---
status: approved
issue: 1856
spec: spec/2026-12-23-1856-dispatch-blocks-loop.md
tiers:
  1: "heavy — concurrency: a thread, the task lock, a stop and the server exit meet here"
  2: "standard — one writer takes an existing lock, with a regression check"
reviewers:
  - codex (plan)  # one read-only review of the draft; step 1 is heavy
  - codex (diff)  # another provider than the implementer
files:
  - apps/backend/agents/gen_functional.py
  - apps/backend/agents/planner.py
  - apps/backend/agents/review_lane.py
  - apps/web-server/server/main.py
  - apps/web-server/server/routes/execution.py
  - tests/test_dispatch_off_loop.py
  - tests/test_evaluator.py
  - tests/test_gen_functional_routing.py
  - tests/test_planner.py
  - tests/test_source_suite.py
  - tests/test_stop_during_ingest.py
  - plan/2026-12-23-1856-dispatch-blocks-loop.md
dependencies: []
---

# Plan: starting a verify Job must not stop the server from answering (#1856)

`_run_dispatch_blocking` starts a thread and then waits for it on the server's
loop. Packing the workspace, the database and the Kubernetes create took 4.2 s in
production. The health check has a 1 s limit; three misses restart the server.

Approved decisions:

- The dispatch runs in a thread and is **awaited**, under the existing task lock.
  The caller still gets "dispatched or run in-pod".
- **A stop during a dispatch is refused** (409) and changes nothing, in both
  flows: Gen-Functional's own task and a Planner replan. No Job is deleted.
- A rerun, handback, delete or ingest during a dispatch is refused as busy by the
  lock they already take.
- If the lock is busy at the start, retry each second for at most 60 s. Each time
  it is taken, dispatch only if the attempt is still the one that asked.
- Server exit waits for running dispatches after the inline stages, within one
  deadline. SIGKILL is TF#1857, not this change.
- No setting, table, status value or dependency is added.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 The health check answers within 1 s while a verify Job is being dispatched | `GET /api/health` during a 3 s fake dispatch, and a ticker on the loop | pre-merge |
| O2 A stop accepted before the Job is created means no Job, and the task stays stopped | stop before the dispatch, planner flow: no Job, `stopped`; stop during it, both flows: 409, status unchanged | pre-merge |
| O3 A rerun is refused while a dispatch runs, or no Job is created for the old attempt | `rerun_pipeline`, the web route and a real handback get the lock's busy message; a rerun that wins the gap leads to no Job | pre-merge |
| O4 A stop is never reported as done while a Job for that attempt goes on unnoticed | the answer during a dispatch is 409, also when the planner swallows the cancel; a dispatch that already failed keeps its status | pre-merge |
| O5 A dispatched task's status is not put back to an earlier stage | two forced overlapping writes: `evaluating` and the review fields both stay | pre-merge |
| O6 The guarantees of #1850 hold | the #1850 tests; giving up on the lock sends one completion event and starts no in-pod verify | pre-merge |

## Steps

1. Dispatch off the loop → verify by `pytest tests/test_dispatch_off_loop.py`.
   - `gen_functional.py`, before `_verify_job_id` (512):
     - `DISPATCHING: dict[Path, asyncio.Future[bool]]`.
     - `_dispatch_off_loop`: False unless `TFACTORY_VERIFY_EXEC=kubejob`; True if
       the folder is already in `DISPATCHING`. Else read status and `rerun_count`,
       register the running dispatch, all before the first `await`; remove it in a
       done callback; await it through `asyncio.shield`.
     - `_dispatch_locked`: under `task_lock.writer_lock(spec_dir)`, return True
       (neither a Job nor in-pod) if status or `rerun_count` changed; else run
       `_dispatch_verify_as_job_if_enabled` with `asyncio.to_thread`. On
       `TaskBusyError` sleep 1 s and retry, at most 60 times. On giving up, if the
       folder exists, write `failed` / `verify_dispatch_failed` under the same
       condition, through `asyncio.to_thread`.
   - `_advance_to_evaluator` (472) becomes async and awaits it; so do its calls
     at 1532 and 1642.
   - `_run_dispatch_blocking` (578): drop the running-loop branch with its thread
     pool. It now always runs in the worker thread.
   - `planner.py`: `_advance_to_evaluator` (1484) and `_finalize_replan` (965)
     become async; the calls at 1056 and 1374 are awaited.
   - `planner.stop_planner` (1568): return `"dispatching"` when the folder is in
     `DISPATCHING`, before looking for the planner and again after the wait for
     the cancelled planner. After that wait also return None when the status is
     `failed` with a phase that starts with `verify_`.
   - `routes/execution.py:753` `stop_task`: `"dispatching"` → 409 `The verify Job
     is being started; it cannot be stopped`.
   - `server/main.py`, after `drain_own_inline_stages`: wait for the values of
     `DISPATCHING` for what is left of `SHUTDOWN_DRAIN_SECONDS`. Test the real
     lifespan: a dispatch already running, one started by an inline stage during
     the drain, and the deadline.
   - Test the MCP stdio stop proxy: it passes the 409 on.
   - Existing tests, assertions unchanged. Await the call: seven in
     `test_evaluator.py`, one each in `test_gen_functional_routing.py`,
     `test_planner.py` and `test_stop_during_ingest.py`. Async fake: one in
     `test_planner.py`, two in `test_source_suite.py`.
   Deps: none
   Traps: a call that is not awaited passes without running, for example
   `test_advance_to_evaluator_swallows_import_errors`; run the changed files with
   `-W error::RuntimeWarning`. No `await` between the look in `DISPATCHING` and
   `task.cancel()`. Run tests with a temporary HOME; run `ratchet_lint.py` alone.
   Skills: none
2. `review_lane.py:46` `_write_status_patch`: read and write under
   `workspace_status.worker_ref_lock`, and write with `write_json_atomic`. The
   timestamps and the guard around the stage event stay as they are → verify by
   `pytest tests/test_dispatch_off_loop.py -k review tests/test_review_lane.py`.
   Deps: none
   Traps: the lock waits. The lane is off by default; do not add a thread for it.
   Skills: none

## Post-merge

1. File a CFactory issue: a stop that TFactory refuses is shown as accepted, and
   the card ends as stopped when the task finishes.
2. Release with the next TFactory version, after the owner's OK. Then check O1 in
   production: one real task reaches `evaluating` with no failed liveness probe.

## Tests

- The verify commands above; each new test fails on `dev` first, except the guard
  "stop before the dispatch".
- One new test runs the real `dispatch_verify_job` with a fake cluster and a real
  SQLite store under the lock.
- Passing: `test_verify_dispatch`, `test_gen_functional`, `test_liveness*`,
  `test_web_liveness_sweep`, `test_review_lane*`, `test_handback_rerun`, full CI,
  ruff, and the ratchet on its own.

Tried in a throwaway copy, about 75 lines in 5 files: all cases above except the
health request, the web rerun route, the handback, the stdio proxy and the real
lifespan. 330 tests passed in the files that change or use this path. Not tried:
a real Kubernetes cluster.

## Rollback

Revert the commits. No data, schema or setting changes.

## Deviations

After the Codex diff review, all in step 1:

- The task lock is taken inside the worker thread, not around the `await`, so a
  loop that goes down cannot release it while the Job is being created.
- `DISPATCHING` holds the attempt with the running dispatch. A caller for a newer
  attempt waits for the older one and then dispatches; only a caller for the same
  attempt does nothing.
- `handback/rerun.py` (not in `files:`): the rerun reads and writes the status
  under `worker_ref_lock` too, so giving up on the lock cannot overwrite it.
- `server/main.py`: the wait for the inline stages has its own thread, because
  dispatches can fill the shared pool.
- Giving up on a deleted task writes nothing (`FileNotFoundError`), instead of a
  check that the folder exists.

## Evidence

- 1: `pytest tests/test_dispatch_off_loop.py -W error::RuntimeWarning` → 24 passed
- 1 red: `the health test on origin/dev, its synchronous dispatch called from a coroutine` → failed, loop blocked 3.0 s
- 1 red: `pytest tests/test_dispatch_off_loop.py on origin/dev, before the deleted-task case was added` → 18 failed, 1 passed (the guard "stop before the dispatch"); most fail because the call is not async there
- 1: `pytest test_evaluator test_gen_functional_routing test_gen_functional test_source_suite (188), test_planner (71), test_stop_during_ingest test_bare_task_id test_mcp_stdio_spec_tasks (53), test_verify_dispatch (160), test_liveness* test_web_liveness_sweep test_review_lane* test_process_hardening (85), test_handback_rerun test_handback_webhook test_task_lock (154)` → all passed
- 2: `pytest tests/test_dispatch_off_loop.py -k review tests/test_review_lane.py` → passed
- 2 red: `test_an_overlapping_review_write_keeps_evaluating on origin/dev` → failed, the status went back to generated
- 1 red: `the five cases added after the diff review, on the reviewed commit` → 5 failed
- 1: `after the review fixes: the files above plus test_verify_workspace, test_tfactory_routes_tasks, test_startup_hook_globals` → 815 passed
- O1: `test_health_answers_while_a_job_is_created` → passed
- O2: `test_a_stop_before_the_dispatch_makes_no_job, test_a_stop_during_the_dispatch_is_refused` → 3 passed
- O3: `test_reruns_are_busy_during_the_dispatch, test_a_rerun_*, test_a_second_caller_makes_no_second_job` → 4 passed
- O4: `test_a_planner_that_ignores_the_cancel_and_dispatches, test_a_dispatch_that_failed_keeps_its_status, test_the_mcp_stop_passes_the_refusal_on` → 3 passed
- O5: `test_an_overlapping_review_write_keeps_evaluating` → passed
- O6: `test_a_lock_that_*, test_the_in_pod_answer_is_kept, test_the_server_exit_*, test_verify_dispatch` → passed

## Review triage

- codex-plan r1: 8 findings
- codex-plan r1 F1 [blocker] CFactory reports a refused stop as accepted => rejected: it does the same today, as TFactory answers 404 in the normal flow and CFactory keeps the card at stopping (`card_intake.py:129`); own CFactory issue under Post-merge; the proxy test is added
- codex-plan r1 F2 [blocker] a second caller can dispatch after the first releases the lock => fixed (plan/2026-12-23-1856-dispatch-blocks-loop.md); the restore of an earlier Job is not changed here
- codex-plan r1 F3 [blocker] the second look misses a dispatch that already failed => fixed (plan/2026-12-23-1856-dispatch-blocks-loop.md)
- codex-plan r1 F4 the timeout can fail the wrong workspace and block the loop => fixed (plan/2026-12-23-1856-dispatch-blocks-loop.md)
- codex-plan r1 F5 a cancelled caller loses the in-pod answer => rejected: a stop never cancels during a dispatch, so only a server exit does, and then no in-pod verify could run (TF#1857)
- codex-plan r1 F6 the server exit can miss a dispatch started by a draining stage => fixed (plan/2026-12-23-1856-dispatch-blocks-loop.md)
- codex-plan r1 F7 health request, busy message, handback and overlap are not tested => fixed (plan/2026-12-23-1856-dispatch-blocks-loop.md)
- codex-plan r1 F8 the shared helper changes timestamps and the event guard => fixed (plan/2026-12-23-1856-dispatch-blocks-loop.md)
- codex-diff r1: 5 findings
- codex-diff r1 F1 [blocker] the lock is released while the thread still works => fixed (apps/backend/agents/gen_functional.py)
- codex-diff r1 F2 [blocker] a newer attempt is taken for a duplicate => fixed (apps/backend/agents/gen_functional.py)
- codex-diff r1 F3 [blocker] giving up can overwrite a rerun => fixed (apps/backend/agents/handback/rerun.py); a folder swapped by an ingest within the write itself stays possible, as for every status writer today
- codex-diff r1 F4 the exit deadline misses the wait for a free thread => fixed (apps/web-server/server/main.py)
- codex-diff r1 F5 one sleep after the last try => fixed (apps/backend/agents/gen_functional.py)
