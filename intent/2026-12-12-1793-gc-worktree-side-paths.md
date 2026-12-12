---
status: approved
issue: 1793
author: olafkfreund
---

# Intent: the worktree sweep reclaims the side paths and respects the per-spec lock

## Problem

`gc_terminal_worktrees` (`apps/backend/agents/liveness_sweep.py`) frees the disk of terminal specs by deleting `<spec_dir>/.worktree`. Since #1788 a spec can also hold two side paths:

- `.worktree.stale`: the residue of an old tree that could not be fully deleted during a replacement;
- `.worktree.next`: a staging tree left by a process that was killed during a replacement.

`_add_spec_worktree` clears them on the spec's next replacement. A spec that goes terminal never gets one, so they stay on the workspaces volume for good.

The sweep also deletes without the per-spec lock `.worktree.lock` that #1788 put around a replacement. `triaged` is a terminal status, and a handback moves the worktree of a triaged spec, so the sweep can delete a tree while a replacement is building or swapping it. That race is older than #1788.

## Proposed outcome

- **O1.** For a terminal spec, the sweep removes `.worktree.stale` and `.worktree.next` as well as `.worktree`, including a spec that has only a side path left.
- **O2.** The sweep skips a spec whose `.worktree.lock` is held and leaves all its paths alone; a later sweep reclaims it.
- **O3.** A spec that is not terminal keeps `.worktree` and both side paths.

## Affected users and systems

The TFactory web-server's periodic sweep (`apps/web-server/server/main.py`) and the workspaces volume. Handback replacements on triaged specs.

## Constraints

- Depends on PR #1792 (#1788), which adds the lock and the side paths. This work is cut from that branch and goes onto `dev` after it merges.
- Reuse the lock and `_clear_worktree_path` from #1788. No second copy of either.
- The sweep stays best-effort: it never raises and never touches the base clone's objects.
- The set of terminal statuses does not change.
- No deploy, cluster or secret change.

## Open questions

None.
