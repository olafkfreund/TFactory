---
status: approved
issue: 1974
tiers:
  1: "standard - local new logic in the sandbox lifecycle, with a regression check"
  2: "light - changelog"
reviewers:
  - agy (plan)  # which pod states count as never started
  - agy (diff)  # provider other than the implementer
files:
  - plan/2026-12-28-1974-pod-never-started.md
  - apps/backend/tools/runners/kube_sandbox.py
  - apps/backend/agents/evaluator.py
  - apps/backend/agents/regression/runner.py
  - apps/backend/agents/nix_env.py
  - tests/test_pod_never_started_1974.py
  - CHANGELOG.md
dependencies: []
---

# Plan: a pod that never started is not a failed test (#1974)

## Why

When the lane's pod cannot be scheduled or its image cannot be pulled, no test
runs, yet a regression run records FAILED. `lane_never_ran` knows only a failed
pack or input fetch. The evaluator, stability and browser lanes use the same
function and misread it the same way.

## Proposed outcome

- **O1.** A run with positive evidence that its test container never started is "could not run", with the reason.
- **O2.** Every other run is graded as before.

## Design

Fixed in `kube_sandbox.py`, so every lane gets it. Decided by the manager on the
owner's pre-approval of 2026-12-23.

- While waiting, `_run_job` looks at the pod until it has seen the `lane`
  container running or terminated. The Job deadline deletes a pending pod, so
  the last pod seen is remembered.
- "Never started" needs positive evidence. The Job did not succeed, `lane` was
  never seen started, and the last pod seen is `Pending`, not evicted
  (`reason: Evicted` or a `DisruptionTarget` condition), and is unscheduled or has
  a container waiting on an image pull or configuration reason (`PodInitializing`
  and `ContainerCreating` do not count).
- Then it returns `[kube-sandbox] lane never started: <reason>` plus the
  not-collected marker, and nothing is collected. Otherwise the result is as
  before: eviction, a pod gone without evidence, a deadline just after the pod
  was ready to start, no pod ever seen.
- `_describe_pod` adds the pod's reason (`reason=Evicted`), a disruption and the
  scheduling reason.
- `lane_never_ran` accepts that first line, as it does a failed pack. A log from
  a started container that begins with a host-only first line gets `[lane log]`
  above it, so a test cannot fake it.
- The regression runner raises `LaneNotCollectedError` as it already does:
  nothing is saved or notified.
- `run_pytest_lane_via_nix` does not retry a never-started lane: it has already
  waited the whole deadline.
- Rejected: reading the Job's events for a pod that a quota refused. It needs a
  wider cluster role for a rare case. Decided by the manager on the owner's
  pre-approval of 2026-12-23.

## Done when

| Outcome | Proven by (`tests/test_pod_never_started_1974.py`) | When |
|---|---|---|
| O1 never started is "could not run" | `test_a_pod_that_never_started_never_ran`, `test_the_regression_run_could_not_run`, `test_a_pod_that_never_started_is_not_retried` | pre-merge |
| O2 a started lane is still graded | `test_a_started_lane_is_still_graded`, `test_without_evidence_the_result_is_unchanged` | pre-merge |

## Risks

- A pod last seen unscheduled or failing to pull that then starts and vanishes
  within one 3 s poll is still called never started.
- A pod or Job that a quota refuses keeps the result it has today.

## Steps

1. Add the tests, then the change in `kube_sandbox.py` and the two wordings that
   name only the old causes (`evaluator.py`, `runner.py`), the retry stop
   (`nix_env.py`) → verify by the new
   file and every test file that names these modules.
   Deps: none
   Traps: the pod is gone after the Job deadline. A test's own output must not
   be able to fake the marker.
   Skills: none
2. `CHANGELOG.md` (Unreleased, Fixed) → verify by `git diff`.
   Deps: 1
   Traps: none.
   Skills: none

## Tests

`tests/test_pod_never_started_1974.py` and every test file that names
`kube_sandbox`, `evaluator` or `regression`.

## Rollback

Revert the PR. No data migration.

## Deviations

None yet.

## Evidence

- 1 red: `pytest tests/test_pod_never_started_1974.py` with the new tests on dev's code → 7 failed, 7 passed
- 1: `pytest tests/test_pod_never_started_1974.py` → 15 passed
- 1: `pytest` on the tests/ files that name kube_sandbox, nix_env, regression or evaluator → 3147 passed, 2 skipped
- 2: CHANGELOG.md
- O1: `pytest tests/test_pod_never_started_1974.py` → 15 passed
- O2: `pytest tests/test_pod_never_started_1974.py` → 15 passed

## Review triage


- agy-plan r1: 4 findings
- agy-plan r1 F1 [blocker] evicted pods read as never started, eviction reason dropped => fixed (apps/backend/tools/runners/kube_sandbox.py)
- agy-plan r1 F2 [blocker] deadline race or vanished pod read as never started => fixed (apps/backend/tools/runners/kube_sandbox.py)
- agy-plan r1 F3 test output can still fake the never-ran marker => fixed (apps/backend/tools/runners/kube_sandbox.py)
- agy-plan r1 F4 never-started lane is retried, waiting the deadline twice => fixed (apps/backend/agents/nix_env.py)
- agy-diff r1: 1 finding
- agy-diff r1 F1 No test for a pod that is being disrupted => fixed (tests/test_pod_never_started_1974.py)
