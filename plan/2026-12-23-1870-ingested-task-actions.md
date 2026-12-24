---
status: approved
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
  - tests/test_task_route_rbac.py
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
- The reject route needs the member role. A viewer gets 403, proven through the real access checker.
- The approve test asserts the refusal text that names the route to use, so it fails before the change.
- A bare id never reaches a planner task or another project by a new way (see Task references).
- `routes/tasks.py` is not touched (#1861 changes it).
- `techdocs/specs/tfactory-web-api.openapi.json` is not edited: it is an old
  snapshot without the rerun and ingest routes, and nothing generates or checks it.

## Task references

`require_task_access` authorizes the project first. For a bare id it stores
`project:spec`, and `authorized_task_ref(task_id, request)` returns that. For a
qualified id it returns the id itself. No helper looks a bare id up again.

`ingest_only_dir(ref)` takes only `project:spec`. A bare id gives None. It also
gives None when the project's `.tfactory/specs` has that spec.

| Caller | Reference it passes | What a bare planner id gets |
|---|---|---|
| `recover_task` | `ref = authorized_task_ref(task_id, raw_request)`; it replaces `task_id` only if `ingest_only_dir(ref)` is a folder | 400, as before |
| `recover_task`, rerun branch | `ingest_only_dir(f"{project_id}:{spec_id}")`, from the parsed `task_id` | not reached |
| `stop_task` | `_refuse_stop_of_verify_job(authorized_task_ref(task_id, request))`, which calls `ingest_only_dir(ref)` and never `_ingest_spec_dir` | 404, as before |
| `apply_correction` | `authorized_task_ref(task_id, request)`, split once, into `ingest_only_dir`, then `.tfactory/specs/<spec>` of that project | 409 (new route, changes nothing) |
| `_ingested_refusal` | `authorized_task_ref(task_id, request) if request else task_id`; used only to refuse | as before |

`_stop_ingest_planner` is not changed.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 Recover of an ingested task that can be rerun starts it again | `test_recover_reruns_an_ingested_task`, `test_recover_refuses_an_active_ingested_task` | pre-merge |
| Recover says when no planner was started | `test_recover_reruns_an_ingested_task` (`TFACTORY_AUTO_PLAN=0`) | pre-merge |
| O2 Stop says it cannot end a verify Job | `test_stop_says_it_cannot_end_a_verify_job` | pre-merge |
| O3 Reject is answered and changes nothing | `test_reject_is_refused_with_a_reason`, `test_reject_of_an_unknown_task_is_404` | pre-merge |
| Only a member may reject | `test_only_a_member_may_reject` in `tests/test_task_route_rbac.py` | pre-merge |
| O4 Approve is answered and pushes and merges nothing | `test_approve_is_refused_with_a_reason` (asserts `POST /api/tfactory/tasks/{spec_id}/merge`) | pre-merge |
| O5 A bare id never acts on another project's task | `test_a_bare_id_never_picks_another_project` | pre-merge |
| A planner task keeps its own path | `test_a_planner_task_keeps_its_own_path`, `test_a_call_without_a_request_keeps_the_old_answer_for_a_bare_id` | pre-merge |

## Tests to write

`tests/test_ingested_task_actions.py`: 9 test functions, 19 cases, over HTTP.
The last one calls the two worktree routes directly, with no request.

- Fixture: projects `p1`, `p2` visible and `hid` hidden. `TFACTORY_WORKSPACE_ROOT`
  is a temp folder. `TFACTORY_AUTO_PLAN=0`. The role check is stubbed.
- Fixture: `verify_dispatch._probe_job` is mocked (Job running), so no test asks a cluster.
- The unknown-task test asserts the detail "Task/spec not found".
- The planner test puts a verify Job ref in the workspace of the same name.
  Stop of the planner task must still be 404.

`tests/test_task_route_rbac.py`: add `test_only_a_member_may_reject` on its
SQLite fixture. `viewer-a` gets 403. `member-a` gets 404 "Task/spec not found".
Set `TFACTORY_WORKSPACE_ROOT` to `tmp_path`.

Old code: 13 of the 38 cases in the two files fail, 25 pass. With the change all 38 pass.

## Steps

1. Recover and stop. Write `tests/test_ingested_task_actions.py` first.
   red: `python -m pytest tests/test_ingested_task_actions.py -k "recover_reruns or recover_refuses or verify_job"`
   on the old code gives 4 failed, 1 passed (stop with an ended Job is 404 today).
   - `routes/tfactory_tasks.py:1317-1397`: move everything in `_rerun_route` after
     `_spec_dir_or_404` into `async def rerun_spec(spec_dir: Path)`, with
     `spec_id = spec_dir.name`. The route returns `await rerun_spec(spec_dir)`.
     The body is unchanged.
   - `routes/execution.py`, before `_stop_ingest_planner` (line 729): add
     `ingest_only_dir(ref: str) -> Path | None`. Split `project:spec`. Return
     `_ingest_spec_dir(...)` when `task_lock.holds` it and the project's
     `.tfactory/specs/<spec>` is not a folder. Else return None.
   - `recover_task` (line 792): add `raw_request: Request = None` as the last
     parameter. Use the refs from Task references. For an ingested folder, before
     the `.tfactory` lookup, call `rerun_spec` (imported in the function). Answer
     in the route's `{"success": true, "data": {...}}` shape. When
     `planner_scheduled` is false, the message says "planner not started" and why.
   - `stop_task` (line 747): add `_refuse_stop_of_verify_job(ref)`. Call it just
     before the 404 "Task is not running". It runs `refuse_while_verify_job_runs`
     on `ingest_only_dir(ref)` and turns `VerifyJobUnfinishedError` into 409.

   → verify by the recover, stop and bare-id tests. `tests/test_stop_during_ingest.py`,
   `tests/test_rerun_old_verify_job.py`, `tests/test_interrupted_build_phases.py`
   and `tests/test_tfactory_routes_tasks.py` pass.
   Deps: none
   Traps: keep the lock order in the moved body (writer_lock, Job probe, flock).
   `recover_task` is also called directly by tests and the MCP stdio proxy, so
   the new parameter stays optional and last.
   Skills: none
2. Reject and approve. Add `test_only_a_member_may_reject` first.
   red: `python -m pytest tests/test_ingested_task_actions.py tests/test_task_route_rbac.py -k "reject_is or reject_of or approve_is or may_reject"`
   on the old code gives 8 failed.
   - `routes/execution.py`, before `/create-and-run` (line 915): add
     `POST /{task_id}/apply-correction` with `require_task_access("member")`.
     404 "Task/spec not found" when neither `ingest_only_dir` nor
     `.tfactory/specs/<spec>` has the task. Else 409 "TFactory cannot send a task
     back to a fixer; nothing was changed. Reject the AIFactory task instead."
     The body is not read.
   - `routes/tasks_worktree.py`: add
     `_ingested_refusal(task_id: str, request: Request | None)`. Call it first in
     `create_pr_from_task` (line 1428) and `merge_worktree` (line 1762). Each gets
     a new last parameter `request: Request = None`. The answer is
     `{"success": False, "error": ...}`. The error names
     `POST /api/tfactory/tasks/{spec_id}/merge`. Both routes stay admin only.

   → verify by the reject, approve, bare-id and member tests and
   `tests/test_project_authz_route_table.py`.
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
tests/test_task_route_rbac.py -n 4`, with a temporary HOME and
`KUBECONFIG=/dev/null`. All pass (333 on the trial copy).

`ruff check` reports one I001 in `tfactory_tasks.py` that `dev` already has.

## Rollback

Revert the merge commit. No data or schema changes.

## Deviations

- The recover route is split in two helpers, one for ingested and one for planner tasks, to stay within the branch limit. The answers are the same.

## Evidence

- 1 red: `pytest tests/test_ingested_task_actions.py tests/test_task_route_rbac.py` on the old code → 13 failed, 25 passed
- 1: `pytest tests/test_ingested_task_actions.py tests/test_task_route_rbac.py` → 38 passed
- 1: 78 test files that touch these routes → 2269 passed, 32 skipped
- 2 red: the reject and approve tests in those two files on the old code → failed
- 2: `scripts/ratchet_lint.py` → PASSED
- 3: CHANGELOG.md
- 3: techdocs/apis/rest-api.md
- O1: `pytest -k "test_recover_reruns_an_ingested_task or test_recover_refuses_an_active_ingested_task"` → passed
- O2: `test_stop_says_it_cannot_end_a_verify_job` → passed
- O3: `pytest -k "test_reject_is_refused_with_a_reason or test_only_a_member_may_reject"` → passed
- O4: `test_approve_is_refused_with_a_reason` → passed
- O5: `test_a_bare_id_never_picks_another_project` → passed

## Review triage

- agy-plan r1: 4 findings
- agy-plan r1 F1 no test proves that the reject route needs the member role => fixed (990b7a303b)
- agy-plan r1 F2 the approve check already passes without the change => fixed (990b7a303b)
- agy-plan r1 F3 step 1 does not say which task reference the stop helper uses => fixed (990b7a303b)
- agy-plan r1 F4 the recover message and the unknown-task 404 are not proven => fixed (tests/test_ingested_task_actions.py)
- agy-diff r1: 3 findings
- agy-diff r1 F1 the changelog line is in a released section => fixed (c46cc8e53f)
- agy-diff r1 F2 intent and spec are not in files: => rejected: the check excepts the own workflow files of a task
- agy-diff r1 F3 the reject text is slightly imprecise for a planner task => rejected: the approved text, and true advice for a task that AIFactory built
