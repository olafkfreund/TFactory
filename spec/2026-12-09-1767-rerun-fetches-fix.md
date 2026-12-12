---
status: approved
issue: 1767
intent: intent/2026-12-09-1767-rerun-fetches-fix.md
---

# Spec: a rerun after an AIFactory fix tests the fix

Depends on #1766, which gives handover specs their own `.worktree` and adds `_add_spec_worktree(..., sha=)`. This task starts once #1766 is merged.

## Design

1. **Payload** (`apps/web-server/server/routes/handback.py`, `AIFactoryCompletePayload`). Add two optional fields:
   - `head_sha: str | None`: 40 hex characters, lower-cased by a validator.
   - `source_branch: str | None`: must pass `_REF_RE`, must not start with `-`, and must not contain `..`.
   An invalid value is a 422 from pydantic. AIFactory already sends both fields.
2. **Advance the spec's worktree.** This is a new function, `advance_to_fix(spec_dir, project_id, head_sha, branch, root)` in `apps/backend/agents/handback/rerun.py`.
   - It needs an existing `.worktree`. Without one it returns the reason `"no per-spec worktree to move"`. It never moves the shared clone.
   - The base clone is `_project_root(project_id, root)`.
   - Record `old = git -C .worktree rev-parse HEAD`.
   - Call `_add_spec_worktree(base_clone, .worktree, branch, spec_dir.name, sha=head_sha)`. It removes the old worktree, puts the spec ref on the fixer's commit and adds the worktree there, verified.
   - On success, rewrite `context/source.json` with `source_sha=head_sha` and `source_branch=branch`, and set `status.json` `fix_shas = {"from": old, "to": head_sha}`.
   - Return `None`, or the failure reason.
   Changing `source_sha` makes the drift guard pin the new commit. The handback's `tested_sha` (#1744) follows from the new HEAD.
3. **Route order.** The existing order is: auth, rate limit, resolve, loop decision (`passed` / `stuck`), `already_running`. After those:
   - If `head_sha` is set, call `advance_to_fix`.
   - On failure, return HTTP 409 with `{"action": "checkout_failed", "reason": ..., "task_id": ...}`. Do this **before** `record_cycle`, so the attempt neither uses up a loop cycle nor changes the status.
   - On success, continue to `record_cycle` and `rerun_pipeline` as today.
   Without `head_sha` the route is unchanged.
4. **No change to** `rerun_pipeline`, `task_rerun` or the manual rerun route (O4).

## Alternatives rejected

- **Always fetch the branch tip on every rerun.** That also changes manual reruns, and the tip can be newer than the fix AIFactory reported.
- **Move the shared clone when there is no `.worktree`.** That brings back the cross-spec race from #742.
- **Run the fetch inside `rerun_pipeline`.** The manual paths call it too, and the HTTP route must return the checkout failure synchronously.

## Risks

- **A callback during a run is refused by `already_running` before anything moves.** Two callbacks at once for one task are already bounded by the per-task rate limiter. The worktree move and the status write are still not atomic against a second concurrent callback. Accepted, with the same exposure as `rerun_pipeline`'s status write today.
- **The fetch needs the clone's credentials.** If it fails, the response is `checkout_failed` with git's stderr cut to 200 characters. That is the same message shape as ingest.
- **An old AIFactory that does not send `head_sha`** keeps today's behaviour.

## Verification

- **O1:** a temporary repo with a spec `.worktree` on commit A and a new commit B on the branch. A `TestClient` callback with `head_sha=B` is checked for three things:
  - `.worktree` HEAD equals B;
  - `source.json` `source_sha` equals B;
  - the planner was scheduled with `.worktree`.
- **O2:** `status.json` `fix_shas == {"from": A, "to": B}`, and `_head_sha(.worktree) == B`.
- **O3:** a `head_sha` that does not exist, no `.worktree`, and a bad branch name. The first two return 409 `checkout_failed`; the bad branch name is rejected with 422. In every case the cycle count and the status are unchanged.
- **O4:** a callback without `head_sha`, and `task_rerun`. Both leave the worktree untouched; the existing tests still pass.
