---
status: approved
issue: 1619
tiers:
  1: "light — one new test file, no product code"
reviewers:
  - codex (diff)
files:
  - plan/2027-01-01-1619-partial-verify-regression-test.md
  - tests/test_replan_partial_verify.py
dependencies: []
---

# Plan: prove that the verify runs after the replan budget is used up

## Why

#1619 symptom 2 (seen on 0.13.1): after `planner_replan_budget_partial_verify` no evaluator ran.
On dev (a4c40340) it does run, inside the server and with a Kubernetes verify Job.
The only test of this path replaces `_advance_to_evaluator` with a mock, so a break would pass CI.

## Proposed outcome

- **O1.** A test fails if the planner's partial-verify path stops starting the verify.

## Design

One test file that starts `schedule_planner(mode="replan")` with the budget used up and one committed test.
Real: planner, hand-over, evaluator, job dispatch, `verify_pipeline`. Stubbed: the model session, the test
runner, the workspace packing, the Kubernetes API and the job store session.

- In the server: the evaluator task runs and the status ends `evaluated`.
- Kubejob: one Job is created, nothing runs in the server, and `run_verify_pipeline` ends `triaged*`.

The planner never runs inside a verify Job: the Job runs only `agents.verify_pipeline` (evaluator, triager).

Rejected: a product change (nothing fails on dev). The 0.13.1 cause was not identified; since then #1856
moved the dispatch off the server loop and #1857 fails a verify that was lost.

Limit: the test runs the Job's pipeline in the test process. It does not start a real pod.

## Done when

1. The new test file passes, and both tests fail when `TFACTORY_AUTO_EVALUATE=0`.

## Steps

1. Add `tests/test_replan_partial_verify.py` (draft tried out: two tests; sort imports and format).

## Tests

`pytest tests/test_replan_partial_verify.py`, then `ruff check tests`, `ruff format --check`, ratchet lint.

## Rollback

Delete the test file.

## Deviations

None.

## Evidence

- Draft test on a4c40340: 2 passed. With `TFACTORY_AUTO_EVALUATE=0`: 2 failed.
- Final file: 2 passed. With `planner._advance_to_evaluator` made to return at once: 2 failed (then restored).
- 20 runs with `-n 8`: 2 passed each time.
- With the planner, evaluator, verify-dispatch and dispatch-off-loop tests: 365 passed.
- `ruff check apps/backend tests scripts` and format: clean. Ratchet: no changed files under `apps/backend`.

## Review triage

None yet.
