---
status: approved
issue: 2094
tiers:
  1: "standard, local change to one result file and its reader, with regression tests"
files:
  - plan/2027-01-02-2094-stale-deploy-result.md
  - apps/backend/agents/deploy_lane.py
  - apps/backend/agents/deploy_policy.py
  - apps/backend/agents/evaluator.py
  - apps/backend/agents/handback/rerun.py
  - apps/backend/agents/triage_report.py
  - apps/backend/agents/triager.py
  - tests/test_deploy_lane.py
  - tests/test_deploy_policy.py
  - tests/test_handback_rerun.py
  - tests/test_triage_report.py
  - CHANGELOG.md
dependencies: []
reviewers:
  - codex   # diff review, default of agent-team mode
---

# An evaluation uses only its own deploy result

## Why
The deploy lane writes `findings/deploy_verification.json` and the triage reads it. Nothing removes the file. When a later
evaluation of the same task has no deploy result, because the lane failed or never ran, the old file counts for the new
commit. Nothing says that the lane failed: the error is swallowed without a log line.

## Proposed outcome
- **O1.** A deploy result of an earlier evaluation never counts for a later one, also when the new one stops early.
- **O2.** A required deploy without a result is not proven, and the triage report and the completion event say why.
- **O3.** A change that needs no deploy check is reported as before.

## Design
One function, `reset_deploy_verification`, removes the file. When the contract requires the lane, it then writes a record
that holds only a reason ("no result from this evaluation"). It runs at three points:

- when a rerun starts, so a run that stops before the evaluator, or a Job that dies, has no old result;
- when the evaluator starts, next to the line that removes the old verdicts (#1866). The run without a Job has no deploy
  lane, so this is the only point that covers it;
- when the deploy lane starts.

A record, not only a deletion: a verify Job sends its files back by copying them over the old ones, so a file that is
only deleted in the Job would still be there afterwards.

When the lane ends with an error, the record names the kind of error and the log has the rest. The message itself stays
out of the record, because it can hold a command line. The gate already treats a file without `levels` as no proof; it
now adds the reason. The triage report gets a section "Deploy not proven", only in this case.

Rejected: comparing a commit or run number in the file (more code, and old files have none).

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 no old result | tests for error, early stop, not required any more, rerun | pre-merge |
| O2 reason shown | tests on the gate and on the report | pre-merge |
| O3 as before | the existing tests, and one on the report | pre-merge |

## Steps
1. Tests (red), then the change. Check: the test files above, then the suite.
   Deps: none

## Tests
The tests above and the whole suite.

## Rollback
Revert the commit. A record without `levels` is no proof for the old code either.

## Deviations
- `tests/test_handback_rerun.py` was missing from the file list; it has the test for the rerun.
- After the review: the result is also dropped when a correction moves the task to another commit (`advance_to_fix`).
- `deploy_lane.py` imports `deploy_policy` at the top (CodeQL): the error handler also needs it, and there is no import cycle.

## Evidence

- 1 red: the four test files below → 10 failed, 124 passed
- 1: `pytest tests/test_deploy_policy.py tests/test_deploy_lane.py tests/test_handback_rerun.py tests/test_triage_report.py`
  → 134 passed
- 1 whole suite without `tests/docker`: 10428 passed, 93 skipped, 7 xfailed, 1 xpassed
- O1: tests/test_deploy_lane.py, tests/test_handback_rerun.py
- O2: tests/test_deploy_policy.py, tests/test_triage_report.py
- O3: tests/test_triage_report.py

## Review triage

- codex-diff r1: 2 findings
- codex-diff r1 F1 [blocker] a refused correction reports the result of the commit before => fixed (apps/backend/agents/handback/rerun.py)
- codex-diff r1 F2 a folder in the place of the file stops the evaluation => rejected: nothing makes a folder there, and a result that cannot be removed must not count
