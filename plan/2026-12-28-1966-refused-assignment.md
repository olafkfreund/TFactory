---
status: approved
issue: 1966
spec: spec/2026-12-28-1966-refused-assignment.md
tiers:
  1: "heavy - money: decides whether a paid run counts as started"
  2: "light - changelog"
reviewers:
  - agy (plan)  # which answers count as refused
  - agy (diff)  # provider other than the implementer
files:
  - intent/2026-12-28-1966-refused-assignment.md
  - spec/2026-12-28-1966-refused-assignment.md
  - plan/2026-12-28-1966-refused-assignment.md
  - apps/web-server/server/services/delegation_runner.py
  - tests/test_refused_assignment_1966.py
  - CHANGELOG.md
dependencies: []
---

# Plan: a refused assignment is not a delegation (#1966)

Decided by the manager on the owner's pre-approval of 2026-12-23.

A refused assignment is ignored, so the task shows as delegated for good.

## Design

As in the spec: `False` or `NotImplementedError` is a refusal and takes the
failed-delegation path; anything else counts.

## Done when

| Outcome | Proven by (`tests/test_refused_assignment_1966.py`) | When |
|---|---|---|
| O1 only a refusal stops the hand-over | `test_a_refusal_is_not_a_delegation`, `test_an_unknown_answer_counts` | pre-merge |
| O2 task and queue item say why | `test_a_refusal_is_not_a_delegation`, `test_auto_fix_marks_it_failed_and_can_start_again` | pre-merge |
| O3 Start works again, one comment | `test_auto_fix_marks_it_failed_and_can_start_again`, `test_start_answers_502_and_can_start_again` | pre-merge |

## Steps

1. Add the tests, then `services/delegation_runner.py`: as in the spec
   (`run_delegation`, a `done` text for `_record_failure`) → verify by the new
   file and the delegation and Auto-Fix tests.
   Deps: none
   Traps: `answer is False`, not a falsy test. No exception text to the caller.
   Skills: none
2. `CHANGELOG.md` (Unreleased, Fixed) → verify by `git diff`.
   Deps: 1
   Traps: none.
   Skills: none

## Tests

`pytest tests/test_refused_assignment_1966.py` and every test file that names
delegation, `auto_fix` or `agent_service`.

## Rollback

Revert the PR. No data migration.

## Deviations

- `_record_failure` picks its closing sentence from the reason instead of a new argument: the lint allows five arguments.

## Evidence

- 1 red: `pytest tests/test_refused_assignment_1966.py` with the new tests on dev's code → 5 failed, 2 passed
- 1: `pytest tests/test_refused_assignment_1966.py` → 7 passed
- 1: `pytest` on the tests/ files that name delegation, auto_fix or agent_service → 476 passed
- 1: `pytest` on apps/web-server/tests → 625 passed, 1 xfailed
- 2: CHANGELOG.md
- O1: `pytest tests/test_refused_assignment_1966.py` → 7 passed
- O2: `pytest tests/test_refused_assignment_1966.py` → 7 passed
- O3: `pytest tests/test_refused_assignment_1966.py` → 7 passed

## Review triage

- agy-plan r1: 1 finding
- agy-plan r1 F1 The no-agent case had an empty error text => fixed (tests/test_refused_assignment_1966.py)
- agy-diff r1: 1 finding
- agy-diff r1 F1 No assertion that the provider's own error text stays out => fixed (tests/test_refused_assignment_1966.py)
