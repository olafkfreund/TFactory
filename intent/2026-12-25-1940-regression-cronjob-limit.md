---
status: approved
issue: 1940
author: olafkfreund
---

# Intent: the regression CronJob has a time limit and no unused variable (#1940)

## Problem

`charts/tfactory/templates/regression-cronjob.yaml` has two faults on current dev.

- It sets `TFACTORY_WORKSPACES_PVC`. No Python code reads it since verify stopped
  co-mounting the workspaces claim (#1160).
- Its Job has no `activeDeadlineSeconds`. With `concurrencyPolicy: Forbid`, one
  run that never ends (hung, or `Pending` for ever) stops every later run, with
  no error.

## Proposed outcome

- **O1.** The CronJob pod no longer sets `TFACTORY_WORKSPACES_PVC`.
- **O2.** A regression Job is ended after a limit that can be set; the default is longer than a normal run.
- **O3.** A run that is cut off records no result and requests no revert.

## Affected users and systems

Chart installs with `regressionSchedule.enabled=true`. No other install changes.

## Constraints

The default render (CronJob off) does not change. No cluster is touched.

## Open questions

None. Settled by the manager on the owner's pre-approval of 2026-12-23:

- The default limit is 82800 seconds (23 h). See the spec.
- The portal Deployment also sets the unused variable. It stays: removing it
  changes the default render and is not this issue.
