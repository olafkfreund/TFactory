---
status: approved
issue: 1789
intent: intent/2026-12-12-1789-handover-pin-rollback.md
---

# Spec: a handover that cannot read `context/source.json` fails cleanly and unwinds

## Design

All changes are in `apps/backend/agents/tools_pkg/tools/task_control.py`, outside `_add_spec_worktree`.

**Catch the fault.** In `task_create_and_run`, the `try` around `snapshot_aifactory_spec` and `_pin_handover_worktree` (`:1287-1305`) keeps `except SnapshotError as exc: setup_err = str(exc)` and gains a second clause:

```python
except (OSError, ValueError, TypeError) as exc:
    setup_err = f"handover setup failed: {type(exc).__name__}: {exc}"
```

`FileNotFoundError` is an `OSError` and `json.JSONDecodeError` is a `ValueError`, and JSON that parses but is not an object raises `TypeError` on the item assignment at `:1131`, so a missing, corrupt or non-object `source.json`, and a failing `write_text` at `:1133`, now set `setup_err` and reach the existing rollback. The same clause also covers an `OSError`, `ValueError` or `TypeError` from the snapshot call itself, which today escapes the same way.

**Unwind the worktree.** A new module-level helper next to `_pin_handover_worktree`:

```python
def _unwind_spec_worktree(base_clone: Path, worktree: Path, spec_id: str) -> None:
```

It does nothing unless `(worktree / ".git").exists()`, that is, unless this attempt's `git worktree add` succeeded. Otherwise it runs, from the base clone and with the same stripped git environment `_add_spec_worktree` uses (no `GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `GIT_COMMON_DIR`):

1. `git worktree remove --force <worktree>`, which unregisters it;
2. `git update-ref -d refs/tfactory/specs/<spec_id>`.

Both are best-effort: `check=False`, a 60 s timeout, and `OSError` and `subprocess.SubprocessError` suppressed, so cleanup never raises. The rollback at `:1307-1310` calls it before `shutil.rmtree(spec_dir, ignore_errors=True)`, with `base_clone` computed as `_pin_handover_worktree` does (`Path(project_entry.get("root_path", ".")).expanduser()`).

The guard keeps today's behaviour where no worktree was added: a `SnapshotError` before the pin, and a warning from `_add_spec_worktree`, whose own `_failure` already deletes a ref it wrote and deliberately leaves an older pin alone.

## Alternatives rejected

- **Catch inside `_pin_handover_worktree` and return the warning.** It fixes the read but not an `OSError` from the snapshot call, and the rollback would still leave the worktree and ref.
- **`except Exception`.** Hides programming errors; the two families named are the ones an I/O fault raises.
- **Always delete the per-spec ref in the rollback.** A failed pin can preserve an older ref on purpose (`test_missing_sha_preserves_older_pin`); only a worktree this attempt added proves the ref is this attempt's.
- **Reuse `liveness_sweep._delete_spec_ref`.** It deletes the ref only and runs from inside the worktree; the rollback also has to unregister the worktree, and importing a private helper across modules for one `git` call is not worth it.
- **Share one git-environment helper with `_add_spec_worktree`.** It would edit that function while TFactory#1788 is changing it.
- **Rely on the next ingest's `git worktree prune`.** It clears the registry entry eventually but never the ref.

## Risks

- Both this PR and TFactory#1788 edit `task_control.py`. This change touches lines near 1104 and 1304-1310 and adds `import contextlib`; TFactory#1788 (PR #1792) adds `import fcntl` at the same spot, so whichever merges second keeps both imports, sorted `contextlib`, `fcntl`, `importlib`.
- `git worktree remove --force` on a path git no longer knows fails harmlessly; `rmtree` still removes the directory.
- The stripped git environment is a third copy of the same five lines (also in `_add_spec_worktree` and `liveness_sweep._delete_spec_ref`).

## Verification

- O1: new cases in `tests/test_handover_worktree.py`, parametrized over a corrupt and a missing `context/source.json` (the fault is injected by wrapping `snapshot_aifactory_spec`): the call returns `isError` with `handover setup failed` in the text and raises nothing. They fail before the change with the escaped `JSONDecodeError` / `FileNotFoundError`.
- O2: the same cases assert the spec dir is gone, `git worktree list --porcelain` in the base clone has no entry under the resolved spec dir, `git rev-parse --verify refs/tfactory/specs/<spec_id>` fails, the planner was not scheduled, and, with the fault removed, the same `task_create_and_run` call succeeds.
- O3: the whole of `tests/test_handover_worktree.py` and `tests/test_mcp_task_control.py` pass unchanged, including the three existing `o4` unwind tests and `test_missing_sha_preserves_older_pin`.
