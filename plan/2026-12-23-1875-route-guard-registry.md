---
status: approved
issue: 1875
spec: spec/2026-12-23-1875-route-guard-registry.md
tiers:
  1: "heavy — rewrites the security gate for route authorization"
  2: "heavy — decides what counts as a security guard"
  3: "heavy — declarations on security handlers"
  4: "light — one changelog line"
reviewers:
  - codex (plan) # heavy steps
  - codex (diff) # the gate decides what counts as a guard
files:
  - intent/2026-12-23-1875-route-guard-registry.md
  - spec/2026-12-23-1875-route-guard-registry.md
  - plan/2026-12-23-1875-route-guard-registry.md
  - CHANGELOG.md
  - tests/test_project_authz_route_table.py
  - apps/web-server/server/mcp_stdio/auth.py
  - apps/web-server/server/mcp_stdio/router.py
  - apps/web-server/server/pty/access.py
  - apps/web-server/server/rmux/bridge.py
  - apps/web-server/server/routes/coverage.py
  - apps/web-server/server/routes/execution.py
  - apps/web-server/server/routes/files.py
  - apps/web-server/server/routes/gdpr.py
  - apps/web-server/server/routes/git.py
  - apps/web-server/server/routes/github.py
  - apps/web-server/server/routes/github_auth.py
  - apps/web-server/server/routes/mcp_copilot.py
  - apps/web-server/server/routes/project_authz.py
  - apps/web-server/server/routes/projects.py
  - apps/web-server/server/routes/settings_llm_providers.py
  - apps/web-server/server/routes/specs.py
  - apps/web-server/server/routes/tasks.py
  - apps/web-server/server/routes/terminal.py
  - apps/web-server/server/routes/tfactory_tasks.py
  - apps/web-server/server/routes/worktree_tools.py
  - apps/web-server/server/websockets/events.py
  - apps/web-server/server/websockets/logs.py
  - apps/web-server/server/websockets/progress.py
  - apps/web-server/server/websockets/task_access.py
  - apps/web-server/server/websockets/terminal.py
dependencies: []
---

# Plan: the route authorization test uses a guard registry

The test stops guessing from bytecode. Guards register themselves; every route
needs a registered guard, a `guarded_by` declaration or a listed reason. No
run-time change in who may do what. Design and names follow AIFactory#2183.

Approved decisions, carried from the spec:

- The registry lives in `routes/project_authz.py`; nothing reads it on a request.
- A dependency counts when it is registered for one of the route's `project_id`, `projectId`, `task_id` or `spec_id` path parameters, or for `"*"` (only `require_deployment_admin`).
- No crediting by query or body field name. No `Depends` is added to any route.
- A declared guard must be referred to by the handler or a same-module helper; `require_acw_access` must be in the route's dependant tree.
- A declaration is checked by name only: the guard's parameters are ignored and a discarded filter result still passes. Only project and task path routes also need a dependency; `{spec_id}` routes do not. This limit is accepted.
- `require_deployment_admin` as `"*"` proves only that a route whose sole guard is `ADMIN_ONLY` keeps it. Console attach also has `ProjectAccessChecker`; `test_typing_into_an_agent_console_is_for_administrators` covers its `ADMIN_ONLY`.
- `require_acw_scope` and `mcp_copilot._check_auth` are not registered: neither checks a project.
- No list of findings. A route found to lack a check is reported to the owner, not written into the test.

All three code steps were tried on a copy of `dev` at abb09c72: the route test
gave 30 passed. Line numbers below are from that commit; names are the
reference if they moved.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 every route guarded, declared or listed | `test_every_route_is_guarded_or_listed` | pre-merge |
| O2 a guard counts only for what it authorizes (a declaration is checked by name only) | `test_route_guard_rules`, `test_declared_guards_are_referenced_by_their_handler` | pre-merge |
| O3 each unguarded route named with a reason, no stale entry | `test_every_route_is_guarded_or_listed` | pre-merge |
| O4 no access change | `apps/` diff holds only imports, registrations, declarations and one comment; authz tests pass | pre-merge |

## Steps

All server paths are under `apps/web-server/server/`.

1. `tests/test_project_authz_route_table.py:37-236`: remove `_has_guard`, `test_project_route_table`, `test_unguarded_route_fails_route_table` and the imports only they use. Keep the other tests. Add:
   - `_dependency_guard` (dependant tree; matches `required | {"*"}`), `_route_is_guarded`, `_names` (names in the handler and same-module helpers), `_unreferenced_guards`, `_app()` (`create_app()` plus `console_router` from `server.rmux` and `router` from `server.mcp_remote.server`).
   - `test_every_route_is_guarded_or_listed`: fails on an unlisted unguarded route, a stale entry, a listed route that is now guarded, an empty reason, a route listed twice, and a project or task path route without a dependency that is not in the second list.
   - `test_declared_guards_are_referenced_by_their_handler`.
   - `test_route_guard_rules`: a loaded but uncalled guard does not count; a project guard does not pass a `{task_id}` route; `ADMIN_ONLY` does; `guarded_by` rejects an unregistered function; `require_acw_access` declared without being a dependency is reported.
   - `test_uncredited_dependency_route_refuses_caller`: a viewer key on `POST /api/mcp-stdio/tasks/create-and-run?project_id=p1` gets 403 and the handler is not reached.
   - `NON_PROJECT_ROUTES`, built from groups with one reason each (92 routes): public or pre-login (11); OIDC callback (1); mail OAuth callback (2); handback webhook (1); public badge (1); MCP transport (2); caller's own account (20); organization routes (15); fixed reply or pure function of the request (10); deployment-wide read, any signed-in caller (27); `GET /api/settings`, "stored secrets go to administrators only" (1); `POST /api/logs/frontend`, "browser error log: each signed-in user's browser appends its own errors" (1). Read each handler before listing it; one that does not match its reason is reported to the manager, not listed.
   - `PATH_ROUTES_WITHOUT_DEPENDENCY` (5): `POST /api/specs/{project_id}/{spec_id}/pr`, the badge, `GET /api/mcp-stdio/spec-tasks/{project_id}/{spec_id}`, `POST .../rerun` on the same path, `POST /api/mcp-stdio/projects/{project_id}/tasks/archive`.
   → verify by `pytest tests/test_project_authz_route_table.py`: the new tests fail (no registry).
   Deps: none
   Traps: `create_app()` mounts the two routers only when their feature is on.
   Skills: none
2. `routes/project_authz.py` (after `SCOPE_CEILING`, line 54): add `_PROJECT_GUARDS` (`WeakKeyDictionary`), `ENDPOINT_GUARDS`, `project_guard`, `project_guard_for`, `dependency_guard_params`, `is_project_guard`, `guarded_by`, as in AIFactory `dev`. Then register these (`@project_guard`, or `@project_guard_for(...)` with the parameters shown; in `require_acw_access` wrap the closure returned at line 140 with `project_guard(_check, path_params=("project_id", "task_id"))`):
   - `mcp_stdio/auth.py`: `require_acw_access:111`
   - `mcp_stdio/router.py`: `_authorize_key:142`
   - `pty/access.py`: `may_use:49`
   - `routes/execution.py`: `_status_access:173` with `"task_id"`; add the comment "Returns normally when `ingest_missing` is set: a handler using this must check that flag."
   - `routes/project_authz.py`: `require_deployment_admin:130` with `"*"`, `require_admin_principal:137`, `require_project_role:283`, `visible_project_ids:354`, `ProjectAccessChecker:522` with `"project_id", "projectId"`, `TaskAccessChecker:564` with `"task_id"`, `creator_org:594`
   - `routes/settings_llm_providers.py`: `require_held_address:293`
   - `routes/terminal.py`: `_service_only:158`, `_authorize_path:166`, `_owned:181`, `_visible:193`
   - `routes/tfactory_tasks.py`: `_authorize_spec_request:130`
   - `websockets/events.py`: `_load_org_ids:224`
   - `websockets/task_access.py`: `TaskSocketAccess:25`, `AllTaskSocketAccess:83`
   → verify by `pytest tests/test_project_authz_route_table.py -k route_guard_rules`: passes (failed before).
   Deps: 1
   Traps: a class used as a dependency only builds an object, so it authorizes nothing. Register only what refuses a caller or filters by project.
   Skills: none
3. Add `@guarded_by(...)` under the route decorator (name:line). Import the guard at module level where it is not already. `.project_authz` and `server.routes.project_authz` are the same module: where the file already has a module-level `from .project_authz import (...)` block (execution, specs, tasks, tfactory_tasks), add `guarded_by`, `project_guard` / `project_guard_for` and any other new name to that block, not in a second import (ruff F811). `routes/git.py` already imports `require_held_address` from `.settings_llm_providers`; do not import it again. Leave function-local imports as they are (tests patch these names).
   - `mcp_stdio/router.py`: `visible_project_ids` on proxy_list_projects:158, proxy_get_running_tasks:192; `visible_project_ids, require_project_role` on proxy_list_tasks:175; `creator_org` on proxy_add_project:257; `require_acw_access` on proxy_create_and_run_task:316; `_authorize_key` on proxy_ingest_spec:353, proxy_get_spec_task:420, proxy_rerun_spec_task:475, proxy_archive_tasks:507; `_authorize_key, visible_project_ids` on proxy_list_spec_tasks:381
   - `rmux/bridge.py`: `ProjectAccessChecker` on attach:153, detach:218, agent_console_ws:303
   - `routes/coverage.py`: `require_project_role` on get_coverage:195, record_commit_coverage:261
   - `routes/execution.py`: `visible_project_ids` on get_running_tasks:109; `require_project_role` on create_and_run_task:1123
   - `routes/files.py`: `creator_org` on discover_projects:281; `require_project_role` on list_directory_direct:387, read_file_direct:450, serve_project_file:571
   - `routes/gdpr.py`: `require_deployment_admin` on trigger_gdpr_erasure:38
   - `routes/git.py`: `require_project_role` on get_git_branches:97, get_current_git_branch:122, detect_main_branch:146, check_git_status:179, initialize_git:229; `require_held_address` on check_ollama_status:374, list_ollama_models:407, list_ollama_embedding_models:429
   - `routes/github.py`: `visible_project_ids, creator_org` on list_github_user_repos:453; `require_project_role, require_admin_principal` on detect_github_repo:525, add_git_remote:635; `visible_project_ids, require_admin_principal` on get_github_branches:557; `creator_org` on create_github_repo:599; `require_project_role` on get_fork_info:1610
   - `routes/github_auth.py`: `require_project_role` on auto_detect_github:185, persist_github_token:443
   - `routes/mcp_copilot.py`: `require_project_role` on mcp_endpoint:446
   - `routes/projects.py`: `visible_project_ids` on list_projects:502; `creator_org` on scan_for_projects:547, add_project:692
   - `routes/settings_llm_providers.py`: `require_held_address` on list_ollama_models:322, list_openai_compat_models:374
   - `routes/specs.py`: `require_project_role, creator_org` on ingest_spec:510; `require_project_role` on attach_pr:809
   - `routes/tasks.py`: `require_project_role, visible_project_ids` on list_tasks:1200; `require_project_role` on create_task:1285
   - `routes/terminal.py`: `_visible` on list_terminals:205, get_sessions:310; `require_project_role` on create_terminal:224; `_service_only` on cleanup_terminals:320; `_service_only, _authorize_path` on clear_terminal_sessions:341; `_authorize_path` on list_terminal_worktrees:473, create_terminal_worktree:493, remove_terminal_worktree:529; `_owned` on get_terminal:573, close_terminal:580, resize_terminal:592, save_terminal_buffer:606; `may_use` on check_terminal_alive:707
   - `routes/tfactory_tasks.py`: `visible_project_ids` on _list_tasks_route:415; `_authorize_spec_request` on _get_task_route:471, _get_verdicts_route:530, _get_ac_fidelity_json_route:548, _get_ac_fidelity_md_route:566, _get_triage_report_json_route:584, _get_triage_report_md_route:602, _get_previous_verdicts_route:610, _get_previous_triage_report_route:621, _get_test_plan_route:642, _get_pr_comment_body_route:661, _get_catalog_route:863, _get_evidence_artifact_route:1014, _get_screenshot_route:1100, _get_video_route:1118, _merge_accepted_tests_route:1340, _dismiss_run_route:1383, _rerun_route:1391, _list_visual_baselines_route:1540, _get_visual_baseline_route:1581, _accept_visual_baseline_route:1640; `require_project_role` on websocket_logs:766
   - `routes/worktree_tools.py`: `require_project_role` on open_worktree_in_ide:255, open_worktree_in_terminal:306
   - `websockets/events.py`: `_load_org_ids` on events_websocket:254
   - `websockets/logs.py`: `TaskSocketAccess` on task_logs_websocket:18; `AllTaskSocketAccess` on all_logs_websocket:85
   - `websockets/progress.py`: `TaskSocketAccess` on task_progress_websocket:18; `AllTaskSocketAccess` on all_progress_websocket:99
   - `websockets/terminal.py`: `may_use` on terminal_websocket:52
   → verify by `pytest tests/test_project_authz_route_table.py`: 30 passed (`test_every_route_is_guarded_or_listed` failed before).
   Deps: 2
   Traps: declare only what the handler or its helper calls. `ruff check` must show no F811 (a name imported twice).
   Skills: none
4. `CHANGELOG.md` line 3, under the first `## Unreleased`: add `### Security` with one line, "The route authorization test now needs a registered guard or a listed reason for every route. Who may do what does not change. (#1875)" → verify by `grep -c "(#1875)" CHANGELOG.md` gives 1 (0 before).
   Deps: 3
   Traps: older `## Unreleased` headings exist further down; use the first.
   Skills: none

## Tests

- `pytest tests/test_project_authz_route_table.py` → 30 passed.
- `pytest tests/test_mcp_stdio_authz.py tests/test_mcp_stdio_spec_tasks.py tests/test_mcp_stdio_routes.py tests/test_terminal_ownership.py tests/test_deployment_admin_routes.py tests/test_ws_org_routing.py tests/test_ws_task_access.py tests/test_specs_attach_pr.py tests/test_ingested_task_actions.py` → all pass.
- `ruff check` and `ruff format --check` on the changed files: no new findings (two `UP041` in `github_auth.py` were there before).

## Rollback

Revert the commit. Nothing is stored and no behaviour depends on the registry.

## Deviations

- Step 1: `NON_PROJECT_ROUTES` holds 91 routes, not 92. Two handlers did not match their planned reason; the manager decided both:
  - `POST /api/auth/register` is for administrators, not "public or pre-login". Its dependency `_admin_only` only calls `require_deployment_admin`, so `project_authz.py` registers it for `"*"` too. The route now counts as guarded and is not listed.
  - `POST /api/logs/frontend` is listed as "browser error log: accepted without a session", which is what `PUBLIC_PATHS` says.
- Step 1 (codex-diff r1): the walk also takes `HEAD` and `OPTIONS` handlers; a mount or plain route must be named in `OTHER_ROUTES`; the refresh routes and `/metrics` have their own true reasons; both lists need a non-empty reason; `_depends_on` takes only a registered closure from the factory's own module.
- Step 2 (codex-diff r1 F3): `dependency_guard_params` credits the exact registered class, not a subclass. Unlike AIFactory's version, which this plan otherwise follows.
- Step 3: `tests/test_ingested_task_actions.py` (not in `files:`) imports `tfactory_tasks` at the top. It replaced `visible_project_ids` with a fake before that module was first loaded, so `guarded_by` refused the fake when the file ran alone. Only tests replace guards.
- Step 2: the comment on `_status_access` stands above the decorator, on two lines.
- `mcp_stdio/router.py` and `routes/tfactory_tasks.py` each keep one `I001` that `dev` already has under ruff 0.15.17. The unrelated imports were left alone.

## Evidence

- 1 red: `pytest tests/test_project_authz_route_table.py` (new test file, old code) → 3 failed, 27 passed: no attribute `ENDPOINT_GUARDS` / `guarded_by`
- 1: all listed handlers were read against their reason → 90 match, 2 do not (see Deviations)
- 2: `pytest tests/test_project_authz_route_table.py -k route_guard_rules` → 1 passed (failed in "1 red")
- 3 red: `pytest tests/test_project_authz_route_table.py` (registry in place, every `@guarded_by` removed in a scratch copy) → 1 failed, 29 passed: `test_every_route_is_guarded_or_listed`, unguarded routes
- 3: `pytest tests/test_project_authz_route_table.py` → 1 failed, 29 passed: only the two reported routes. With both listed as planned: 30 passed
- 3: declarations compared with the step 3 list by script → 91 of 91 match, none extra
- 4 red: `grep -c "(#1875)" CHANGELOG.md` → 0
- 4: `grep -c "(#1875)" CHANGELOG.md` → 1
- after the manager's decision and codex-diff r1, red: `pytest tests/test_project_authz_route_table.py` (tests changed, `project_authz.py` not) → 2 failed, 28 passed: a subclass that checks nothing was credited; `/openapi.json` and the frontend mount were not looked at
- O1, O3: `pytest tests/test_project_authz_route_table.py` → 30 passed, `test_every_route_is_guarded_or_listed` included
- O2: `test_route_guard_rules`, `test_declared_guards_are_referenced_by_their_handler` → passed
- O4: `pytest` on the nine authz test files under Tests → 579 passed; the `apps/` diff holds only imports, registrations, declarations, the registry and comments
- lint: `ruff check` on the changed files → 2 `UP041`, 2 `I001`, all four also on the base commit; `ruff format --check` → 26 files already formatted

## Review triage

- codex-plan r1: 8 findings
- codex-plan r1 F1 step 3 import instruction breaks the no-F811 rule => fixed (`ruff check <changed files>` on a scratch copy with the merged imports → only the two old UP041; 657 tests passed)
- codex-plan r1 F2 `"*"` does not prove every `ADMIN_ONLY` guard stays => fixed (spec/2026-12-23-1875-route-guard-registry.md)
- codex-plan r1 F3 O2 and Risks understate the limit of declarations => fixed (spec/2026-12-23-1875-route-guard-registry.md)
- codex-plan r1 F4 `_status_access` passes a route that ignores `ingest_missing` => fixed (plan/2026-12-23-1875-route-guard-registry.md)
- codex-plan r1 F5 `_load_org_ids` credit would hide lost delivery filtering => rejected: tests/test_ws_org_routing.py fails when the delivery check is removed
- codex-plan r1 F6 socket classes credited by constructor name => rejected: tests/test_ws_all_task_access.py fails when filtering is removed
- codex-plan r1 F7 `require_held_address` could let a future `{spec_id}` route pass => fixed (spec/2026-12-23-1875-route-guard-registry.md)
- codex-plan r1 F8 create-and-run refusal could come from token scope => rejected: the test key has `task:write` and a viewer membership, so the 403 is from the project role
- codex-diff r1: 7 findings
- codex-diff r1 F1 a HEAD-only or OPTIONS-only handler is never looked at => fixed (this change)
- codex-diff r1 F2 a mount or plain Starlette route is skipped silently => fixed (this change)
- codex-diff r1 F3 a subclass that overrides the check still counts as a guard => fixed (this change)
- codex-diff r1 F4 a closure with the name of `require_acw_access` counts without registration => fixed (this change)
- codex-diff r1 F5 the refresh routes are not "served without a session" => fixed (this change)
- codex-diff r1 F6 `/metrics` can need a bearer => fixed (this change)
- codex-diff r1 F7 an empty reason in the second list passes => fixed (this change)
