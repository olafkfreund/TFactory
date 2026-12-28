---
status: approved
issue: 1995
spec: spec/2026-12-28-1995-stop-while-generating.md
tiers:
  1: "heavy - concurrency and money: a cancel that may be swallowed"
reviewers:
  - agy (plan)   # second view on the cancel paths before approval
  - agy (diff)   # the implementer's blind spots
files:
  - intent/2026-12-28-1995-stop-while-generating.md
  - spec/2026-12-28-1995-stop-while-generating.md
  - plan/2026-12-28-1995-stop-while-generating.md
  - apps/backend/agents/workspace_status.py
  - apps/backend/agents/planner.py
  - apps/backend/agents/gen_functional.py
  - tests/test_stop_during_generation.py
  - CHANGELOG.md
dependencies: []
---

# Plan: Stop also ends a run that is writing its tests

Decided by the manager on the owner's pre-approval of 2026-12-23.

The generator task gets a name and `stop_planner` cancels it too. Its stop stands from the cancel on:
writes dropped, no further session, no replan or verify. The status is `planner_failed`, phase `stopped`.
Limits: the evaluator and triager stages stay as they are. A generator that a planner started while it
outran the stop may open one session before it is cancelled.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 Stop ends a run in `generating` with no further session, replan or verify | `tests/test_stop_during_generation.py` | pre-merge |
| O2 A slow generator gets 202, stays stopped, and rerun waits | the same file | pre-merge |
| O3 A stopped run can be run again or replaced | the same file and `tests/test_stop_during_ingest.py` | pre-merge |

## Steps

1. Name the task, move `_STOP_ACCEPTED` to `workspace_status.py`, extend `stop_planner` and `live_planner`,
   guard the generator's writes and sessions; CHANGELOG. → `pytest tests/test_stop_during_generation.py`
   Deps: none
   Traps: a swallowed cancel; a stop while DISPATCHING stays refused; a finished generator is not overwritten
   Skills: none

## Tests

`pytest tests/test_stop_during_generation.py tests/test_stop_during_ingest.py` and every test file naming a changed module → all pass.

## Rollback

Revert the commit. No data changes.

## Deviations

- `tests/test_stop_during_ingest.py` also changes: after the second diff review a planner that swallowed
  the stop also pays for no retry and no fallback session (`_end_if_stop_requested` in `planner.py`).

## Evidence

- 1 red: `pytest tests/test_stop_during_generation.py` with the code of dev → 7 failed, 4 passed (before the last two tests were added)
- 1: `pytest` over tests/test_stop_during_generation.py, tests/test_stop_during_ingest.py and the planner, generator and rerun files → 185 passed
- 1: `pytest -n 4` over every root test file that names the planner, the generator or the status module → 2643 passed
- O1: `pytest tests/test_stop_during_generation.py` → 13 passed
- O2: `pytest tests/test_stop_during_generation.py` → 13 passed
- O3: `pytest tests/test_stop_during_generation.py tests/test_stop_during_ingest.py` → passed, part of the 185 above

## Review triage

- agy-plan r1: 3 findings
- agy-plan r1 F1 [blocker] A stop between the dispatch and the end of the generator overwrites a finished run => fixed (apps/backend/agents/planner.py)
- agy-plan r1 F2 No test that a re-ingest waits while the generator unwinds => fixed (tests/test_stop_during_generation.py)
- agy-plan r1 F3 An import note written by a worker thread can land after the stop => rejected: it changes neither status nor phase and starts nothing
- agy-diff r1: 2 findings
- agy-diff r1 F1 [blocker] A second Stop while the generator unwinds answers 404 => fixed (apps/backend/agents/planner.py)
- agy-diff r1 F2 A generator that has not begun after an empty plan cannot be stopped => fixed (tests/test_stop_during_generation.py)
- agy-diff r2: 1 finding
- agy-diff r2 F1 [blocker] A stopped planner can still start its retry and fallback sessions => fixed (apps/backend/agents/planner.py)
