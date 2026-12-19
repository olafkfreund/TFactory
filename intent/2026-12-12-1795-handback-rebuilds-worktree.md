---
status: approved
issue: 1795
author: olafkfreund
---

# Intent: a handback after a restart rebuilds the spec worktree instead of failing

## Problem

Every boot runs `gc_terminal_worktrees` (`apps/web-server/server/main.py:261`, on by default). `triaged` is in `_GC_TERMINAL_STATUSES` (`apps/backend/agents/liveness_sweep.py:63`), so the first boot after triage removes `<spec>/.worktree` and deletes the per-spec ref.

A triaged spec is exactly the one waiting for AIFactory's fix. When the fix arrives at `/api/handback/aifactory-complete`, `_advance_worktree_for_fix` (`apps/web-server/server/routes/handback.py:168`) calls `advance_to_fix` (`apps/backend/agents/handback/rerun.py:115`), which returns "no per-spec worktree to move" at `:130`. The route answers 409 `checkout_failed` and the fix is never re-tested. Any pod roll while a fix is in flight breaks the automatic re-test.

The comment at `liveness_sweep.py:57-62` says removing a still-needed worktree "would only degrade a later rerun to the shared-clone fallback". For a handback that is no longer true.

Found in the plan review for #1793 by reading the code; not reproduced live.

## Proposed outcome

- **O1.** When a triaged spec has no `.worktree` (removed by the startup GC, or never present), a handback with `head_sha` and `source_branch` rebuilds it on `head_sha` and the re-test proceeds; no 409.
- **O2.** `status.json` `fix_shas.from` is the worktree's previous HEAD when there was one, else the spec's `tested_sha`, else `null`; it is never an empty string.
- **O3.** A handback for a spec that still has its worktree, and every failure path (unknown commit, no git repo, `head_sha` without `source_branch`), behave as today, including the 409.
- **O4.** The comment in `liveness_sweep.py` says what a removed worktree costs now.

## Affected users and systems

TFactory handback intake and the automatic fail → fix → re-test loop. `apps/backend/agents/handback/rerun.py`, one comment in `apps/backend/agents/liveness_sweep.py`.

## Constraints

- Builds on TFactory#1788 (PR #1792, branch `fix/1788-handback-advance-keeps-worktree`), which reworked `_add_spec_worktree`; this branch is cut from it until #1792 is on `dev`.
- `_add_spec_worktree` and the startup GC are not changed. Option (b) of the issue (the sweep skips triaged specs with an open handback cycle) is left out.
- Never touch the shared project clone's checkout.

## Open questions

None. Left out on purpose: the several-replicas race from the issue (another pod's sweep removing the tree between `advance_to_fix` and `rerun_pipeline`) needs option (b) and is not fixed here.
