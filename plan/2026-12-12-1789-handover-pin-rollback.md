---
status: approved
issue: 1789
spec: spec/2026-12-12-1789-handover-pin-rollback.md
tiers:
  1: "standard — local error handling and cleanup in one module, with a new regression check"
reviewers:
  - claude (plan) # manager's plan review (Opus); the step is not light
  - claude (diff) # manager's diff review against this plan
files:
  - apps/backend/agents/tools_pkg/tools/task_control.py
  - tests/test_handover_worktree.py
  - plan/2026-12-12-1789-handover-pin-rollback.md
dependencies: []
---

# Plan: a handover that cannot read `context/source.json` fails cleanly and unwinds

TFactory, branch `fix/1789-handover-pin-rollback` off `dev` (includes #1784). Lines read at `c324578d`. The PR says `Closes #1789`.

TFactory#1788 (branch `fix/1788-handback-advance-keeps-worktree`) also edits `apps/backend/agents/tools_pkg/tools/task_control.py`, inside `_add_spec_worktree` around lines 669-695. This plan does not touch that function. One line does collide: PR #1792 adds `import fcntl` at the spot where this plan adds `import contextlib`. Whichever PR merges second keeps both imports, sorted `contextlib`, `fcntl`, `importlib`. If #1792 is on `dev` when step 1 runs, reuse its `_clear_worktree_path(git, path)` for the worktree half of D2 and record that as a deviation; otherwise `worktree remove --force` stays.

## Decisions carried from the spec

- **D1 Catch the fault.** In `task_create_and_run`, the `try` at `task_control.py:1287-1305` keeps `except SnapshotError as exc: setup_err = str(exc)` and gains, after it:
  ```python
  except (OSError, ValueError, TypeError) as exc:
      setup_err = f"handover setup failed: {type(exc).__name__}: {exc}"
  ```
  This covers the `read_text` / `json.loads` at `:1130`, JSON that parses but is not an object (`TypeError` at `:1131`), the `write_text` at `:1133`, and the same errors from `snapshot_aifactory_spec` itself. No `except Exception`.
- **D2 Unwind helper.** New module-level function placed directly above `_pin_handover_worktree` (`:1105`):
  ```python
  def _unwind_spec_worktree(base_clone: Path, worktree: Path, spec_id: str) -> None:
  ```
  - Returns at once unless `(worktree / ".git").exists()` (only a worktree this attempt added is unwound).
  - Builds the stripped environment: `os.environ` without `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_COMMON_DIR`.
  - Runs `git -C <base_clone> worktree remove --force <worktree>`, then `git -C <base_clone> update-ref -d refs/tfactory/specs/<spec_id>`; each with `check=False`, `capture_output=True`, `timeout=60`, `cwd=str(base_clone)`, inside `contextlib.suppress(OSError, subprocess.SubprocessError)`. It never raises and returns nothing.
  - One-line docstring: `"""Unregister a worktree this handover added and delete its per-spec ref (#1789). Best-effort."""`
- **D3 Rollback.** At `:1307-1310`, before `shutil.rmtree(spec_dir, ignore_errors=True)`:
  `_unwind_spec_worktree(Path(project_entry.get("root_path", ".")).expanduser(), worktree, spec_id)`.
- **Not changed:** `_add_spec_worktree`, `_pin_handover_worktree`, `liveness_sweep`, the message of a `SnapshotError`, and every path where no worktree was added (an older ref a failed pin preserved stays).

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 A missing or corrupt source.json after the pin gives an error result, no exception | new parametrized test in tests/test_handover_worktree.py (isError, text, nothing raised) | pre-merge |
| O2 Spec dir, registered worktree and per-spec ref are gone and a retry succeeds | the same test's unwind and retry asserts | pre-merge |
| O3 Existing unwinds and the successful handover are unchanged | tests/test_handover_worktree.py and tests/test_mcp_task_control.py pass | pre-merge |

## Steps

1. Write the test first, run it red, then apply D1-D3.
   - Add to `tests/test_handover_worktree.py`, after `test_handover_o4_unimportable_snapshotter_fails_and_unwinds` (`:741`), `test_handover_unreadable_source_json_fails_and_unwinds`, decorated `@_requires_sdk`, `@pytest.mark.asyncio` and `@pytest.mark.parametrize("fault", ["corrupt", "missing"])`. Base it on the reproduction `/tmp/claude-1000/s/660918055287/scratchpad/test_hunt_tf_pin_rollback.py` (use the file's own helpers directly; no import from `tests.`):
     - repo with `feature/x` via `_init_repo_with_branches`; `_scaffold_aifactory_spec(aifactory_root, "demo", "spec-x")`; `project_create`;
     - `monkeypatch.setattr(tc, "snapshot_aifactory_spec", faulty)` where `faulty(**kwargs)` calls the real function, then writes `"{"` to `<dest_spec_dir>/context/source.json` (corrupt) or unlinks it (missing), and returns the snapshot;
     - call `task_create_and_run` with `confirm: True`; assert `res.get("isError") is True` and `"handover setup failed" in _tool_text(res)` (the call itself must not raise);
     - assert `not spec_dir.exists()`; `str(spec_dir.resolve())` not in `_git(repo, "worktree", "list", "--porcelain").stdout` (resolved from the start, so a symlinked tmp path cannot make the assert pass vacuously); `_git(repo, "rev-parse", "--verify", "refs/tfactory/specs/spec-x").returncode != 0`; `planner_calls == []`;
     - `monkeypatch.undo()` is not usable here (the fixture also patches); instead restore with `monkeypatch.setattr(tc, "snapshot_aifactory_spec", real_snapshot)`, call again and assert no `isError` and `(spec_dir / ".worktree").is_dir()`.
   - Typed signature: `tmp_path: Path, handover_env: dict, monkeypatch: pytest.MonkeyPatch, fault: str` and `-> None`; type `faulty`'s `**kwargs: Any` and its return.
   → verify by (repo root):
   ```bash
   V=/mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin
   env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server $V/python -m pytest -q -p no:cacheprovider tests/test_handover_worktree.py tests/test_mcp_task_control.py
   PATH=$V:$PATH env -u PYTHONPATH $V/python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts
   ```
   The ratchet must say PASSED.
   Red run: the new test before D1-D3 fails with the escaped `JSONDecodeError` (corrupt) and `FileNotFoundError` (missing).
   Deps: none
   Traps:
   - `contextlib` may not be imported in `task_control.py` (imports at `:42-48`); add it in sorted position if missing.
   - Apply D1 alone first and rerun: the test must then fail on the worktree or ref assert, which proves D2-D3 are needed. If it already passes, stop and report (the unwind would be untested).
   - If the tests are skipped by `_requires_sdk` in this venv, they prove nothing: stop and report rather than record a pass.
   - Known local issue: pre-commit may fail on `test_mcp_remote_session_key` (stale `mcp` in the venv); commits use `--no-verify`.

## Post-merge

None.

## Tests

The two commands under step 1: all tests pass, none of the new ones skipped, the ratchet says PASSED.

## Rollback

Revert the merge commit. No schema, config or data change.

## Deviations

- Step 1 (D1): one clause `except (SnapshotError, OSError, ValueError, TypeError) as exc: setup_err = _setup_error(exc)` instead of two. The new `_setup_error` returns `str(exc)` for a `SnapshotError` (message unchanged) and `handover setup failed: <Type>: <msg>` otherwise. A second clause added a statement to `task_create_and_run` and the ratchet refused it (PLR0915).
- Step 1 (D2, D3): the helper is `_rollback_handover(spec_dir, root_path, spec_id)`, not `_unwind_spec_worktree(base_clone, worktree, spec_id)`. It takes the project's `root_path` string, does the worktree and ref cleanup under the same `.git` guard, and also does the `shutil.rmtree(spec_dir)`; the rollback in `task_create_and_run` is now that one call. Building the path and adding a call inside the async tool raised ASYNC240 and PLR0915.
- Step 1: the two `git` calls carry `# noqa: S603` and `# noqa: S607` with reasons, as `liveness_sweep._delete_spec_ref` does.
- Step 1: TFactory PR #1792 was still open at implementation time, so `worktree remove --force` stays (plan review F2).
- Step 1: `tests/test_mcp_task_control.py` holds one test and it is skipped (quarantined in the file itself); it proves nothing for O3. The O3 evidence is `tests/test_handover_worktree.py`.

## Evidence

- 1: `pytest tests/test_handover_worktree.py tests/test_mcp_task_control.py` → 28 passed, 1 skipped (the quarantined test_mcp_task_control test)
- 1: `scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts` → ratchet PASSED: no changed file regressed (ruff + mypy); new violations: none
- 1: `pytest tests/test_handover_worktree.py -k unreadable_source_json` (before the fix) → 2 failed: escaped JSONDecodeError and FileNotFoundError
- 1: `pytest tests/test_handover_worktree.py -k unreadable_source_json` (with the catch only) → 2 failed: the worktree is still registered (prunable)
- O1: `pytest tests/test_handover_worktree.py -k unreadable_source_json` → 2 passed: isError with 'handover setup failed', nothing raised
- O2: `pytest tests/test_handover_worktree.py -k unreadable_source_json` → 2 passed: no spec dir, no registered worktree, no per-spec ref, retry succeeds
- O3: `pytest tests/test_handover_worktree.py` → 28 passed, the three o4 unwind tests and test_missing_sha_preserves_older_pin included

## Review triage

- claude-diff r1: 2 findings
- claude-diff r1 F1 TypeError in the except tuple also turns a programming error into an error result instead of a traceback => rejected: the message names the type and the workspace unwinds cleanly; accepted trade-off of the plan-review finding
- claude-diff r1 F2 files: omits the intent and spec files that are in the diff => rejected: workflow artifacts, which the artifact gate counts outside files:
- claude-plan r1: 4 findings
- claude-plan r1 F1 'no coordination needed' is wrong: PR #1792 adds import fcntl where this plan adds import contextlib => fixed (plan)
- claude-plan r1 F2 reuse _clear_worktree_path from #1792 for the worktree half if it is on dev at implementation time => fixed (plan)
- claude-plan r1 F3 add TypeError to the except tuple for JSON that parses but is not an object => fixed (plan)
- claude-plan r1 F4 assert on str(spec_dir.resolve()) from the start so the worktree assert cannot pass vacuously => fixed (plan)
