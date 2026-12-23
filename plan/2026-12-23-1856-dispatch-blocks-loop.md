---
status: draft
issue: 1856
spec: spec/2026-12-23-1856-dispatch-blocks-loop.md
tiers:
  1: "heavy — concurrency: a thread, the task lock, a stop and the server exit meet here"
  2: "standard — one writer moves to an existing locked helper, with a regression check"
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
- If the lock is busy at the start, retry each second for at most 60 s.
- Server exit waits for running dispatches. SIGKILL is TF#1857, not this change.
- No setting, table, status value or dependency is added.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 The health check answers within 1 s while a verify Job is being dispatched | a ticker on the loop never gaps over 1 s during a 3 s fake dispatch | pre-merge |
| O2 A stop accepted before the Job is created means no Job, and the task stays stopped | stop before the dispatch, planner flow: no Job, `stopped`; stop during it, both flows: 409, status unchanged | pre-merge |
| O3 A rerun is refused while a dispatch runs, or no Job is created for the old attempt | `rerun_pipeline` and the web route are busy; a rerun during the lock wait leads to no Job | pre-merge |
| O4 A stop is never reported as done while a Job for that attempt goes on unnoticed | the answer during a dispatch is 409, also when the planner swallows the cancel | pre-merge |
| O5 A dispatched task's status is not put back to an earlier stage | a review write that overlaps the `evaluating` write keeps `evaluating` | pre-merge |
| O6 The guarantees of #1850 hold | the #1850 tests; giving up on the lock sends one completion event and starts no in-pod verify | pre-merge |
| O7 In production the server keeps answering during a dispatch | after the release: one real task reaches `evaluating`, no failed liveness probe in the pod's events | post-merge |

O7 is not in the intent. It is the production check of O1.

## Steps

1. Dispatch off the loop → verify by `pytest tests/test_dispatch_off_loop.py`.
   - `gen_functional.py`, before `_verify_job_id` (512):
     - `DISPATCHING: dict[Path, asyncio.Future[bool]]`.
     - `_dispatch_locked`: under `task_lock.writer_lock(spec_dir)` run
       `_dispatch_verify_as_job_if_enabled` with `asyncio.to_thread`. On
       `TaskBusyError` sleep 1 s and retry, at most 60 times. After a wait, go on
       only if the status is `generated` and `rerun_count` is unchanged; else
       return True, which means neither a Job nor in-pod. On giving up, the same
       conditional `verify_dispatch_failed` write as at 554-570.
     - `_dispatch_off_loop`: False unless `TFACTORY_VERIFY_EXEC=kubejob`; else
       register the running dispatch before the first `await`, remove it in a
       done callback, and await it through `asyncio.shield`.
   - `_advance_to_evaluator` (472) becomes async and awaits it; so do its calls
     at 1532 and 1642.
   - `_run_dispatch_blocking` (578): drop the running-loop branch with its thread
     pool. It now always runs in the worker thread.
   - `planner.py`: `_advance_to_evaluator` (1484) and `_finalize_replan` (965)
     become async; the calls at 1056 and 1374 are awaited.
   - `planner.stop_planner` (1568): return `"dispatching"` when the folder is in
     `DISPATCHING`, before looking for the planner and again after the wait for
     the cancelled planner.
   - `routes/execution.py:753` `stop_task`: `"dispatching"` → 409 `The verify Job
     is being started; it cannot be stopped`.
   - `server/main.py`, before `drain_own_inline_stages`: wait for the values of
     `DISPATCHING`, at most `SHUTDOWN_DRAIN_SECONDS`.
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
2. `review_lane.py:46` `_write_status_patch`: call
   `workspace_status.write_status_patch(spec_dir, "review", **fields)`, which
   takes the status lock and sends the same stage event → verify by
   `pytest tests/test_dispatch_off_loop.py -k review tests/test_review_lane.py`.
   Deps: none
   Traps: remove imports that are no longer used.
   Skills: none

## Post-merge

1. Release with the next TFactory version, after the owner's OK. Then O7.

## Tests

- The verify commands above; each new test fails on `dev` first, except the guard
  "stop before the dispatch".
- One new test runs the real `dispatch_verify_job` with a fake cluster and a real
  SQLite store under the lock.
- Passing: `test_verify_dispatch`, `test_gen_functional`, `test_liveness*`,
  `test_web_liveness_sweep`, `test_review_lane*`, `test_handback_rerun`, full CI,
  ruff, and the ratchet on its own.

Tried in a throwaway copy: about 61 lines added and 21 removed in 5 files. All
of the cases above except the web rerun route and the server's own exit passed,
together with the files listed. Not tried: a real Kubernetes cluster.

## Rollback

Revert the commits. No data, schema or setting changes.

## Deviations

None yet.

## Evidence

None yet.

## Review triage

None yet.
