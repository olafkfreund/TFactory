---
status: draft
issue: 1788
spec: spec/2026-12-12-1788-handback-advance-keeps-worktree.md
tiers:
  1: "heavy — changes how a spec's git worktree is replaced and recovered after a failure"
reviewers:
  - claude (plan) # batch rule: the manager session reviews the plan; the step is heavy
  - claude (diff) # manager decision (2026-12-12): Opus reviews the diff; the implementer is Fable
files:
  - intent/2026-12-12-1788-handback-advance-keeps-worktree.md
  - spec/2026-12-12-1788-handback-advance-keeps-worktree.md
  - plan/2026-12-12-1788-handback-advance-keeps-worktree.md
  - apps/backend/agents/tools_pkg/tools/task_control.py
  - tests/test_handback_rerun.py
dependencies: []
---

# Plan: a failed move to the fix commit must not delete the spec worktree

## Decisions carried from the spec

Today `_add_spec_worktree` (`apps/backend/agents/tools_pkg/tools/task_control.py`, about lines 560-697) removes an existing `<spec_dir>/.worktree` (lines 669-676) before `git worktree add` (line 678). A failed add leaves the spec with no worktree: every handback retry then returns 409 `no per-spec worktree to move`, and a rerun verifies the shared clone. The fix is only in that function. `advance_to_fix` and `apps/backend/agents/handback/rerun.py` do not change.

- **D1** When `worktree` exists, add the new worktree at a staging path, `staged = worktree.with_name(worktree.name + ".next")`, from the per-spec ref with the same `git worktree add --detach --force`. Run the HEAD check against `target_sha` on the path that was added. When `worktree` does not exist, add straight to `worktree` as today.
- **D2** Only after the HEAD check passes on the staging path, with `aside = worktree.with_name(worktree.name + ".prev")`:
  1. `git worktree move <worktree> <aside>`. If it returns non-zero (the directory is not a registered worktree, or git will not move it), clear `worktree` with the existing code (`git worktree remove --force`, then `shutil.rmtree(..., ignore_errors=True)` if it is still there).
  2. `git worktree move <staged> <worktree>`.
  3. If step 2 returns non-zero: when `aside` exists, `git worktree move <aside> <worktree>`; clear the staging path; return `_failure("git worktree move for <branch> failed: <stderr 200 chars>")`. If the move back also fails, append `; old worktree left at <aside>: <stderr 200 chars>` to the warning.
  4. On success, clear `aside`.
- **D3** On a failed add or a failed HEAD check while staging, clear the staging path the same way and return the warning as today. Do not touch `worktree`.
- **D4** Before the add, clear stale `staged` and `aside` paths (left by a killed process) the same way. `git worktree prune` stays first.
- **D5** `_failure` is unchanged: it still deletes `refs/tfactory/specs/<id>` when this call wrote it.
- Keep: the returned `(warning, sha)` contract, the per-spec ref, the HEAD check (#742), the sha pin (#1766), the hermetic `_git` helper, and the `except Exception` that turns any error into a warning. The `except` path must also clear the staging path.
- Suggested shape: one inner helper `_clear(path)` (remove --force, then rmtree if the path still exists) used for the old tree, the stale side paths and the failure cleanup; `target = staged if worktree.exists() else worktree`. If the ratchet objects to the function's size, move the swap (D2) into a module-level helper that takes `_git` and returns a warning or `None`.
- Checked with git 2.56 in a scratch repo: aside, restore and swap leave one spec worktree registered; git refuses to move a directory that is not a registered worktree (exit 128).

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 When the checkout of the fix commit fails, .worktree still exists on its old commit and a rerun still resolves to it | tests (a) and (b): after the injected add failure or move failure, .worktree is on commit A and _rerun_sut_dir returns it | pre-merge |
| O2 A retry of the same move after a transient failure succeeds and puts .worktree on the fix commit | tests (a) and (b): the second advance_to_fix returns None and .worktree is on commit B | pre-merge |
| O3 After a move, successful or failed, the spec has one worktree, with no leftover staging directory or extra worktree list entry | tests (a), (b) and (c): no .worktree.next or .worktree.prev, two entries in git worktree list | pre-merge |

## Steps

1. Tests first, then the fix.
   - `tests/test_handback_rerun.py`, after `test_advance_to_fix_unknown_sha_preserves_worktree_and_files` (about line 241), using the file's `_seed_fix_repo` and `_git` helpers:
     - (a) `test_advance_to_fix_failed_add_keeps_worktree_and_retry_works(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None`. Monkeypatch `agents.tools_pkg.tools.task_control.subprocess.run` with a wrapper that returns `subprocess.CompletedProcess(cmd, 128, "", "fatal: unable to write new index file")` for the first command containing both `"worktree"` and `"add"`, and calls the real `subprocess.run` otherwise. Source: `/tmp/claude-1000/s/923992629301/scratchpad/hunt/t/test_tf1771_failed_advance.py` (drop its `importlib` loading and prints). Assert:
       - the first `advance_to_fix(sd, "proj", sha_b, branch, root=tmp_path)` returns a string containing `worktree add`;
       - `sd / ".worktree"` is a directory, its HEAD is `sha_a`, `app.txt` reads `build A\n`;
       - `_rerun_sut_dir(sd, "proj", tmp_path) == sd / ".worktree"` (import it from `agents.handback.rerun`);
       - `source.json` and `status.json` are byte-identical to before the call;
       - `sd / ".worktree.next"` and `sd / ".worktree.prev"` do not exist, and `git worktree list --porcelain` in `base_clone` has exactly two `worktree ` lines;
       - the second call returns `None`, HEAD is `sha_b`, `app.txt` reads `fix B\n`, and the leftover assertions hold again.
     - (b) `test_advance_to_fix_failed_move_restores_worktree_and_retry_works(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None`. The same wrapper, but it fails the first command that contains `"worktree"` and `"move"` and whose source argument (`cmd[cmd.index("move") + 1]`) ends with `.worktree.next`. The move aside and the move back must run for real. Assert the first call returns a string containing `worktree move`, then the same assertions as (a). Share the wrapper and the assertions between (a) and (b) with one small helper in the test file.
     - (c) `test_advance_to_fix_clears_stale_side_dirs(tmp_path: Path) -> None`: create `sd / ".worktree.next"` and `sd / ".worktree.prev"`, each with a file in it, call `advance_to_fix`, assert `None`, HEAD `sha_b`, and that both are gone.
   - Run the tests before the fix and keep the output for the `1 red:` Evidence line: (a) must fail on the `.worktree` assertion. (b) cannot inject its fault before the fix (no move exists yet), so it fails on its first assertion; (c) fails on the leftover directories.
   - `apps/backend/agents/tools_pkg/tools/task_control.py`, lines 669-695 of `_add_spec_worktree`: apply D1-D4. Update the docstring with two sentences on the staged add and swap (#1788).
   - Verify by:
     ```
     V=/mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin
     env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server $V/python -m pytest -q -p no:cacheprovider tests/test_handback_rerun.py tests/test_handover_worktree.py tests/test_handback_webhook.py tests/test_liveness_sweep.py tests/test_spec_ingest_workspace.py tests/test_worktree_repair.py tests/test_verify_workspace.py
     PATH=$V:$PATH env -u PYTHONPATH $V/python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts
     ```
     All pass; the ratchet says PASSED.

   Deps: none
   Traps:
   - TFactory PR #1784 (#1647) is open and touches `apps/backend/agents/handback/rerun.py` and the handback route. This plan edits neither. If it merges first, rebase on `origin/dev` and rerun the checks.
   - The ratchet must not report new PLR0912/PLR0915 for `_add_spec_worktree`; the function already carries `noqa: PLR0913`. Keep the added branches inside the `_clear` helper.
   - New test functions need `-> None` and typed arguments (mypy strict).
   - The test patches `subprocess.run` on the `task_control` module object, which is the global `subprocess` module: `monkeypatch` restores it, and the wrapper must pass every other call to the real function, including the test's own `_git` helper.
   - `worktree.exists()` must be read once, before the add, to choose the target. Do not re-read it after the add.
   - Use `TMPDIR=/tmp/claude-1000/s/923992629301/scratchpad` if pytest reports no tmp space.

## Post-merge

1. Released with the next TFactory image. Nothing else.

## Tests

The step 1 commands: all pass, ratchet PASSED. Before the fix, test (a) fails with `.worktree` missing.

## Rollback

Revert the merge commit. A `.worktree.next` or `.worktree.prev` directory left by a killed process is harmless and can be deleted by hand, followed by `git worktree prune` in the base clone.

## Deviations

None yet.

## Evidence

## Review triage
