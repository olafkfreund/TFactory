---
status: draft
issue: 1870
spec: spec/2026-12-23-1870-ingested-task-actions.md
tiers:
  1: "heavy — a click now reruns a task (paid run) under the task lock, chosen across projects"
  2: "heavy — new authorized route and the answer of the push and merge routes"
  3: "light — changelog and API page"
reviewers:
  - agy (plan)  # steps 1 and 2 are heavy
  - agy (diff)  # another provider than the implementer
files:
  - apps/web-server/server/routes/execution.py
  - apps/web-server/server/routes/tfactory_tasks.py
  - apps/web-server/server/routes/tasks_worktree.py
  - tests/test_ingested_task_actions.py
  - CHANGELOG.md
  - techdocs/apis/rest-api.md
  - plan/2026-12-23-1870-ingested-task-actions.md
dependencies: []
---

# Plan: actions on an ingested test task (#1870)

CFactory sends recover, reject (`apply-correction`), approve
(`worktree/create-pr`, then `worktree/merge`) and stop to
`/api/tasks/{spec_id}/...` with a bare id. None of them reaches a task under
`workspaces/<project>/specs`.

Decided by the manager on the owner's pre-approval of 2026-12-23:

- Act only on the ref the access check authorized (`authorized_task_ref`).
- Recover reruns, through the existing rerun gate. `targetStatus` and `autoRestart` are ignored.
- Stop does not delete a verify Job; it answers 409.
- Reject is refused (409). Nothing is sent to AIFactory.
- No ingested task is pushed or merged by the worktree routes, whatever its status.
- A planner task (spec also under `.tfactory/specs`) keeps its own path. Recover
  takes the authorized ref only for an ingested task, so a bare-id recover of a
  planner task is still 400 (CFactory's payload would reset it to backlog). The
  one difference: `apply-correction` is new and refuses it with 409.
- `routes/tasks.py` is not touched (#1861 changes it).
- `techdocs/specs/tfactory-web-api.openapi.json` is not edited: it is an old
  snapshot without the rerun and ingest routes, and nothing generates or checks it.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 Recover of an ingested task that can be rerun starts it again | `test_recover_reruns_an_ingested_task`, `test_recover_refuses_an_active_ingested_task` | pre-merge |
| O2 Stop says it cannot end a verify Job | `test_stop_says_it_cannot_end_a_verify_job` | pre-merge |
| O3 Reject is answered and changes nothing | `test_reject_is_refused_with_a_reason`, `test_reject_of_an_unknown_task_is_404` | pre-merge |
| O4 Approve is answered and pushes and merges nothing | `test_approve_is_refused_with_a_reason` | pre-merge |
| O5 A bare id never acts on another project's task | `test_a_bare_id_never_picks_another_project` | pre-merge |
| A planner task keeps its own path | `test_a_planner_task_keeps_its_own_path` | pre-merge |

## Steps

1. Recover and stop. Write `tests/test_ingested_task_actions.py` first and see it fail.
   - `routes/tfactory_tasks.py:1317-1397`: move everything in `_rerun_route` after
     `_spec_dir_or_404` into `async def rerun_spec(spec_dir: Path)`, with
     `spec_id = spec_dir.name`; the route returns `await rerun_spec(spec_dir)`.
     Body unchanged.
   - `routes/execution.py`, before `_stop_ingest_planner` (line 729): add
     `ingest_only_dir(ref) -> Path | None`: split `project:spec`; return
     `_ingest_spec_dir(...)` when `task_lock.holds` it and the project's
     `.tfactory/specs/<spec>` is not a folder; else None.
   - `recover_task` (line 792): add `raw_request: Request = None` as the last
     parameter; when given, take `authorized_task_ref(task_id, raw_request)` as `task_id` only if
     `ingest_only_dir` of it gives a folder.
     Before the `.tfactory` lookup, if `ingest_only_dir` gives a folder, call
     `rerun_spec` (imported in the function) and answer in the route's
     `{"success": true, "data": {...}}` shape. When `planner_scheduled` is false, the
     message says the planner was not started and why.
   - `stop_task` (line 747): before the 404 "Task is not running", call a helper
     that runs `refuse_while_verify_job_runs` on the ingest folder and turns
     `VerifyJobUnfinishedError` into 409.

   → verify by the recover, stop and bare-id tests; `tests/test_stop_during_ingest.py`,
   `tests/test_rerun_old_verify_job.py`, `tests/test_interrupted_build_phases.py`,
   `tests/test_tfactory_routes_tasks.py` pass.
   Deps: none
   Traps: keep the lock order in the moved body (writer_lock, Job probe, flock).
   `recover_task` is also called directly by tests and the MCP stdio proxy, so
   the new parameter stays optional and last.
   Skills: none
2. Reject and approve.
   - `routes/execution.py`, before `/create-and-run` (line 915): add
     `POST /{task_id}/apply-correction` with `require_task_access("member")`.
     404 when neither `ingest_only_dir` nor `.tfactory/specs/<spec>` has the task,
     else 409 "TFactory cannot send a task back to a fixer; nothing was changed.
     Reject the AIFactory task instead."
   - `routes/tasks_worktree.py`: add `_ingested_refusal(task_id, request)` and
     call it first in `create_pr_from_task` (line 1428) and `merge_worktree`
     (line 1762), each with a new last parameter `request: Request = None`. The
     answer is `{"success": False, "error": ...}` and names
     `POST /api/tfactory/tasks/{spec_id}/merge`. Both routes stay admin only.

   → verify by the reject, approve and bare-id tests and `tests/test_project_authz_route_table.py`.
   Deps: 1
   Traps: the route-table test fails on a task route without a guard.
   Skills: none
3. `CHANGELOG.md`: one line under `## Unreleased` / `### Fixed`.
   `techdocs/apis/rest-api.md`: a short table of the four actions on an ingested
   task, above `## WebSocket endpoints` → verify by reading the diff.
   Deps: 2
   Traps: none
   Skills: none

## Post-merge

None.

## Tests

`pytest tests/test_ingested_task_actions.py tests/test_stop_during_ingest.py
tests/test_project_authz_route_table.py tests/test_rerun_old_verify_job.py
tests/test_interrupted_build_phases.py tests/test_tfactory_routes_tasks.py
tests/test_dispatch_off_loop.py tests/test_handback_rerun.py
tests/test_task_contract_access.py tests/test_mcp_stdio_authz.py
tests/test_recovery.py tests/test_tasks_worktree_route.py
tests/test_task_route_rbac.py -n 4`, with a temporary HOME. All pass.

`ruff check` reports one I001 in `tfactory_tasks.py` that `dev` already has.

## Rollback

Revert the merge commit. No data or schema changes.

## Deviations

None yet.

## Evidence

## Review triage

Draft review findings, all confirmed in the code and folded in:

- Bare-id recover would have reached planner tasks: narrowed to ingested tasks.
- No test for planner precedence or the reject route's member role: added.
- The recover message claimed a rerun with no planner started: fixed.
- The reject advice did not fit a planner task: shortened.
- Only some active statuses are swept to `stalled`: spec corrected.
- Two existing route test files were missing from the test command: added.
