---
status: approved
issue: 1955
spec: spec/2026-12-25-1955-auto-fix-off-server-check.md
tiers:
  1: "heavy - money: decides whether a poll starts paid runs"
  2: "light - changelog and one OpenAPI description"
reviewers:
  - agy (plan)  # the gate and what it does not cover, before approval
  - agy (diff)  # provider other than the implementer
files:
  - intent/2026-12-25-1955-auto-fix-off-server-check.md
  - spec/2026-12-25-1955-auto-fix-off-server-check.md
  - plan/2026-12-25-1955-auto-fix-off-server-check.md
  - apps/web-server/server/services/auto_fix_service.py
  - apps/web-server/server/routes/auto_fix.py
  - tests/test_auto_fix_round_limit.py
  - techdocs/specs/tfactory-web-api.openapi.json
  - CHANGELOG.md
dependencies: []
---

# Plan: the server checks the Auto-Fix switch (#1955)

Decided by the manager on the owner's pre-approval of 2026-12-23.

The claim holds on current `dev`: `check_new_and_start_all` and `_run_round`
never read `enabled`. With the switch off a poll starts three issues. A page
opened earlier keeps polling, and each delegated start costs money. The change
is the one from PFactory#1299. #1951 edits the same service (only
`start_auto_fix`) and merges first.

Decisions:

- The server reads the saved switch before listing and before every start. Off
  means no list and no start. The answer stays 200 with empty `started`.
- The start already running finishes. The git pull and the delegation tracker
  run as before, so a `check-new` call still advances tasks already handed over.
  A page loaded with the switch off does not poll (as before); the PR text says
  so and that a tracker trigger of its own would be a follow-up.
- One info log line when off at listing, one when a round is stopped.
- `waiting` is listed minus started minus failed.
- A direct `check-new` call obeys the switch too, also on a project that never
  had it on. The one-issue start route does not (manual action).
- No page change.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 a poll with Auto-Fix off lists and starts nothing | `test_a_poll_with_auto_fix_off_starts_none` | pre-merge |
| O2 a running round stops before its next start | `test_switching_auto_fix_off_stops_the_rest_of_a_round` | pre-merge |
| O3 a `check-new` call still advances handed-over tasks | the tracker assertion in `test_a_poll_with_auto_fix_off_starts_none` | pre-merge |

## Steps

1. In `tests/test_auto_fix_round_limit.py` give the `board` project
   `"autoFix": {"enabled": True}` and add the two tests above. In
   `auto_fix_service.py` add, above `check_new_and_start_all`:

   ```python
   def _switched_on(project_id: str) -> bool:
       """Read the saved switch now; a page that is still open may not know it changed."""
       return bool((get_config(project_id) or {}).get("enabled"))
   ```

   In `_run_round`: call `check_new_issues` only when `_switched_on`, else keep an
   empty list and log "Auto-Fix is off, nothing listed"; first thing in the start
   loop, when off log "Auto-Fix switched off, round stopped" and `break`; return
   `"waiting": len(new_issues) - len(started) - len(errors)`.
   Verify: the two new tests fail before and pass after.
   Deps: #1951 merged
   Traps: the existing tests need the switch on in their fixture; run tests with a
   temporary HOME
   Skills: none
2. `CHANGELOG.md` (Unreleased, Fixed, above the #1948 entry): the server now
   checks the switch; off lists and starts nothing, also from an old page; a
   running poll stops before its next start and `waiting` counts the rest;
   a `check-new` call still
   advances delegated tasks, but a page loaded with the switch off does not poll; a script calling `check-new` with the switch
   never on now starts nothing; the one-issue start still works. In the
   `check-new` docstring in `routes/auto_fix.py` and the same description in
   `techdocs/specs/tfactory-web-api.openapi.json` add, after the first line:
   "With Auto-Fix switched off nothing is listed or started (#1955)."
   In the #1948 changelog entry, the sentence on waiting issues becomes: "Waiting
   issues start only on a later poll while Auto-Fix New is on: every 5 minutes or
   on Refresh with the project's GitHub Issues page open, or on a direct
   `check-new` call."
   Verify: `git diff` shows the three; the JSON loads.
   Deps: 1
   Traps: none
   Skills: none

## Tests

- `pytest tests/test_auto_fix_round_limit.py tests/test_auto_fix_pull_on_poll.py
  tests/test_delegation_v1_gaps.py tests/test_delegation_planner_failure.py
  tests/test_string_identifier.py tests/test_project_clone_pod_token.py
  tests/test_git_provider_base_url_guard.py`
  (`test_delegation_planner_failure.py` arrives with #1951; leave it out before
  that merge)
- ruff check and ruff format on the changed Python files. Ruff already reports
  one `datetime.UTC` finding in the service on `dev`.

## Rollback

Revert the merge commit. No data, schema or setting change.

## Deviations

## Evidence

- 1 red: `pytest tests/test_auto_fix_round_limit.py` with dev's code → 3 failed, 13 passed
- 1: `pytest` over the Auto-Fix and delegation tests → 177 passed
- 1: `gates (ruff and mypy ratchets, constructs)` → no changed file regressed
- 2: CHANGELOG.md
- O1: `pytest tests/test_auto_fix_round_limit.py` → passed
- O2: `pytest tests/test_auto_fix_round_limit.py` → passed
- O3: `pytest tests/test_auto_fix_round_limit.py` → passed

## Review triage

- agy-plan r1: 2 findings
- agy-plan r1 F1 the dependencies field does not name #1951 => rejected: that field lists files that add a dependency; the order is in the step, and #1951 is merged
- agy-plan r1 F2 the test covers only a switch set to off => fixed (tests/test_auto_fix_round_limit.py::test_a_poll_with_auto_fix_off_starts_none)
- agy-diff r1: 1 finding
- agy-diff r1 F1 the changelog holds a cut copy of the #1948 text and leaves the old one => fixed (CHANGELOG.md)
