---
status: approved
issue: 1788
spec: spec/2026-12-12-1788-handback-advance-keeps-worktree.md
tiers:
  1: "heavy — changes how a spec's git worktree is replaced and recovered after a failure, with a lock"
reviewers:
  - claude (plan) # batch rule: the manager session reviews the plan; the step is heavy
  - claude (diff) # manager decision (2026-12-12): Opus reviews the diff; the implementer is Fable
files:
  - intent/2026-12-12-1788-handback-advance-keeps-worktree.md
  - spec/2026-12-12-1788-handback-advance-keeps-worktree.md
  - plan/2026-12-12-1788-handback-advance-keeps-worktree.md
  - apps/backend/agents/tools_pkg/tools/task_control.py
  - apps/backend/agents/verify_artifacts.py # D9: the jUnit sweep skips the side paths
  - tests/test_handback_rerun.py
  - tests/test_verify_artifacts_side_paths.py # D9 test
dependencies: []
---

# Plan: a failed move to the fix commit must not delete the spec worktree

## Decisions carried from the spec

Today `_add_spec_worktree` (`apps/backend/agents/tools_pkg/tools/task_control.py`, about lines 560-697) removes an existing `<spec_dir>/.worktree` (lines 669-676) before `git worktree add` (line 678). A failed add leaves the spec with no worktree: every handback retry then returns 409 `no per-spec worktree to move`, and a rerun verifies the shared clone. `advance_to_fix` and `apps/backend/agents/handback/rerun.py` do not change (re-checked after #1784 merged: the call at rerun.py:139 is the same).

With `staged = worktree.with_name(worktree.name + ".next")` and `stale = worktree.with_name(worktree.name + ".stale")`:

- **D1** When `worktree` exists, add the new worktree at `staged` from the per-spec ref with the same `git worktree add --detach --force`. Run the HEAD check against `target_sha` on the path that was added. When `worktree` does not exist, add straight to `worktree` as today. Read `worktree.exists()` once, before the add.
- **D2** Only after the HEAD check passes on `staged`:
  1. Clear `worktree` (D6).
  2. If `worktree` still exists, `os.rename(worktree, stale)` and run `git worktree prune`. If the rename raises, clear `staged` and return `_failure("old worktree for <branch> could not be removed: <error 200 chars>")`.
  3. `git worktree move <staged> <worktree>`. Non-zero: clear `staged` and return `_failure("git worktree move for <branch> failed: <stderr 200 chars>")`.
- **D3** On a failed add or a failed HEAD check while staging, clear `staged` (D6) and return the warning as today. Do not touch `worktree`. The `except Exception` path clears `staged` too.
- **D4** Before the add, clear `staged` and `stale` (D6). `git worktree prune` stays first.
- **D5** Before the ref is fetched or pinned, read the old tree's HEAD (`rev-parse HEAD` in `worktree`, empty when there is none). In `_failure`, when this call wrote the ref: if that HEAD is known and `worktree` is still a directory, `git update-ref <spec_ref> <old head>`; otherwise `update-ref -d` as today. Keep the "per-spec ref not removed" suffix for a failed delete.
- **D6** `_clear(path)`: `git worktree unlock <path>`, `git worktree remove -f -f <path>`, then `shutil.rmtree(path, ignore_errors=True)` if it still exists. Return codes of the two git commands are ignored. Use it for the old tree, `staged` and `stale`.
- **D7** Hold `fcntl.flock(fh, fcntl.LOCK_EX)` on `worktree.parent / (worktree.name + ".lock")` from before the ref work until the function returns (open the file with `"w"` inside a `with`; closing releases it). Create `worktree.parent` first. Blocking, no timeout. The base-clone check and the sha format check stay outside the lock.
- **D8** `base_clone = base_clone.resolve()` and `worktree = worktree.resolve()` at the top of the function.
- **D9** `apps/backend/agents/verify_artifacts.py`, the `spec_dir.rglob("*.xml")` loop (about line 101): take the list from a new module-level helper `_junit_reports(spec_dir: Path) -> list[Path]` that returns the sorted `*.xml` files whose first path part relative to `spec_dir` is not `.worktree.next` or `.worktree.stale`. Files under `.worktree` stay in: the Go lane writes its jUnit report there (`nix_env.py`, `_GOTEST_STAGE`).
- Keep: the returned `(warning, sha)` contract, the per-spec ref, the HEAD check (#742), the sha pin (#1766), the hermetic `_git` helper, and the `except Exception` that turns any error into a warning.
- Accepted risk from the spec: a failed move after the old tree was removed leaves no `.worktree`. No move-aside, no recovery in `rerun.py`.
- Suggested shape: move the body under the lock into a module-level helper (for example `_replace_spec_worktree`) if the ratchet objects to the function's size.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 When the checkout of the fix commit fails, .worktree still exists on its old commit and a rerun still resolves to it | test (a): after the injected add failure, .worktree is on commit A and _rerun_sut_dir returns it | pre-merge |
| O2 A retry of the same move after a transient failure succeeds and puts .worktree on the fix commit | test (a): the second advance_to_fix returns None and .worktree is on commit B | pre-merge |
| O3 After a move, successful or failed, the spec has one worktree, with no leftover staging directory or extra worktree list entry | tests (a) to (f): no .worktree.next, the expected git worktree list count, residue only at .worktree.stale until the next call | pre-merge |

## Steps

1. Tests first, then the fix.
   - `tests/test_handback_rerun.py`, after `test_advance_to_fix_unknown_sha_preserves_worktree_and_files`, using the file's `_seed_fix_repo` and `_git` helpers. One small helper in the test file builds the fault wrapper for `agents.tools_pkg.tools.task_control.subprocess.run`; it passes every other call to the real function. A second helper returns the number of `worktree ` lines of `git worktree list --porcelain` in `base_clone`.
     - (a) `test_advance_to_fix_failed_add_keeps_worktree_and_retry_works(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None`. For the first command with `"worktree"` and `"add"`, the wrapper runs the real command and then returns `subprocess.CompletedProcess(cmd, 128, "", "fatal: unable to write new index file")`. Source: `/tmp/claude-1000/s/923992629301/scratchpad/hunt/t/test_tf1771_failed_advance.py`. Assert:
       - the first `advance_to_fix(sd, "proj", sha_b, branch, root=tmp_path)` returns a string containing `worktree add`;
       - `sd / ".worktree"` is a directory, its HEAD is `sha_a`, `app.txt` reads `build A\n`;
       - `_rerun_sut_dir(sd, "proj", tmp_path) == sd / ".worktree"`;
       - `source.json` and `status.json` are byte-identical to before the call;
       - `refs/tfactory/specs/<sd.name>` in `base_clone` resolves to `sha_a` (D5);
       - `.worktree.next` and `.worktree.stale` do not exist, and the worktree count is 2;
       - the second call returns `None`, HEAD is `sha_b`, `app.txt` reads `fix B\n`, and the leftover assertions hold again.
     - (b) `test_advance_to_fix_failed_move_leaves_no_staging_tree`: the wrapper returns 128 for the first `worktree move` without running it. Assert the result contains `worktree move`, `.worktree.next` and `.worktree.stale` do not exist, and the worktree count is 1 (the accepted window: `.worktree` is gone).
     - (c) `test_advance_to_fix_partial_delete_parks_residue`: the wrapper returns 128 for `worktree remove` of the `.worktree` path without running it, and `task_control.shutil.rmtree` is patched to skip that same path (real `rmtree` otherwise). Assert `advance_to_fix` returns `None`, `.worktree` HEAD is `sha_b`, `.worktree.stale/app.txt` reads `build A\n`, and the worktree count is 2. Then `monkeypatch.undo()`, call `advance_to_fix` again, and assert `.worktree.stale` is gone.
     - (d) `test_advance_to_fix_clears_locked_staging_and_stale_dirs`: with the test's `_git`, `worktree add --detach <sd/.worktree.next> <sha_a>` and `worktree lock --reason initializing <sd/.worktree.next>` in `base_clone`; create `sd / ".worktree.stale"` with a file. Assert `advance_to_fix` returns `None`, HEAD is `sha_b`, both side paths are gone, and the worktree count is 2.
     - (e) `test_advance_to_fix_waits_for_the_spec_lock`: the test holds `fcntl.flock(LOCK_EX)` on `sd / ".worktree.lock"`, starts `advance_to_fix` in a `threading.Thread`, joins with a 1 second timeout and asserts the thread is alive and `.worktree` HEAD is still `sha_a`. It releases the lock, joins (30 second timeout), and asserts the result is `None` and HEAD is `sha_b`.
     - (f) `test_advance_to_fix_two_concurrent_calls_leave_one_tree`: two threads call `advance_to_fix` with the same arguments. Both return `None`, HEAD is `sha_b`, no side paths, worktree count 2.
   - `tests/test_verify_artifacts_side_paths.py` (new): (g) `_junit_reports(spec_dir)` over a tmp spec dir with `findings/junit.xml`, `.worktree/.tf-gotest/junit.xml`, `.worktree.next/pom.xml` and `.worktree.stale/pom.xml` returns the first two only.
   - Run the tests before the fix and keep the output for the `1 red:` Evidence line. Expected red: (a) on the `.worktree` assertion, (b) on the warning text, (c) and (d) on the side paths, (e) because the call does not wait, (g) on the missing helper. (f) may pass before the fix; it is a regression guard, (e) is the red proof of the lock.
   - `apps/backend/agents/tools_pkg/tools/task_control.py`, `_add_spec_worktree`: apply D1-D8. Update the docstring with a short paragraph on the staged add, the swap and the lock (#1788).
   - `apps/backend/agents/verify_artifacts.py`: apply D9.
   - Verify by:
     ```
     V=/mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin
     env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server $V/python -m pytest -q -p no:cacheprovider tests/test_handback_rerun.py tests/test_verify_artifacts_side_paths.py tests/test_handover_worktree.py tests/test_handback_webhook.py tests/test_liveness_sweep.py tests/test_spec_ingest_workspace.py tests/test_worktree_repair.py tests/test_verify_workspace.py tests/test_nix_junit_artifacts.py
     PATH=$V:$PATH env -u PYTHONPATH $V/python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts
     ```
     All pass; the ratchet says PASSED.

   Deps: none
   Traps:
   - The ratchet must not report new PLR0912/PLR0915 for `_add_spec_worktree`; the function already carries `noqa: PLR0913`. Split the body if needed.
   - New test functions need `-> None` and typed arguments (mypy strict).
   - The tests patch `subprocess.run` and `shutil.rmtree` through the `task_control` module, which are the global modules: `monkeypatch` restores them, and each fake must pass every other call to the real function, including the test's own `_git` helper.
   - `fcntl` is POSIX only; the backend already runs only on Linux. `flock` locks are per open file description, so the test's holder and the function's own `open` conflict even inside one process.
   - The lock file `.worktree.lock` stays in the spec dir. It is not `*.xml` and nothing sweeps it.
   - Use `TMPDIR=/tmp/claude-1000/s/923992629301/scratchpad` if pytest reports no tmp space.

## Post-merge

1. Released with the next TFactory image. Nothing else.

## Tests

The step 1 commands: all pass, ratchet PASSED. Before the fix, test (a) fails with `.worktree` missing.

## Rollback

Revert the merge commit. `.worktree.next`, `.worktree.stale` and `.worktree.lock` left in a spec dir are harmless and can be deleted by hand, followed by `git worktree prune` in the base clone.

## Deviations

- Test (a) fails before the fix on the HEAD assertion (`.worktree` is on commit B), not on a missing `.worktree`: the fault now lets the real add run (review F1), so the old code had already replaced the tree.
- On a first ingest (no `.worktree` directory) the target path gets the same D6 clear before the add. It drops a locked registry entry that a killed `worktree add` left for `.worktree` itself (review F3 names this as the same latent issue).
- D2 uses `Path.rename` instead of `os.rename` (ratchet rule PTH104). Same behaviour.
- The body under the lock is in module-level helpers `_replace_spec_worktree`, `_swap_in_staged` and `_clear_worktree_path` (the plan's suggested shape, needed for the ratchet).

## Evidence

- 1 red: `env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_handback_rerun.py` → 6 failed, 8 passed in 6.64s (before the fix: tests (a) to (f) fail; (a) finds .worktree on commit B after the failed call)
- 1 red: `env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_verify_artifacts_side_paths.py` → ImportError: cannot import name '_junit_reports' from 'agents.verify_artifacts'
- 1: d548df84
- 1: `env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_handback_rerun.py tests/test_verify_artifacts_side_paths.py tests/test_handover_worktree.py tests/test_handback_webhook.py tests/test_liveness_sweep.py tests/test_spec_ingest_workspace.py tests/test_worktree_repair.py tests/test_verify_workspace.py tests/test_nix_junit_artifacts.py` → 204 passed in 135.73s
- 1: `python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts` → ratchet PASSED: no changed file regressed (ruff + mypy); new violations: none.
- 1: `ruff format --check apps/backend apps/web-server scripts tests` → 1323 files already formatted
- O1: tests/test_handback_rerun.py
- O2: tests/test_handback_rerun.py
- O3: tests/test_handback_rerun.py
- O3: tests/test_verify_artifacts_side_paths.py

## Review triage

- claude-plan r1: 6 findings
- claude-plan r1 F1 the mocked add creates nothing, so the leftover check cannot fail; the failed-move and cleanup branches are untested => fixed (plan)
- claude-plan r1 F2 a failed move after the old tree was removed, or a partial delete, leaves no usable .worktree; move-aside variant offered => rejected: move-aside needs submodule/lock fallback and rerun.py crash recovery; window accepted in spec (the partial-delete residue is parked at .worktree.stale, D2)
- claude-plan r1 F3 a kill during worktree add leaves a locked entry that remove --force and prune do not clear => fixed (plan)
- claude-plan r1 F4 no per-spec lock; a second call can delete the first call's staging tree => fixed (plan)
- claude-plan r1 F5 the jUnit rglob would upload XML from a stale .worktree.next => fixed (plan)
- claude-plan r1 F6 the failure deletes the per-spec ref while the kept tree is on the old commit; relative paths resolve against the base clone => fixed (plan)
- claude-diff r1: 4 findings
- claude-diff r1 F1 liveness_sweep gc_terminal_worktrees does not reclaim .worktree.stale and does not take the per-spec lock => deferred: #1793
- claude-diff r1 F2 the blocking lock has no timeout; git calls under it allow 120 s each => rejected: bounded and cannot deadlock; blocking with no timeout is the accepted spec decision
- claude-diff r1 F3 if the rename to .worktree.stale raises after a partial delete, a gutted .worktree remains => rejected: a same-directory rename failing is the accepted residual risk in the spec
- claude-diff r1 F4 the 30 s final join in the concurrency test could time out on a loaded runner => rejected: it fails loudly, never passes silently
