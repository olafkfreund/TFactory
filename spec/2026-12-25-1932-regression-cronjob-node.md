---
status: approved
issue: 1932
intent: intent/2026-12-25-1932-regression-cronjob-node.md
---

# Spec: the regression CronJob can attach the workspaces volume

## Design

All in `charts/tfactory/templates/regression-cronjob.yaml`. Decided by the
manager on the owner's pre-approval of 2026-12-23:

1. Unless `workspaces.accessMode` (default `ReadWriteOnce`) is `ReadWriteMany`,
   the pod gets a required `podAffinity` on `kubernetes.io/hostname` to the
   server pod (`tfactory.selectorLabels` and
   `app.kubernetes.io/component: server`).
2. The pod gets `.Values.tolerations`, for every access mode.
3. `ReadWriteOncePod` fails the render: the portal pod holds the claim.
4. `.Values.affinity` is not copied. It may carry a rule that would stop the two
   pods sharing a node, and the required rule already follows the portal.

## Alternatives rejected

- Document the limit only: the nightly run would still do nothing.
- `nodeName`, or a lookup of the portal's node: not known at render time.
- Preferred affinity: still allows the node that cannot attach.
- Running the regression inside the portal pod: a much larger change.

## Risks

- No portal pod, or a full portal node: the CronJob pod stays `Pending`. With
  `concurrencyPolicy: Forbid` no later run starts until that Job finishes or is
  deleted. Documented.
- A RuntimeClass (gVisor) can add tolerations to the portal pod only, as the
  CronJob pod has no `runtimeClassName`. A taint covered only that way keeps the
  CronJob pod `Pending`. The chart README says to use the `tolerations` value.
- Upgrading does not change a Job already stuck attaching the volume, and it
  blocks every later run. The CHANGELOG and chart README say to delete it. No
  `activeDeadlineSeconds` is added: that is a separate decision.
- A portal rollout during a nightly run can place the new portal pod on another
  node, where it waits for the volume until the run ends. This was already
  possible and is not changed here. The chart README says so.
- Not tried on a cluster.

## Verification

- O1: render tests for `ReadWriteOnce`, unset, `ReadWriteMany` and `ReadWriteOncePod`.
- O2: render test comparing the two pods' `tolerations`.
- O3: read the README.
- O4: `sha256sum` of `helm template rel charts/tfactory` before and after.
