---
status: approved
issue: 1994
tiers:
  1: "standard - narrows one check, with regression checks both ways"
reviewers:
  - agy (diff)   # does it let a test through that leaves out a number of the criterion?
files:
  - plan/2026-12-28-1994-criterion-numbers.md
  - apps/backend/agents/gen_functional.py
  - tests/test_criterion_numbers_1994.py
  - CHANGELOG.md
dependencies: []
---

# Plan: demand only numbers the spec states (#1994)

Decided by the manager on the owner's pre-approval of 2026-12-23.

## Why

The check that a test asserts the numbers of its criterion reads the planner's words. "JUnit 5",
"3 fraction digits" or "MAX_VALUE + 1" then count as numbers of the criterion, and correct tests are
rejected and planned anew at extra cost.

## Proposed outcome

- **O1.** Numbers that only the planner wrote are not demanded.
- **O2.** A number that the cited criterion, or the spec text outside the list of criteria, states is still demanded.
- **O3.** When the cited criterion cannot be found, the check works as before.

## Design

A number in the planner's words counts only if the approved spec states it. The spec is read from the
unchanged intake (`context/aifactory_spec.md`, through `approved_criteria`), without its headings, its
list numbers and the criteria the subtask does not cite. The same text feeds the two-step check that
an expected value may not vanish.

Rejected: only the cited criterion. A worked example in the text or a table would no longer count.

Risk: a planner that cites the wrong criterion loosens the check for that subtask. The verdict still
judges the test against the criterion.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 Numbers that only the planner wrote are not demanded | `test_the_planners_own_numbers_are_not_demanded` | pre-merge |
| O2 A number that the spec states is still demanded | `test_a_number_of_the_spec_is_still_demanded` | pre-merge |
| O3 When the cited criterion cannot be found, the check works as before | the same test, two cases, and `test_without_a_spec_nothing_changes` | pre-merge |

## Steps

1. `apps/backend/agents/gen_functional.py`: `_numbers_of_the_spec`, used in `_criterion_text`; tests; CHANGELOG. → `pytest tests/test_criterion_numbers_1994.py tests/test_literal_gate_waiver.py`
   Deps: none
   Traps: both callers of `_criterion_text`
   Skills: none

## Post-merge

1. Release, then a Java verify over MCP.

## Tests

`pytest tests/test_criterion_numbers_1994.py tests/test_literal_gate_waiver.py tests/test_gen_functional.py tests/test_regenerate_test.py tests/test_criterion_literals.py tests/test_unresolvable_import_report.py` → all pass.

## Rollback

Revert the commit.

## Deviations

- After the diff review the rule is stricter: only a criterion whose number and text match the parsed list
  is left out; indented sub-items, tables and every other line count, however the spec writes the number.
  Any error while reading the spec leaves the check as it was.

## Evidence

- 1 red: `pytest tests/test_criterion_numbers_1994.py` on the code before → 13 failed (it cannot take the spec folder)
- 1: `pytest` on the six files under Tests → 169 passed
- O1: `pytest tests/test_criterion_numbers_1994.py` → pass, part of the 169 above
- O2: `pytest tests/test_criterion_numbers_1994.py` → pass, part of the 169 above
- O3: `pytest tests/test_criterion_numbers_1994.py` → pass, part of the 169 above

## Review triage

- agy-diff r1: 5 findings
- agy-diff r1 F1 [blocker] Sub-items and renumbered criteria drop numbers of the cited criterion => fixed (apps/backend/agents/gen_functional.py)
- agy-diff r1 F2 [blocker] `1300L`, `1_300`, `500ms` or `-5` in the spec are not seen as stated => fixed (apps/backend/agents/gen_functional.py)
- agy-diff r1 F3 An unexpected error switches the check off => fixed (apps/backend/agents/gen_functional.py)
- agy-diff r1 F4 Half of a time or version can become a number => fixed (apps/backend/agents/gen_functional.py)
- agy-diff r1 F5 The guardrail that calls the check is not tested => fixed (tests/test_criterion_numbers_1994.py)
- agy-diff r2: 2 findings
- agy-diff r2 F1 `.5` in the spec is not seen as stated; `1e6` is left as it is, criteria do not use it => fixed (apps/backend/agents/gen_functional.py)
- agy-diff r2 F2 The test passes when one of two numbers is dropped => fixed (tests/test_criterion_numbers_1994.py)
