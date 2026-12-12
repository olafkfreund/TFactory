---
status: draft
issue: 1802
spec: spec/2026-12-12-1802-swap-keeps-a-tree.md
tiers:
  1: "standard — a one-line move of an existing git call in the worktree swap, with a real-git regression test"
reviewers:
  - claude (plan) # session rule (2026-12-12): the manager's Opus review of the plan draft
  - claude (diff) # session rule (2026-12-12): Opus reviews the diff; the implementer is Fable
files:
  - intent/2026-12-12-1802-swap-keeps-a-tree.md
  - spec/2026-12-12-1802-swap-keeps-a-tree.md
  - plan/2026-12-12-1802-swap-keeps-a-tree.md
  - apps/backend/agents/tools_pkg/tools/task_control.py
  - tests/test_handback_rerun.py
dependencies: []
---

# Plan: replacing a spec worktree must not lose both trees when git cannot remove the old one

TFactory, branch `fix/1802-swap-keeps-a-tree` off `dev`. The PR says `Closes #1802`. The team lead does the one step in its own session; nothing is handed off.

## Decisions carried from the spec

`_swap_in_staged` (`apps/backend/agents/tools_pkg/tools/task_control.py`, lines 664-683) clears the old `.worktree`, and only when a directory is still there renames it to `.worktree.stale` and runs `git worktree prune` (line 679). Then it runs `git worktree move <staged> <worktree>` (line 680). When `git worktree remove -f -f` fails but `rmtree` deletes the directory, git still lists `.worktree`, no prune runs, and the move is refused with `is a missing but already registered worktree`. `_failure` then clears `.worktree.next` and drops the per-spec ref: the spec has no tree.

- **D1** Run `git worktree prune` directly before `git worktree move`, on every path: move the call at line 679 out of the `if worktree.exists():` block, to after it. The return code stays ignored, as today.
- **D2** Nothing else changes: the order (build, verify, clear, move), the per-spec lock, the ref handling in `_failure`, and the cleanup of `.worktree.next` after a failed move (#1788).
- Rejected, do not build: keeping `.worktree.next` after a failed move (nothing reads it; the next replacement clears it; it contradicts #1788's outcome and `test_advance_to_fix_failed_move_leaves_no_staging_tree`), `git worktree move --force`, and a fallback `git worktree add --force` at `.worktree`.
- Accepted risk, unchanged from #1788: a move that fails for another reason leaves the spec without `.worktree`.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 When git cannot remove the old worktree but its directory can be deleted, the replacement succeeds and .worktree is on the requested commit | new test test_advance_to_fix_replaces_a_tree_git_cannot_remove in tests/test_handback_rerun.py | pre-merge |
| O2 After that replacement the spec has one worktree, with no .worktree.next or .worktree.stale and no extra worktree list entry | the same test: no side paths and a worktree count of 2 | pre-merge |

## Steps

1. Test first, then the fix.
   - `tests/test_handback_rerun.py`, after `test_advance_to_fix_failed_move_leaves_no_staging_tree` (line 336), with the file's helpers `_seed_fix_repo`, `_head`, `_assert_no_side_paths`, `_worktree_count` and `_BRANCH`:
     `test_advance_to_fix_replaces_a_tree_git_cannot_remove(tmp_path: Path) -> None`
     - `sd, base_clone, _, sha_b = _seed_fix_repo(tmp_path, branch=_BRANCH)`;
     - overwrite the old tree's git file: `(sd / ".worktree" / ".git").write_text("gitdir: /nonexistent\n", encoding="utf-8")`. `git worktree remove` then fails its validation and `rmtree` deletes the directory;
     - `advance_to_fix(sd, "proj", sha_b, _BRANCH, root=tmp_path)` returns `None`;
     - `_head(sd / ".worktree") == sha_b` and `(sd / ".worktree" / "app.txt").read_text(encoding="utf-8") == "fix B\n"`;
     - `_assert_no_side_paths(sd)` and `_worktree_count(base_clone) == 2`.
     Source of the case: `/tmp/claude-1000/s/923992629301/scratchpad/hunt-tests/test_tf1792_swap.py::test_old_tree_with_a_broken_git_file`.
   - Red run: run the new test before the fix and keep the output for the `1 red:` Evidence line. Expected: `advance_to_fix` returns `git worktree move for <branch> failed: fatal: '...' is a missing but already registered worktree`, so the `is None` assertion fails.
   - `apps/backend/agents/tools_pkg/tools/task_control.py`, `_swap_in_staged`: apply D1. Reword the comment: the rename parks the residue; the prune after it drops the registry entry of an old tree whose directory is gone, on both paths (#1802).
   - Verify by:
     ```
     V=/mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin
     env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server $V/python -m pytest -q -p no:cacheprovider tests/test_handback_rerun.py tests/test_handover_worktree.py tests/test_handback_webhook.py tests/test_liveness_sweep.py tests/test_spec_ingest_workspace.py tests/test_worktree_repair.py
     PATH=$V:$PATH env -u PYTHONPATH $V/python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts
     $V/ruff format --check apps/backend/agents/tools_pkg/tools/task_control.py tests/test_handback_rerun.py
     ```
     All pass; the ratchet says PASSED.

   Deps: none
   Traps:
   - `test_advance_to_fix_partial_delete_parks_residue` relies on the prune after the rename: the prune must still run on that path. Moving the call below the `if` block keeps it.
   - `test_advance_to_fix_failed_move_leaves_no_staging_tree` expects a worktree count of 1 after a failed move; do not change `_failure`.
   - The new test needs no fault injection and no `monkeypatch`: the damaged `.git` file makes real git fail.
   - `advance_to_fix` reads the old HEAD with its own `_git_head` before the call; with the damaged file it is empty and `status.json` records `"from": ""`. Do not assert on `fix_shas` in this test.
   - PR #1796 (open, #1793) changes the lock helper in `task_control.py`. If it merges first, rebase; `_swap_in_staged` is outside its hunk. Check with `git log origin/dev -3 -- apps/backend/agents/tools_pkg/tools/task_control.py` before pushing.
   - New test functions need `-> None` and typed arguments (mypy strict).
   - Use `TMPDIR=/tmp/claude-1000/s/923992629301/scratchpad` if pytest reports no tmp space.

## Post-merge

1. Released with the next TFactory image. Nothing else.

## Tests

The step 1 commands: all pass, ratchet PASSED. Before the fix the new test fails on the returned warning.

## Rollback

Revert the merge commit. No data or schema changes.

## Deviations

None yet.

## Evidence

## Review triage
