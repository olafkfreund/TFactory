---
status: approved
issue: 1853
author: olafkfreund
---

# Intent: an old verify Job must not overwrite a rerun

## Problem

A rerun is accepted while the verify Job of the earlier attempt may still be
running. Nothing in the rerun path looks for that Job.

- The Job name depends only on the task. If the old Job still runs when the
  rerun reaches dispatch, the new attempt does all its planning and generation
  and is then failed with "verify Job name is taken by another Job".
- Until then the two share the workspace archive, the job-state row and, on a
  shared volume, the spec folder. The old Job can write over the new attempt.
- Even after the old Job has ended, two late steps can still hit the rerun:
  restoring the old archive, and the reaper failing the task for a vanished Job.

All reruns go through `rerun_pipeline`: the web route, the handback and the
`task_rerun` tool. The tool checks no task status at all. It has not been seen
in production.

Two points from the issue no longer hold: the review lane now takes the status
lock (#1856), and an old completion receipt is delivered or dropped on the next
sweep (#1846).

## Proposed outcome

- **O1.** While the earlier run's verify Job has not ended, or its state cannot
  be read, every rerun entry refuses with a reason and changes nothing.
- **O2.** Once a rerun is accepted, a late result of an earlier attempt does not
  change the rerun's status or workspace.
- **O3.** A verify Job that has ended does not block a rerun.

## Affected users and systems

People and agents who rerun a task; AIFactory's handback; the portal and its
reconcile loop.

## Constraints

- No Job is deleted by a rerun.
- No new setting, table, status value or dependency.

## Open questions

None.

- How is the old attempt kept out? **A: refuse the rerun while its Job is
  unfinished.** Decided by the manager under the owner's delegation of
  2026-12-23. Every rerun entry refuses the same way, and a failed Job probe
  refuses too.
