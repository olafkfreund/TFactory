---
status: approved
issue: 1942
intent: intent/2026-12-25-1942-claim-cleanup-spec-delete.md
---

# Spec: claim cleanup and spec delete (#1942)

Decided by the manager on the owner's pre-approval of 2026-12-23.

## Design

### Claims

`restore_packed_workspaces_once` (`apps/backend/agents/verify_dispatch.py`),
the restore tick, removes regular files in `<data>/.handback-claims/` whose
mtime is over 7 days old. It does so with or without a completion webhook,
because claims are made either way. The tick runs only with Job verify on. A linked claim
folder is left alone, entries are read with `lstat`, and an `OSError` keeps the
file.

A claim is made after the run has ended, when its result is already restored.
It only stops two control-plane processes sending that one result, seconds
apart. A decided restore is never delivered again, so no live run depends on a
week-old claim.

### Delete

`_delete_task_dir` (`apps/web-server/server/routes/tasks.py`) becomes async and,
under the task lock and before `rmtree`, refuses with 409 when (the agent
service is always asked for `project_id:spec_id`, its own key, even when the
request named a bare spec id):

- the agent service of this process runs the task, or still waits for a slot to
  start it (`is_running`, new `is_queued`);
- its worker ref names a packed result that is not restored or given up on yet,
  and the ref is at most 7 days old;

- `status` is queued, planning, generating, executing, evaluating, triaging,
  reviewing, running or in_progress;
- `status` is pending, planned, planned_empty, replan_needed or evaluated, and
  `updated_at` is within the watchdog's stall deadline (15 minutes by
  default); when `updated_at` is missing or unparsable, as in the pfactory
  pickup's `pending`, the mtime of `status.json` counts instead;
- `review_status` is reviewing, with the same age rule;
- it is `generated` with `verify_pending` (a verify is being started);
- `planner_running` is true;
- `refuse_while_verify_job_runs` (the rerun's guard, #1853) raises;
- `status.json` exists but cannot be read as an object;
- the spec folder is, or is under, a link inside the workspace root.

The verify Job probe is the only await, and it runs first, so nothing can start
between the other checks and `rmtree`.

A folder with no `status.json`, a resting `generated` spec, `stalled`, `stuck`,
failed and finished specs, and old hand-off states stay deletable.

Why the age rule: the five hand-off states rest for good when the next stage is
switched off (`TFACTORY_AUTO_*=0`), was not scheduled, or was lost in a
restart, and nothing moves them. A scheduled stage writes its own status within
seconds. The review lane has no heartbeat, and a dead one leaves
`review_status` at reviewing.

The delete route now tries the workspace copy first, because it is the one the
portal shows. A copy under a project's own `.tfactory/specs` is removed only
when there is no workspace copy, after the same link and refusal checks. One helper does the link check for both
copies; only the workspace root or the project path itself may be a link.

The week on a pending result is a way out: with Job verify off, or the job row
gone, nothing ever decides the restore. It does not override the Job probe,
which has no age limit: while a spec names a `k8s-job` and the cluster cannot
be asked, delete stays refused. The message says so: restore the access, or
remove `worker_ref.json` from the task folder once no Job runs. Likewise an
unreadable `status.json` is refused until someone repairs or removes it.

`queued`, `executing`, `running` and `in_progress` have no age limit either. No
code found writes them to `status.json` (they appear in the job store and in
plan and metadata files), so they cannot strand a spec today.

### Portal

The list stays mounted behind the task page, so a delete remounts it. A refusal
is shown in the page header, because the confirm dialog closes at once.

The task page gets a Delete button with a confirm dialog (the house
`AlertDialog`). It calls `DELETE /api/tasks/{project_id}:{spec_id}`, shows the
server's reason on a refusal, and returns to the list on success.

## Alternatives rejected

- Removing the claim right after the send: a second process that read the same
  pending file could claim again and send twice.
- Deciding claim liveness from worker refs: names are hashes, and a claim only
  exists for a run that has ended.
- A second delete route under `/api/tfactory`: the existing one already has the
  role checks and the interrupted-ingest handling.
- Stopping a running spec and then deleting it: the issue asks for a refusal.

## Risks

- The agent-service check sees this process only. The chart pins one replica; a
  run of another replica is not seen.
- A result still not restored after 7 days can be deleted with the spec.
- A start in the moment between getting a slot and the process being tracked is
  not seen.
- A review that runs longer than the deadline with no other write to
  `status.json` can be deleted under it. The watchdog already treats such a
  review as dead.
- A stage that starts later than the deadline after its hand-off would not be
  protected. None is queued that way today.
- A spec just handed over with auto-fire off cannot be deleted for 15 minutes.
- The cockpit's Remove action now gets 409 for a live spec.
- A server restart during evaluating or triaging (or a `reviewing` status) can
  leave the status there with nothing running. Boot recovery clears only
  planning, generating and `generated` with `verify_pending`; the watchdog that
  marks the others stalled (`APP_LIVENESS_SWEEP_ENABLED`) is off by default.
  Delete keeps refusing, because age alone does not show that nothing runs, and
  the stop and rerun routes refuse these states too. The message says what to
  do: once nothing runs, set status to failed in `status.json` on the server.
  With the watchdog on, it marks them stalled, which can be deleted.

## Verification

- O1: `tests/test_workspace_cleanup.py`, claim cases.
- O2: `TFactoryPortal.delete.test.tsx`, and the at-rest cases.
- O3: the refusal cases in both files.
