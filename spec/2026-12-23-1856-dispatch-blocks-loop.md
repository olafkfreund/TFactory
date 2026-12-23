---
status: approved
issue: 1856
intent: intent/2026-12-23-1856-dispatch-blocks-loop.md
---

# Spec: dispatch off the server's loop, under the task lock

## Design

Run the dispatch in a thread and **await** it, holding the existing task lock.
It is not fire-and-forget: the caller still gets "dispatched or run in-pod".
Paths are under `apps/backend/agents/`.

1. `gen_functional.py`: `_advance_to_evaluator` (472) becomes async. A new
   `_dispatch_off_loop` does nothing unless `TFACTORY_VERIFY_EXEC=kubejob`.
   Otherwise it takes `task_lock.writer_lock(spec_dir)`, runs
   `_dispatch_verify_as_job_if_enabled` with `asyncio.to_thread`, and keeps
   waiting if it is cancelled. `_run_dispatch_blocking` (578) loses its own
   thread pool (621-633). The in-pod fallback stays on the loop.
2. Callers, all made to await: `run_gen_functional` (1532, 1642);
   `planner._advance_to_evaluator` (1484), called only by
   `planner._finalize_replan` (965, at 1056). `_finalize_replan` is sync, has
   one caller (1374, inside async `_run_planner_replan`) and becomes async.
   `verify_pipeline` does not use this path.
3. **Busy** is the task lock itself, a kernel `flock` next to the task folder.
   There is no new marker. It is taken before the first `await`, so nothing
   runs between the `generated` write and the lock. Every rerun path already
   takes it: web rerun (`tfactory_tasks.py:1309`, 409), handback
   (`handback.py:311`, caught at 316), `rerun_pipeline` (`rerun.py:289`) for the
   MCP tool, and ingest replacement. Task delete (`tasks.py:1605`) is refused too.
4. MCP `task_rerun` runs in the stdio server
   (`apps/backend/mcp_server/tfactory_server.py`), a separate process. It works
   on local files, so it meets the same lock and already reports
   `TaskBusyError` (`task_control.py:2391`). With `TFACTORY_API_URL` it is
   refused outright.
5. Lock busy at the start (for example a workspace restore): retry each second
   without blocking, for at most 60 s. After a wait, dispatch only if status is
   still `generated` and `rerun_count` is unchanged; otherwise do nothing and do
   not run in-pod. On giving up, use the existing `verify_dispatch_failed` write.
6. **Stop.** `planner.stop_planner` records the task in a new in-memory set
   before `task.cancel()`. This tells a stop from a shutdown cancel.
   - `dispatch_verify_job` gets a `stopped` callable, checked just before the
     create (1117). If true, no create is sent.
   - After the thread ends, a stop means `verify_dispatch.withdraw_dispatch`
     runs, only for a `worker_ref` this dispatch wrote (`dispatch_id` changed).
   - It first writes the restore sentinel (`restored=False`), so a late
     push-back is never restored. Then it deletes the Job with this attempt's
     annotation and a uid precondition, using **Foreground** propagation, and
     retries (1 s doubling to 30 s) until the Job reads as not found.
   - If the create was sent but the Job was never seen (timeout), "not found"
     counts only after the ref's `create_pending_until`.
   - It then marks its row stuck (`mark_stuck` with `expected_worker_ref`), also
     retried. It sends no completion event: the stop sends the only one.
   - The planner task stays alive all this time, so the existing 30 s limit
     answers "stopping", and the lock and `live_planner` keep reruns refused.
7. `stop_planner` returns None, writing nothing, when the dispatch already
   failed the task (`status=failed`, phase `verify_…`). Today it would write over it.
8. **Shutdown.** `gen_functional` keeps a set of running dispatch tasks, and the
   web lifespan (`server/main.py`, beside `drain_own_inline_stages`) awaits them,
   bounded by `SHUTDOWN_DRAIN_SECONDS`. Without this the thread is killed.
9. `review_lane._write_status_patch` (46-57) uses the locked
   `workspace_status.write_status_patch(spec_dir, "review", ...)`.

RBAC already allows Job `delete`. No setting, table or dependency is added.

## Orders of events

| Event | What happens | Enforced by |
| --- | --- | --- |
| Stop during pack or database writes | no create; "stopped" | `stopped` check |
| Stop during the create | wait, delete, then "stopped" | withdraw |
| Stop, create result unknown, or API down | "stopping" until the Job is confirmed gone | 30 s limit, `cancel_pending` |
| Second stop while "stopping" | the wait goes on | cancel is absorbed until done |
| Rerun or handback during dispatch | refused busy; caller retries | task lock |
| Rerun just before the lock is free | dispatch sees it and does nothing | recheck in step 5 |
| Late push-back from a withdrawn Job | not restored | sentinel |
| Late review write | only review fields, status kept | status lock |
| SIGTERM during dispatch | shutdown waits for it | drain |
| SIGKILL or drain timeout, before "evaluating" | stays `generated` (as today; follow-up) | none |
| The same, after "evaluating" | reconciler ends it after the create grace | existing reaper |
| Kill while withdrawing | never reported "stopped"; a restore cannot overwrite it | sentinel written first |
| Stop served by another replica | refused "not running", nothing changes | `live_planner` |
| Two replicas dispatch one task | the second waits, then finds `evaluating` | lock, `expected_worker_ref` |

The lock holds across replicas only where the volume honours `flock`, as for all
its users today. The chart runs one replica.

#1850 guarantees: kubejob mode still never falls back to an in-container verify
on an error (same `except` path), and each failure still has one writer of
`failed`, plus step 7.

TF#1853 is not solved and not widened: withdraw touches only its own attempt, and
no rerun can start while it holds the lock.

## Alternatives rejected

- Fire-and-forget: loses the in-pod fallback answer and lets the review lane
  start mid-dispatch; a lost task would leave no end.
- A `dispatching` status or marker: every reader must learn it, and a dead
  server leaves it behind. The lock is dropped by the kernel.
- Adding `generated` to the handback's active list: it is also a resting state
  when auto-verify is off.
- Cancelling the thread: Python cannot; the create would still land.
- Refusing the stop instead of deleting: not needed, delete is small.

## Risks

- A hung Kubernetes API keeps a stopped task "stopping" and busy. This is the
  honest answer, and it clears by itself or on restart.
- Shutdown can now take as long as one dispatch (pack plus 30 s create).
- A Job that runs for the seconds before deletion could itself send an event
  from its pod. It is not expected to reach a verdict that fast.
- Callers that mock `_advance_to_evaluator` with a plain function break in tests.
- Rollback: revert the PR. No data or schema changes; a sentinel left behind is
  cleared by the next dispatch.

## Verification

Each test fails on today's code.

- O1: a ticker on the loop with a 3 s fake dispatch never gaps over 1 s.
- O2: stop during a slow pack: no create, task `planner_failed`/`stopped`.
- O3: `rerun_pipeline` and the web route during a dispatch are refused busy, and
  one Job is created.
- O4: stop during a slow create: one delete before "stopped"; with delete
  failing, the answer is "stopping". A pushed-back archive is then not restored.
- O5: a review write overlapping the "evaluating" mark keeps `evaluating`.
- O6: existing #1850 tests pass; a pack failure with a concurrent stop queues one
  completion event.
- Shutdown (supports O6): the drain returns only after the dispatch ends.

## Open questions

None
