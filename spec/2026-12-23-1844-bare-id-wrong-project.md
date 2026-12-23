---
status: approved
issue: 1844
intent: intent/2026-12-23-1844-bare-id-wrong-project.md
---

# Spec: a bare task id must not reach another project's task

Revised after the plan review (Codex, 7 findings). Changed from the version
approved on 2026-12-23: `holds` reads everything twice; bare status looks only at
projects the caller may see; stop checks the role on the project it acts on; the
local MCP refuses an id that is not one path component; all four browser tools
that take a `spec_id` also take a `project_id`.

## Design

Today a project "holds" a bare id when its task folder exists. It will also
hold it while #1843's marker (`.locks/<spec>.ingest.json`) says `done: false`.
Two holders already mean "name the project" (409, or the MCP error), so no new
refusal path is needed.

### The rule: `task_lock.holds(spec_dir)` (new, `apps/backend/agents/task_lock.py`)

1. Folder exists: true.
2. Marker exists and is not done: true. A marker that cannot be read: true.
3. Do 1 and 2 once more, then look at the folder a last time. One retried ingest
   can recover the old attempt, drop the marker and start again between two
   reads.

It only reads. It takes no lock, so it never makes a writer report "busy".

### Where it is used

- `routes/project_authz.py:373` `resolve_task_project`: the workspace folder
  test becomes `holds`. The checkout test (`.tfactory/specs`) stays. The 409
  text becomes "Specify project_id for this task (project_id:spec_id or
  ?project_id=)".
- `routes/execution.py:148` `_ingest_path`: collect holders with `holds`; return
  `status.json` only when there is one holder and the file exists. For a bare id
  `_status_access` passes the projects the caller may see; today it looks at all
  of them, so a hidden project's task changes the answer.
- `routes/execution.py:736` `_stop_ingest_planner` resolves a bare id a second
  time, with viewer visibility. It now also requires the member role on the
  project it found.
- `routes/tasks.py:1664` `delete_task`, the branch used only by direct calls.
- `tools_pkg/tools/task_control.py:269` `_find_tasks` (local MCP). An id that is
  not one path component finds nothing.
- Cluster mode: `mcp_stdio/router.py:370` `proxy_list_spec_tasks` takes an
  optional `task_id` and then also returns `holders`: the visible projects for
  which `holds` is true. `task_control.py:338` `_remote_locate` sends it and
  joins `holders` with the row hits. An older server ignores it, so the client
  behaves as today. Task rows and lists do not change.
- `frontend-web/src/lib/webmcp.ts`: the get, triage report, merge and dismiss
  tools take an optional `project_id`, passed on. Without it, that caller is
  told to name the project and has no way to.

### Callers checked

- `resolve_task_project`: `TaskAccessChecker` (`project_authz.py:477`, every
  `/api/tasks/{task_id}` route), `execution.py:736` `_stop_ingest_planner`,
  `tasks.py:1642` `delete_task`, `tfactory_tasks.py:112,152,742` (dismiss,
  rerun, merge, baselines, reads, log stream), `mcp_stdio/router.py:222,464`,
  `mcp_stdio/auth.py:133`. All get the rule with no edit.
- Recover, and the worktree, plan, log, view and clarification handlers already
  reject a bare id after the access check. With two holders they now give the
  409 first.
- Handback needs `project:spec`. Not affected.
- `tfactory_tasks._find_spec_dir(visible=None)` takes the first hit, and the
  `tasks.py:1670` glob runs only with no registered project. HTTP reaches
  neither. Left as they are.

## Orders of events

A and B both have `spec1`. "Bare" means a bare-id call.

- **A is being replaced.** `start()` writes the marker before the folder moves
  (`task_control.py:1220`). Bare sees two holders and is refused.
- **Killed at any step.** The marker stays not done. Same refusal, until the
  next ingest of A recovers it.
- **Stopped, then replaced.** Same as above; stop itself writes no marker.
- **Rollback fails** (also the #1845 change). The marker stays. Same refusal.
- **Ingest finishes between the two reads** (late write). The folder was there
  before `finish()` dropped the marker, so step 3 sees it.
- **A's first ingest ever.** The marker makes A a holder before its folder
  exists. Correct: the id already means A too.
- **Only A has the id, folder absent.** Bare resolves to A and finds no task, as
  today.
- **Access check and handler each resolve.** A change in between can only add a
  holder, or remove one whose task is really gone.
- **Two replicas on one workspace.** Both read the same folder and marker. Both
  are written by rename. No lock is needed to read.

## Privacy

`holds` runs only over projects the caller may see (`resolve_task_project`,
`_find_tasks`, `holders`). The HTTP 409 names no project. The MCP error names
only visible ones, as today. A hidden project's marker changes nothing.
In multi-tenant mode (off in production) `holders` follows project visibility,
like the HTTP resolver, not the tenant of a task: a marker carries no tenant. A
key can then learn that a project it may see holds that id, and nothing else.

## A marker nobody clears

It can stay for days. Qualified ids keep working for A and B. Bare ids for that
name are refused. A person, the portal or an MCP user can act on the 409 text.
CFactory's Remove and stop send bare ids and will fail until A is ingested
again; the intent already asks for CFactory and AIFactory to send the project.

## Alternatives rejected

- Refuse all bare ids: breaks current callers (decided in the intent).
- Take the task lock while resolving: it is exclusive and non-blocking, so
  readers would make real writers fail with "busy".
- Add rows for absent tasks to the task list: changes every list and card.
- Store a "bare id" index: new state to keep in step with the folders.

## Risks

- While A is replaced, or after a crash, bare calls for B that work today (only
  B's folder present) are refused. This is the point, but callers will see it.
- Bare status then answers "not running" with no data, as it already does for an
  id in two projects. A caller polling bare may read that as finished.
- To be missed, two whole changes of a task would have to fall between the reads.
  Not guarded.
- Rollback: revert the commit. No data or file format changes.

## Size and trial

About 55 lines added and 15 removed in 7 files, plus tests. #1845 edits other
functions in `task_lock.py` and `task_control.py`.

Tried in a throwaway copy. After a real re-ingest of A was killed:

- Today: HTTP stop answered 200 and stopped B's planner. Recover answered 400
  and merge refused the bare id, so neither could reach B.
- With the change: resolver, dismiss lookup, HTTP stop, recover and merge gave
  409; local and cluster MCP asked for `project_id`; status returned no path; B
  was untouched; qualified and only-B-visible calls gave B.
- Nine related test files: 276 passed, 1 skipped.

## Verification

One test module makes the state with a real re-ingest killed after the move.

- O1: bare delete, dismiss, rerun (HTTP and local MCP), stop, recover and merge
  are refused and B's folder and status are unchanged. Today delete removes B.
- O2: bare status, the report and log reads, and cluster `_remote_locate` give
  no B data. Today they return B.
- O3: `proj:spec1` and `other:spec1` answer as before (guard, passes today).
- O4: with no marker and one holder, bare still resolves (guard, passes today).
- O5: O1 and O2 cover each resolver; `holds` unit cases: folder, unfinished
  marker, done marker, unreadable marker, finish between the two reads.

## Open questions

1. A dead marker can only be cleared by ingesting A again: deleting A answers
   404 while its folder is absent (#1843 behaviour). Should Delete on A also
   clear it? Recommendation: not here. It changes #1843's write rules. File a
   follow-up.
