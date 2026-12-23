---
status: approved
issue: 1856
intent: intent/2026-12-23-1856-dispatch-blocks-loop.md
---

# Spec: dispatch off the server's loop, under the task lock

Revised: the version approved on 2026-12-23 removed the Job when a stop came
during its creation. While preparing the plan a test showed that a stop reaches
only a planner's task. In the normal flow Gen-Functional dispatches in its own
task, so the stop answered "Task is not running" and the Job was created. The
owner chose to refuse the stop instead ("do A", 2026-12-23), which intent
question 1 names as the alternative.

Revised again after the plan review (Codex, 8 findings), changed from the version
approved the same day: the attempt is checked on every start, not only after a
wait; a stop does not overwrite a dispatch that already failed; the server exit
waits for dispatches after the inline stages, within one deadline; the review
lane keeps its own writer and takes the status lock.

## Design

Run the dispatch in a thread and **await** it, holding the existing task lock.
It is not fire-and-forget: the caller still gets "dispatched or run in-pod".
Paths are under `apps/backend/agents/`.

1. `gen_functional.py`: `_advance_to_evaluator` (472) becomes async. A new
   `_dispatch_off_loop` does nothing unless `TFACTORY_VERIFY_EXEC=kubejob`.
   Otherwise it takes `task_lock.writer_lock(spec_dir)` and runs
   `_dispatch_verify_as_job_if_enabled` with `asyncio.to_thread`. A cancel of the
   caller does not end it. `_run_dispatch_blocking` (578) loses its own thread
   pool. The in-pod fallback stays on the loop.
2. All callers await: `run_gen_functional` (two places);
   `planner._advance_to_evaluator`, called only by `planner._finalize_replan`,
   which has one caller inside an async function and becomes async.
   `verify_pipeline` does not use this path.
3. A new dict in `gen_functional`, `DISPATCHING` (task folder → running
   dispatch), is set before the first `await` and cleared when the dispatch ends.
4. **Stop is refused.** `planner.stop_planner` first looks in `DISPATCHING`. If
   the task is there it returns `"dispatching"`, cancels nothing and writes
   nothing. The stop route answers 409 "The verify Job is being started; it
   cannot be stopped". This holds for both flows. It looks again after waiting
   for a cancelled planner: an agent session can swallow the cancel and go on to
   dispatch. If that dispatch has already failed (`failed`, phase `verify_…`), the
   stop writes nothing and answers "not running".
5. **Rerun is refused** by the task lock, a kernel `flock`. Web rerun, handback,
   the MCP tool, ingest replacement and delete already take it and report busy.
6. Lock busy at the start (for example a workspace restore): retry each second
   without blocking, for at most 60 s. Status and `rerun_count` are read before
   the first `await`. Each time the lock is taken, dispatch only if both are
   unchanged; otherwise do nothing and do not run in-pod. A second caller for the
   same folder finds it in `DISPATCHING` and does nothing. On giving up, write
   `verify_dispatch_failed` under the same condition, in a thread because it
   waits for the status lock, and only if the task folder still exists.
7. **Server exit.** The web lifespan (`server/main.py`) waits for `DISPATCHING`
   after `drain_own_inline_stages`, because one of those stages may start a
   dispatch. Both share one `SHUTDOWN_DRAIN_SECONDS`.
8. `review_lane._write_status_patch` (46-57) reads and writes under
   `worker_ref_lock` and writes by rename. Its timestamps and its guard around
   the stage event stay.

No Job is deleted. No setting, table or dependency is added.

## Orders of events

| Event | What happens | Enforced by |
| --- | --- | --- |
| Stop before the dispatch starts, planner flow | stopped; no dispatch | existing `_stop_accepted` |
| Stop during the dispatch, either flow | 409, the Job is created | `DISPATCHING` |
| Stop while waiting for the lock | 409 | `DISPATCHING` |
| Planner ignores the cancel and dispatches | 409 | second look, step 4 |
| Stop after the dispatch | "not running", as today | none |
| Rerun or handback during the dispatch | refused busy; caller retries | task lock |
| Rerun just before the lock is free, or before it is first taken | dispatch sees it and does nothing | check in step 6 |
| Second caller for the same task | does nothing | `DISPATCHING`, check in step 6 |
| Planner ignores the cancel, dispatch fails at once | its failure stays, one event | step 4 |
| Late review write | only review fields, status kept | status lock |
| SIGTERM during the dispatch, or before an inline stage starts one | server exit waits for it | step 7 |
| SIGKILL before "evaluating" | stays `generated` (as today; TF#1857) | none |
| SIGKILL after "evaluating" | reconciler ends it after the create grace | existing reaper |
| Two replicas dispatch one task | the second waits, then finds `evaluating` | lock |

The stop check and the cancel run on the loop with no `await` between them, so a
dispatch cannot start in the gap. `DISPATCHING` is per process: a stop served by
another replica answers "not running", as today. The chart runs one replica.

#1850 guarantees: kubejob mode still never falls back to an in-container verify
on an error (same `except` path), and each failure has one writer of `failed`.

## Alternatives rejected

- Remove the Job on a stop (the earlier version): about 85 more lines, deletes
  Jobs in the cluster, and still misses the normal flow.
- Fire-and-forget: loses the in-pod fallback answer; a lost task has no end.
- A `dispatching` status: every reader must learn it, and a dead server leaves
  it behind.
- Cancelling the thread: Python cannot; the create would still land.

## Risks

- A person cannot stop a task for the seconds a dispatch takes, or up to 60 s
  more while the lock is busy. The answer says so.
- Server exit can take as long as one dispatch.
- Tests that replace `_advance_to_evaluator` with a plain function must change.
  A call that is not awaited passes without running: every direct call in the
  tests is updated, also those that do not fail.
- A server exit that runs out of time cancels the caller. If the dispatch then
  answers "run in-pod", nobody does; the task stays `generated` (TF#1857).
- **CFactory** shows a refused stop as "stop accepted" and the card as stopping
  until the task ends, then as stopped. It does so today too, because TFactory
  answers "not running" in the normal flow. It needs its own CFactory issue.
- An interrupted ingest also counts as a busy lock. It ends after 60 s in
  `verify_dispatch_failed`, or in nothing if the folder is gone.
- Rollback: revert the PR. No data or schema changes.

## Size and trial

About 75 lines in 5 files, plus tests. The full design was tried in a throwaway
copy: every case in the table except the web rerun route, the real server exit
and SIGKILL; also the real `dispatch_verify_job` with a fake cluster. 13 calls or
fakes in existing tests were updated, assertions unchanged. Not tried: a real
Kubernetes cluster.

## Verification

Each test fails on today's code.

- O1: `GET /api/health` answers within 1 s while a 3 s fake dispatch runs, and a
  ticker on the loop never gaps over 1 s.
- O2: stop in the planner flow before the dispatch: no Job, status `stopped`
  (guard). Stop during it, both flows: 409, status unchanged.
- O3: `rerun_pipeline`, the web route and a real handback during a dispatch are
  refused with the lock's own message, and one Job is created.
- O4: the stop answer during a dispatch is never "stopped" or "stopping", also
  when the planner swallows the cancel first.
- O5: a review write overlapping the "evaluating" mark keeps `evaluating`.
- O6: existing #1850 tests pass; giving up on the lock sends one completion event
  and starts no in-pod verify.
- Supports O6: the server exit returns only after the dispatch ends; a cancelled
  caller does not end the dispatch.

## Open questions

None
