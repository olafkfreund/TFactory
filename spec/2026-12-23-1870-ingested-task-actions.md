---
status: approved
issue: 1870
intent: intent/2026-12-23-1870-ingested-task-actions.md
---

# Spec: actions on an ingested test task (#1870)

## Design

Decided by the manager on the owner's pre-approval of 2026-12-23.

- **Which task.** `require_task_access` already resolves a bare id among the
  projects the caller sees, answers 409 for two holders, and records the result
  (`authorized_task_ref`, #1844). The handlers use that result. A new helper,
  `ingest_only_dir(ref)` in `routes/execution.py`, gives the workspace folder
  when the task is ingested and the project's `.tfactory/specs` has no spec of
  that name. A planner task keeps today's path: recover uses the authorized ref
  only for an ingested task, so a bare-id recover of a planner task stays 400.
- **Task references.** `ingest_only_dir` takes only `project:spec` and gives
  None for a bare id. Recover, stop and reject pass it the authorized ref.
  Create-pr and merge do the same when there is a request, and use it only to
  refuse. So a bare id reaches no planner task and no other project by a new
  way. The one exception is the new reject route, which only refuses.
- **Recover** reruns the ingested task through the gate of
  `POST /api/tfactory/tasks/{spec_id}/rerun`: task lock, verify Job probe,
  status check, `rerun_pipeline`. That body moves unchanged into
  `rerun_spec(spec_dir)` so both routes call it. `targetStatus` and
  `autoRestart` are ignored: an ingested task has no board status to reset.
  The answer's message says when no planner was started, and why.
- **Stop.** After the planner path finds nothing to stop,
  `refuse_while_verify_job_runs` turns the 404 into 409 while the Job has not
  ended or cannot be read.
- **Reject.** New route `POST /api/tasks/{task_id}/apply-correction`, member
  role. Unknown task: 404. Otherwise 409 with a reason. The body is not read.
- **Approve.** `create-pr` and `merge` answer `success: false` with a reason for
  an ingested task, in the shape these routes already use. CFactory reads that
  as a refusal and skips the follow-up step.

## Alternatives rejected

- Merge an ingested task by status. It has no worktree for these routes, and
  `POST /api/tfactory/tasks/{spec_id}/merge` already commits accepted tests,
  with its own guards and a dry run by default.
- Send the reject on to AIFactory through `agents/handback`. It writes to another
  service and starts a paid fixer run from a click on a test task.
- Delete the verify Job on stop. It needs new cleanup of status, worker ref and
  queue row; the issue accepts "says that it cannot".
- Teach recover to reset a task that still reads as active. The liveness sweep
  turns a dead `planning`, `generating`, `evaluating`, `triaging` or `reviewing`
  run into `stalled`, which recover accepts. Other active statuses (`pending`,
  `planned`, `generated`, `evaluated`, `executing`, `running`, `in_progress`)
  are not swept and can stay at 409; that is left as it is here.

## Risks

- With automatic planning off or no planner, recover resets the task to
  `pending` and still answers success. CFactory reads only `success`, and a
  second recover is 409. The rerun route does the same today.
- Recover now spends a planner run. It needs the member role and CFactory asks
  for confirmation; the rerun gate refuses active tasks and live Jobs.
- Recover of a `completed` task reruns it, as rerun does. The previous verdict
  is kept (#1852). A `triaged` task is refused.
- A Job probe failure makes stop answer 409 instead of 404.
- The MCP stdio recover proxy passes no request, so a bare id still gets 400
  there. Qualified ids work.

## Verification

In `tests/test_ingested_task_actions.py`, over HTTP. The task lookup of the
access check is real there; the role check is stubbed. The role is proven in
`tests/test_task_route_rbac.py`, with the real access checker.

- O1: recover by bare and qualified id sets `pending` and `rerun_count` 1; an active task is 409 and unchanged.
- O2: stop with an active Job is 409; with an ended Job 404.
- O3: apply-correction is 409 and the status is unchanged. An unknown id is 404
  with "Task/spec not found", not an unrouted 404. A viewer gets 403.
- O4: create-pr and merge answer `success: false`, and the error names
  `POST /api/tfactory/tasks/{spec_id}/merge`. `success: false` alone is also
  true on `dev`.
- O5: hidden project 404, two holders 409, nothing changed.
- With automatic planning off, the recover message says the planner was not started.

Decided by the manager on the owner's pre-approval of 2026-12-23: the reject
route needs the member role, proven by a viewer's 403; the approve test asserts
the refusal text that names the route to use.
