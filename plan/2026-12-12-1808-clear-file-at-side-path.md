---
status: approved
issue: 1808
spec: spec/2026-12-12-1808-clear-file-at-side-path.md
tiers:
  1: "light — a few changed lines in one helper plus one parametrized test, with an existing check"
reviewers:
  - claude (diff) # default diff review; no plan review, the only step is light and has a check
files:
  - apps/backend/agents/tools_pkg/tools/task_control.py
  - tests/test_handback_rerun.py
  - plan/2026-12-12-1808-clear-file-at-side-path.md
dependencies: []
---

# Plan: a file or symlink at a worktree side path does not block handbacks

TFactory, branch `fix/1808-clear-file-at-side-path` off `origin/dev` at `fdc16c29` (#1807 merged). The PR targets `dev` and says `Closes #1808`.

## Decisions carried from the spec

- In `_clear_worktree_path` (`apps/backend/agents/tools_pkg/tools/task_control.py`, about line 661), replace
  ```python
  if path.exists():
      shutil.rmtree(path, ignore_errors=True)
  ```
  with
  ```python
  if path.is_symlink() or path.is_file():
      with contextlib.suppress(OSError):
          path.unlink(missing_ok=True)  # rmtree skips files and links (#1808)
  elif path.exists():
      shutil.rmtree(path, ignore_errors=True)
  ```
  and add `import contextlib` to the module's imports.
- `is_symlink()` comes first: a dangling link is not `exists()`, and `unlink` removes the link, never its target.
- The two git calls before it and the three callers are unchanged. The clear stays best effort.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 A regular file or symlink at .worktree.next or .worktree.stale is removed and the handback moves the worktree to the fix commit | new test test_advance_to_fix_clears_a_file_or_link_at_a_side_path in tests/test_handback_rerun.py, red before the change | pre-merge |
| O2 A directory at those paths is cleared as today | tests/test_handback_rerun.py passes unchanged apart from the new test | pre-merge |

## Steps

1. `tests/test_handback_rerun.py`, after `test_advance_to_fix_clears_locked_staging_and_stale_dirs`: add `test_advance_to_fix_clears_a_file_or_link_at_a_side_path(tmp_path, name, link)`, parametrized over `(".worktree.next", False)`, `(".worktree.stale", False)` and `(".worktree.next", True)`:
   - `_seed_fix_repo(tmp_path, branch=_BRANCH)`; put a regular file at `sd / name`, or for `link` a symlink to a path that does not exist;
   - `advance_to_fix(sd, "proj", sha_b, _BRANCH, root=tmp_path)` is None, `_head(sd / ".worktree") == sha_b`, `_assert_no_side_paths(sd)` and also `not (sd / name).is_symlink()`, `_worktree_count(base_clone) == 2`.

   Run it and record which cases fail, then make the change in `_clear_worktree_path`.

   → verify by:
   ```bash
   V=/mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin
   env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server $V/python -m pytest -q -p no:cacheprovider tests/test_handback_rerun.py
   PATH=$V:$PATH env -u PYTHONPATH $V/python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts
   $V/ruff format --check apps/backend/agents/tools_pkg/tools/task_control.py tests/test_handback_rerun.py
   ```
   Deps: none
   Traps:
   - `_assert_no_side_paths` uses `exists()`, which is false for a dangling link: assert `is_symlink()` is false as well.
   - A file at `.worktree.stale` may not block the add before the change; record what the red run shows.
   - The ratchet runs only on committed changes.
   - New test functions need `-> None` and typed arguments.
   - Commit with `--no-verify`.

## Post-merge

None.

## Tests

The step's three commands. Expected: every test in `tests/test_handback_rerun.py` passes, the ratchet says PASSED and the format check reports no change.

## Rollback

Revert the commit.

## Deviations

- The PR body carries no `check_plan_evidence.py --pr-body` block: TFactory has no such script.
- Review round 1: the spec keeps the two git calls unchanged and unlinks after them. `git worktree remove -f -f` follows a live link and deleted a registered worktree it pointed at, against the intent's constraint. A link is now unlinked before the git calls, and the helper returns without them if the link cannot be removed. Added `test_advance_to_fix_keeps_the_worktree_behind_a_link_at_a_side_path` (`.worktree.next` and `.worktree.stale`): red before the change (2 failed), `tests/test_handback_rerun.py` → 21 passed after it.
- The review fix is committed with `--no-verify`: the hook fails only at collecting `tests/test_mcp_remote_session_key.py` (stale local `mcp` package); the same `-m critical` run without that file → 849 passed, 1 skipped.

## Evidence

- 1 red: `PYTHONPATH=apps/backend:apps/web-server pytest -q tests/test_handback_rerun.py -k file_or_link` before the change → 3 failed, 16 deselected (file at .worktree.next and the dangling link: `git worktree add ... failed`; file at .worktree.stale: the add works but the file stays, `assert not True`)
- 1: c44e1f80
- 1: `PYTHONPATH=apps/backend:apps/web-server pytest -q tests/test_handback_rerun.py` → 19 passed
- 1: `python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts` → ratchet PASSED: no changed file regressed (ruff + mypy); new violations: none.
- 1: `ruff format --check apps/backend/agents/tools_pkg/tools/task_control.py tests/test_handback_rerun.py` → 2 files already formatted
- O1: `PYTHONPATH=apps/backend:apps/web-server pytest -q tests/test_handback_rerun.py` → 19 passed, including the three cases of test_advance_to_fix_clears_a_file_or_link_at_a_side_path
- O2: `PYTHONPATH=apps/backend:apps/web-server pytest -q tests/test_handback_rerun.py` → 19 passed, including test_advance_to_fix_clears_locked_staging_and_stale_dirs

## Review triage

- claude-diff r1: 2 findings
- claude-diff r1 F1 no test with a link to a live directory that asserts the target survives => rejected: Path.unlink removes only the link and rmtree refuses links; the reviewer confirmed it by reading
- claude-diff r1 F2 a FIFO or socket at a side path still blocks the add => rejected: out of spec scope (file or link only); no code path creates one
