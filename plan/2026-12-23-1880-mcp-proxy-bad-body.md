---
status: approved
issue: 1880
tiers:
  1: "standard — four proxy calls in one router switch to an existing body helper, access rules unchanged, with regression tests"
  2: "light — one changelog line"
reviewers:
  - agy  # plan review: a proxy body and task id change is checked before code
  - agy  # diff review: a provider other than the implementer
files:
  - plan/2026-12-23-1880-mcp-proxy-bad-body.md
  - apps/web-server/server/mcp_stdio/router.py
  - tests/test_mcp_stdio_routes.py
  - tests/test_mcp_stdio_authz.py
  - CHANGELOG.md
dependencies: []
---

# Plan: a bad body runs nothing on the four stdio MCP write proxies (#1880)

## Why

In `apps/web-server/server/mcp_stdio/router.py`, `proxy_add_project`,
`proxy_create_and_run_task`, `proxy_start_task` and `proxy_recover_task` read
their body with `_read_json_body`. It turns broken JSON into `{}`, so the call
runs with default options. A body that is valid JSON but not an object, or a
wrong field type, answers 500.

`proxy_recover_task` does not pass the request to `recover_task`. So a bare id
of an ingested task is not resolved and recover answers 400.

Both reproduced on the current `origin/dev`: 15 new tests fail there.

## Proposed outcome

- **O1.** A body that is not a valid JSON object with valid fields answers 422
  on all four routes. Nothing runs and no audit row is written.
- **O2.** An empty body keeps today's defaults on create-and-run, start and recover.
- **O3.** Recover through the proxy resolves a bare id of an ingested task.

## Design

Use `_read_options` (added by #1879) and delete `_read_json_body`, which then
has no caller.

| Route | Model | Empty body |
|---|---|---|
| add project | `ProjectCreate` | 422, "A project body is required" (today 500) |
| create-and-run | `StartTaskRequest` | `StartTaskRequest()` |
| start | `StartTaskRequest` | `StartTaskRequest()` |
| recover | `RecoverTaskRequest` | `RecoverTaskRequest()` |

Recover also passes `request` as `raw_request`. The access dependency already
stores the authorized `project:spec` of a bare id on `request.state.task_ref`,
and `recover_task` reads it. A planner task with a bare id still gets 400.

Decided by the manager on the owner's pre-approval of 2026-12-23:

- Broken JSON or a non-object body gives 422 on all four proxies.
- An empty body keeps the defaults. The direct start and create-and-run routes
  require a body, but the proxy accepts none today, so it stays accepted.

No caller in this repository posts to these four routes: the stdio MCP tools
only GET and post `/api/specs/ingest`. The `factory` CLI in the Factory
repository posts to two of them: `{gitUrl, name?, branch?}` to add project and
`{"autoRestart": true}` to recover (with a `project:spec` id). Both are valid and
behave as before. Other callers that send a valid object, or no body where
empty is accepted, see no change.

The OpenAPI file does not change: it declares no body for these routes and no
signature changes. No guide describes their body handling; the changelog does.

## Steps

1. Code and tests.
   - `router.py`: in the four routes replace `_read_json_body` with
     `_read_options` as in the table. In recover pass `request`. Delete
     `_read_json_body` and `import json`.
   - `tests/test_mcp_stdio_routes.py`: for the four routes, broken JSON, `[]`
     `null` and a wrong field type answer 422, the delegated function is not called
     and nothing is audited. On create-and-run, start and recover an empty body
     passes the default model and a non-default body passes its values. Add
     project with an empty body or `{}` answers 422.
   - `tests/test_mcp_stdio_authz.py`: a member recovers an ingested task by its
     bare id through the proxy; its status becomes `pending`.

   Verify: the test command below.
   Deps: none
   Skills: none

2. `CHANGELOG.md`, `## Unreleased` / `### Fixed`: one line with (#1880).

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

All pass. `ruff format --check` passes on the three Python files.
`ruff check` on `router.py` already reports one I001 on `dev`; leave it.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 bad body runs nothing | `pytest tests/test_mcp_stdio_routes.py -k "bad_proxy_body or without_a_source"` | pre-merge |
| O2 empty body keeps defaults, a sent body is used | `pytest tests/test_mcp_stdio_routes.py -k proxy_body_reaches` | pre-merge |
| O3 bare id recovers | `pytest tests/test_mcp_stdio_authz.py -k bare_id_of_an_ingested` | pre-merge |

## Rollback

Revert the commit. No data or state is migrated.

## Deviations

## Evidence

- 1 red: `pytest tests/test_mcp_stdio_routes.py tests/test_mcp_stdio_authz.py` on dev without this change → 19 failed, 89 passed
- 1: the six test files under Tests → 171 passed
- 1: `scripts/ratchet_lint.py` → PASSED
- 2: CHANGELOG.md
- O1: `pytest tests/test_mcp_stdio_routes.py -k "bad_proxy_body or without_a_source"` → all passed
- O2: `pytest tests/test_mcp_stdio_routes.py -k proxy_body_reaches` → all passed
- O3: `pytest tests/test_mcp_stdio_authz.py -k bare_id_of_an_ingested` → passed

## Review triage
- agy-plan r1: 0 findings
- agy-diff r1: 0 findings
