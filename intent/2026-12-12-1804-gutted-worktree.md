---
status: approved
issue: 1804
author: olafkfreund
---

# Intent: a failed park of a partly deleted worktree must not leave a gutted `.worktree`

## Problem

When a handback moves a spec to the fix commit, `_swap_in_staged` (`apps/backend/agents/tools_pkg/tools/task_control.py:664-683`) deletes the old `.worktree`, and if the delete was only partial it renames the residue to `.worktree.stale` so the new tree can take the path. If that rename fails, the function returns a warning (`:675-678`). `_failure` (`:706-723`) then removes the staged new tree and, because a `.worktree` directory still exists, resets the per-spec ref to the old commit.

The spec is left with a gutted `.worktree`: a directory that is no longer a usable checkout of the old commit. `_rerun_sut_dir` resolves to it because it is a directory, so a rerun tests a broken tree. A retry repeats the same steps, and the rebuild from TFactory#1795 does not apply, because the directory exists.

The rename fails in practice when `.worktree.stale` is already occupied by residue that could not be deleted either: `rename` onto a non-empty directory is refused. That is the state after two partial deletes in a row, for example with files the server cannot remove.

Found in the plan review for #1802; it predates #1802.

## Proposed outcome

- **O1.** When the old tree is only partly deleted and `.worktree.stale` already holds residue that cannot be removed, the move to the fix commit still succeeds: `.worktree` is the new tree on the fix commit.
- **O2.** After that move the spec has one worktree: no `.worktree.next`, no extra entry in the base clone's worktree list, and all residue is under `.worktree.stale`.
- **O3.** Every other path of the swap behaves as today: a clean delete, a first partial delete (residue parked at `.worktree.stale`), a failed `git worktree move`, and a retry that clears the residue once it can be deleted.

## Affected users and systems

TFactory handback (fix → re-test) and any re-ingest that replaces an existing spec worktree. One helper in `task_control.py`.

## Constraints

- Keep the outcomes of TFactory#1788: O1 (a failed move keeps a usable old tree), O2 (a retry works), O3 (one worktree, no leftover staging directory, no extra registry entry).
- No new side path names: `.worktree.next` and `.worktree.stale` are the only ones the artifact sweep skips (`verify_artifacts.py:50`) and the GC change in TFactory#1796 reclaims.
- PRs #1805 (TFactory#1802) and #1796 (TFactory#1793) edit the same function or file; this change must stay small enough to rebase over either.

## Open questions

None.
