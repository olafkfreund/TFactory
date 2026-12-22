---
status: approved
issue: 1804
intent: intent/2026-12-12-1804-gutted-worktree.md
---

# Spec: a failed park of a partly deleted worktree must not leave a gutted `.worktree`

## Design

One change, in `_swap_in_staged` (`apps/backend/agents/tools_pkg/tools/task_control.py:664-683`), in the branch that handles a partial delete:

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

and the branch in `_swap_in_staged` calls it:

```python
try:
    _park_residue(worktree)
except OSError as exc:
    return f"old worktree for {branch} could not be removed: {str(exc)[:200]}"
```

The `is_symlink` / `is_dir` guard keeps the residue inside the spec dir: a `.worktree.stale` that is a symlink is never followed (plan review r1 F2).

`rename` onto a non-empty directory fails, which is the realistic cause (the intent's two partial deletes in a row). `tempfile.mkdtemp` makes a new empty directory inside `.worktree.stale`, and `rename` onto an empty directory is allowed, so the gutted directory moves there. `.worktree` is then free, the existing `git worktree prune` drops the old registry entry, and `git worktree move` puts the staged tree in place: the advance succeeds on the fix commit.

All residue stays under the one name `.worktree.stale`. The next call's leftover loop (`:754-757`) tries to delete it again, and the artifact sweep and the GC keep treating it as one side path.

If parking fails, the function returns the same warning as today and `_failure` runs as today. That covers: `.worktree.stale` is a file or a symlink; `.worktree.stale` or the spec dir is not writable (EACCES); the path is a mount point (EBUSY); `.worktree.stale` is missing when `mkdtemp` runs (`FileNotFoundError`). All are `OSError` and are caught, so behaviour there is unchanged. Those cases are not fixed; see Risks.

## Why this and not the two ideas in the issue

Measured against TFactory#1788's outcomes:

- **Remove the gutted directory, so the next advance rebuilds it (#1795).** Not possible in general: the directory is gutted because `git worktree remove` and `rmtree` have just failed to remove it. It would also give up #1788 O2 for this call (the retry is what succeeds, not the call).
- **Leave `.worktree.next` in place and report it.** That breaks #1788 O3 (a leftover staging directory and an extra registry entry), nothing resolves to `.worktree.next`, and the next call clears it and stages again, so the gutted `.worktree` stays and a rerun still tests it.
- **Parking inside `.worktree.stale`** keeps all three: the call ends with a usable `.worktree` (stronger than O1, which only asks for the old tree), no retry is needed (O2), and there is one worktree with no staging directory (O3).

## Alternatives rejected

- **Park first, delete later** (`git worktree move` the intact old tree aside, move the new one in, then delete the old). It never guts a tree, but it rewrites the swap, needs a move-back path for a failed second move, and `git worktree move` refuses a tree with a damaged `.git` (the #1802 trigger). Too large while #1805 and #1796 edit the same lines.
- **A numbered side path (`.worktree.stale.1`).** The artifact sweep and the GC know two names only; a third would leak.
- **Make `rmtree` fix permissions and retry.** It removes one cause of partial deletes but not files the server does not own, and it changes `_clear_worktree_path` for every caller.

## Risks

- `.worktree.stale` can accumulate one `residue-*` directory per failed delete until something can remove it. It is bounded by the number of handbacks of one spec, and it is the same residue that would otherwise sit in `.worktree`.
- The last-resort cases listed under Design still leave a gutted `.worktree`, as today.
- Overlap: PR #1805 moves the `git worktree prune` line two lines below this hunk, and PR #1796 edits the same file. Whichever merges second rebases; the hunks touch adjacent lines.
- New `import tempfile` in the import block that TFactory#1789 and #1788 also extended (`contextlib`, `fcntl`); it sorts after `subprocess`, away from those lines.

## Verification

- O1: new test in `tests/test_handback_rerun.py`, built like `test_advance_to_fix_partial_delete_parks_residue` (`:352`): seed `.worktree.stale` with a file, make `git worktree remove` of `.worktree` fail and `rmtree` skip both `.worktree` and `.worktree.stale`; `advance_to_fix` returns `None` and `.worktree` HEAD is the fix commit. Before the change it returns "old worktree for … could not be removed" and `.worktree` still holds build A.
- O2: the same test asserts no `.worktree.next`, `_worktree_count(base_clone) == 2`, the seeded file still under `.worktree.stale`, and the old tree's `app.txt` ("build A") under `.worktree.stale/residue-*/`; then, with the faults removed, a second advance leaves no `.worktree.stale`.
- O3: the rest of `tests/test_handback_rerun.py`, `tests/test_handover_worktree.py` and `tests/test_verify_artifacts_side_paths.py` pass unchanged.
