---
status: approved
issue: 1958
intent: intent/2026-12-25-1958-one-planner-per-task.md
---

# Spec: One task has at most one starting or running planner

Decided by the manager on the owner's pre-approval of 2026-12-23.

## Design

- A decorator `_one_start_per_task` in `agent_service.py` wraps
  `start_task_execution` and `start_spec_creation`. Before the first await it
  refuses a task that is in `running_tasks` or in `_starting`, else adds it to
  `_starting`, and discards it in `finally`. The two old checks go.
- The inner code drops the claim early (spawn failed, run registered), and a
  newer start can claim before the older one ends. So the decorator records who
  claimed (`_claims`) and drops only its own.
- `_starting` is the set #1956 adds. The claim now covers the whole start, not
  only the part from the admission wait. A claimed task keeps its place, which
  is what #1956's `_place_kept` already does with this set.
- `TaskBusyError(ValueError)`, "Task <id> is already running or starting". The
  text keeps "already running", which Auto-Fix matches today.
- #1956's `except` around the spawn moves up to include the admission wait and
  becomes `except BaseException`, so a cancelled start frees its place too.
- `run_delegation` re-raises `TaskBusyError` before the handler that records a
  planner failure. It also refuses a claimed task before it forgets the
  `planned` mark.
- `/start` and the Auto-Fix start route answer 409. Only a delegating Auto-Fix
  start reaches that: the plain one already treats "already running" as fine,
  answers `started` and starts nothing. That stays.
- A module `logger` in `agent_service.py`.
- `/start` writes task files before it reaches a start (model and base branch,
  the simple fast path, the plan-review status). So it checks once, before the
  first write: a task that `is_starting` (new on the service), or is running
  without a manually approved plan, gets 409. This replaces the later "Task is
  already running" check. The route's `except TaskBusyError` clauses stay for
  a start that claims while the force path waits on `stop_task`.

## Alternatives rejected

- The second call waits for the first: it needs a future per task and can hang
  for as long as the admission queue. A 409 says what happens.
- Only a check in each route: five callers reach the start; the claim belongs
  in the service. `/start` adds one early check, only because it writes first.
- A lock or a durable claim: the web server runs one process; `running_tasks`
  is in memory too.
- Releasing the place in the decorator: it would also release on failures
  before a place was asked for.

## Risks

- A claim that is never dropped would block a task until restart: the `finally`
  covers every exit.
- Two web replicas can still start the same task. Unchanged, out of scope.
- A refused delegation still sends the "planning" status event and, from
  Auto-Fix, leaves its queue item at "planning". When the other start was not an
  Auto-Fix one, that item stays so until the next Auto-Fix start.
- A queued start still cannot be stopped from the UI. Unchanged.
- Recover with auto-restart on a starting or queued task writes the reset status,
  is refused, and reports "Auto-restart failed" while the first start goes on.
  Before, it started a second planner.
- `/start` on a running task with a manually approved plan stops the run and
  starts again (`routes/execution.py`). Unchanged; it needs its own issue.
- Two quick Auto-Fix starts for one new issue write two specs, so two task ids,
  and the per-task claim does not meet. #1960 claims per issue (its O4). The gap
  stays until #1960 merges.

- `/start` on a running task with an approved plan but no valid plan file
  still writes before the service refuses it. Part of the same separate issue.

## Verification

- O1: `test_two_starts_make_one_planner` (both starts).
- O2: `test_a_second_delegation_is_refused_without_a_mark` (status.json is
  unchanged) and the 409 tests: the three `/start` branches, the route, and a
  delegating Auto-Fix start through the real service.
  `test_a_refused_start_changes_no_file` (starting and running; simple, review
  and override paths) and
  `test_plain_auto_fix_start_answers_started_while_starting`.
- Claim: `test_a_running_task_is_refused`, `test_a_successful_start_drops_its_claim`
  and `test_a_late_end_keeps_a_newer_claim`.
- O3: the last part of the O1 test and `test_a_cancelled_start_leaves_no_mark`.
- O4: `test_a_cancelled_start_leaves_no_mark` (the start is seen queued).
