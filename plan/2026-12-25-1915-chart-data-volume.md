---
status: draft
issue: 1915
spec: spec/2026-12-25-1915-chart-data-volume.md
tiers:
  1: "heavy - deployment change to where secrets and user data are stored"
  2: "light - documentation"
reviewers:
  - agy (plan)  # independent check of the upgrade and data-loss cases
  - agy (diff)  # a provider other than the implementer
files:
  - intent/2026-12-25-1915-chart-data-volume.md
  - spec/2026-12-25-1915-chart-data-volume.md
  - plan/2026-12-25-1915-chart-data-volume.md
  - charts/tfactory/templates/data-pvc.yaml
  - charts/tfactory/templates/deployment.yaml
  - charts/tfactory/values.yaml
  - charts/tfactory/README.md
  - tests/helm/test_data_persistence.py
  - CHANGELOG.md
dependencies: []
---

# Plan: optional volume for the chart's app data folder (#1915)

The chart keeps `/home/nonroot/.tfactory` in an `emptyDir`, so replacing the pod
loses the project registry, verification run data, saved profiles,
`.jwt_secret` and `.token`. Add an opt-in volume.

Rules, all decided by the manager on the owner's pre-approval of 2026-12-23:

- Off by default; the default render does not change.
- Values `persistence.data.{enabled, existingClaim, size: 10Gi, storageClass,
  accessMode: ReadWriteOnce}`.
- Read them nil-safe (`((.Values.persistence).data) | default dict`), for
  `--reuse-values`.
- Fail the render for more than one possible pod unless `accessMode` is
  `ReadWriteMany`.
- When enabled, add `fsGroupChangePolicy: OnRootMismatch` to the pod security
  context unless the user set one. No other security context change.
- No change to the rollout strategy, no `resource-policy: keep`, no JWT or
  token settings, no CronJob volume.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 The folder can be kept on the chart's claim or an existing one | the claim and existingClaim tests | pre-merge |
| O2 An upgrade that does not ask renders the same manifests | the default test and the render diff | pre-merge |
| O3 A setting that cannot attach fails at render | the several-replicas tests | pre-merge |
| O4 The README covers what is lost, enabling and claim deletion | review of the README section | pre-merge |

## Steps

1. The volume and its test.
   - New `tests/helm/test_data_persistence.py`, marked `helm`, skipped without
     the binary. It runs `helm template` only. Cases: defaults and
     `--set persistence=null` give `{name: tfactory-data, emptyDir: {}}` and no
     PVC; enabled gives one PVC `*-data` (RWO, 10Gi, the given storageClass)
     that the volume claims; `existingClaim=mine` is claimed and no PVC is
     made; `rmux.enabled=true` with `replicaCount=2` renders; the pod has
     `OnRootMismatch` only when enabled and keeps a value the user set;
     `replicaCount=2` and `autoscaling.maxReplicas=3` fail with
     "ReadWriteMany", and pass with `accessMode=ReadWriteMany` (the claim takes
     that mode and the size) or with
     persistence off.
   - New `charts/tfactory/templates/data-pvc.yaml`: copy
     `workspaces-pvc.yaml`'s shape. Render when `$data.enabled` and not
     `$data.existingClaim`; name `{{ include "tfactory.fullname" . }}-data`;
     component label `data`; size default `10Gi`.
   - `charts/tfactory/templates/deployment.yaml:355-356`, the `tfactory-data`
     volume:

     ```
     {{- if $data.enabled }}
     {{- $pods := ternary .Values.autoscaling.maxReplicas (ternary 1 .Values.replicaCount .Values.rmux.enabled) .Values.autoscaling.enabled }}
     {{- if and (gt (int $pods) 1) (ne ($data.accessMode | default "ReadWriteOnce") "ReadWriteMany") }}
     {{- fail "persistence.data.enabled with more than one replica needs persistence.data.accessMode=ReadWriteMany: a ReadWriteOnce volume cannot attach across nodes." }}
     {{- end }}
     persistentVolumeClaim:
       claimName: {{ $data.existingClaim | default (printf "%s-data" (include "tfactory.fullname" .)) }}
     {{- else }}
     emptyDir: {}
     {{- end }}
     ```

   - `deployment.yaml:55`, the pod `securityContext`: define `$data` here (the
     volume reuses it) and, when enabled, render
     `merge (deepCopy (.Values.podSecurityContext | default dict)) (dict
     "fsGroupChangePolicy" "OnRootMismatch")`. Without it the kubelet widens
     `0600` files on each mount and the app refuses its credential files.
   - `charts/tfactory/values.yaml`: a commented `persistence.data` block before
     the workspaces block (line 362), and one line in the header list.
   - Verify: offline `helm template` for each case the test lists; the default
     output is unchanged. CI runs the test file.
   Deps: none
   Traps: never run `tests/helm` or contact a cluster locally; only offline
   `helm template`. Run tests with a temporary HOME.
   Skills: none
2. Documentation.
   - `charts/tfactory/README.md`: a `persistence.data` row in "Values surface"
     and a section "App data persistence" before "Requirements": what the folder
     holds; what is kept elsewhere (database, Secrets, workspaces volume); the
     set `enabled` in the values file, not `--set` (an
     upgrade without it deletes the claim); wait for runs to finish; `umask 077`,
     copy out without a `.` entry, `tar -tf`, `helm upgrade`, copy back and
     restart commands; the archive holds
     secrets; the claim is deleted by uninstall, disabling or rollback; RWX for
     several replicas (attach only: several writers are not supported or
     tested); storage that ignores `fsGroup`; `fsGroup` and the read-only root filesystem; the
     one-time recursive change on a mismatched `existingClaim`; the CronJob keeps
     its `emptyDir`.
   - `CHANGELOG.md`, Unreleased, Fixed: one bullet ending `(#1915)`.
   - Verify: read the rendered section against step 1's behaviour.
   Deps: 1
   Traps: none
   Skills: none

## Tests

- Locally: offline `helm template` of the step 1 cases; `ruff check` and
  `ruff format --check` on the new test.
- `pytest tests/test_kube_sandbox.py tests/test_runner_image_workflows.py` → pass.
- CI `helm (P4 acceptance)` runs the new file (8 tests) with the other chart
  tests. It is not run locally.

## Rollback

Revert the commit. An install that enabled persistence must first copy the
folder out: the older chart deletes the claim it created.

## Deviations

None yet.

## Evidence

## Review triage
