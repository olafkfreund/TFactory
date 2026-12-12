---
status: draft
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

- **D1** In `_swap_in_staged` (`apps/backend/agents/tools_pkg/tools/task_control.py:664-683`), the partial-delete branch (`:672-678`) becomes:
  ```python
  stale = worktree.with_name(worktree.name + ".stale")
  try:
      worktree.rename(stale)
  except OSError:
      # .stale still holds residue an earlier call could not delete: park this
      # residue inside it, so the path is never a gutted directory (#1804).
      try:
          worktree.rename(tempfile.mkdtemp(prefix="residue-", dir=stale))
      except OSError as exc:
          return f"old worktree for {branch} could not be removed: {str(exc)[:200]}"
  ```
  The lines after it (`git worktree prune`, `git worktree move`) are unchanged.
- **D2** `import tempfile` in the import block (`:42-49`), sorted after `subprocess`.
- **D3** The warning text of the last-resort case is unchanged. `_failure`, `_clear_worktree_path`, `_replace_spec_worktree` and the side path names are not changed.
- **Why not the issue's two ideas** (against TFactory#1788's outcomes): removing the gutted directory is not possible in general, because the delete has just failed; leaving `.worktree.next` breaks #1788 O3 (leftover staging directory, extra registry entry) and nothing resolves to it. Parking inside `.worktree.stale` ends the call with a usable `.worktree` on the fix commit, one worktree and no staging directory.
- **Accepted limit:** if the second rename fails too (`.worktree.stale` is a file or not writable), the gutted `.worktree` stays, as today.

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
   - TFactory#1789 added `import contextlib` and #1788 `import fcntl` to the same import block; keep the block sorted (`…, subprocess, tempfile`).
   - If the red run fails for another reason than the warning above (for example the leftover loop deletes the seeded `.worktree.stale` despite the patched `rmtree`), the scenario is not reproduced: stop and report.
   - The ratchet counts statements and branches per function; if D1 trips it in `_swap_in_staged`, move the two renames into a small module-level helper next to it and record the deviation.
   - `tempfile.mkdtemp` returns a `str`; `Path.rename` accepts it.
   - Known local issue: pre-commit may fail on `test_mcp_remote_session_key`; commits use `--no-verify`.

## Post-merge

None.

## Tests

The two commands under step 1: all pass, the new test not skipped, the ratchet says PASSED.

## Rollback

Revert the merge commit. No schema, config or data change; a `residue-*` directory already parked under `.worktree.stale` is removed by the existing cleanup like any other residue.

## Deviations

## Evidence

## Review triage
