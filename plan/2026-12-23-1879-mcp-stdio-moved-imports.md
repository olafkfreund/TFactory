---
status: approved
issue: 1879
tiers:
  1: "standard — five proxy calls and one body helper in one router, access rules unchanged, with regression tests"
  2: "light — one changelog line and one removed OpenAPI parameter"
reviewers:
  - agy  # plan review
  - agy  # diff review
files:
  - plan/2026-12-23-1879-mcp-stdio-moved-imports.md
  - apps/web-server/server/mcp_stdio/router.py
  - apps/web-server/server/routes/projects.py
  - tests/test_mcp_stdio_routes.py
  - tests/test_mcp_stdio_authz.py
  - techdocs/specs/tfactory-web-api.openapi.json
  - CHANGELOG.md
dependencies: []
---

# Plan: the stdio MCP proxy calls moved functions where they are (#1879)

## Why

Five routes in `apps/web-server/server/mcp_stdio/router.py` import their
function from `server.routes.tasks` when called. The functions moved (#360), so
each call raises `ImportError` and answers 500. Reproduced on `origin/dev` at
2cd15ff0: logs, diff, approve-plan, create-pr and merge all fail this way.

The logs route has a second fault behind the first: it passes `tail=`, and
`get_task_logs(task_id)` takes no such argument (`TypeError`).

CI did not see it because `tests/test_mcp_stdio_authz.py` put fake
`get_task_logs` and `get_worktree_diff` onto `server.routes.tasks` with
`raising=False`, which creates the missing names.

## Proposed outcome

- **O1.** All five routes reach today's function with today's arguments.
- **O2.** A proxy route whose function moves or changes its arguments fails CI.
- **O3.** No role or scope changes. An audit row for create-pr or merge says
  whether the action succeeded.
- **O4.** A bad body on approve-plan, create-pr or merge runs nothing.
- **O5.** The portal's own log view (`GET /api/projects/{id}/tasks/{spec}/logs`)
  answers again. It calls the same moved `get_task_logs` (`routes/projects.py`,
  line 1500). A scan of `server/` finds no other call to a moved name.

## Design

| Route | Import from | Call |
|---|---|---|
| logs | `routes.tasks_logs.get_task_logs` | `(task_id)`; drop the `tail` query parameter |
| diff | `routes.tasks_worktree.get_worktree_diff` | `(task_id)` |
| approve-plan | `routes.tasks_plan.approve_plan` (`ApprovePlanRequest` stays in `routes.tasks`) | `(task_id, options or ApprovePlanRequest())` |
| create-pr | `routes.tasks_worktree.create_pr_from_task`, `CreatePRFromTaskOptions` | `(task_id, options, request)` |
| merge | `routes.tasks_worktree.merge_worktree`, `WorktreeMergeOptions` | `(task_id, options, request)` |

`request` is what the ingested-task refusal of #1870 reads.

**Access.** Calling a route function directly does not run its dependencies.
None of the five takes a user or a database session. The only dependency on the
direct routes is `require_task_access(role)`, which ends in
`require_project_role`. The proxy runs the same function through
`_authorized_key`, after its scope check:

| Route | Direct route role | Proxy scope and role |
|---|---|---|
| logs, diff | viewer | `mcp:read`, viewer |
| approve-plan | member | `task:write`, member |
| create-pr, merge | admin | `task:merge`, admin |

The routers add no other dependency. Nothing to add, nothing widened.

**Bad body.** `_read_json_body` turns broken JSON into `{}`. Once the imports
work, a broken `{"noCommit": true` would make a real merge commit, a broken
create-pr would drop `baseBranch`, `targetRepo` and `draft`, and a broken
approve-plan would restart the task. A new `_read_options(request, model)`
validates the raw body with the route's own model: empty means defaults, anything
invalid (broken JSON, not an object, wrong type) is 422, as on the direct routes.
The three routes use it. The other proxy routes keep `_read_json_body`: they
worked before and are not changed here.

**Callers.** The stdio client is in this repo
(`apps/backend/agents/tools_pkg/http_client.py`). Its current tools call none of
the five routes, so dropping `tail` breaks no in-repo caller.

**Audit.** The audit call stays after each write. `create_pr_from_task` and
`merge_worktree` report failure as `{"success": false}` instead of raising, so
their rows get `details.success`. The row is kept on failure, because a failed
create-pr may already have pushed. `approve_plan` raises on failure, so it
needs no flag. Reads are not audited.

**Task ids.** As on the direct routes, the five take `project_id:spec_id`. A
bare id passes the access check and is then refused by the function. This is
unchanged and not widened here.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 all five routes reach today's function | the route sweep and `test_logs_diff_and_merge_run_for_real` | pre-merge |
| O2 a moved function fails CI | the route sweep, red on the old router | pre-merge |
| O3 access unchanged, the audit row says how it ended | the role tests and `test_proxy_passes_the_body_and_records_the_outcome` | pre-merge |
| O4 a bad body runs nothing | `test_bad_body_runs_nothing` | pre-merge |
| O5 the portal's log view answers | `test_logs_diff_and_merge_run_for_real` | pre-merge |

The tests below pass. On the old router the sweep, the real-repository, the body
and the bad-body tests fail. The three role tests pass both ways: they guard
access rules that already hold.

## Steps

The full trial diff is what these steps describe; it applied cleanly on
2cd15ff0 and its tests passed.

1. Code and tests.
   - `router.py`: change the five imports and calls as in the table. Remove the
     `tail` parameter of `proxy_get_task_logs`. In `proxy_create_pr` and
     `proxy_merge_worktree` pass
     `details={"success": result.get("success") is not False}` to
     `_audit_mcp_write`. Add `_read_options` and use it in approve-plan,
     create-pr and merge.
   - `tests/test_mcp_stdio_authz.py`, `env`: patch
     `server.routes.tasks_logs.get_task_logs` (signature `(task_id)`) and
     `server.routes.tasks_worktree.get_worktree_diff`, without `raising=False`.
   - New `tests/test_mcp_stdio_routes.py` (reuses `env`, fake key):
     - one test calls every proxy route once, with each delegated function
       replaced by an autospec of the real one. It also fails when a route is
       added or removed without an entry.
     - viewer cannot approve; member cannot create-pr or merge.
     - approve-plan, create-pr and merge pass a non-default body to the function;
       create-pr and merge also pass `request` and audit a returned failure as
       `success: false`.
     - broken JSON, a non-object body and a wrong type answer 422 on the three, and the
       function is not called.
     - real logs, diff and merge on a temporary repository; nothing is pushed.

   Verify: the test command below.
   Deps: none
   Traps: the `env` fixture replaces some functions, so take the real ones at
   import time. Create-pr is only ever called as a fake.
   Skills: none
   - `routes/projects.py` `get_project_task_logs`: import `get_task_logs` from
     `tasks_logs`; the real-repository test calls it too.

2. `CHANGELOG.md`, `## Unreleased` / `### Fixed`: one line with (#1879).
   `techdocs/specs/tfactory-web-api.openapi.json`: remove the `tail` parameter
   of `/api/mcp-stdio/tasks/{task_id}/logs` (hand edit; no script found that
   regenerates it).

   Verify: read the diff.
   Deps: 1
   Skills: none

## Tests

Run with a temporary `HOME`.

```
pytest tests/test_mcp_stdio_routes.py tests/test_mcp_stdio_authz.py \
  tests/test_mcp_stdio_proxy.py tests/test_mcp_stdio_spec_tasks.py \
  tests/test_ingested_task_actions.py tests/test_task_route_rbac.py -q
```

All pass. `ruff check` on `router.py` already reports one I001 on `dev`; leave it.

## Rollback

Revert the commit. No data or state is migrated.

## Deviations

## Evidence

- 1 red: `pytest tests/test_mcp_stdio_routes.py tests/test_mcp_stdio_authz.py` on the old code → 16 failed, 67 passed
- 1: `pytest tests/test_mcp_stdio_routes.py tests/test_mcp_stdio_authz.py` → 83 passed
- 1: the test files that touch the stdio proxy, the task routes and the project routes → 688 passed, 26 skipped
- 1: `scripts/ratchet_lint.py` → PASSED
- 2: CHANGELOG.md
- 2: techdocs/specs/tfactory-web-api.openapi.json
- O1: `pytest tests/test_mcp_stdio_routes.py` → passed
- O2: `pytest tests/test_mcp_stdio_routes.py` → passed, red on the old router
- O3: `pytest tests/test_mcp_stdio_authz.py` and `-k records_the_outcome` → passed
- O4: `pytest tests/test_mcp_stdio_routes.py -k bad_body` → passed
- O5: `pytest tests/test_mcp_stdio_routes.py -k run_for_real` → passed

## Review triage

- agy-plan r1: 3 findings
- agy-plan r1 F1 no test sends a wrong field type => fixed (2a1c0b34ae)
- agy-plan r1 F2 the design table names the old call for approve-plan => fixed (2a1c0b34ae)
- agy-plan r1 F3 the portal's own log route calls the moved function too, and three other proxies still ignore broken JSON => fixed (2a1c0b34ae)
- agy-diff r1: 2 findings
- agy-diff r1 F1 An import in the test is unused => fixed (340cc931bf)
- agy-diff r1 F2 Four write proxies still read broken JSON as empty options, and recover does not pass the request => deferred: #1880
