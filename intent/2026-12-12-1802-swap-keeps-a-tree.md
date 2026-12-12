---
status: approved
issue: 1802
author: olafkfreund
---

# Intent: replacing a spec worktree must not lose both trees when git cannot remove the old one

## Problem

Since #1792, `_add_spec_worktree` (`apps/backend/agents/tools_pkg/tools/task_control.py`) builds the new worktree at `<spec_dir>/.worktree.next`, verifies it, removes the old `<spec_dir>/.worktree` and then runs `git worktree move` to put the new tree in its place.

Removing the old tree is best effort: `git worktree remove -f -f`, then `rmtree` of the directory. When git refuses the removal but `rmtree` deletes the directory, git still lists a worktree at `.worktree`. `git worktree move` then refuses the path:

```
git worktree move for main failed: fatal: '.../.worktree' is a missing but already registered worktree
```

The failure path clears the new tree and drops the per-spec ref. The spec is left with no worktree at all:

- every handback retry returns 409 `no per-spec worktree to move`;
- a rerun without `head_sha` falls back to the shared project clone and verifies the wrong tree.

Before #1792 the same case worked, because `git worktree add --force` takes over a listed path whose directory is gone. Reproduced on dev 42c8a106 with an old worktree whose `.git` file was overwritten; the same test passes on 42c8a106^.

## Proposed outcome

- **O1.** When git cannot remove the old worktree but its directory can be deleted, the replacement succeeds: `<spec_dir>/.worktree` is on the requested commit.
- **O2.** After that replacement the spec has one worktree: no `.worktree.next` or `.worktree.stale`, and no extra entry in the base clone's worktree list.

## Affected users and systems

TFactory handback (webhook with `head_sha`), spec ingest retries and the handover pin: every caller of `_add_spec_worktree` over an existing worktree.

## Constraints

- Keep the guarantees of #742, #1766 and #1788: the new tree is added from the per-spec ref, verified against the pinned commit, and built before the old one is touched.
- Keep the per-spec lock of #1788. PR #1796 (open) changes the lock helper in the same file; this change stays out of it.
- No deploy, cluster or secret change.

## Open questions

None.
