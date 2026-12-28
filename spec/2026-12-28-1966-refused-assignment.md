---
status: approved
issue: 1966
intent: intent/2026-12-28-1966-refused-assignment.md
---

# Spec: a refused assignment is not a delegation (#1966)

Decided by the manager on the owner's pre-approval of 2026-12-23.

## Design

In `services/delegation_runner.py`, `run_delegation`:

- A refusal is `assign_to_user` answering `False` (`answer is False`), or raising
  `NotImplementedError`. Every other answer, `None` included, counts as handed
  over.
- A refusal takes the failed-delegation path of #1951 and #1960:
  `_record_failure` writes the task log, fails the plan and sets the task to
  `human_review` / `errors`; then `PlannerFailedError` carries our fixed text.
  Auto-Fix already marks the entry `failed` with that text, and the start route
  already answers 502 with it. Neither needs a change.
- The log line of this case says "Nobody was assigned", because the plan comment
  may be on the issue. The next run finds it by its marker and does not post it
  again.

## Alternatives rejected

- AIFactory's new exception class and 409: more code, and this repository
  already has one path for a delegation that failed.
- Treating a raised error as handed over: an error is not an answer. It already
  fails the delegation today, and that stays.
- A control to build the task locally: this fork has no coder agent (#1114).

## Risks

- A provider that answers `False` although it assigned would allow a second paid
  run. The shared copy answers `False` only for a shown refusal.
- A raised error after the assignment went through still allows one (unchanged).
- If listing the comments fails on the next try, the comment is posted again
  (unchanged).
- `PlannerFailedError` now also covers a refusal; its name is narrower than that.

## Verification

`tests/test_refused_assignment_1966.py`.
