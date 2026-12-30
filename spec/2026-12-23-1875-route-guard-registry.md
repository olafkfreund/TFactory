---
status: approved
issue: 1875
intent: intent/2026-12-23-1875-route-guard-registry.md
---

# Spec: the route authorization test uses a guard registry

## Design

`routes/project_authz.py` gets AIFactory's registry: `project_guard`,
`project_guard_for`, `dependency_guard_params`, `is_project_guard`,
`guarded_by`, `ENDPOINT_GUARDS`. Nothing reads it on a request.

A route passes when a dependency in its tree is registered for one of its own
`project_id`, `projectId`, `task_id` or `spec_id` path parameters, or its
handler is declared with `guarded_by`. A REST route with `project_id`,
`projectId` or `task_id` in its path needs the dependency; the five that cannot
have one are named with a reason.

`require_deployment_admin` is registered for `"*"`: it refuses everyone who is
not a deployment administrator, so as a dependency it passes any route. This
way the test proves that a route whose only guard is `ADMIN_ONLY` keeps it. A
route with a second guard (console attach) still passes without `ADMIN_ONLY`;
`test_typing_into_an_agent_console_is_for_administrators` in
`tests/test_deployment_admin_routes.py` catches that. AIFactory lists
administrator routes instead.

`require_admin_principal` and `require_held_address` are registered for
handlers that call them in the body. `require_held_address` refuses a
non-administrator a model-server address other than the default or stored one.

The test adds `console_router` and the remote MCP router, which `create_app()`
mounts only when enabled. It has two lists: routes without a guard, grouped by
reason, and the five path routes. A stale entry, or an entry whose route is now
guarded, fails.

Other differences from AIFactory:

- No crediting by query or body field name. One route would need it (`POST /api/mcp-stdio/tasks/create-and-run`); it is declared and has a refusal test.
- A declared guard's name must appear in the handler or a same-module helper it uses. `require_acw_access` is only ever a dependency, so it must be in the route's dependant tree instead.

## Alternatives rejected

- Keep the bytecode walker and add prefixes: it cannot say why a route is exempt.
- Add `Depends` guards to body-checked routes: it changes order and replies, so it changes behaviour.
- List the administrator routes with a reason: the test would still pass after someone removed `ADMIN_ONLY`.
- Keep a list of findings in the test (the draft of 2026-12-23): the administrator guards now on `dev` cover those routes, and a public test is no place for such a list.

## Risks

- The name check proves a reference, not that the check runs on every path. A guard called only under a condition still counts; review of a new declaration has to catch that.
- A declaration is checked by name only. The parameters the guard is registered
  for are ignored and a discarded filter result still passes. Project and task
  path routes still need a dependency; `{spec_id}` routes and routes with no
  such parameter do not.
- `_status_access` returns without refusing when an ingest id belongs to no
  project and sets `request.state.ingest_missing`. A new task route that uses it
  must check that flag, as `get_task_status` does; the test cannot see this.
- A route added by another open branch fails this test after the merge until it has a guard or an entry. That is intended.

## Verification

- O1: `test_every_route_is_guarded_or_listed`.
- O2: `test_route_guard_rules`, `test_declared_guards_are_referenced_by_their_handler`.
- O3: `test_every_route_is_guarded_or_listed` (stale and now-guarded asserts).
- O4: the diff to `apps/` adds only imports, registrations, declarations and one comment; the existing authz tests pass.
