---
status: approved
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
- Accepted risk: the prune runs on the shared base clone under the per-spec lock only, so it can land inside another spec's `git worktree move`, between the directory rename and the registry update, and drop that spec's entry. The window is microseconds and already exists through the prune before every add (line 754); this change adds one more prune per replacement.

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
   - `advance_to_fix` reads the old commit before the call; with the damaged file it cannot (today `fix_shas.from` is `""`, after PR #1799 it is null). Do not assert on `fix_shas` in this test.
   - Two open PRs touch the same files. #1796 (#1793) changes the lock helper in `task_control.py`; `_swap_in_staged` is outside its hunk. #1799 edits `tests/test_handback_rerun.py` near line 336, where the new test goes: expect a conflict there. Before pushing, `git fetch origin` and `git log origin/dev -3 -- apps/backend/agents/tools_pkg/tools/task_control.py tests/test_handback_rerun.py`; rebase if either merged.
   - New test functions need `-> None` and typed arguments (mypy strict).
   - Use `TMPDIR=/tmp/claude-1000/s/923992629301/scratchpad` if pytest reports no tmp space.

## Post-merge

1. Released with the next TFactory image. Nothing else.

## Tests

The step 1 commands: all pass, ratchet PASSED. Before the fix the new test fails on the returned warning.

## Rollback

Revert the merge commit. No data or schema changes.

## Deviations

- The ratchet line and the commit id are recorded in a second commit: the ratchet only gates committed files.

## Evidence

- 1 red: `env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_handback_rerun.py -k git_cannot_remove` (before the fix) → 1 failed: advance_to_fix returned "git worktree move for aifactory/1767 failed: fatal: '.../.worktree' is a missing but already registered worktree"
- 1: `env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_handback_rerun.py tests/test_handover_worktree.py tests/test_handback_webhook.py tests/test_liveness_sweep.py tests/test_spec_ingest_workspace.py tests/test_worktree_repair.py` → 150 passed
- 1: `ruff format --check apps/backend/agents/tools_pkg/tools/task_control.py tests/test_handback_rerun.py` → 2 files already formatted
- 1: 1b17dc78
- 1: `python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts` → ratchet PASSED: no changed file regressed (ruff + mypy); new violations: none.
- O1: tests/test_handback_rerun.py
- O2: tests/test_handback_rerun.py

## Review triage

- claude-plan r1: 4 findings
- claude-plan r1 F1 a failed rename of a partly deleted old tree leaves a gutted .worktree that cannot be rebuilt => deferred: #1804
- claude-plan r1 F2 the prune on the shared clone can land inside another spec's worktree move and drop its entry => fixed (plan)
- claude-plan r1 F3 the trap names only #1796 while #1799 edits the test file near the new test, and fix_shas.from becomes null => fixed (plan)
- claude-plan r1 F4 name populated submodules as the likely trigger in the D1 comment => rejected: the hunt test with a populated submodule in the old tree passes on dev, git removes that tree with the double force
- claude-diff r1: 0 findings
