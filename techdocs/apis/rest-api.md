# Web REST API

The FastAPI backend (`apps/web-server/`) is the management surface for the portal
and any HTTP integration.

- **Title:** `TFactory Web API`
- **Description:** *Web API for TFactory — self-hosted AI task management + agent orchestration*
- **Version:** `0.5.0` (read from `apps/backend/__init__.py`)
- **Auth:** Bearer **JWT** (`BearerAuth` security scheme applied to all endpoints)
- **Interactive docs:** Swagger UI at `/docs`, ReDoc at `/redoc` — enabled only when
  `APP_DEBUG=true`
- **OpenAPI:** generated dynamically (`custom_openapi()` in `server/main.py`);
  ~**300 paths**. The committed snapshot is
  [`techdocs/specs/tfactory-web-api.openapi.json`](https://github.com/olafkfreund/TFactory/blob/main/techdocs/specs/tfactory-web-api.openapi.json)
  and is rendered by Backstage on the `tfactory-web-api` API entity.

!!! note "Regenerating the spec"
    The committed OpenAPI snapshot is produced from the running app:
    ```bash
    cd apps/web-server
    .venv/bin/python -c "import json; from server.main import app; \
      json.dump(app.openapi(), open('../../techdocs/specs/tfactory-web-api.openapi.json','w'), indent=2)"
    ```
    Re-run after adding or changing routes so Backstage stays in sync.

## Route groups (by router prefix)

| Prefix | Router | Purpose |
|--------|--------|---------|
| `/api/auth` | `auth_routes.py` | register / login / refresh / logout / me (JWT) |
| `/api/auth/oidc` | `oidc_routes.py` | OIDC login + callback (`APP_OIDC_ENABLED`) |
| `/api/orgs` | `organizations.py`, `audit.py` | organizations, members, audit log + export |
| `/api/keys` | `api_keys.py` | scoped API-key management |
| `/api/git-credentials` | `git_credentials.py` | encrypted Git credentials |
| `/api/test-credentials` | `test_target_credentials.py` | test-target login credentials (#107) |
| `/api/provider-runtimes` | `provider_runtimes.py` | LLM provider runtime config |
| `/api/llm` | `llm_endpoints.py` | models, providers, connection test |
| `/api/cloud` | `cloud.py` | cloud posture assessments (run / list / get) (#133) |
| `/api/visual-inspections` | `visual_inspection.py` | visual-regression baselines (#109) |
| `/api/projects` | `projects.py`, `auto_fix.py`, `mcp.py` | projects, init, worktrees, tasks, auto-fix, mcp-status |
| `/api/tasks` | `tasks.py`, `execution.py` | task logs, status, start / stop / recover, create-and-run |
| `/api/tfactory/tasks` | `tfactory_tasks.py` | TFactory task list / get / run |
| `/api/files` | `files.py` | list / read / write / search / diff / serve / discover |
| `/api/terminals` | `terminal.py` | PTY session create / input / close |
| `/api/email` | `email.py` | Gmail / Outlook OAuth + test |
| `/api/github` | `github.py` | GitHub status + verify |
| `/api/git`, `/api/ollama`, `/api/claude-code`, `/api/mcp`, `/api/updates` | `git.py` | git ops, Ollama mgmt, Claude Code, MCP, update checks |
| `/api/capabilities` | `capabilities.py` | feature discovery for the UI |
| `/api/memory` | `context.py` | Graphiti / memory DB config + test |
| `/api/logs` | `logs.py` | server log listing / fetch |
| `/api/skills` | `skills.py`, `tfactory_skills.py` | skills catalog |
| `/api/settings` | `settings.py`, `cli_accounts.py` | app settings + CLI account login/import |
| `/api/notifications` | `notifications.py` | notifications |
| `/api/health` | — | `{ "status": "healthy", "version": "<v>" }` |

> The committed OpenAPI document is authoritative for exact methods, paths,
> parameters and schemas. The table above is a navigational index.

## Actions on an ingested test task

`task_id` is `project_id:spec_id`, or a bare `spec_id` that one visible project holds.

| Call under `/api/tasks/{task_id}` | Answer for a task under `workspaces/<project>/specs` |
|---|---|
| `POST /recover` | re-runs it; 409 while it is active or its verify Job has not ended |
| `POST /stop` | stops the inline planner; 409 while its verify Job has not ended (the Job is not stopped) |
| `POST /apply-correction` | 409: TFactory cannot send a task back to a fixer |
| `POST /worktree/create-pr`, `POST /worktree/merge` | `success: false`; commit accepted tests with `POST /api/tfactory/tasks/{spec_id}/merge` |

## Merging

`POST /api/tfactory/tasks/{spec_id}/merge` commits the accepted tests (a dry-run unless
`dry_run` is `false`). The branch and the folder come from the task: `repo_dir` is
refused (400), and the commit is made in a temporary worktree of the registered
project. When ingest recorded an origin, the commit is pushed there, and only to the
recorded branch; otherwise it stays on the project's local branch. The answer says
which in `pushed`, and `unchanged` is true when the branch already held the tests. A
task with an origin but no recorded branch cannot be merged from here (400).

Only files in the task's own `tests/` folder are committed. The recorded branch may be
the default branch: the push then goes straight to it, with no pull request. Without an
origin, the branch must not be checked out anywhere, the project included (a killed
merge whose temporary folder still exists counts too); otherwise the answer is
`ok: false` with git's text.

The push runs in the web pod. A github.com HTTPS origin needs `GH_TOKEN` or
`GITHUB_TOKEN` there (chart: `mcpCredentials.providers.github: true`, off by default);
an SSH origin needs the pod's SSH key or agent. Other HTTPS hosts, GitLab included,
get no credential helper. Per-connection git credentials are not used. Without access
the answer is `ok: false` with `fetch origin '<branch>' failed: ...`.

`POST /api/tasks/{task_id}/worktree/merge` takes `merge_method` `merge` only;
`squash` and `rebase` answer `success: false` and change nothing.
`POST /api/projects/{id}/github/prs/{n}/merge` answers 400 for an unknown method,
and for `rebase` on a GitLab project. On GitLab, `merge` still follows the merge
request's own squash setting.

## WebSocket endpoints

Real-time channels under `apps/web-server/server/websockets/`:

| Channel | Purpose |
|---------|---------|
| `…/{project_id}/logs` | stream task logs |
| `…/{project_id}/progress` | stream build-progress events |
| `…/{project_id}/events` | stream stage-lifecycle events |
| `…/{session_id}/terminal` | interactive terminal session |

## MCP proxies on the web-server

| Mount | Transport | Notes |
|-------|-----------|-------|
| `/api/mcp-stdio` | stdio bridge | always mounted; scoped via `acw_`-keyed API keys |
| `/api/mcp-remote` | HTTP + SSE | opt-in `TFACTORY_MCP_REMOTE_ENABLED=true`; for Cursor / Continue.dev |

See the [MCP server](mcp-server.md) page for the tool surface itself.

## Response conventions

- The frontend `api-client.ts` wraps responses as `{ success: true, data: <body> }`;
  **backend endpoints return raw objects**, not pre-wrapped.
- Error responses return `{ success: false, error: "message" }`.
