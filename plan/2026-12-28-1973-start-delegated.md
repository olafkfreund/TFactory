---
status: approved
issue: 1973
spec: spec/2026-12-28-1973-start-delegated.md
tiers:
  1: "heavy - money and concurrency: decides whether a second paid run can start"
  2: "light - changelog"
reviewers:
  - agy (plan)  # what counts as handed over
  - agy (diff)  # provider other than the implementer
files:
  - intent/2026-12-28-1973-start-delegated.md
  - spec/2026-12-28-1973-start-delegated.md
  - plan/2026-12-28-1973-start-delegated.md
  - apps/web-server/server/services/delegation_runner.py
  - apps/web-server/server/services/delegation_tracker.py
  - apps/web-server/server/services/auto_fix_service.py
  - apps/web-server/server/services/agent_service.py
  - apps/web-server/server/routes/execution.py
  - tests/test_start_delegated_1973.py
  - tests/test_delegation_planner_failure.py
  - tests/test_delegation_v1_gaps.py
  - tests/test_auto_fix_without_delegation.py
  - CHANGELOG.md
dependencies: []
---

# Plan: Start leaves a handed-over task alone (#1973)

Decided by the manager on the owner's pre-approval of 2026-12-23.

Start runs locally on a task Copilot already has, and a planner-only run is
recorded as completed.

## Design

As in the spec: one `flock` claim for the whole hand-over; a marker that says an
assignment was attempted; Recover as the way back from an unconfirmed one;
`declined` unlocks Start; `run_delegation` updates the queue item; the monitor
leaves a planner-only exit 0, retried or not, to `run_delegation`.

## Done when

| Outcome | Proven by (`tests/test_start_delegated_1973.py`) | When |
|---|---|---|
| O1 a handed-over or unknown task is refused, also during the hand-over | `test_start_refuses_a_handed_over_task`, `test_an_unconfirmed_hand_over_is_not_repeated`, `test_two_clicks_at_once_pay_once`, `test_a_second_hand_over_is_refused`, `test_start_and_auto_fix_at_once_leave_the_winner_in_the_queue` | pre-merge |
| O2 a failed, declined or unconfirmed hand-over starts again, an accepted one is not released | `test_start_delegates_again_after_a_failure`, `test_a_declined_task_starts_again`, `test_recover_releases_an_unconfirmed_hand_over`, `test_a_dead_claim_before_the_assignment_is_released`, `test_recover_does_not_release_a_hand_over`, `test_a_failed_start_says_so_in_the_queue`, `test_a_lost_race_does_not_mark_the_item_failed` | pre-merge |
| O3 planner-only is not completed, retried runs too | `test_a_planner_only_run_is_not_completed` | pre-merge |

## Steps

1. Red tests, then the five source files as in the spec → verify by the new file
   and every test file that names a changed module.
   Deps: none
   Traps: the claim is taken before the planner and held until the answer; only a
   refusal or Recover removes the marker. No exception text to the caller. A
   planner that exits non-zero must still end as failed.
   Skills: none
2. `CHANGELOG.md` (Unreleased, Fixed) → verify by `git diff`.
   Deps: 1
   Traps: none.
   Skills: none

## Tests

`tests/test_start_delegated_1973.py`, and every test file that names a changed module.

## Rollback

Revert the PR. A leftover `delegation.json` or lock file is ignored by the old code.

## Deviations

- The tracker removes `delegation.json` in the step that marks the item declined, under the hand-over claim; "declined" no longer unlocks a marker anywhere.
- Auto-Fix writes its queue item only inside the claim, and leaves "delegated" to `run_delegation`, so a lost race changes nothing.
- Recover holds the claim while it checks and releases, not only a look before.
- The marker is written with `write_json_atomic`; Recover releases only one that says "claimed", so an unreadable one stays handed over.

## Evidence

- 1 red: `pytest tests/test_start_delegated_1973.py` with the new tests on dev's code → 28 failed, 3 passed
- 1: `pytest tests/test_start_delegated_1973.py` → 31 passed
- 1: `pytest` on the tests/ files that name delegation, auto_fix, agent_service, execution or task_lock → 2198 passed, 32 skipped
- 1: `pytest` on apps/web-server/tests → 625 passed, 1 xfailed
- 2: CHANGELOG.md
- O1: `pytest tests/test_start_delegated_1973.py` → 31 passed
- O2: `pytest tests/test_start_delegated_1973.py` → 31 passed
- O3: `pytest tests/test_start_delegated_1973.py` → 31 passed

## Review triage

- agy-plan r1: 5 findings
- agy-plan r1 F1 [blocker] Two clicks can start a second paid planner and corrupt status.json => fixed (apps/web-server/server/services/delegation_runner.py)
- agy-plan r1 F2 [blocker] No way back after declined, empty or unconfirmed hand-over => fixed (apps/web-server/server/services/auto_fix_service.py)
- agy-plan r1 F3 Retried planner-only runs end as completed => fixed (apps/web-server/server/services/agent_service.py)
- agy-plan r1 F4 Start and queue drift; lost race marks item failed => fixed (apps/web-server/server/services/delegation_runner.py)
- agy-plan r1 F5 Test gaps: concurrent clicks and retry monitor path => fixed (tests/test_start_delegated_1973.py)
- agy-diff r1: 4 findings
- agy-diff r1 F1 [blocker] A declined task started again through Auto-Fix is refused for good => fixed (apps/web-server/server/services/delegation_tracker.py)
- agy-diff r1 F2 Recover releases without holding the hand-over claim => fixed (apps/web-server/server/routes/execution.py)
- agy-diff r1 F3 A lost race overwrites the winner's queue item => fixed (apps/web-server/server/services/auto_fix_service.py)
- agy-diff r1 F4 The marker is written non-atomically => fixed (apps/web-server/server/services/delegation_runner.py)
- agy-diff r2: 1 finding
- agy-diff r2 F1 The tracker is missing from the files list of the plan => fixed (plan/2026-12-28-1973-start-delegated.md)
