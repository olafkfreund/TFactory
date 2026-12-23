---
status: draft
issue: 1844
spec: spec/2026-12-23-1844-bare-id-wrong-project.md
tiers:
  1: "heavy — decides which project's task is deleted, stopped or rerun, while another process may be replacing one"
  2: "light — one optional field in one tool, with an existing test file"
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
  as held. After the marker, the folder is looked at once more, because an
  ingest may finish between the two reads.
- Two holders already mean "name the project" (HTTP 409, MCP error). No new
  refusal path, state, lock or setting. Bare ids with one holder work as today.
- Reading takes no lock. The lock is exclusive and does not wait, so a reader
  would make real writers fail as busy.
- Only projects the caller may see are looked at. The 409 names no project.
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
     or unreadable (`OSError`, `ValueError`, `KeyError`, `TypeError`); else look
     at the folder again.
   - `routes/project_authz.py:376` `resolve_task_project`: the workspace folder
     test becomes `task_lock.holds(...)`. The checkout test stays. The 409 text
     (383) becomes `Specify project_id for this task (project_id:spec_id or
     ?project_id=)`.
   - `routes/execution.py:150` `_ingest_path`: collect the holders among the
     registered projects. Return `status.json` only when there is one holder and
     the file exists.
   - `routes/tasks.py:1664` `delete_task` (direct calls only): use `holds`, and
     the same 409 text at 1676.
   - `tools_pkg/tools/task_control.py:269` `_find_tasks`: use `holds`.
   - `mcp_stdio/router.py:370` `proxy_list_spec_tasks`: optional `task_id`. When
     given, the answer also has `holders`, the visible projects that hold it.
     Task rows do not change.
   - `task_control.py:347` `_remote_locate`: send `task_id` and join `holders`
     with the projects of the matching rows. An older server sends no `holders`;
     the client then behaves as today.
   - Tests: the state is made by a real re-ingest in a child process that is
     killed after the folder moved. `holds` unit cases: folder, unfinished
     marker, done marker, unreadable marker, and a finish between the two reads.
     Cluster lookup: a holder without a row, and a server without `holders`.
   Deps: none
   Traps: import `task_lock` inside the function in web-server code, as the
   neighbours do. `project_id` and `task_id` go through `safe_component` before
   they reach a path. Run tests with a temporary HOME. Run `ratchet_lint.py`
   alone: it swaps files while it runs.
   Skills: none
2. `apps/frontend-web/src/lib/webmcp.ts:136`: `tfactory_dismiss_run` takes an
   optional `project_id` and passes it to `dismissRun` as `projectId`, so a
   caller that is told to name the project can. Test in `webmcp.test.ts`, with
   and without it → verify by the frontend's vitest run of that file and its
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

None yet.

## Evidence

None yet.

## Review triage

None yet.
