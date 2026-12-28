---
status: approved
issue: 2004
tiers:
  1: "standard - local grading logic with a regression check"
reviewers:
  - agy (plan)   # second view on what counts as "ran and failed"
  - agy (diff)   # the implementer's blind spots
files:
  - plan/2026-12-28-2004-failing-test-not-verified.md
  - apps/backend/agents/stability_runner.py
  - apps/backend/agents/evaluator.py
  - apps/backend/agents/confidence.py
  - apps/backend/agents/ac_fidelity.py
  - apps/backend/agents/traceability.py
  - apps/backend/agents/triager.py
  - tests/test_failing_test_not_verified.py
  - CHANGELOG.md
dependencies: []
---

# Plan: a criterion with a test that fails every run is not verified

## Why

`_ac_status` (`agents/ac_fidelity.py`) returns `verified` as soon as one test is accepted. A second test of
the same criterion that ran and failed every time changes nothing, so the table says "Verified 6/6" while the
product breaks one criterion.

## Proposed outcome

- **O1.** A criterion with a test that ran and failed an assertion in every run is `unverified`, and the table names that test.
- **O2.** An import or collection error, a flaky test, a lint reject, a test that never ran, and a rejected version that was
  replaced by an accepted regeneration change nothing. `unverifiable` stays `unverifiable`.

## Design

Decided by the manager on the owner's pre-approval of 2026-12-23.

- The signal: `StabilityResult.ran_and_failed` is true when `failure_kind == "assertion"` and every run's own
  output counts a failed test ("1 failed", or Maven's "Tests run: N, Failures/Errors"). The kind alone is not
  enough: a Gradle compile error prints "BUILD FAILED" and is classed `assertion`.
- It is stored as `signals_summary.ran_and_failed` in `apply_consistent_fail_reason`, where the reason is
  decided. `signals_summary` is rebuilt from measurements just before, so the judge cannot set it.
- The rule reads that key, whatever the verdict label: `unverifiable` first, then a failed test gives
  `unverified`, then the rule as before. The entry gets `failing_tests: [test ids]`.
- No new grade. A replaced regeneration is already removed from the verdict rows.
- Readers:
  - `ac_fidelity.{json,md}` (also what the portal serves): grade, counts, `all_acs_verified`, a
    `summary.failing_tests` count when nonzero, one line naming each failing test.
  - `traceability.py`: the row becomes `failed` (VAL-0), also when another planned test was never generated.
  - Triager: copies `signals_summary` into the ledger rows; the "0/N verified" warning names failing tests
    instead of saying no test exercises a criterion.
  - `val_block.py` and handback: no change; they read verdicts and levels, not the ledger.
- Limits: a runner whose failure is not classed `assertion` (typically Jest, Go) changes nothing, as before.
  Source-suite rows carry no stability signal and change nothing.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 A test failing every run takes `verified` away and is named | `tests/test_failing_test_not_verified.py` | pre-merge |
| O2 Every other case changes nothing | the same file | pre-merge |

## Steps

1. Tests first, then the signal, the rule, its readers and the CHANGELOG entry.
   → `pytest tests/test_failing_test_not_verified.py`
   Deps: none
   Traps: a compile error classed `assertion`; a lost or unfinished run; a judge-written key
   Skills: none

## Tests

`tests/test_failing_test_not_verified.py` and every test file naming a changed module → all pass.

## Rollback

Revert the commit. Old `verdicts.json` files have no key and grade as before.

## Deviations

None yet.

## Evidence

- 1 red: `pytest tests/test_failing_test_not_verified.py` with the code of dev → 15 failed, 1 passed
- 1: `pytest tests/test_failing_test_not_verified.py` → 16 passed
- 1: `pytest -n 6` over every root test file that names a changed module → 2078 passed, 1 skipped
- 1: `python3` with the new pattern on the stored output of `java-money-verify-20261228c` → all three runs of the failing test are recognised
- O1: `pytest tests/test_failing_test_not_verified.py` → 16 passed
- O2: `pytest tests/test_failing_test_not_verified.py` → 16 passed

## Review triage

- agy-plan r1: 3 findings
- agy-plan r1 F1 A test and its retry in one phase are named and counted twice => fixed (apps/backend/agents/ac_fidelity.py)
- agy-plan r1 F2 The table leaves out a failing test that is flagged and locked by a person, traceability does not => rejected: a test that fails every run is rejected, not flagged, and a lock is a person's own decision about that test
- agy-plan r1 F3 No test for a flagged failing test and one that never ran => fixed (tests/test_failing_test_not_verified.py)
- agy-diff r1: 0 findings
