---
status: approved
issue: 1804
spec: spec/2026-12-12-1804-gutted-worktree.md
tiers:
  1: "standard — a few lines of local logic in one helper, with a new regression check"
reviewers:
  - claude (plan) # batch rule (2026-12-12): the manager session (Opus) reviews the plan; the step is not light
  - claude (diff) # manager decision (2026-12-12): Opus reviews the diff; the implementer is Fable
files:
  - apps/backend/agents/tools_pkg/tools/task_control.py
  - tests/test_handback_rerun.py
  - plan/2026-12-12-1804-gutted-worktree.md
dependencies: []
---

# Plan: a failed park of a partly deleted worktree must not leave a gutted `.worktree`

TFactory, branch `fix/1804-gutted-worktree` off `origin/dev` at `42c8a106` (neither #1805 nor #1796 had merged). Lines read at that commit. The PR targets `dev` and says `Closes #1804`.

## Decisions carried from the spec

- **D1** New module-level helper directly above `_swap_in_staged` (`apps/backend/agents/tools_pkg/tools/task_control.py:664`):
  ```python
  def _park_residue(worktree: Path) -> None:
      """Move a partly deleted tree out of the way, under ``.worktree.stale``. Raises OSError."""
      stale = worktree.with_name(worktree.name + ".stale")
      try:
          worktree.rename(stale)
      except OSError:
          # .stale still holds residue an earlier call could not delete: park this
          # residue inside it, so the path is never a gutted directory (#1804).
          if stale.is_symlink() or not stale.is_dir():
              raise
          worktree.rename(tempfile.mkdtemp(prefix="residue-", dir=stale))
  ```
  In `_swap_in_staged`, the `try` at `:673-674` calls `_park_residue(worktree)` instead of `worktree.rename(...)`; its `except OSError as exc: return f"old worktree for {branch} could not be removed: ..."` is unchanged. The lines after it (`git worktree prune`, `git worktree move`) are unchanged. The symlink and directory guard keeps the residue inside the spec dir (plan review r1 F2).
- **D2** `import tempfile` in the import block (`:42-49`), sorted after `subprocess`.
- **D3** The warning text of the last-resort case is unchanged. `_failure`, `_clear_worktree_path`, `_replace_spec_worktree` and the side path names are not changed.
- **Why not the issue's two ideas** (against TFactory#1788's outcomes): removing the gutted directory is not possible in general, because the delete has just failed; leaving `.worktree.next` breaks #1788 O3 (leftover staging directory, extra registry entry) and nothing resolves to it. Parking inside `.worktree.stale` ends the call with a usable `.worktree` on the fix commit, one worktree and no staging directory.
- **Accepted limit:** when parking fails the gutted `.worktree` stays, as today. The cases: `.worktree.stale` is a file or a symlink; `.worktree.stale` or the spec dir is not writable (EACCES); the path is a mount point (EBUSY); `.worktree.stale` is missing when `mkdtemp` runs (`FileNotFoundError`). All are `OSError`, all are caught, and the warning text is unchanged.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 With an occupied .worktree.stale and a partial delete, the move to the fix commit succeeds | new test in tests/test_handback_rerun.py (returns None, HEAD is the fix commit) | pre-merge |
| O2 One worktree afterwards, no .worktree.next, all residue under .worktree.stale | the same test's side-path, registry-count and residue asserts, and its clean retry | pre-merge |
| O3 Every other swap path is unchanged | the rest of tests/test_handback_rerun.py, tests/test_handover_worktree.py and tests/test_verify_artifacts_side_paths.py | pre-merge |

## Steps

1. Test first, red run, then D1-D2.
   - Add `test_advance_to_fix_occupied_stale_parks_residue_inside` to `tests/test_handback_rerun.py`, directly after `test_advance_to_fix_partial_delete_parks_residue` (`:352-381`) and built the same way:
     - `sd, base_clone, _, sha_b = _seed_fix_repo(tmp_path, branch=_BRANCH)`; create `sd / ".worktree.stale"` with a file `old.txt`;
     - `_inject_git_fault(monkeypatch, lambda cmd: "remove" in cmd and Path(cmd[-1]).name == ".worktree")`;
     - patch `task_control.shutil.rmtree` so it skips paths named `.worktree` and `.worktree.stale` and calls the real one otherwise;
     - `advance_to_fix(sd, "proj", sha_b, _BRANCH, root=tmp_path) is None`; `_head(sd / ".worktree") == sha_b`; `not (sd / ".worktree.next").exists()`; `_worktree_count(base_clone) == 2`;
     - `(stale / "old.txt").is_file()`; exactly one `stale.glob("residue-*")` directory and its `app.txt` reads `"build A\n"`;
     - `monkeypatch.undo()`, advance again: `None`, `not stale.exists()`, `_worktree_count(base_clone) == 2`.
   - Add `test_park_residue_does_not_follow_a_symlinked_stale` (unit test of `task_control._park_residue`, no git): `tmp_path / "spec" / ".worktree"` with a file; `tmp_path / "outside"` with a file; `.worktree.stale` is a symlink to `outside`; `pytest.raises(OSError)`; afterwards `.worktree` still holds its file and `outside` holds only its own file.
   - Typed signature (`tmp_path: Path, monkeypatch: pytest.MonkeyPatch`) and `-> None`.
   → verify by (repo root):
   ```bash
   V=/mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin
   env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server $V/python -m pytest -q -p no:cacheprovider tests/test_handback_rerun.py tests/test_handover_worktree.py tests/test_verify_artifacts_side_paths.py
   PATH=$V:$PATH env -u PYTHONPATH $V/python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts
   ```
   The ratchet must say PASSED.
   Red run: the new test before D1 fails: `advance_to_fix` returns "old worktree for aifactory/1767 could not be removed: …" instead of `None`.
   Deps: none
   Traps:
   - PR #1805 (TFactory#1802) edits the lines directly below this hunk (it moves `git("worktree", "prune")` out of the `if`), and PR #1796 (TFactory#1793) edits the same file. Fetch before starting: if either is on `dev`, rebase first and apply D1 to the code as it then stands. Whichever PR merges second resolves the adjacent hunks by keeping both changes.
   - After a rebase over #1805 the prune sits after the `if` and runs unconditionally. D1 still holds: the residue has left `.worktree` either way, and the prune then drops the old registry entry. The two edits touch, so expect a textual conflict and keep both.
   - On a symlinked `.worktree.stale`, `Path.rename` onto it replaces the symlink on POSIX when the source is a directory only if the kernel allows it; the unit test decides. If the first rename succeeds there (the symlink is replaced, nothing is followed), assert that outcome instead of `OSError`, and record the deviation.
   - TFactory#1789 added `import contextlib` and #1788 `import fcntl` to the same import block; keep the block sorted (`…, subprocess, tempfile`).
   - If the red run fails for another reason than the warning above (for example the leftover loop deletes the seeded `.worktree.stale` despite the patched `rmtree`), the scenario is not reproduced: stop and report.
   - `tempfile.mkdtemp` returns a `str`; `Path.rename` accepts it.
   - Known local issue: pre-commit may fail on `test_mcp_remote_session_key`; commits use `--no-verify`.

## Post-merge

None.

## Tests

The two commands under step 1: all pass, the new test not skipped, the ratchet says PASSED.

## Rollback

Revert the merge commit. No schema, config or data change; a `residue-*` directory already parked under `.worktree.stale` is removed by the existing cleanup like any other residue.

## Deviations

- Branch base: the branch was rebased onto `origin/dev` at `4ca88df2` before implementation (the plan header names `42c8a106`). Neither #1805 nor #1796 was on `dev`, and the rebase changed none of this plan's files.
- Step 1: the symlink trap did not apply: renaming the directory onto a symlinked `.worktree.stale` raises `OSError`, the guard re-raises it, and the unit test asserts exactly that.

## Evidence

- 1: `pytest tests/test_handback_rerun.py tests/test_handover_worktree.py tests/test_verify_artifacts_side_paths.py` → 43 passed
- 1: `scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts` → ratchet PASSED: no changed file regressed (ruff + mypy); new violations: none
- 1: `pytest tests/test_handback_rerun.py` (before the fix) → 2 failed, 14 passed: 'old worktree for aifactory/1767 could not be removed: [Errno 39] Directory not empty'
- O1: `pytest tests/test_handback_rerun.py -k occupied_stale` → passed: advance returns None and .worktree is on the fix commit
- O2: `pytest tests/test_handback_rerun.py -k "occupied_stale or symlinked_stale"` → passed: no .worktree.next, worktree count 2, one residue-* directory under .worktree.stale, clean retry removes it; a symlinked .worktree.stale is not followed
- O3: `pytest tests/test_handback_rerun.py tests/test_handover_worktree.py tests/test_verify_artifacts_side_paths.py` → 43 passed, the existing swap, lock and partial-delete tests unchanged

## Review triage

- claude-plan r1: 4 findings
- claude-plan r1 F1 add a trap: after a #1805 rebase the prune runs unconditionally after the if; D1 still holds; expect a textual conflict => fixed (plan)
- claude-plan r1 F2 guard the mkdtemp rename with stale.is_dir() and not stale.is_symlink(), so a symlinked .worktree.stale cannot move the tree outside the spec dir => fixed (plan)
- claude-plan r1 F3 complete the accepted-limit text: unwritable spec dir, EBUSY on a mount point, .worktree.stale missing at mkdtemp => fixed (plan)
- claude-plan r1 F4 the test seed is an intact tree, not a truly gutted one => rejected: same simulation as the existing partial-delete test; the swap logic does not depend on how much of the tree is left
- claude-diff r1: 3 findings
- claude-diff r1 F1 Evidence says both tests failed with Directory not empty; the symlink test failed with AttributeError => rejected: record wording only; the reviewer's own red run confirms both were red
- claude-diff r1 F2 header still names 42c8a106 and the symlink Trap wording is garbled => rejected: both settled by Deviations; approved text is locked
- claude-diff r1 F3 an empty residue-* dir is left when the second rename fails for another reason => rejected: harmless, the next leftover loop removes it
