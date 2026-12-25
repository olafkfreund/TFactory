---
status: approved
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
  `--reuse-values`. The `persistence=null` test proves it.
- Fail the render for more than one possible pod unless `accessMode` is
  `ReadWriteMany`. The pod count is the Deployment's replicas (1 with rmux,
  else `replicaCount`), or `autoscaling.maxReplicas` if autoscaling is on and
  that is larger.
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
| O4 The copy commands keep dotfiles and file modes | the BusyBox test | pre-merge |

## Steps

1. The volume and its test.
   - New `tests/helm/test_data_persistence.py`, marked `helm`, skipped without
     the binary. It runs `helm template` only. Cases: defaults and
     `--set persistence=null` give `{name: tfactory-data, emptyDir: {}}` and no
     PVC; enabled gives one PVC `*-data` (RWO, 10Gi, the given storageClass)
     that the volume claims; `existingClaim=mine` is claimed and no PVC is
     made; `rmux.enabled=true` with `replicaCount=2` renders; the pod has
     `OnRootMismatch` only when enabled and keeps a value the user set;
     `replicaCount=2`, `autoscaling.maxReplicas=3`,
     and `replicaCount=2` with `autoscaling.maxReplicas=1`, fail with
     "ReadWriteMany", and pass with `accessMode=ReadWriteMany` (the claim takes
     that mode and the size) or with
     persistence off; `existingClaim=mine` with `replicaCount=2` fails the same
     way and passes with `ReadWriteMany`. One more case, skipped without
     `busybox`, takes the two `kubectl exec ... -- sh -c '...'` commands from the
     README and runs them on temporary folders, under umask `077`, with a
     dotfile, a nested name with a space, a name starting with `-` and modes
     `0600`, `0640`, `0660`: all arrive with their content and mode. A last
     case, needing only the README: the `bash` block that writes
     `tfactory-data.tar` does not also run `helm upgrade`.
   - New `charts/tfactory/templates/data-pvc.yaml`: copy
     `workspaces-pvc.yaml`'s shape. Render when `$data.enabled` and not
     `$data.existingClaim`; name `{{ include "tfactory.fullname" . }}-data`;
     component label `data`; size default `10Gi`.
   - `charts/tfactory/templates/deployment.yaml:355-356`, the `tfactory-data`
     volume:

     ```
     {{- if $data.enabled }}
     {{- $pods := ternary 1 .Values.replicaCount .Values.rmux.enabled }}
     {{- if .Values.autoscaling.enabled }}
     {{- $pods = max $pods .Values.autoscaling.maxReplicas }}
     {{- end }}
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
   - `charts/tfactory/values.yaml`: a `persistence.data` block (live keys with
     explanatory comments, as `workspaces:` has) before
     the workspaces block (line 362), and one line in the header list.
   - Verify: the test file passes locally; `helm lint --strict charts/tfactory`
     passes; the default `helm template` output is byte-identical. CI runs the
     test file again.
   Deps: none
   Traps: of `tests/helm`, run only `test_data_persistence.py` locally (offline
   `helm template`); the rest downloads a chart. Contact no cluster. Run tests
   with a temporary HOME.
   Skills: none
2. Documentation.
   - `charts/tfactory/README.md`: a `persistence.data` row in "Values surface"
     and a section "App data persistence" before "Requirements": what the folder
     holds; what is kept elsewhere (database, Secrets, workspaces volume); the
     set `enabled` in the values file, not `--set` (an
     upgrade without it deletes the claim); wait for runs to finish; the new pod
     starts empty, with a new token and JWT secret, until the copy back and
     restart; then these commands: `umask 077`; copy out with
     `kubectl exec deploy/<name> -- sh -c 'cd /home/nonroot/.tfactory && find . -mindepth 1 -maxdepth 1 -exec tar -cf - {} +' > tfactory-data.tar`;
     `tar -tf`; then, in a second code block so that a pasted block cannot run
     past a failed copy, "only when both succeeded": `helm upgrade`;
     `rollout status`; copy back with
     `kubectl exec -i deploy/<name> -- sh -c 'umask 0 && tar -C /home/nonroot/.tfactory -xf -' < tfactory-data.tar`;
     `&&` `rollout restart`. A failed copy back: keep `tfactory-data.tar`; for
     `Permission denied` under a read-only folder, `chmod u+w` it in the pod and
     copy back again (BusyBox tar sets a new folder's mode before filling it).
     Also: the archive holds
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

- `pytest tests/helm/test_data_persistence.py`, with `helm` and `busybox` on
  `PATH` → 12 passed, none skipped.
- `helm lint --strict charts/tfactory` → 0 failed.
- `ruff check` and `ruff format --check` on the new test.
- The suites that read the chart: `pytest tests/test_kube_sandbox.py
  tests/test_runner_image_workflows.py tests/test_mcp_status_route.py
  tests/test_job_service_links.py tests/test_mcp_doctor.py` → pass.
- CI `helm (P4 acceptance)` runs the new file with the other chart tests.

## Rollback

Revert the commit. An install that enabled persistence must first copy the
folder out: the older chart deletes the claim it created.

## Deviations

None yet.

## Evidence

- 1 red: `pytest tests/helm/test_data_persistence.py` on dev → 8 failed, 4 passed
- 1: `pytest tests/helm/test_data_persistence.py` with BusyBox 1.37.0 on PATH → 12 passed
- 1: `helm lint --strict charts/tfactory` → 1 chart linted, 0 failed
- 1: `pytest` on the root tests that read the charts → 191 passed, 1 skipped
- 2: charts/tfactory/README.md
- O1: `pytest tests/helm/test_data_persistence.py` → 12 passed
- O2: `pytest tests/helm/test_data_persistence.py` → 12 passed
- O3: `pytest tests/helm/test_data_persistence.py` → 12 passed
- O4: charts/tfactory/README.md
- O4: `pytest tests/helm/test_data_persistence.py` → 12 passed

## Review triage

- agy-plan r1: 4 findings
- agy-plan r1 F1 plan skips the new test and helm lint locally => fixed (plan/2026-12-25-1915-chart-data-volume.md: Tests and step 1 Verify/Traps now run test_data_persistence.py and helm lint --strict; the two other suites stay because they read the chart, so they are not unrelated)
- agy-plan r1 F2 copy commands unpinned and the empty-volume window not stated => fixed (charts/tfactory/README.md: find-based copy-out, 'umask 0' copy-in and the window, with the upgrade in a separate block from the copy-out and a note on a failed copy-back; tests/helm/test_data_persistence.py runs both commands with real BusyBox and checks the block split; plan and spec D7 agree)
- agy-plan r1 F3 replicaCount=2 with maxReplicas=1 allows RWO; no existingClaim failure test => fixed (charts/tfactory/templates/deployment.yaml takes the larger pod count; tests/helm/test_data_persistence.py covers both cases; spec D4 and plan updated)
- agy-plan r1 F4 'commented block' wording and nil-safe form unproven => fixed (plan/2026-12-25-1915-chart-data-volume.md says live keys with comments; the nil-safe expression is kept, since the persistence=null render passes on helm 4.3.3 and 3.20.2)
- agy-diff r1: 2 findings
- agy-diff r1 F1 a failed upgrade does not stop the copy back => fixed (charts/tfactory/README.md)
- agy-diff r1 F2 the rmux case checks nothing about the volume => fixed (tests/helm/test_data_persistence.py)
