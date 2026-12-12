---
status: approved
issue: 1785
author: olafkfreund
---

# Intent: a test stage can be stopped during ingest planning and started again

## Problem

CFactory can stop a running test stage (`cfactory_stop_card_stage`, CFactory#584). It relays the stop to TFactory as `POST /api/tasks/{id}/stop` and later starts the stage again through `POST /api/specs/ingest`. Two TFactory answers break that:

- **Stop answers 404 while the planner runs.** `stop_task` (`apps/web-server/server/routes/execution.py:697`) only knows tasks that run as child processes of the agent service. An ingested spec's planner runs as a background task inside the web-server (`schedule_planner`, `apps/backend/agents/planner.py`). The route answers `404 Task is not running`, and the planner keeps running. Reproduced on `origin/dev` at `9e115658`: with a planner still running, the stop answers 404 and the task is still alive afterwards.
- **Re-ingest answers 409.** `create_spec_ingest_workspace` (`apps/backend/agents/tools_pkg/tools/task_control.py:811`) refuses any spec whose workspace directory exists. A stopped attempt leaves its directory, so the same spec can never be ingested again.

So CFactory cannot confirm a stop of a test stage that is still planning, and a stopped test stage cannot be resumed.

## Proposed outcome

- **O1.** A stop sent while an ingested spec's planner is running cancels the planner and answers 200.
- **O2.** After that stop the spec's status is terminal and says it was stopped, and no later stage starts for that attempt.
- **O3.** Ingesting a spec whose earlier attempt was stopped starts a new attempt and answers as a first ingest does, not 409.
- **O4.** Ingesting a spec whose workspace exists and was not stopped still answers 409, and that workspace is untouched.
- **O5.** A stop for a task with no running planner and no running child process still answers 404, as today.

## Affected users and systems

- TFactory web-server: the stop route and the spec ingest path.
- CFactory's stop relay and its resume of a stopped test stage (CFactory#584, #618, #621). No CFactory change is needed: it already treats 200 as stopped.
- People who stop a test stage from RFactory or CFactory.

## Constraints

- A stop touches only the attempt it names. A spec that was not stopped is never replaced by a re-ingest.
- No new workspace status value: CFactory, the cockpit and the liveness sweep read the existing set.
- TFactory runs one web-server replica (`replicaCount: 1`), and the planner task lives in that process. A stop that reaches another replica is out of scope.
- Not in this task: stopping the later stages (generating, evaluating, triaging). They still answer 404 to a stop, as today.
- `task_control.py` is being edited by TFactory#1788 and #1789 in other functions; this task changes `create_spec_ingest_workspace` only.

## Open questions

None. The issue allows either a real stop or a typed "not yet stoppable" answer for the planning window; this intent takes the real stop.
