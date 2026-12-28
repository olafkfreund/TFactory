---
status: approved
issue: 1979
spec: spec/2026-12-28-1979-follow-delegated.md
tiers:
  1: "heavy - money and concurrency: a wrong declined allows a second paid run"
  2: "light - settings text and changelog"
reviewers:
  - agy (plan)  # what counts as delivered, and the locks
  - agy (diff)  # provider other than the implementer
files:
  - intent/2026-12-28-1979-follow-delegated.md
  - spec/2026-12-28-1979-follow-delegated.md
  - plan/2026-12-28-1979-follow-delegated.md
  - apps/web-server/server/services/delegation_tracker.py
  - apps/web-server/server/services/auto_fix_service.py
  - apps/web-server/server/main.py
  - apps/web-server/server/config.py
  - apps/backend/runners/github/providers/github_provider.py
  - apps/backend/runners/github/providers/http_github_provider.py
  - .github/workflows/factory-github-drift.yml
  - tests/test_delegation_follow_1979.py
  - apps/web-server/.env.example
  - docs/environment-reference.md
  - tests/test_hub_client_copy.py
  - CHANGELOG.md
dependencies: []
---

# Plan: delegated tasks are followed with no page open (#1979)

Decided by the manager on the owner's pre-approval of 2026-12-23.

`scan_delegated_tasks` runs only inside the Auto-Fix round the web page asks for.

## Design

As in the spec: a server loop, the existing round lock and hand-over claim,
pull requests of every state, and no decline on a doubtful list. The two provider
files are copies of the hub's at d17255876fe275e2fb1c78f985c33d95534c755c.

## Done when

| Outcome | Proven by (`tests/test_delegation_follow_1979.py`) | When |
|---|---|---|
| O1 | `test_follows_with_auto_fix_off_and_starts_nothing`, `test_the_server_runs_the_follower_and_stops_it`, `test_zero_turns_the_loop_off`, `test_the_loop_survives_a_failed_round` | pre-merge |
| O2 | `test_follows_with_auto_fix_off_and_starts_nothing` | pre-merge |
| O3 | `test_two_rounds_ask_and_send_once`, `test_a_project_whose_round_is_held_is_left_alone`, `test_an_item_changed_during_the_provider_call_is_kept`, `test_an_item_whose_hand_over_is_claimed_is_left_alone` | pre-merge |
| O4 | `test_a_failing_project_does_not_stop_the_others` | pre-merge |
| O5 | `test_follows_with_auto_fix_off_and_starts_nothing` | pre-merge |
| O6 | `test_a_delivered_pull_request_is_never_declined`, `test_nothing_is_declined_on_a_list_that_was_cut_off`, `test_a_provider_error_keeps_the_items_as_they_are`, `test_a_rest_pull_request_is_found` | pre-merge |

## Steps

1. Tests, then the providers, the tracker, the round lock, `config.py` and
   `main.py`.
   Red line: nothing here starts an agent, a build or a paid run, every
   transition goes through the hand-over claim, and no status another writer set
   is overwritten.
   - Deps: none.
   - Traps: the provider files must stay byte-equal to the hub's, so
     `ruff format` must not be run on them.
   - Skills: none.
2. `.env.example`, the environment reference, `CHANGELOG.md`.
   - Deps: 1.
   - Traps: the changelog has more than one "### Fixed" heading.
   - Skills: none.

## Tests

`tests/test_delegation_follow_1979.py`, and every test file that names a changed module.

## Rollback

Set `APP_DELEGATION_FOLLOW_INTERVAL_MINUTES=0`, or revert the commit. No stored
format changes; items already moved to `in_review` or `declined` stay so.

## Deviations

None yet.

## Evidence

- 1 red: `pytest tests/test_delegation_follow_1979.py` with the new tests on dev's code → 26 failed, 3 passed
- 1: `pytest tests/test_delegation_follow_1979.py tests/test_hub_client_copy.py` → 40 passed
- 1: `pytest` on the tests/ files that name delegation, auto_fix, the providers or the settings → 878 passed, 26 skipped
- 1: `pytest` on apps/web-server/tests → 625 passed, 1 xfailed
- 2: CHANGELOG.md
- 2: docs/environment-reference.md
- O1: `pytest tests/test_delegation_follow_1979.py` → 29 passed
- O2: `pytest tests/test_delegation_follow_1979.py` → 29 passed
- O3: `pytest tests/test_delegation_follow_1979.py` → 29 passed
- O4: `pytest tests/test_delegation_follow_1979.py` → 29 passed
- O5: `pytest tests/test_delegation_follow_1979.py` → 29 passed
- O6: `pytest tests/test_delegation_follow_1979.py` → 29 passed

## Review triage

- agy-plan r1: 3 findings
- agy-plan r1 F1 No test shows that a transition takes the hand-over claim => fixed (tests/test_delegation_follow_1979.py)
- agy-plan r1 F2 A merge request GitLab leaves out can hide that the list was cut off => fixed (apps/web-server/server/services/delegation_tracker.py)
- agy-plan r1 F3 A cancelled task is not awaited in a test => fixed (tests/test_delegation_follow_1979.py)
- agy-diff r1: 0 findings
