---
status: approved
issue: 1947
---

# Intent: a killed lane run must not leave its scratch copy for good (#1947)

## Problem

`run_pytest_lane_via_nix` (`apps/backend/agents/nix_env.py`) copies the whole
project checkout into `_nixrun-<12 hex>` beside it and removes the copy in a
`finally`. A killed process (eviction, restart, out of memory, Job deadline)
never reaches the `finally`. Nothing else removes these folders: line 899 is the
only place that names them, and line 1091 the only removal. The claim holds on
`origin/dev`.

## Outcome

Leftover scratch copies are removed at web-server start and once a day, also for a
spec that never runs again, and a copy a run may still use is not.

## Affected

The pytest lane callers that share the workspaces volume: the web pod (inline
verify) and the regression CronJob. A verify run's scratch is in the spec folder;
a regression run's is in the volume root. Verify Jobs and lane (sandbox) Jobs
work on a packed copy in an `emptyDir` (lane Jobs since #1391), and the non-root
caller unpacks the results. Jobs from before that did mount it and may have left
root-owned files that the non-root sweeper cannot delete.

## Constraints

- Deleting cannot be undone, so doubt means keep.
- Follow no links at or below a swept root. Remove only names this code makes.
- No new setting, service or dependency.

## Open questions

None. Settled in the spec. Decided by the manager on the owner's pre-approval of
2026-12-23.
