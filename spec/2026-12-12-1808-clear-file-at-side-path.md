---
status: approved
issue: 1808
intent: intent/2026-12-12-1808-clear-file-at-side-path.md
---

# Spec: a file or symlink at a worktree side path does not block handbacks

## Design

`_clear_worktree_path` (`apps/backend/agents/tools_pkg/tools/task_control.py`, about line 651) ends with:

```python
if path.exists():
    shutil.rmtree(path, ignore_errors=True)
```

Replace it with:

```python
if path.is_symlink() or path.is_file():
    path.unlink(missing_ok=True)  # rmtree skips files and links (#1808)
elif path.exists():
    shutil.rmtree(path, ignore_errors=True)
```

wrapped so that an `OSError` from the unlink is swallowed, as `ignore_errors=True` does for the tree (`contextlib.suppress(OSError)`).

`is_symlink()` is tested first: `exists()` follows links and is false for a dangling one, and `rmtree` refuses a link anyway. `unlink` removes the link itself, never its target. The two git calls before it are unchanged.

The helper has three callers, all in the same file: the leftover clear before the add (`.worktree.next` and `.worktree.stale`), the staged path after a failed add, and the live `.worktree` before the swap. The last one now also removes a symlink at `.worktree` where today it stays; the swap then fails either way or moves the staged tree in, which is the wanted result.

## Alternatives rejected

- Failing the handback with a clear reason when a file is found: still needs someone to delete the file by hand.
- Removing only regular files: a dangling symlink blocks the add the same way.

## Risks

- A link at a side path that someone placed on purpose is removed. The paths are TFactory's own scratch names inside the spec directory; nothing else is expected there.

## Verification

In `tests/test_handback_rerun.py`:

- O1: a new parametrized test puts a regular file at `.worktree.next`, a regular file at `.worktree.stale`, and a dangling symlink at `.worktree.next`, runs `advance_to_fix`, and asserts it returns None, `.worktree` is at the fix commit, no side path is left and the base clone has two worktrees. The `.worktree.next` cases fail before the change.
- O2: the existing `test_advance_to_fix_clears_locked_staging_and_stale_dirs` and the other tests in the file pass unchanged.
