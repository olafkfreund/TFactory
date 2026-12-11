---
status: approved
issue: 1767
author: olafkfreund
---

# Intent: a rerun after an AIFactory fix tests the fix

## Problem

When AIFactory's QA Fixer finishes a correction, it calls TFactory's `POST /api/handback/aifactory-complete`. TFactory then reruns the pipeline (`agents/handback/rerun.py`, `rerun_pipeline`) against the spec's existing `.worktree`, or against the shared project clone when that is missing.

Nothing fetches the fixer's commits first, so the rerun tests the code that already failed:
- **Spec-ingest workspaces:** the planner's drift guard (`agents/planner.py`, `_checkout_drift`) pins HEAD to the spec's `source_sha`, the pre-fix commit.
- **Handover path with `TFACTORY_TRIAGER_GIT_WRITE=1`:** the rerun tests TFactory's own write-back commit.

AIFactory already sends what TFactory needs. Its callback body carries `source_branch` and `head_sha`, the fixer's commit (`apps/backend/pfactory/tfactory_client.py` in AIFactory). TFactory's `AIFactoryCompletePayload` declares neither field, so pydantic drops both.

The fail → fix → re-test loop (epic #182) therefore cannot pass on a real fix. A fix that works is reported as failing again, and after enough cycles the task is marked stuck.

This comes from reading the code. It has not been reproduced live.

## Proposed outcome

- **O1.** When the callback carries a valid `head_sha` and `source_branch`, the rerun's planner runs on a checkout of exactly that commit, and the drift guard pins it.
- **O2.** `status.json` records the commit the rerun replaced and the fixer's commit, and the handback's `tested_sha` (#1744) is the fixer's commit.
- **O3.** If the fixer's commit cannot be fetched or checked out, the rerun does not start. The callback answers with a clear reason, and the task is not left in an active state.
- **O4.** A callback without `head_sha` (an older AIFactory) and a manual `task_rerun` behave exactly as they do today.

## Affected users and systems

- TFactory: the web-server handback route, `agents/handback/rerun.py`, the spec workspace and its `.worktree`, and `status.json`.
- AIFactory: no change. It already sends the fields.
- Operators running the fail → fix → re-test loop.

## Constraints

- Fetch only from the project's configured remote, and validate the inputs: `head_sha` is 40 hex characters, and the branch name passes a safe-ref check. Never run a ref straight from the payload through a shell.
- Do not move the shared project clone that other specs use. Only the spec's own worktree moves.
- Keep the existing auth, rate limiting, loop decision and `already_running` guard, in that order.
- Heavy tier: this is git state under concurrency.

## Open questions

1. **The handover path has no per-spec worktree until #1766 lands.** Should this task wait for #1766? Or should it refuse to rerun there, and reply that the fix cannot be checked out, until #1766 lands? Recommendation: do #1766 first, then this task covers both paths.
