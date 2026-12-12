---
status: approved
issue: 1788
author: olafkfreund
---

# Intent: a failed move to the fix commit must not delete the spec worktree

## Problem

When a handback webhook carries `head_sha`, `advance_to_fix` (`apps/backend/agents/handback/rerun.py`) moves the spec's own worktree `<spec_dir>/.worktree` to the fix commit through `_add_spec_worktree` (`apps/backend/agents/tools_pkg/tools/task_control.py`).

`_add_spec_worktree` removes the existing worktree first and only then runs `git worktree add`. If the add fails (disk full, an lfs smudge error, a timeout), the old worktree is already gone. After that:

- every webhook retry returns 409 `no per-spec worktree to move`, because `advance_to_fix` refuses a spec without `.worktree`;
- a rerun without `head_sha` falls back to the shared project clone (`_rerun_sut_dir`) and verifies the wrong tree.

One transient git failure makes the spec unrecoverable. The issue has a reproduction with real git.

## Proposed outcome

- **O1.** When the checkout of the fix commit fails, `<spec_dir>/.worktree` still exists on the commit it had before, and a rerun still resolves to it.
- **O2.** A retry of the same move after a transient failure succeeds and puts `.worktree` on the fix commit.
- **O3.** After a move, successful or failed, the spec has one worktree: no leftover staging directory and no extra entry in the base clone's worktree list.

## Affected users and systems

TFactory handback (`POST` handback webhook with `head_sha`) and reruns after a handback. `_add_spec_worktree` is also used by spec ingest and the handover pin; a retry of those over an existing worktree gets the same protection.

## Constraints

- Keep the guarantees of #742 and #1766: the worktree is added from the per-spec ref and its HEAD is verified against the pinned commit.
- Never touch the shared project clone's checkout.
- A first ingest (no worktree yet) must behave as today.
- No deploy, cluster or secret change.

## Open questions

None.
