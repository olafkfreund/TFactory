---
status: draft
issue: 1850
spec: spec/2026-12-23-1850-verify-job-name-clash.md
tiers:
  1: "heavy — concurrency: two Jobs of one task must never both be live"
  2: "heavy — deployment: decides whether a Job counts as created"
  3: "heavy — concurrency: moves the verification into a worker thread"
reviewers:
  - codex  # plan review, before approval
  - codex  # diff review; Claude implements
files:
  - intent/2026-12-23-1850-verify-job-name-clash.md
  - spec/2026-12-23-1850-verify-job-name-clash.md
  - plan/2026-12-23-1850-verify-job-name-clash.md
  - apps/backend/agents/verify_dispatch.py
  - apps/backend/agents/evaluator.py
  - tests/test_verify_dispatch.py
  - tests/test_evaluator.py
  - tests/test_gen_functional.py
dependencies: []
---

# Plan: a quick rerun must not restart TFactory (#1850)

A finished verify Job stays for five minutes, and its name depends only on the
task. A rerun in that time cannot create its Job, verifies inside the TFactory
container on the event loop, and the health check restarts the container.

Approved decisions:

- Each attempt gets its own Job name, from the job id and its `dispatch_id`.
  `tools/runners/job_dispatch.py`, shared with the hub, does not change.
- Before packing, dispatch probes the previous attempt's Job by its stored name.
  Still active, or no clear answer: the rerun ends as failed with a reason, and
  nothing runs inside the container.
- A 409 on create counts as created. Other creation errors keep the fallback
  inside the container.
- The verification inside the container runs in a worker thread. A stop waits for
  that thread to end.
- Not in this task: the lost first verdict (#1852), the liveness limit, and
  removing the fallback inside the container.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 A rerun started right after a finished run gets its own verify Job and ends with its own verdict. | new tests in tests/test_verify_dispatch.py; after the release one new task and a rerun within five minutes | post-merge |
| O2 A verify Job name that is already taken never leads to a verification inside the TFactory container. | new tests in tests/test_verify_dispatch.py and tests/test_gen_functional.py | pre-merge |
| O3 While a verification runs inside the TFactory container, the health check still answers in time. | new tests through run_evaluator in tests/test_evaluator.py | pre-merge |

## Steps

1. `verify_dispatch.py:550,749,1029`: `verify_job_name(job_id, dispatch_id)`, used
   by dispatch and by `build_verify_job_manifest` (through `cfg.dispatch_id`).
   `verify_dispatch.py:996`, after `previous` is read and before the pack: if the
   previous `worker_ref` is a `k8s-job` with a `job_name`, call `_probe_job` with
   the stored namespace, name and `dispatch_id`. Refuse when it is active (an
   error or an ownership mismatch already reads as active), or when it is not
   found but `create_pending_until` has not passed. Refuse through
   `_fail_unpacked_dispatch` with its own reason, then raise
   `VerifyWorkspacePackError`, as a failed pack does today → verify by tests:
   two attempts get different names and the second is created while the first,
   finished, still exists; active, unclear and pending each refuse, apply nothing
   and leave the archive alone; an old-style stored name is probed as stored
   Deps: none
   Traps: `_fail_unpacked_dispatch` writes the phase `verify_workspace_pack_failed`, so give it a phase argument; the names stay within 63 characters; a verify Job runs with `TFACTORY_VERIFY_EXEC` unset, so it never dispatches and cannot refuse itself
   Skills: none
2. `verify_dispatch.py:1112`, before the general `except`: an exception with
   `status == 409` logs and counts as dispatched → verify by tests: 409 returns a
   `VerifyDispatch` and keeps the worker ref; through
   `_dispatch_verify_as_job_if_enabled` the in-container evaluator is not
   scheduled; a 500 still falls back
   Deps: 1
   Traps: without step 1 a 409 can be the old Job, so both ship in one PR
   Skills: none
3. `evaluator.py:4724,4758,4802`: run `_maybe_run_build`, `_build_all_bundles` and
   `_maybe_run_equivalence_lane` through one small helper around
   `asyncio.to_thread`. On cancellation it waits for the thread, then raises the
   cancellation → verify by tests through `run_evaluator`: while a fake
   verification blocks, a ticker on the loop keeps running; a cancel during it
   ends only after the thread has ended
   Deps: none
   Traps: the module-level names are patched by existing tests, so look them up at call time; `kube_sandbox.py:713` behaves differently with and without a running loop, and in the thread there is none
   Skills: none

## Post-merge

1. With the next TFactory release (needs its own approval): one new small task and
   one rerun within five minutes, about $0.25 (approved by the owner on
   2026-12-23). Check: a second Job with another name, a new verdict, no container
   restart, and a second completion in CFactory. This also closes #1823.

## Tests

- `pytest tests/test_verify_dispatch.py tests/test_probe_job_404.py tests/test_probe_job_active.py tests/test_evaluator.py tests/test_gen_functional.py`
- The new tests fail on the old code.
- The full suites with a temporary HOME; `scripts/ratchet_lint.py`.

## Rollback

Revert the commit. There is no migration. Jobs from the new version keep their
stored name, so the old version still follows them.

## Deviations

None yet.

## Evidence

## Review triage
