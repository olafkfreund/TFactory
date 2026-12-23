---
status: approved
issue: 1808
author: olafkfreund
---

# Intent: a file or symlink at a worktree side path does not block handbacks

## Problem

A handback with `head_sha` stages the new worktree at `<spec>/.worktree.next` and first clears whatever is left there and at `<spec>/.worktree.stale` (`_clear_worktree_path` in `apps/backend/agents/tools_pkg/tools/task_control.py`, #1788). The clear ends with `shutil.rmtree(path, ignore_errors=True)`, which removes a directory and does nothing for a regular file or a symlink. With a file at `.worktree.next`, `git worktree add` fails with "already exists" on every handback for that spec, and nothing ever removes the file.

No known code path creates such a file; it was found in a bug hunt after #1792 and confirmed with a failing test. Low priority, small fix.

## Proposed outcome

- **O1.** A regular file or a symlink at `.worktree.next` or `.worktree.stale` is removed by the clear, and the handback moves the worktree to the fix commit.
- **O2.** A directory at those paths is cleared as today.

## Affected users and systems

Specs whose directory holds a stray file or link at a worktree side path; the handback route and the liveness sweep that call the same helper.

## Constraints

- A symlink is removed as a link; its target is never followed or deleted.
- The clear stays best effort: a failed removal does not raise.

## Open questions

None.
