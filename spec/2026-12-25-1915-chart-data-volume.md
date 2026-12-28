---
status: approved
issue: 1915
intent: intent/2026-12-25-1915-chart-data-volume.md
---

# Spec: optional volume for the app data folder

## Design

Decided by the manager on the owner's pre-approval of 2026-12-23:

- D1. Values `persistence.data.{enabled: false, existingClaim: "", size: 10Gi,
  storageClass: "", accessMode: ReadWriteOnce}`. The names are PFactory's; the
  PVC template is shaped like `templates/workspaces-pvc.yaml`. 10Gi, not
  PFactory's 1Gi, because run data and, without `workspaces.enabled`, clones
  live here.
- D2. New `templates/data-pvc.yaml` creates `<fullname>-data` when enabled and
  no `existingClaim` is given. The `tfactory-data` volume in `deployment.yaml`
  uses that claim or the existing one, else stays `emptyDir: {}`.
- D3. Both templates read `((.Values.persistence).data) | default dict`, so
  `helm upgrade --reuse-values` with no `persistence` key still renders.
- D4. Rendering fails when enabled, `accessMode` is not `ReadWriteMany` and the
  server can have more than one pod. The count is the Deployment's replicas
  (1 with rmux, else `replicaCount`) and, with autoscaling, the larger of that
  and `autoscaling.maxReplicas`: the Deployment starts at its own replicas even
  under an HPA. With `existingClaim`, `accessMode` states what that claim
  supports, and the same rule applies.
- D5. No strategy change. The Deployment already uses `maxSurge: 0`, so at one
  replica the old pod is stopped before the new one needs the volume.
- D6. When enabled, the pod `securityContext` gets `fsGroupChangePolicy:
  OnRootMismatch`, keeping a value the user set. The default, `Always`, ORs
  group read/write into every file on each mount, and the app refuses
  `mcp-credentials.json` unless it is `0600` or stricter
  (`core/mcp_credentials.py:72`, `cli/mcp_commands.py:64`). The default render
  is unchanged. `fsGroup: 65532` is already set; the root filesystem stays
  read-only.
- D7. The operator copies the folder out and back with `kubectl exec` and the
  image's BusyBox tools, with a local `umask 077`, a `tar -tf` check before the
  upgrade, and no `.` entry in the archive (the volume root belongs to another
  user). Copy-out, in the folder: `find . -mindepth 1 -maxdepth 1 -exec tar -cf -
  {} +`, which keeps dotfiles and takes any name. Copy-in: `umask 0 && tar -C
  <folder> -xf -`, because BusyBox tar applies the umask to the modes it
  restores. A folder the new pod has already made keeps its own mode. The
  upgrade is in a second README code block, so a pasted block stops at the copy
  out. BusyBox tar cannot fill a read-only folder it has just made: the copy
  back fails, the archive is kept, and `chmod u+w` plus a second copy back
  finishes it. Until the
  copy back and restart, the new pod runs on an empty volume with a new token
  and JWT secret; the README says so. The
  setting goes in the values file: an upgrade without it deletes the claim. The
  chart adds no migration job.

## Alternatives rejected

- On by default: an upgrade would create a claim and could stay Pending.
- `APP_JWT_SECRET` / `APP_API_TOKEN` chart settings, or rendering
  `externalSecrets.refs.jwtSecret`: the volume keeps both files. A separate
  feature.
- `helm.sh/resource-policy: keep` on the claim: the workspaces claim has none.
  The README warns instead.
- Putting the folder on the workspaces volume: couples two settings and changes
  existing installs.
- A volume for the regression CronJob: a second pod cannot share an RWO claim.

## Risks

- Turning it on replaces the pod; without the copy the current data is lost
  once. README says so.
- The claim is deleted by uninstall, disabling or rolling back.
- An `existingClaim` whose root does not match is changed recursively once; the
  README says to `chmod 600` the credential files. The kubelet behaviour is from
  Kubernetes documentation, not observed on a cluster.
- Storage that ignores `fsGroup` (NFS, some CSI drivers) is not made writable
  by the chart. README says what the claim root needs.
- `ReadWriteMany` only lets the volume attach. Several writers on one folder are
  not shown safe (`.jwt_secret` and `.token` are created without a lock,
  `server/config.py`). README says it is not supported or tested.
- `OnRootMismatch` also applies to the workspaces volume of the same pod.
- An operator who sets `enabled` only with `--set` loses the claim on the next
  upgrade. README says to use the values file.
- A node change during a rollout can show a short Multi-Attach error until the
  old pod has detached.
- The restore commands were not run against a cluster or the image. They are
  tested with a local BusyBox 1.37; the image has 1.38 or later.

## Verification

- O1: render tests for the chart claim, `existingClaim` and the fsGroup policy.
- O2: render test with defaults and `persistence=null`; diff of the default
  `helm template` output before and after.
- O3: render tests for `replicaCount=2` (also with `existingClaim`, and with
  `autoscaling.maxReplicas=1`) and autoscaling, and RWX passing.
- O4: review of `charts/tfactory/README.md`, and a test that runs its two
  `kubectl exec` commands with BusyBox on a temporary folder.
- `helm lint --strict charts/tfactory` passes.
