---
status: approved
issue: 1932
author: olafkfreund
---

# Intent: the regression CronJob can attach the workspaces volume

## Problem

The portal and the regression CronJob mount the same `<release>-workspaces`
claim, `ReadWriteOnce` by default. The CronJob has the chart's `nodeSelector`
but no pod affinity and no `tolerations`. On a cluster with several nodes its pod
can start on a node that cannot attach the volume, so the nightly run does
nothing. Read from the chart and confirmed by a failing render test; not tried
on a cluster.

The chart README also says only that the CronJob "keeps its own `emptyDir`",
which reads as if its runs and baseline were lost.

## Proposed outcome

- **O1.** Unless the claim is `ReadWriteMany`, the CronJob pod must run on the portal pod's node; a claim it can never share is refused at render time.
- **O2.** The CronJob pod has the same `tolerations` as the portal pod.
- **O3.** The chart README says the runs and baseline are on the workspaces volume.
- **O4.** The default render does not change.

## Affected

Installs with `regressionSchedule.enabled=true` (off by default).

## Constraints

No new value or dependency. Never touch a cluster.

## Open questions

Settled. Decided by the manager on the owner's pre-approval of 2026-12-23:

- The issue asks where the Jobs started by the run are scheduled. No verify or
  lane Job has mounted the workspaces claim since 0.9.37 (#1160), so the Jobs
  need no change.
- Fix the scheduling rather than only document the limit.
