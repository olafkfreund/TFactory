---
status: approved
issue: 1958
spec: spec/2026-12-25-1958-one-planner-per-task.md
tiers:
  1: "heavy - money and concurrency: decides whether a second paid planner starts"
  2: "light - changelog and one README table row"
reviewers:
  - agy (plan)  # the claim, the cancel path and the order with #1956 and #1960
  - agy (diff)  # provider other than the implementer
files:
  - apps/web-server/server/services/auto_fix_service.py
  - tests/test_auto_fix_without_delegation.py
  - tests/test_auto_fix_round_limit.py
  - intent/2026-12-25-1958-one-planner-per-task.md
  - spec/2026-12-25-1958-one-planner-per-task.md
  - plan/2026-12-25-1958-one-planner-per-task.md
  - apps/web-server/server/services/agent_service.py
  - apps/web-server/server/services/delegation_runner.py
  - apps/web-server/server/routes/execution.py
  - apps/web-server/server/routes/auto_fix.py
  - tests/test_one_start_per_task.py
  - tests/test_delegation_planner_failure.py
  - CHANGELOG.md
  - apps/web-server/README.md
dependencies: []
---

# Plan: One task has at most one starting or running planner (#1958)

Decided by the manager on the owner's pre-approval of 2026-12-23.

`start_task_execution` checks only `running_tasks`, which is filled after the
admission wait and the spawn, so two quick calls start two paid planners.
`start_spec_creation` has the same gap around its spawn. A start that has to
wait for a place also crashes: `_poll_verify_admission` uses a `logger` that
`agent_service.py` does not define.

**Order:** #1956 merges first. This plan builds on its `_starting` set,
`_place_kept` and the `except` around the spawn. Do not start before it is on
`dev`.

Decisions:

- The claim is `_starting`, taken before the first await by one decorator on
  `start_task_execution` and `start_spec_creation`, dropped in `finally`. The
  decorator drops only its own claim (`_claims`), because the inner code drops
  `_starting` early and a newer start can claim before the older one ends.
- The second call is refused with `TaskBusyError(ValueError)`, "Task <id> is
  already running or starting". It does not wait. A delegation still joins a
  planner that is already in `running_tasks` (#1951, unchanged). `/start` on a
  running task with a manually approved plan still stops it and starts again;
  unchanged, a separate issue.
- A refusal records no failure and changes no file: `_run_planner` refuses a
  claimed task before `_forget_planned`, and `run_delegation` re-raises.
- `/start` checks once before its first write (`is_starting`, or running
  without an approved plan) and answers 409.
- `/start` and an Auto-Fix start answer 409. #1960 refuses a plain Auto-Fix
  start, so that case is gone.
- A failed or cancelled start frees its place: #1956's handler covers the
  admission wait too and catches `BaseException`.
- Border with #1960: it makes Auto-Fix mark the queue item `failed` on any
  exception from `run_delegation`. Whichever of the two merges second adds
  `except TaskBusyError: raise` before that handler in
  `auto_fix_service.py`, adds that file to `files:`, and keeps both
  `except` clauses in `routes/auto_fix.py`. #1960 also removes the plain
  Auto-Fix start and claims each issue, so whichever merges second drops the
  CHANGELOG words about a plain start. Two quick starts for one new issue are
  #1960's to stop (its O4), not this plan's.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 one process for two starts | `test_two_starts_make_one_planner` | pre-merge |
| O2 no failure, no file change, 409 | `test_a_second_delegation_is_refused_without_a_mark`, `test_a_refused_start_changes_no_file`, the `..._409_while_starting` tests | pre-merge |
| O2 Auto-Fix leaves its queue alone when the task is busy | `test_delegating_auto_fix_start_answers_409_while_starting` | pre-merge |
| O3 failed or cancelled start leaves nothing | `test_two_starts_make_one_planner`, `test_a_cancelled_start_leaves_no_mark` (also starts again) | pre-merge |
| O4 a start waits for a place | `test_a_cancelled_start_leaves_no_mark` | pre-merge |
| Only its own claim; a running task refused | `test_a_late_end_keeps_a_newer_claim`, `test_a_successful_start_drops_its_claim`, `test_a_running_task_is_refused` | pre-merge |

## Steps

1. Add `tests/test_one_start_per_task.py` (it imports the `db` fixture
   from #1956's `tests/test_job_state_held_places.py`); give the mocked service
   in `tests/test_delegation_planner_failure.py` `is_starting` False; change:
   - `services/agent_service.py`: `import functools`; a module
     `logger = logging.getLogger(__name__)` after the imports;
     `TaskBusyError` and `_one_start_per_task` before `class AgentService`;
     `self._claims: dict[str, object]` beside `_starting`;
     decorate both starts and delete their `if task_id in self.running_tasks`
     check; in `start_task_execution` move #1956's `try:` up to
     `await self._await_verify_admission(task_id)` and make its handler
     `except BaseException`; delete the `self._starting.add` in
     `_await_verify_admission`; add `is_starting`.
   - `services/delegation_runner.py`, `run_delegation`:
     `except TaskBusyError: raise` before `except Exception`. In `_run_planner`,
     when there is no running process and the task is in `_starting`, raise
     `TaskBusyError` before `_forget_planned`.
   - `routes/execution.py`: a `_task_busy()` helper (409, "Task is already
     starting or running"); in `start_task`, move the `force_execution` read up
     and add the one early check before the first write, replacing the later
     running refusal; `except TaskBusyError` before the catch-alls of the
     spec-creation start, the delegation and the normal start.
   - `routes/auto_fix.py`, `start_auto_fix_one`: `except TaskBusyError` (409)
     before `except ValueError`, which would answer 404.
   → verify by the new tests and #1956's tests passing
   Deps: none
   Traps: run tests with a temporary HOME. The patch of the trial is relative
   to `dev` plus #1956's code.
   Skills: none
2. `CHANGELOG.md` (Unreleased, Fixed) and the `POST /api/tasks/{id}/start` row
   in `apps/web-server/README.md` → verify by `git diff`
   Deps: 1
   Traps: none
   Skills: none

## Tests

`pytest tests/test_one_start_per_task.py tests/test_job_state_held_places.py
tests/test_delegation_planner_failure.py tests/test_delegation_v1_gaps.py`,
all pass. `ruff format --check` on the changed Python files passes.

#1956's and this plan's CHANGELOG and docs hunks may need a hand merge.

## Rollback

Revert the commit. No data or schema changes.

## Deviations

- The module `logger` came with #1956, which merged first, so this change no longer adds it.
- The two terminal handles #1956 closes on a failed spawn are also closed when the start is cancelled.
- #1960 merged first and refuses a plain Auto-Fix start, so O2's plain case and its test are gone. Auto-Fix now checks for a busy task before it touches its queue (`auto_fix_service.py`, `tests/test_auto_fix_without_delegation.py`), sends the button an event and answers 409.

## Evidence

- 1 red: `pytest tests/test_one_start_per_task.py` with the new test on dev's code → 19 failed
- 1: `pytest tests/test_one_start_per_task.py` → 19 passed
- 1: `pytest` on the tests/ files that name agent_service, job_state, admission, delegat, auto_fix or routes.execution → 1104 passed
- 1: `pytest apps/web-server/tests` → 625 passed, 1 xfailed
- 1: `python scripts/ratchet_lint.py`, banned constructs and security lint → no regression
- 2: CHANGELOG.md
- 2: apps/web-server/README.md
- O1: `pytest tests/test_one_start_per_task.py` → 19 passed
- O2: `pytest tests/test_one_start_per_task.py` → 19 passed
- O3: `pytest tests/test_one_start_per_task.py` → 19 passed
- O4: `pytest tests/test_one_start_per_task.py` → 19 passed; also test_a_start_that_waits_for_a_place_gets_one of #1956

## Review triage

- agy-plan r1: 3 findings
- agy-plan r1 F1 second /start wrote task files or answered 200 before the refusal => fixed (apps/web-server/server/routes/execution.py)
- agy-plan r1 F2 no test for a plain Auto-Fix start while starting => fixed (tests/test_one_start_per_task.py)
- agy-plan r1 F3 cancel test did not restart or check claims; 409 tests did not check detail => fixed (tests/test_one_start_per_task.py)
- agy-diff r1: 2 findings
- agy-diff r1 F1 the test of a dropped claim passes without the change => fixed (tests/test_one_start_per_task.py)
- agy-diff r1 F2 the changelog claims a logger fix that #1956 already made => fixed (CHANGELOG.md)
