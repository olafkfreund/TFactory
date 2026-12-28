---
status: approved
issue: 1973
intent: intent/2026-12-28-1973-start-delegated.md
---

# Spec: Start leaves a handed-over task alone (#1973)

Decided by the manager on the owner's pre-approval of 2026-12-23.

## Design

- One claim for the whole hand-over: `run_delegation` holds a `flock` (the
  repository's `agents.task_lock`, on `.tfactory/.locks/<spec>.delegation.lock`)
  from before the planner until the assignment is answered. The kernel drops it
  when its owner dies, so no dead claim has to be detected. While it is held,
  Start, Auto-Fix and Recover answer 409 and change nothing.
- `delegation.json` in the spec dir says an assignment was attempted: written as
  `claimed` before the comment and assignment, `assigned` after the answer,
  removed on a refusal. With the file, a task counts as handed over.
- `is_handed_over` is that file, or a queue entry of the spec in
  `HANDED_OVER_STATUSES` (also tasks delegated before this change). A queue
  status `declined` overrides both: Start works again.
- Way back from an unconfirmed hand-over (assignment raised, or server stopped):
  the plan is set to `in_progress` when the marker is written, so the page, which
  finds no process, offers Recover. The task log says: check the issue first,
  then use Recover. Recover removes an unconfirmed marker and refuses (409) a
  confirmed hand-over. It never restarts a task that wants delegation.
- `run_delegation` keeps an existing queue item of the spec up to date
  (`planning`, `delegated`, `failed`), for Start as for Auto-Fix. A call that
  loses the claim writes no `failed`.
- Start reads the delegation flags with `_read_task_metadata` (both files). A task
  to delegate with a `spec.md` but no plan goes to the planner-only run.
- The monitor writes no terminal status, progress or notification for a
  planner-only run that exits 0, also when it is a retried run.

## Alternatives rejected

- An exclusively created file as the whole claim: a dead owner would need a
  heartbeat check; the lock needs none.
- Writing the flags to `task_metadata.json` in Auto-Fix: misses existing specs.
- A field in `test_plan.json` or `status.json`: planner runs rewrite both.
- Removing the marker when the assignment raises: could pay twice.
- A new button or route for the way back: Recover is there.

## Risks

- The claim needs `flock` to work on the shared volume, as Auto-Fix already does.
- After an unconfirmed hand-over, using Recover without checking the issue can
  pay for a second agent run.
- `declined` exists only for tasks with a queue item. A task delegated from Start
  without one is never tracked, so after an accepted assignment it has no way
  back from the page.
- A delegated task in progress has no process, so the page shows Recover on it;
  Recover refuses it.
- A planner process that outlives its server is not stopped by the freed claim.
- Tasks delegated by Start before this change have no marker and no queue entry.
- Approve-plan can still start a local run, which builds nothing.

## Verification

`tests/test_start_delegated_1973.py`.
