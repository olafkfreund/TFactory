---
status: approved
issue: 1766
author: olafkfreund
---

# Intent: test the commit AIFactory handed over

## Problem

On the AIFactory handover path (`task_create` → `workspaces/snapshotter.py`), TFactory records the handed-over commit as `sha_at_handover` but never checks it out. The planner then runs against the shared project checkout (`agents/tools_pkg/tools/task_control.py`). No `source_sha` is set, so the drift guard (`agents/planner.py`, `_checkout_drift`) does nothing.

As a result, a run tests whatever the shared checkout happens to have checked out:
- That may not be the commit AIFactory handed over.
- It can change between the planner starting and the evaluator running, because other specs use the same clone.

#1765 made the handback honest about this, since `tested_sha` is the HEAD actually tested. It does not make TFactory test the right commit.

Spec-ingest workspaces already solve this: `create_spec_ingest_workspace` makes a per-spec worktree at the source commit and records `source_sha`.

## Proposed outcome

- **O1.** A handover task's planner, and every later stage, runs in the spec's own worktree at `sha_at_handover`, and the drift guard pins that commit.
- **O2.** The handback's `tested_sha` equals `sha_at_handover` on a clean run.
- **O3.** Two handovers for different commits of the same project run at the same time without affecting each other's checkout.
- **O4.** If `sha_at_handover` is missing or cannot be checked out, the task fails clearly before planning and does not fall back to the shared checkout.
- **O5.** Per-spec worktrees from handovers are cleaned up the same way spec-ingest worktrees are, so the clone does not collect stale worktrees.

## Affected users and systems

- TFactory: `workspaces/snapshotter.py`, the handover task creation in `task_control.py`, the planner start, and worktree cleanup.
- The shared project clones under the TFactory workspace root.
- AIFactory handovers. AIFactory itself does not change.

## Constraints

- Reuse the spec-ingest worktree helper. Do not build a second mechanism.
- Never check out or reset the shared clone's own HEAD.
- Git operations on the shared clone (worktree add and prune) must be safe when two tasks start at once.
- Heavy tier: concurrency on the shared clone.

## Open questions

1. **Ordering with #1767.** Recommendation: land this first, so #1767 can rely on a per-spec worktree on both paths.
