---
status: approved
issue: 1940
intent: intent/2026-12-25-1940-regression-cronjob-limit.md
---

# Spec: a time limit for the regression CronJob (#1940)

## Design

Decided by the manager on the owner's pre-approval of 2026-12-23.

- New value `regressionSchedule.activeDeadlineSeconds`, default 82800, rendered
  on `jobTemplate.spec`. `null` removes it. The schema refuses `0` and strings.
- Delete the `TFACTORY_WORKSPACES_PVC` entry from the CronJob env.

How long a run can take:

- Each corpus entry runs one after another (`runner.run_corpus`).
- A lane Job has a 900 s deadline (`run_pytest_lane_via_nix`). It is dispatched
  up to twice when pytest prints no exit marker, and `RetryingRunner` allows 2
  attempts per test. Worst case is about 1 hour per test, plus scheduling.
- The number of tests and projects has no upper bound, and all projects share
  one Job. So no finite default covers every corpus.

82800 is the longest limit that still ends a stuck run before the next nightly
start, so a stuck run costs no later night. It holds 23 tests that all take the
worst case, or 276 tests of 5 minutes each. Larger corpora raise the value.

A cut-off run is safe as the code stands:

- `run_regression` stores the run only after the last test, and
  `cli.main` calls `notify_aifactory` (the revert request) only after that.
- The run, pointer, baseline, trend and quarantine files are written atomically.
  The two report files are not, and nothing reads them back.
- A cut between storing and baseline advance leaves the old baseline, so a
  regression is reported again by the next run.
- The shell is PID 1, so Python gets no catchable signal before the kill and
  turns nothing into an `ERROR` outcome.
- A project finished earlier in the same Job keeps its complete result.

## Alternatives rejected

- A shorter default such as 6 or 12 h: could cut a large corpus that is working.
- A per-project limit with `timeout` in the shell loop: a second mechanism, and
  it does not end a `Pending` Job.
- No schema entry: `12h` would reach the API server and fail at apply time.

## Risks

- A corpus that needs more than 23 h is now cut every night. It records nothing,
  and the Job shows `DeadlineExceeded`. The README says to raise the value.
- Kubernetes deletes the pod of a Job past its deadline, so its log is lost
  unless logs are collected elsewhere.
- Lane Jobs already started run on until their own 900 s deadline.
- All projects share one Job and run in a fixed order, so the projects listed
  after the cut-off one do not run, on every run that hits the limit.
- A killed run skips the `finally` that removes the lane's scratch copy
  (`nix_env.py`, `_nixrun-*`), so one copy of the checkout can stay at the root
  of the workspaces volume per cut-off run. The same kill skips `discard()`
  (`kube_sandbox.py`), so the lane's archives (keys under `tfactory/_/tfsbx-`)
  can stay in the object store. Both documented; a sweep is a follow-up, not
  part of this issue.
- Jobs created before the upgrade have no limit; delete an unfinished one once.
- `helm upgrade --reuse-values` does not take the new default, so no limit is
  rendered there unless the value is set.
- With a schedule more frequent than daily, a stuck run skips the starts within
  23 h unless the value is lowered.

## Verification

- O1: `tests/helm/test_regression_cronjob_limits.py`
- O2: the same file (default, set, a large value from a
  values file, `null`, `0` and `12h`)
- O3: `tests/test_regression_orchestrator.py::test_a_run_cut_off_mid_corpus_records_nothing`
