---
status: draft
issue: 1940
spec: spec/2026-12-25-1940-regression-cronjob-limit.md
tiers:
  1: "heavy - deployment change: Kubernetes now ends a chart Job"
  2: "light - documentation"
reviewers:
  - agy (plan)  # independent check of the default limit and the cut-off safety
  - agy (diff)  # a provider other than the implementer
files:
  - intent/2026-12-25-1940-regression-cronjob-limit.md
  - spec/2026-12-25-1940-regression-cronjob-limit.md
  - plan/2026-12-25-1940-regression-cronjob-limit.md
  - charts/tfactory/templates/regression-cronjob.yaml
  - charts/tfactory/values.yaml
  - charts/tfactory/values.schema.json
  - tests/helm/test_regression_cronjob_limits.py
  - tests/test_regression_orchestrator.py
  - charts/tfactory/README.md
  - docs/regression-suite.md
  - CHANGELOG.md
dependencies: []
---

# Plan: a time limit for the regression CronJob (#1940)

The regression Job has no `activeDeadlineSeconds`, so with `Forbid` one stuck run
stops every later one. Its pod also sets `TFACTORY_WORKSPACES_PVC`, which no
code reads.

Rules, all decided by the manager on the owner's pre-approval of 2026-12-23:

- New value `regressionSchedule.activeDeadlineSeconds`, default 82800 (23 h),
  on `jobTemplate.spec`, rendered with `int64`. `null` removes it; the schema
  refuses `0` and strings.
- Why 23 h: tests run one after another, the worst case is about 1 h per test
  (2 attempts x 2 lane Jobs x 900 s), and the corpus has no upper bound. 23 h is
  the longest limit that still ends a stuck run before the next nightly start.
- A cut-off run needs no code change: the run is stored and the revert requested
  only after the last test. It can leave a `_nixrun-*` scratch copy on the
  volume, and the lane's archives (keys under `tfactory/_/tfsbx-`) in the object
  store; both are documented, and a sweep is a follow-up.
- The limit reaches only new Jobs, and `--reuse-values` does not take the new
  default. The changelog says both.
- Remove the variable from the CronJob only. The Deployment's copy stays, so the
  default render does not change.
- #1936 also edits these files and merges first.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 The CronJob pod no longer sets `TFACTORY_WORKSPACES_PVC` | `tests/helm/test_regression_cronjob_limits.py` | pre-merge |
| O2 A regression Job is ended after a limit that can be set; the default is longer than a normal run | `tests/helm/test_regression_cronjob_limits.py` | pre-merge |
| O3 A run that is cut off records no result and requests no revert | `test_a_run_cut_off_mid_corpus_records_nothing` in `tests/test_regression_orchestrator.py` | pre-merge |

## Steps

1. Chart and tests.
   - `charts/tfactory/templates/regression-cronjob.yaml`: delete the
     `TFACTORY_WORKSPACES_PVC` entry (lines 92-93); after
     `jobTemplate.spec.backoffLimit` add
     `{{- with .Values.regressionSchedule.activeDeadlineSeconds }}` /
     `activeDeadlineSeconds: {{ int64 . }}`.
   - `charts/tfactory/values.yaml`: `activeDeadlineSeconds: 82800` under
     `regressionSchedule`, with a comment.
   - `charts/tfactory/values.schema.json`: after `replicaCount` add
     `regressionSchedule.activeDeadlineSeconds`, type `["integer", "null"]`,
     `minimum: 1`. This place does not clash with #1936.
   - New `tests/helm/test_regression_cronjob_limits.py`; append the cut-off test
     to `tests/test_regression_orchestrator.py`.
   -> verify by the commands under Tests.
   Deps: none
   Traps: render tests only, never a cluster. The default render must not change.
   Skills: none
2. `charts/tfactory/README.md` (the node rule bullet and a new one after it),
   `docs/regression-suite.md` (Nightly schedule), `CHANGELOG.md`
   (Unreleased, Fixed, below the newest entries so the patch also applies on dev): describe the limit, its default, what a cut-off run
   leaves (skipped later projects, `DeadlineExceeded`, lost log, `_nixrun-*`, object
   store archives)
   and the upgrade notes. -> verify by reading the diff.
   Deps: 1
   Traps: none
   Skills: none

## Tests

- `pytest tests/helm -q` -> all pass, 3 skipped (needs `helm`).
- `pytest tests/test_regression*.py -q` -> all pass.
- `helm lint charts/tfactory` -> 0 failed.
- `helm template rel charts/tfactory` before and after -> no difference apart
  from generated secrets.

## After merge

Once, after upgrading a release: delete any unfinished
`<fullname>-regression-*` Job; it was created without a limit.

## Rollback

Revert the commit. To drop only the limit on a live install, set
`regressionSchedule.activeDeadlineSeconds=null`.

## Deviations

None yet.

## Evidence

Trial copies, after the review fixes:

- `tests/helm` and `tests/test_regression*.py` on dev: 216 passed, 3 skipped.
- `tests/helm` and the orchestrator test with the patch on #1936: 81 passed,
  3 skipped.
- The two new or changed test files on the old code: 6 failed, 6 passed.
- Without `int64` the values-file test fails.
- `helm lint`: 0 failed. The default render does not differ.
- After the last fixes, root chart and regression tests: 221 passed, 1 skipped
  on the trial copy and on dev `b16d3032`; 232 passed, 1 skipped on #1936.
  The helm files, run one at a time, passed on all three.

## Review triage

Draft review by three reviewers (design, operations, proof). All confirmed:

- Jobs created before the upgrade get no limit: changelog, README, After merge.
- A cut-off run can leave a `_nixrun-*` copy: README, spec Risks. Sweep is a
  follow-up.
- It can also leave the lane's object store archives: README, spec Risks.
- The changelog entry at the top did not apply on newer dev: moved down.
- The new orchestrator test now has type annotations.
- `--reuse-values` gets no limit: changelog, spec Risks. Read from Helm's
  behaviour, not run.
- Projects after the cut-off one never run: README, guide, spec Risks.
- How to recognise a cut-off run: README.
- No test guarded `int64`: values-file test added.
