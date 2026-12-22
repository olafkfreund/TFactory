---
status: approved
issue: 1793
spec: spec/2026-12-12-1793-gc-worktree-side-paths.md
tiers:
  1: "heavy — deletes spec worktrees on the shared volume under a lock that a concurrent replacement also takes"
reviewers:
  - claude (plan) # batch rule: the manager session reviews the plan; the step is heavy
  - claude (diff) # manager rule for this batch: Opus reviews the diff; the implementer is Fable
files:
  - intent/2026-12-12-1793-gc-worktree-side-paths.md
  - spec/2026-12-12-1793-gc-worktree-side-paths.md
  - plan/2026-12-12-1793-gc-worktree-side-paths.md
  - apps/backend/agents/liveness_sweep.py
  - apps/backend/agents/tools_pkg/tools/task_control.py # D1: the lock becomes a shared helper
  - tests/test_liveness_sweep.py
dependencies: []
---

# Plan: the worktree sweep reclaims the side paths and respects the per-spec lock

## Decisions carried from the spec

Since #1788 (PR #1792) a spec dir can hold `.worktree`, `.worktree.next` (staging tree), `.worktree.stale` (undeletable residue) and `.worktree.lock`. `_add_spec_worktree` in `apps/backend/agents/tools_pkg/tools/task_control.py` takes a blocking `fcntl.flock` on `<worktree>.lock` inline (about lines 641-642) and clears paths with `_clear_worktree_path(git, path)` (about line 650: `git worktree unlock`, `git worktree remove -f -f`, then `rmtree` if the path still exists). `gc_terminal_worktrees` in `apps/backend/agents/liveness_sweep.py` (about lines 454-492) only deletes `.worktree` of terminal specs with `rmtree`, without the lock.

- **D1** In `task_control.py`, add next to `_clear_worktree_path`:
  ```python
  @contextlib.contextmanager
  def _spec_worktree_lock(worktree: Path, *, blocking: bool = True) -> Iterator[bool]:
  ```
  It opens `worktree.with_name(worktree.name + ".lock")` with `"w"`, calls `fcntl.flock(fh, fcntl.LOCK_EX)` or, when not blocking, `fcntl.LOCK_EX | fcntl.LOCK_NB`, and yields `True`. A `BlockingIOError` from the non-blocking call yields `False`. The `try/except BlockingIOError` wraps only the `flock` call, never the `yield`, and the `with open(...)` block encloses the `yield`, so the file stays open while the caller runs and closing it releases the lock. Make sure `contextlib` and `collections.abc.Iterator` are imported in `task_control.py`. `_add_spec_worktree` replaces its inline `open` and `flock` with `with _spec_worktree_lock(worktree):`. Its behaviour does not change.
- **D2** `gc_terminal_worktrees` builds `paths = [p for p in (spec_dir / ".worktree", spec_dir / ".worktree.next", spec_dir / ".worktree.stale") if p.is_dir()]` and skips the spec when the list is empty. The `status.json` read and the `_GC_TERMINAL_STATUSES` check stay as they are.
- **D3** The removal runs inside `with _spec_worktree_lock(spec_dir / ".worktree", blocking=False) as held:`. When `held` is false, skip the spec. An `OSError` from opening the lock file also skips the spec.
- **D4** For each path, in the order above: if it is `.worktree` and `(path / ".git").is_file()`, call `_delete_spec_ref(path, spec_dir.name)` first, as today. Then call `_clear_worktree_path(git, path)` where `git(*args)` runs `subprocess.run(["git", "-C", str(path), *args], check=False, capture_output=True, text=True, timeout=60, cwd=str(path), env=<the stripped env>)`. Wrap the call in `contextlib.suppress(OSError, subprocess.SubprocessError)`, and after it, if the path still exists, `shutil.rmtree(path, ignore_errors=True)`, so a git timeout cannot keep a tree. Build the stripped environment once per sweep; take the dict comprehension out of `_delete_spec_ref` into a small module-level function used by both.
- **D5** Append `spec_dir` to the result when none of the three paths exists after the removal.
- Import `_clear_worktree_path` and `_spec_worktree_lock` inside `gc_terminal_worktrees` (`# noqa: PLC0415` with the reason "keeps the sweep importable without the tools package loaded at module import").
- Never delete `.worktree.lock`. The terminal statuses do not change. The sweep never raises.
- Update the function's docstring: three paths, the lock, and that the registry entry is now removed with the tree.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 For a terminal spec, the sweep removes .worktree.stale and .worktree.next as well as .worktree, including a spec that has only a side path left | tests (a), (b) and (e) | pre-merge |
| O2 The sweep skips a spec whose .worktree.lock is held and leaves all its paths alone, and a later sweep reclaims it | test (c) | pre-merge |
| O3 A spec that is not terminal keeps .worktree and both side paths | test (d) | pre-merge |

## Steps

1. Tests first, then the change.
   - `tests/test_liveness_sweep.py`, in the `gc_terminal_worktrees` section (after `test_gc_keeps_active_and_worktreeless`, about line 372), using the file's `_spec` and `_spec_with_worktree` helpers. Each new test is typed (`tmp_path: Path`, `-> None`).
     - (a) `test_gc_removes_side_paths_of_a_terminal_spec`: a `triaged` spec with `.worktree`, `.worktree.next` and `.worktree.stale`, each a directory with one file. The sweep returns `[spec_dir]` and none of the three exists. `status.json` exists.
     - (b) `test_gc_removes_a_lone_stale_dir`: a `failed` spec with only `.worktree.stale`. The sweep returns `[spec_dir]` and the directory is gone.
     - (c) `test_gc_skips_a_spec_whose_worktree_lock_is_held`: a `triaged` spec with `.worktree` and `.worktree.stale`. The test opens `spec_dir / ".worktree.lock"` with `"w"` and holds `fcntl.flock(fh, fcntl.LOCK_EX)`. The sweep returns `[]` and both directories exist. After the file is closed, the sweep returns `[spec_dir]` and both are gone. Then a non-blocking `fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)` on a fresh open of `.worktree.lock` succeeds, which proves the sweep released its lock.
     - (d) `test_gc_keeps_side_paths_of_an_active_spec`: a `generating` spec with all three directories. The sweep returns `[]` and all three exist.
     - (e) `test_gc_removes_registered_worktrees_and_their_registry_entries`: real git, following `test_gc_removes_handover_worktree_and_deletes_spec_ref` in the same file (move its base-clone setup into a small helper both tests use). Create `.worktree` with `_add_spec_worktree(..., sha=...)`, then `git worktree add --detach <spec_dir/.worktree.next> <sha>` and `git worktree lock --reason initializing <spec_dir/.worktree.next>` in the base clone. After the sweep: `[spec_dir]` is returned, neither path exists, the per-spec ref is gone, and `git worktree list --porcelain` in the base clone has exactly one `worktree ` line.
   - Run the tests before the change and keep the output for the `1 red:` Evidence line. Expected red: (a) and (b) on the leftover side paths, (c) because the sweep removes `.worktree` while the lock is held, (e) on the leftover `.worktree.next` and the worktree count. (d) passes before the change; it is a regression guard.
   - `apps/backend/agents/tools_pkg/tools/task_control.py`: apply D1.
   - `apps/backend/agents/liveness_sweep.py`: apply D2-D5.
   - Verify by:
     ```
     V=/mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin
     env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server $V/python -m pytest -q -p no:cacheprovider tests/test_liveness_sweep.py tests/test_handback_rerun.py tests/test_spec_ingest_workspace.py tests/test_handover_worktree.py
     PATH=$V:$PATH env -u PYTHONPATH $V/python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts
     $V/ruff format --check apps/backend apps/web-server scripts tests
     ```
     All pass; the ratchet says PASSED; the format check reports no file to reformat.

   Deps: none
   Traps:
   - The branch is cut from `fix/1788-handback-advance-keeps-worktree` (PR #1792). Rebase onto `origin/dev` after #1792 merges and before the PR is opened, so the diff holds only this change. Do not open the PR while #1792 is open.
   - After `git worktree remove` the path is gone, so a later `subprocess.run(..., cwd=str(path))` raises `FileNotFoundError`. `_clear_worktree_path` runs no git after the remove; keep `_delete_spec_ref` before the clear.
   - `flock` locks belong to the open file description: the test's holder and the sweep's own `open` conflict inside one process, which is what test (c) relies on.
   - The ratchet runs only on committed changes and must not report new violations in `liveness_sweep.py` or `task_control.py` (PLR0912 for `gc_terminal_worktrees`: move the per-spec removal into a helper if needed). CI also runs `ruff format --check`.
   - The machine is loaded: the four test files take about two minutes. Run only these.
   - Use `TMPDIR=/tmp/claude-1000/s/923992629301/scratchpad` if pytest reports no tmp space.

## Post-merge

1. Released with the next TFactory image. Nothing else.

## Tests

The step 1 commands: all pass, ratchet PASSED, format clean. Before the change, tests (a), (b), (c) and (e) fail.

## Rollback

Revert the merge commit. Side paths the sweep already removed are not needed by anything.

## Deviations

- The per-spec removal is in a helper `_reclaim_spec_paths` (the plan allowed this for the ratchet), and the stripped git environment is `_hermetic_git_env`.
- The branch was cut from the #1792 branch and rebased onto `dev` after #1792 was squash-merged; the step 1 commit is 9669a0a2 (was fd73163a).
- The red and first green runs used `-k gc` on `tests/test_liveness_sweep.py` (the loaded machine); the full four-file list ran once after the change.

## Evidence

- 1 red: `env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_liveness_sweep.py -k gc` → 4 failed, 4 passed, 23 deselected in 1.15s (before the change: tests (a), (b), (c) and (e) fail; (d) passes)
- 1: 9669a0a2
- 1: `env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_liveness_sweep.py tests/test_handback_rerun.py tests/test_spec_ingest_workspace.py tests/test_handover_worktree.py` → 109 passed in 86.46s (after the rebase onto dev with #1792 merged; ratchet PASSED, format clean)
- 1: `env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_liveness_sweep.py tests/test_handback_rerun.py tests/test_spec_ingest_workspace.py tests/test_handover_worktree.py` → 109 passed in 98.65s
- 1: `python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts` → ratchet PASSED: no changed file regressed (ruff + mypy); new violations: none.
- 1: `ruff format --check apps/backend apps/web-server scripts tests` → 1323 files already formatted
- O1: tests/test_liveness_sweep.py
- O2: tests/test_liveness_sweep.py
- O3: tests/test_liveness_sweep.py

## Review triage

- claude-plan r1: 3 findings
- claude-plan r1 F1 the lock helper must catch BlockingIOError around flock only and hold the file across the yield; test (c) should prove the sweep released its lock => fixed (plan)
- claude-plan r1 F2 contextlib and collections.abc.Iterator imports must exist in task_control.py => fixed (plan)
- claude-plan r1 F3 a triaged spec loses its worktree to the sweep before its handback arrives (pre-existing) => deferred: #1795
- claude-diff r1: 2 findings
- claude-diff r1 F1 hermetic git env built per spec, not per sweep as D4 says => rejected: negligible cost
- claude-diff r1 F2 local _git test helper is a pass-through => rejected: cosmetic, keeps the diff small
