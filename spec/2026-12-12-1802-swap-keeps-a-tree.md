---
status: approved
issue: 1802
intent: intent/2026-12-12-1802-swap-keeps-a-tree.md
---

# Spec: replacing a spec worktree must not lose both trees when git cannot remove the old one

## Design

One change, in `_swap_in_staged` (`apps/backend/agents/tools_pkg/tools/task_control.py`), the helper that puts the verified tree at `.worktree.next` in place of `.worktree`.

- **D1 Prune after the old tree is cleared, in every case.** Today `git worktree prune` runs only after a partial delete was renamed to `.worktree.stale`. It moves to directly before `git worktree move`, so it runs on both paths: after the rename, and after a clean delete. Prune drops a registry entry whose directory is gone, which is exactly the entry that blocks the move. With no such entry it does nothing.
- **D2 Nothing else changes.** The order (build, verify, clear the old tree, move), the per-spec lock, the ref handling in `_failure` and the cleanup of `.worktree.next` after a failed move stay as #1788 specified.

Prune is safe here for the other trees of the base clone: it only removes entries whose working directory no longer exists, and the function already runs it once before the add.

## Alternatives rejected

- **Keep `.worktree.next` when the move fails after the old tree is gone** (proposed in the issue). Nothing reads `.worktree.next`: `advance_to_fix` refuses a spec without `.worktree` before it calls this function, a rerun resolves `.worktree` or the shared clone, and the next replacement clears `.worktree.next` first (#1788 D4). The kept tree would only be a leftover, against #1788's outcome "no leftover staging directory" and its test `test_advance_to_fix_failed_move_leaves_no_staging_tree`. Making it useful needs recovery in `rerun.py`, which #1788 rejected (manager decision 2026-12-12).
- **`git worktree move --force`.** Git needs the flag twice when the destination is locked, and it would also override a destination that is a live worktree. Prune removes only what is gone.
- **Fall back to `git worktree add --force` at `.worktree` when the move fails.** A second way to build the tree, for a failure that D1 removes. No other cause of a refused move is known.

## Risks

- A move that fails for another reason still leaves the spec without `.worktree`. That is the window #1788 accepted; this change makes it smaller and does not close it.
- One more `git worktree prune` per replacement: a few milliseconds in the base clone, under the per-spec lock.

## Verification

- O1: a real-git test in `tests/test_handback_rerun.py`. The old worktree's `.git` file is overwritten, so `git worktree remove` fails and `rmtree` deletes the directory. `advance_to_fix` returns `None`, `.worktree` is on the fix commit with its file content.
- O2: the same test: `.worktree.next` and `.worktree.stale` do not exist and `git worktree list --porcelain` in the base clone shows two worktrees.
- Regression: the existing worktree tests (`tests/test_handback_rerun.py`, `tests/test_handover_worktree.py`, `tests/test_handback_webhook.py`) stay green, including the partial-delete test, whose prune moves but still runs.
