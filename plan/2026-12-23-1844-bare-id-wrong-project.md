---
status: approved
issue: 1844
spec: spec/2026-12-23-1844-bare-id-wrong-project.md
tiers:
  1: "heavy — decides which project's task is deleted, stopped or rerun, while another process may be replacing one"
  2: "light — one optional field in four tools of one file, with an existing test file"
reviewers:
  - codex (plan)  # one read-only review of the draft; step 1 is heavy
  - codex (diff)  # another provider than the implementer
files:
  - apps/backend/agents/task_lock.py
  - apps/backend/agents/tools_pkg/tools/task_control.py
  - apps/web-server/server/routes/project_authz.py
  - apps/web-server/server/routes/execution.py
  - apps/web-server/server/routes/tasks.py
  - apps/web-server/server/mcp_stdio/router.py
  - apps/frontend-web/src/lib/webmcp.ts
  - apps/frontend-web/src/lib/webmcp.test.ts
  - apps/web-server/tests/test_task_status_ingest.py  # fakes need visible projects
  - tests/test_stop_during_ingest.py  # one fake needs a role
  - tests/test_mcp_stdio_spec_tasks.py
  - tests/test_bare_task_id.py
  - tests/test_mcp_cluster_mode.py
  - plan/2026-12-23-1844-bare-id-wrong-project.md
dependencies: []
---

# Plan: a bare task id must not reach another project's task (#1844)

Projects A and B can both have a task `spec1`. While A's is being replaced by an
ingest, or after that ingest was killed, A's task folder is absent. A call that
names only `spec1` then finds one folder, B's, and acts on it. Reproduced on
`dev`: a bare delete removes B's task.

Approved decisions:

- A project **holds** an id when its task folder exists, or when the marker of
  #1843 (`.locks/<spec>.ingest.json`) is not done. An unreadable marker counts
  as held. Both are read twice, then the folder once more: an ingest can finish,
  or recover and start again, between two reads.
- Two holders already mean "name the project" (HTTP 409, MCP error). No new
  refusal path, state, lock or setting. Bare ids with one holder work as today.
- Reading takes no lock. The lock is exclusive and does not wait, so a reader
  would make real writers fail as busy.
- Only projects the caller may see are looked at, now also for a bare status. The
  409 names no project. `holders` follows project visibility, not the tenant.
- Stop checks the member role on the project it acts on, not only on the one the
  access check found.
- A marker left by a dead ingest keeps bare calls refused until A is ingested
  again. Clearing it when A is deleted is a follow-up issue, not this change.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 A bare delete, dismiss, rerun, stop, recover or merge never acts on another project's task | `tests/test_bare_task_id.py`: each is refused and B's folder and status are unchanged | pre-merge |
| O2 Bare reads give no data of another project's task | the same file: status, report and log reads, and the cluster lookup | pre-merge |
| O3 Ids that name the project work as before | the same file: `proj:spec1` and `other:spec1` | pre-merge |
| O4 A bare id that is not ambiguous works as before | the same file: one holder, no marker | pre-merge |
| O5 A test shows it for each way a bare id is looked up | one case per lookup of step 1, each failing before the change except the O3 and O4 guards | pre-merge |

## Steps

1. The rule and its users → verify by
   `pytest tests/test_bare_task_id.py tests/test_mcp_cluster_mode.py`.
   - `apps/backend/agents/task_lock.py`, before `_aside_of` (171): new
     `holds(spec_dir) -> bool`: folder exists; else marker present and not done,
     or unreadable (`OSError`, `ValueError`, `KeyError`, `TypeError`). Twice, then
     the folder a last time.
   - `routes/project_authz.py:376` `resolve_task_project`: the workspace folder
     test becomes `task_lock.holds(...)`. The checkout test stays. The 409 text
     (383) becomes `Specify project_id for this task (project_id:spec_id under
     /api/tasks, ?project_id= elsewhere)`.
   - `routes/execution.py:150` `_ingest_path`: collect the holders among the
     registered projects. Return `status.json` only when there is one holder and
     the file exists. `_status_access` (184) passes `visible_project_ids` for a
     bare id.
   - `routes/execution.py:736` `_stop_ingest_planner`: after resolving a bare id,
     `require_project_role(user, project_id, "member")`.
   - `routes/tasks.py:1664` `delete_task` (direct calls only): use `holds`, and
     the same 409 text at 1676.
   - `tools_pkg/tools/task_control.py:269` `_find_tasks`: use `holds`. Return
     nothing when `Path(task_id).name != task_id`, before any lookup.
   - `mcp_stdio/router.py:370` `proxy_list_spec_tasks`: optional `task_id`. When
     given, the answer also has `holders`, the visible projects that hold it.
     Task rows do not change.
   - `task_control.py:347` `_remote_locate`: send `task_id` and join `holders`
     with the projects of the matching rows. An older server sends no `holders`;
     the client then behaves as today.
   - Tests: the state is made by a real re-ingest in a child process that is
     killed after the folder moved. `holds` unit cases: folder, unfinished
     marker, done marker, unreadable marker, a finish between two reads, and a
     recovery followed by a new start between two reads.
   - Each entry point is asserted on its own: the 409 (or MCP error) itself, that
     nothing was dispatched, and B unchanged. Recover already answers 400 today,
     so its test asserts the 409. Worktree merge and accepted-tests merge are two
     cases. Reads use an artifact only B has, and the log socket sends nothing.
   - Status: B's answer is the same with and without a hidden project's marker.
   - Stop: the only holder changes to a project where the caller is a viewer,
     between the access check and the action: refused.
   - Delete: `done: true` left behind does not hold; `done: false` does.
   - Cluster: the real proxy in `test_mcp_stdio_spec_tasks.py` with two visible
     holders, a hidden project's marker, and a tenant filter; and in
     `test_mcp_cluster_mode.py` a holder without a row and a server without
     `holders`.
   - Fakes to extend, assertions unchanged: two tests in
     `test_task_status_ingest.py`, one in `test_stop_during_ingest.py`.
   Deps: none
   Traps: import `task_lock` inside the function in web-server code, as the
   neighbours do. `project_id` and `task_id` go through `safe_component` before
   they reach a path. Run tests with a temporary HOME. Run `ratchet_lint.py`
   alone: it swaps files while it runs.
   Skills: none
2. `apps/frontend-web/src/lib/webmcp.ts:92-140`: the get, triage report, merge
   and dismiss tools take an optional `project_id` and pass it on as
   `projectId`, which all four functions already accept, so a caller that is
   told to name the project can. Test in `webmcp.test.ts`, with and without it → verify by the frontend's vitest run of that file and its
   type check.
   Deps: none
   Traps: without `project_id` the call must be the same as today.
   Skills: none

## Post-merge

1. File the follow-up: deleting A while its marker is unfinished should clear it.
2. Released with the next TFactory version, not on its own.

## Tests

- The two verify commands above. Every O1 and O2 case fails on `dev` first.
- Unchanged and passing: `test_mcp_stdio_authz`, `test_mcp_stdio_spec_tasks`,
  `test_tfactory_routes_tasks`, `test_stop_during_ingest`, `test_task_lock`,
  `test_handback_rerun`, `test_handback_webhook`, `test_delete_task_route`,
  `test_specs_route`.
- Full CI, `ruff check`, `ruff format --check`, and the ratchet on its own.

## Rollback

Revert the commits. No data, schema or setting changes.

Known effect: after a crashed ingest of A, CFactory's Stop and Remove on B are
refused until A is ingested again, because they send bare ids
(olafkfreund/CFactory#672).

## Deviations

After the Codex diff review:

- Step 1: stop and delete no longer look a bare id up a second time and check the
  role again. The access check records the project it authorized in
  `request.state.task_ref` (`project_authz.py`, `mcp_stdio/auth.py`), and both act
  on that one. This keeps the approved rule, that a stop acts only on a project it
  checked, and also holds for a caller who may act on both projects.
  `apps/web-server/server/mcp_stdio/auth.py` was not in `files:`.
- Step 1: in the cluster lookup a holder makes an id ambiguous, but alone it is no
  match. The detail route does not check the tenant.

## Evidence

- 1: `pytest tests/test_bare_task_id.py tests/test_mcp_cluster_mode.py` → 26 and 9 passed
- 1: `pytest tests/test_mcp_stdio_spec_tasks.py -k holders` → 1 passed
- 1 red: `the first version of the two files on the code before the change` → 20 failed and 2 passed (the O3 and O4 guards); 3 failed
- 1 red: `pytest tests/test_bare_task_id.py -k one_request with authorized_task_ref returning the bare id` → 2 failed
- 2: `vitest run src/lib/webmcp.test.ts` → 5 passed; type check clean
- 2 red: `the same file with the webmcp.ts before the change` → 1 failed, 4 passed
- O1: `pytest tests/test_bare_task_id.py -k "action or local_mcp or delete or stop"` → passed
- O2: `pytest tests/test_bare_task_id.py -k "read or log or status"` → passed
- O3: `pytest tests/test_bare_task_id.py -k names_the_project` → passed
- O4: `pytest tests/test_bare_task_id.py -k one_holder` → passed
- O5: `pytest tests/test_bare_task_id.py` → 26 passed

## Review triage

- codex-plan r1: 7 findings
- codex-plan r1 F1 [blocker] one retried ingest can hide A from all three reads => fixed (plan/2026-12-23-1844-bare-id-wrong-project.md)
- codex-plan r1 F2 [blocker] bare status shows that a hidden project has a marker => fixed (plan/2026-12-23-1844-bare-id-wrong-project.md)
- codex-plan r1 F3 stop authorizes one lookup and acts on another => fixed (plan/2026-12-23-1844-bare-id-wrong-project.md)
- codex-plan r1 F4 holders ignores the tenant and the real proxy is not tested => fixed (plan/2026-12-23-1844-bare-id-wrong-project.md); tests added, project visibility kept as the limit because the HTTP resolver uses it and a marker has no tenant
- codex-plan r1 F5 the local MCP joins the raw id to a path => fixed (plan/2026-12-23-1844-bare-id-wrong-project.md)
- codex-plan r1 F6 tests need assertions at each entry point => fixed (plan/2026-12-23-1844-bare-id-wrong-project.md)
- codex-plan r1 F7 the advice in the 409 does not fit every caller => fixed (plan/2026-12-23-1844-bare-id-wrong-project.md)
- codex-diff r1: 7 findings
- codex-diff r1 F1 a holder without a visible row is taken as the match => fixed (apps/backend/agents/tools_pkg/tools/task_control.py)
- codex-diff r1 F2 stop and delete can switch projects within one request => fixed (apps/web-server/server/routes/project_authz.py)
- codex-diff r1 F3 the direct delete without any registered project takes the first folder, and its test used the HTTP branch => rejected: that fallback stays as the approved spec says, no HTTP call reaches it; the test now makes the direct call (tests/test_bare_task_id.py)
- codex-diff r1 F4 two whole replacements between reads can still be missed => rejected: a limit the approved spec states; closing it needs the lock, which would make writers fail as busy
- codex-diff r1 F5 a marker with an odd done value counts as finished => fixed (apps/backend/agents/task_lock.py); a JSON null stays "no marker", nothing writes one
- codex-diff r1 F6 the local MCP accepts an empty id and .. => fixed (apps/backend/agents/tools_pkg/tools/task_control.py)
- codex-diff r1 F7 the tests do not show that nothing was started => fixed (tests/test_bare_task_id.py)
