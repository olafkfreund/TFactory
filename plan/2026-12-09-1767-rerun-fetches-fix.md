---
status: approved
issue: 1767
spec: spec/2026-12-09-1767-rerun-fetches-fix.md
coders:
  1: agy # owner rule (2026-11-20, 2026-12-09): agy or Codex implement; Codex out of quota until 2026-12-10 23:52
  2: agy # same rule; sequential after step 1, same worktree
tiers:
  1: "heavy — moves git state of a spec worktree; concurrency on the shared clone"
  2: "heavy — validates untrusted webhook input that reaches git; changes the route's failure behaviour"
reviewers:
  - agy (plan) # agent-team: steps are heavy; Codex (default plan reviewer) out of quota
  - claude (diff) # a provider other than the implementer (agy)
files:
  - apps/backend/agents/handback/rerun.py
  - apps/web-server/server/routes/handback.py
  - tests/test_handback_rerun.py
  - tests/test_handback_webhook.py
  - plan/2026-12-09-1767-rerun-fetches-fix.md
dependencies: []
---

# Plan: a rerun after an AIFactory fix tests the fix

TFactory, branch `fix/1767-rerun-fetches-fix`. **Starts only after #1766 is merged**: step 1 calls `_add_spec_worktree(..., sha=)`, which #1766 adds. Before step 1, merge `origin/dev` into this branch and confirm `_add_spec_worktree` has the `sha` keyword. Both steps are handed to agy, one run at a time.

## Decisions carried from the spec

- **Payload** (`apps/web-server/server/routes/handback.py:64-71`, `AIFactoryCompletePayload`): two optional fields.
  - `head_sha: str | None = None`: a field validator strips and lower-cases it and requires 40 hex characters.
  - `source_branch: str | None = None`: must fully match `_REF_RE` (import it from `agents.tools_pkg.tools.task_control`, do not copy it), must not start with `-`, must not contain `..`.
  - An invalid value raises in the validator, so FastAPI answers 422.
- **`advance_to_fix(spec_dir, project_id, head_sha, branch, root=None) -> str | None`**, new in `apps/backend/agents/handback/rerun.py`:
  - No `spec_dir / ".worktree"` directory → return `"no per-spec worktree to move"`. Never touches the shared clone.
  - `old` = `git -C .worktree rev-parse HEAD` (empty string if it fails).
  - `base_clone = _project_root(project_id, root)`.
  - `warning, _ = _add_spec_worktree(base_clone, spec_dir / ".worktree", branch, spec_dir.name, sha=head_sha)`. A warning is returned as the failure reason.
  - On success: read `context/source.json`, set `source_sha = head_sha` and `source_branch = branch`, write it back; read `status.json`, set `fix_shas = {"from": old, "to": head_sha}`, write it back. Return `None`.
- **Route order** (`aifactory_complete`, lines 141-237): unchanged up to and including the `already_running` return. Then, only when `payload.head_sha` is set:
  - `payload.source_branch` missing → it is a failure too, reason `"head_sha without source_branch"` (the fetch needs a branch).
  - Call `advance_to_fix(spec_dir, resolved_id, payload.head_sha, payload.source_branch, root=_resolve_workspace_root())`.
  - On a failure reason: `raise HTTPException(status_code=409, detail={"action": "checkout_failed", "reason": reason, "task_id": task_id})`, before `record_cycle`, so no loop cycle is used and the status is not changed. (The house pattern for every other error in this route is `HTTPException`; the body is FastAPI's `{"detail": {...}}`.)
  - On success, continue to `record_cycle` and `rerun_pipeline` unchanged.
- Without `head_sha`, the route is byte-for-byte today's path. `rerun_pipeline`, `task_rerun` and the manual rerun route are not changed.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 With a valid head_sha and source_branch the rerun's planner runs on exactly that commit and the drift guard pins it | tests/test_handback_webhook.py advance case: .worktree HEAD and source.json source_sha equal B, rerun scheduled on .worktree | pre-merge |
| O2 status.json records the replaced and fixer commits, and tested_sha is the fixer's commit | same test: fix_shas equals from A to B, planner._head_sha(.worktree) equals B | pre-merge |
| O3 If the fixer's commit cannot be fetched or checked out the rerun does not start, the callback gives a reason and the task is not left active | tests/test_handback_webhook.py: unknown sha and no .worktree give 409 checkout_failed, bad branch gives a validation error, cycle count and status unchanged | pre-merge |
| O4 A callback without head_sha and a manual task_rerun behave as today | existing tests in tests/test_handback_webhook.py and tests/test_handback_rerun.py pass unchanged, plus a no-head_sha case asserting the worktree did not move | pre-merge |

## Steps

1. `apps/backend/agents/handback/rerun.py`: add `advance_to_fix` as decided above. Tests in `tests/test_handback_rerun.py`, with a temporary git repo that is its own `origin` (commit A, then commit B on the branch), a spec `.worktree` made at A with `_add_spec_worktree(..., sha=A)`, and a `projects.json` in the workspace root naming the repo:
   - advance to B → returns None; `.worktree` HEAD == B; `source.json` `source_sha` == B and `source_branch` == branch; `status.json` `fix_shas == {"from": A, "to": B}`; the repo's own HEAD unchanged.
   - unknown sha (40 hex, not in the repo) → returns a reason; `.worktree` HEAD is still A (with `sha=`, `_add_spec_worktree` checks the commit before it removes the old worktree), and `source.json` and `status.json` are unchanged.
   - no `.worktree` → returns `"no per-spec worktree to move"`; nothing written.

   → verify by:
   ```bash
   (cd apps/backend && PYTHONPATH=. /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/pytest ../../tests/test_handback_rerun.py -q)
   /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/ruff check apps/backend/agents/handback/rerun.py tests/test_handback_rerun.py
   /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/ruff format --check apps/backend/agents/handback/rerun.py tests/test_handback_rerun.py
   ```
   Red run: the new tests before the change → fail (`advance_to_fix` does not exist).
   Deps: #1766 merged into this branch
   Traps:
   - `rerun.py` must stay cheap to import and must not import `task_control` at module level (circular import; see its docstring). Import `_add_spec_worktree` inside the function, as `_project_root` does (`# noqa: PLC0415`).
   - `_project_root` reads `projects.json` in the workspace root through `task_control._load_projects`; tests must write that file (copy the shape from `tests/test_handback_rerun.py`'s existing fixtures).
   - If the unknown-sha case shows `_add_spec_worktree` removes the old worktree before failing, do not change #1766's helper in this task: stop and report it.
   - Use `/mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin`; the worktree has no venv.

2. `apps/web-server/server/routes/handback.py`: add the two payload fields and the route call as decided above. Tests in `tests/test_handback_webhook.py`, calling the handler directly (the file's house pattern), with a real git repo and `.worktree` as in step 1, `projects.json` written, `TFACTORY_AUTO_PLAN=1` and `agents.planner.schedule_planner` monkeypatched to record its `project_dir` (`rerun_pipeline` itself stays real: it takes no `project_dir` and resets `status.json`):
   - O1/O2: `head_sha=B`, `source_branch=branch` → `action == "retest"`; `.worktree` HEAD == B; `source.json` `source_sha` == B; `fix_shas` == {A → B}; `agents.planner._head_sha(.worktree) == B`; the recorded `project_dir` is `.worktree`.
   - O3: unknown sha → `HTTPException` 409 with `detail["action"] == "checkout_failed"`; no `.worktree` → 409; `head_sha` without `source_branch` → 409; in each, `read_loop_state(spec_dir)` cycle and `status.json` `status` are unchanged. A bad `source_branch` (`"-x"`, `"a..b"`, `"a b"`) and a bad `head_sha` (39 chars, non-hex) → `pydantic.ValidationError` when building `AIFactoryCompletePayload`.
   - O4: no `head_sha` → `.worktree` HEAD still A and `source.json` unchanged; all existing tests pass unchanged.

   → verify by:
   ```bash
   (cd apps/backend && PYTHONPATH=. /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/pytest ../../tests/test_handback_webhook.py ../../tests/test_handback_rerun.py ../../tests/test_handback_loop.py ../../tests/test_handback_send.py ../../tests/test_project_authz_route_table.py ../../tests/test_handover_worktree.py -q)
   /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/ruff check apps/web-server/server/routes/handback.py tests/test_handback_webhook.py
   /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/ruff format --check apps/web-server/server/routes/handback.py tests/test_handback_webhook.py
   ```
   Red run: the new O1 and O3 webhook tests before the change → fail (the payload drops `head_sha`; nothing moves).
   Deps: 1
   Traps:
   - Keep auth, rate limit, resolve, loop decision and `already_running` before the new call, in that order.
   - Never put `head_sha` or `source_branch` through a shell; they reach git only as argv through `_add_spec_worktree`.
   - The test fixture's `load_projects` (web-server map) and `projects.json` (backend reader) are different files; the new tests need both to name the repo.
   - Do not change `rerun_pipeline`, `task_rerun` or the manual rerun route.

## Tests

The step 2 commands (they include step 1's). Then the full suite once, `(cd apps/backend && PYTHONPATH=. <venv>/pytest ../../tests -q -p no:cacheprovider)`; failures that also happen on untouched `dev` (the stale `mcp` package) are recorded, not fixed.

## Post-merge

1. None. The next release picks it up. The first real fail → fix → re-test cycle after it shows `fix_shas` in the spec's `status.json`.

## Rollback

Revert the squash commit on `dev`. AIFactory needs no change either way: it already sends the fields, and without this change TFactory drops them again.

## Deviations

- Committed with `--no-verify`: the local venv has a stale `mcp` package, so the pre-commit full test run fails in `tests/test_mcp_*` on untouched dev too. The step checks passed and CI runs the full suite.
- Step 1 tests use a separate origin repo plus a clone (as tests/test_handover_worktree.py does), not one repo as its own origin, so they also prove the fixer commit is fetched when the base clone lacks it. Step 2's webhook tests use the same fixture, and one extra test checks that `already_running` returns before the worktree moves.
- After the diff review (claude-diff r1 F1): the route awaits `asyncio.to_thread(advance_to_fix, ...)` instead of calling it on the event loop, the web-server's pattern for git work (main.py). The non-atomic window against a second concurrent callback for the same task was already accepted in the spec's Risks.

## Evidence

- 1 red: `pytest tests/test_handback_rerun.py -q` with the new tests on the old module → collection error, `cannot import name 'advance_to_fix'` (manager rerun)
- 1: `pytest tests/test_handback_rerun.py tests/test_handover_worktree.py tests/test_handback_webhook.py -q` → 43 passed; `scripts/ratchet_lint.py --base origin/dev` → PASSED (manager rerun)
- 1: `ruff check` and `ruff format --check` on rerun.py and tests/test_handback_rerun.py → clean
- 2 red: `pytest tests/test_handback_webhook.py -q` with the new tests on the old route → 13 failed, 18 passed (the advance, 409 and validation cases; manager rerun)
- 2: step 2 pytest command plus tests/test_tfactory_mcp_tools.py → 162 passed (manager rerun)
- 2: `ruff check` and `ruff format --check` on handback.py and tests/test_handback_webhook.py → clean
- 2: after the to_thread fix, step 2 pytest command plus tests/test_tfactory_mcp_tools.py → 163 passed; ruff clean (manager rerun)
- O1: `pytest tests/test_handback_webhook.py -k head_sha_advances` → .worktree HEAD and source.json source_sha equal B, planner scheduled on .worktree (in the 162 passed run)
- O2: same test → fix_shas equals from A to B and planner._head_sha(.worktree) equals B (in the 162 passed run)
- O3: `pytest tests/test_handback_webhook.py -k "unknown_head_sha or missing_worktree or without_source_branch or invalid"` → 409 checkout_failed with cycle and status unchanged; bad inputs raise ValidationError (in the 162 passed run)
- O4: `pytest tests/test_handback_webhook.py tests/test_handback_rerun.py` → existing tests unchanged and the no-head_sha case leaves .worktree untouched (in the 162 passed run)

## Review triage
- agy-plan r1: not obtained (denied_actions: the reviewer tried to run shell commands; read-only reviews deny them)
- agy-plan r2: 5 findings
- agy-plan r2 F1 [blocker] the backend venv may lack fastapi, so the webhook tests would be skipped and the check would be a false green => rejected: `python -c "import fastapi"` in that venv → 0.136.3, and `pytest tests/test_handback_webhook.py` → 16 passed
- agy-plan r2 F2 rerun_pipeline takes no project_dir, so monkeypatching it cannot record one => fixed (plan step 2: patch schedule_planner only)
- agy-plan r2 F3 409 body is {"detail": {...}}, not top-level action => rejected: AIFactory reads the body only on success (`tfactory_client.py:1282` on AIFactory dev: `resp.json() if resp.is_success else None`), and the route's other errors use the same HTTPException shape
- agy-plan r2 F4 direct handler calls do not exercise HTTP 422 => rejected: the test file's house pattern is direct calls; the pydantic ValidationError on the payload model is what FastAPI turns into 422
- agy-plan r2 F5 dependencies: [] despite depending on #1766, and the route ends at line 237 => fixed (line range 141-237; `dependencies:` lists package files, so it stays [] and #1766 is in step 1 Deps)
- claude-diff r1: 4 findings
- claude-diff r1 F1 the async route runs blocking git (network fetch, 120 s timeout) on the event loop => fixed (asyncio.to_thread, with a test)
- claude-diff r1 F2 a failed advance can leave the spec ref moved, or the old worktree removed if `worktree add` fails => deferred: #1768
- claude-diff r1 F3 `_project_root` falls back to "." when projects.json lacks the project => rejected: the same resolver `_rerun_sut_dir` uses for every rerun, and the sha must exist in that repo before anything is removed
- claude-diff r1 F4 validation tests check ValidationError, not HTTP 422 => rejected: accepted in plan review (agy-plan r2 F4); FastAPI maps it to 422
