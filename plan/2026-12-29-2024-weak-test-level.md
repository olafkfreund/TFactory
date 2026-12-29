---
status: approved
issue: 2024
tiers:
  1: "standard — one rule in the level grading, with regression tests"
reviewers:
  - codex   # diff review: a level must never read as passed without proof
files:
  - plan/2026-12-29-2024-weak-test-level.md
  - apps/backend/agents/val_block.py
  - tests/test_val_block.py
  - CHANGELOG.md
dependencies: []
---

# Plan: a weak test is no failure of the app

## Why

A generated test that passes against the app is rejected when a mutation survives it. The level then
reads as failed, as if the app were wrong.

## Proposed outcome

- **O1.** A test that passed and was rejected only for a surviving mutation does not fail its level.
- **O2.** A level with no other test is `not_run`, and a test that failed still fails its level.

## Design

A verdict counts as weak when it is `reject`, its stability is `stable` and its mutation is
`survived`. The level leaves weak tests out, and its reason names how many. The verdict itself, the
report and the ledger of the criteria do not change: a criterion with only a weak test stays unproven.

Rejected: leaving out a failing test when the judge calls its expectation wrong. The judge can be
wrong, and a real defect would then read as a pass.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 a weak test does not fail the level | `tests/test_val_block.py` | pre-merge |
| O2 no proof is no pass | `tests/test_val_block.py` | pre-merge |

## Steps

1. `val_block.py`: the weak label in `build_verification_block` and `_level_status` → verify by `pytest tests/test_val_block.py`
   Deps: none
   Traps: VAL-0 stays passed, because the test did run.
   Skills: none

## Tests

The command of the step, then the whole suite in CI.

## Rollback

Revert the commit.

## Deviations

- Step 1: a flagged test that failed in every run counts as failed. Without the weak test beside it, it
  would now be the only proof of the level.

## Evidence

- 1: `pytest tests/test_val_block.py and the other tests that use the level block` → 190 passed
- 1 red: `pytest tests/test_val_block.py before the change` → 3 failed, 19 passed
- O1: tests/test_val_block.py
- O2: tests/test_val_block.py

## Review triage

- codex r1: 3 findings
- codex r1 F1 [blocker] a flagged test that failed could prove the level => fixed (apps/backend/agents/val_block.py)
- codex r1 F2 a stored verdict named "weak" was left out => fixed (apps/backend/agents/val_block.py)
- codex r1 F3 the reason of a failed level left out the weak tests => fixed (apps/backend/agents/val_block.py)
