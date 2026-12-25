---
status: approved
issue: 1932
spec: spec/2026-12-25-1932-regression-cronjob-node.md
tiers:
  1: "heavy - deployment change to where a chart pod may be scheduled"
  2: "light - documentation"
reviewers:
  - agy (plan)  # independent check of the scheduling rule
  - agy (diff)  # a provider other than the implementer
files:
  - intent/2026-12-25-1932-regression-cronjob-node.md
  - spec/2026-12-25-1932-regression-cronjob-node.md
  - plan/2026-12-25-1932-regression-cronjob-node.md
  - charts/tfactory/templates/regression-cronjob.yaml
  - tests/helm/test_regression_cronjob_scheduling.py
  - charts/tfactory/README.md
  - docs/regression-suite.md
  - CHANGELOG.md
dependencies: []
---

# Plan: the regression CronJob can attach the workspaces volume (#1932)

The regression CronJob mounts the portal's `ReadWriteOnce` workspaces claim with
no pod affinity and no tolerations, so on several nodes it can start where the
volume cannot attach.

Rules, all decided by the manager on the owner's pre-approval of 2026-12-23:

- Unless `workspaces.accessMode` (default `ReadWriteOnce`) is `ReadWriteMany`,
  require `podAffinity` on `kubernetes.io/hostname` to the server pod.
- Add `.Values.tolerations` for every access mode. Do not copy `.Values.affinity`.
- Fail the render for `ReadWriteOncePod`.
- No new value. The default render does not change.
- The Jobs the run starts need no change: none mounts the workspaces claim since
  0.9.37 (#1160).

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 the CronJob runs on the portal's node or the render is refused | `tests/helm/test_regression_cronjob_scheduling.py` | pre-merge |
| O2 same tolerations as the portal | same test file | pre-merge |
| O3 README says where runs and baseline are kept | `charts/tfactory/README.md` | pre-merge |
| O4 default render unchanged | `helm template rel charts/tfactory` piped to `sha256sum`, before and after | pre-merge |

## Steps

1. `charts/tfactory/templates/regression-cronjob.yaml` and the new
   `tests/helm/test_regression_cronjob_scheduling.py`:
   - after the header comment set
     `$accessMode := .Values.workspaces.accessMode | default "ReadWriteOnce"`;
   - after the `workspaces.enabled` check, `fail` for `ReadWriteOncePod`, naming
     that mode in the message;
   - after the pod's `nodeSelector` block, add `tolerations` from
     `.Values.tolerations`, then, if `$accessMode` is not `ReadWriteMany`,
     `affinity.podAffinity.requiredDuringSchedulingIgnoredDuringExecution` with
     `topologyKey: kubernetes.io/hostname` and `matchLabels` of
     `tfactory.selectorLabels` plus `app.kubernetes.io/component: server`;
   - tests (marked `helm`): default and unset access mode, `ReadWriteMany`,
     `ReadWriteOncePod`; the matched labels equal the Deployment's selector plus
     the component and are on the server pod; `.Values.affinity` is not copied;
     `tolerations` equal the portal pod's for `ReadWriteOnce` and are rendered
     for `ReadWriteMany` too (O2).
   Verify with the commands under Tests; the four new cases fail before
   the change (the `ReadWriteMany` one on its missing `tolerations`).
   Deps: none
   Traps: the CronJob pod must not get `tfactory.selectorLabels` as its own
   labels (it would join the Service). `helm` must be on `PATH` or the tests skip.
   Skills: none
2. Docs:
   - `charts/tfactory/README.md`, the line "The regression CronJob keeps its own
     `emptyDir`": say the `emptyDir` is for the app data folder, the runs and
     baseline are kept on the workspaces volume under
     `<mountPath>/<project>/regression/`, and state the node rule, the `Pending`
     case (no later run starts until that Job finishes or is deleted), the
     `ReadWriteOncePod` refusal, that taints need the `tolerations` value
     (RuntimeClass tolerations do not reach the CronJob pod), that a portal
     upgrade during a run may wait for the volume, and a one-time step for
     upgrades from a chart without the node rule: delete an unfinished
     regression Job whose pod cannot attach the volume;
   - `docs/regression-suite.md`, after the "Nightly schedule" YAML: the node
     rule, `nodeSelector` and `tolerations`, the refusal;
   - `CHANGELOG.md`, Unreleased, Fixed: one entry with the refusal of
     `ReadWriteOncePod` (such a values file rendered before) and the post-upgrade step,
     ending `(#1932)`.
   Verify by reading the diff.
   Deps: 1
   Traps: none
   Skills: none

## Tests

- `pytest tests/helm/` -> all pass (with `helm` installed; some skip without
  `kubeconform` or `kind`).
- `helm lint charts/tfactory --set regressionSchedule.enabled=true --set workspaces.enabled=true` -> 0 failed.
- `helm template rel charts/tfactory | sha256sum` -> same before and after.

## After upgrading

An install that already has this bug keeps its stuck Job, and
`concurrencyPolicy: Forbid` then skips every run. Look in `kubectl get jobs` for
an unfinished `<fullname>-regression-*` Job and delete it.

## Rollback

Revert the commit. No data or resource is changed by it.

## Deviations

None yet.

## Evidence

- 1 red: `pytest tests/helm/test_regression_cronjob_scheduling.py` on dev → 4 failed
- 1: `pytest tests/helm/test_regression_cronjob_scheduling.py` → 4 passed
- 1: `helm lint charts/tfactory` with the schedule on → 0 charts failed
- 2: docs/regression-suite.md
- O1: `pytest tests/helm/test_regression_cronjob_scheduling.py` → 4 passed
- O2: `pytest tests/helm/test_regression_cronjob_scheduling.py` → 4 passed
- O3: charts/tfactory/README.md
- O4: `helm template rel charts/tfactory` piped to sha256sum → 17186c03e64661ac before and after

## Review triage

- agy-plan r1: 3 findings
- agy-plan r1 F1 step 1 does not name the tolerations test, and two cases would pass before the change => fixed (plan/2026-12-25-1932-regression-cronjob-node.md: the tests are named; all four cases do fail before the change, the ReadWriteMany one on its missing tolerations)
- agy-plan r1 F2 the changelog entry does not name the refused values file => fixed (plan/2026-12-25-1932-regression-cronjob-node.md; the entry in the tried patch already names it)
- agy-plan r1 F3 a required podAntiAffinity on the release label in the chart's affinity would keep the CronJob pod off the portal's node => rejected: with one portal replica nobody needs such a rule, and the pod then stays Pending with the reason shown, which the README describes
- agy-diff r1: 0 findings
