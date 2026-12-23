---
status: approved
issue: 1793
intent: intent/2026-12-12-1793-gc-worktree-side-paths.md
---

# Spec: the worktree sweep reclaims the side paths and respects the per-spec lock

## Design

- **D1 One lock helper.** `apps/backend/agents/tools_pkg/tools/task_control.py` gets a context manager `_spec_worktree_lock(worktree: Path, *, blocking: bool = True)` that opens `<worktree>.lock`, takes `fcntl.flock(LOCK_EX)` (with `LOCK_NB` when not blocking) and yields `True`, or yields `False` when a non-blocking attempt finds the lock held. `_add_spec_worktree` uses it in place of its inline `open` and `flock` (blocking, as today).
- **D2 The sweep covers three paths.** For each spec dir, `gc_terminal_worktrees` looks at `.worktree`, `.worktree.next` and `.worktree.stale`. A spec with none of them is skipped. The status check is unchanged.
- **D3 The sweep takes the lock without waiting.** It enters `_spec_worktree_lock(spec_dir / ".worktree", blocking=False)`. When the lock is held, or the lock file cannot be opened, the spec is skipped until the next sweep.
- **D4 Removal reuses `_clear_worktree_path`.** For each of the three paths that exists, the sweep calls `_clear_worktree_path(git, path)` with a git runner that works from inside that path (`git -C <path>`, the stripped environment `_delete_spec_ref` already uses, a 60 second timeout). Git errors and timeouts are swallowed. The per-spec ref is deleted first for `.worktree`, as today.
  - For a registered worktree this also removes its registry entry in the base clone, including one left locked by a killed `worktree add`. Today the entry waits for the next ingest's `git worktree prune`, and a locked one is never pruned.
  - For a plain directory (`.worktree.stale`, or a tree whose base clone is gone) git fails and the helper's `rmtree` removes it, as today.
- **D5 Return value.** A spec dir is returned when it had at least one of the three paths and none is left.
- `liveness_sweep.py` imports the two helpers inside the function. `task_control` does not import `liveness_sweep`, so there is no cycle.

Checked with git 2.56: `git -C <worktree> worktree remove -f -f <worktree>` removes the tree and its registry entry when run from inside it, also for a locked entry after `unlock`.

## Alternatives rejected

- **Plain `rmtree` for the side paths.** It would leave a locked registry entry for `.worktree.next` in the base clone for good, and it would be a second removal routine.
- **A blocking lock in the sweep.** One slow replacement would stall the sweep of every other spec.
- **Deleting `.worktree.lock` too.** Removing a lock file that another process may be about to lock breaks the lock. It is empty.
- **Taking `triaged` out of the terminal statuses.** That is a separate question (a handback needs the tree the sweep removes); the issue does not ask for it.

## Risks

- The sweep now creates an empty `.worktree.lock` in a terminal spec dir that has something to reclaim.
- Removing `.worktree` now runs up to two git commands per path. A spec whose base clone is missing costs two failed git calls before the `rmtree`.
- A sweep that holds the lock makes a handback replacement on the same spec wait for the removal to finish. The replacement then finds no `.worktree`; `advance_to_fix` checks for it before the lock, so the add goes straight to `.worktree` and the spec ends with a tree on the fix commit.

## Verification

- O1: tests in `tests/test_liveness_sweep.py`. A terminal spec with all three directories ends with none, and is returned. A terminal spec with only `.worktree.stale` ends without it, and is returned. With real git, a registered `.worktree` and a registered, locked `.worktree.next` are gone and `git worktree list` in the base clone shows only the clone.
- O2: a test holds `flock` on the spec's `.worktree.lock`; the sweep returns nothing and all paths remain. After release, the sweep reclaims them.
- O3: a non-terminal spec with all three directories keeps them.
- Regression: `tests/test_handback_rerun.py` (the wait-for-lock and concurrency tests from #1788), `tests/test_spec_ingest_workspace.py` and the rest of `tests/test_liveness_sweep.py` stay green.
