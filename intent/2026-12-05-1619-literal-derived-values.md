---
status: approved
issue: 1619
author: Olaf Krasicki-Freund
---

# Intent: Count values a generated test derives from its own literals

## Problem

The criterion-literal gate (#888) rejects a generated Python test when a number the criterion states does not appear as a source literal in the test's code. A test that computes the number is rejected although it asserts it. In the run reported in #1619 the criterion said "a title of 101 chars returns 422" and the test built the title as `"a" * (CRITERION_MAX_TITLE_CHARS + 1)` with `CRITERION_MAX_TITLE_CHARS = 100`. The gate reported 101 as missing, four times in a row.

PR #1620 added a waiver: after two literal rejections of one subtask lineage the third test is kept. That stops the loop, but each such subtask still spends two replans from the global budget of 12, and the kept test carries a warning it did not earn.

The second symptom of #1619 (partial verify after the replan budget is spent never runs lanes) is out of scope here. #1620 and #1634 handle it.

## Proposed outcome

- A Python test that derives a criterion value by adding, subtracting or multiplying numeric constants and names bound to numeric constants passes the gate on the first attempt.
- The notes-api test from #1619 passes for the criterion "a title of 101 chars returns 422" without a replan.
- A criterion value that is neither written nor derivable in the test is still rejected. The #888 case (criterion 11.76, test asserts 11.75) stays rejected.
- #1619 closes with the pull request.

## Affected users and systems

- TFactory Gen-Functional: `apps/backend/agents/criterion_literals.py`, used by `apps/backend/agents/gen_functional.py` for the literal gate and for the locked-value check of the two-step generation (#1516).
- Operators of verify runs on Python projects: fewer replans, fewer waiver warnings.
- Go, JavaScript and TypeScript tests are not affected. They keep the text comparison and the waiver.

## Constraints

- Must not weaken #888: an absent, non-derivable value is rejected as before.
- Must keep the waiver in `gen_functional.py` unchanged as the backstop.
- Must not touch the partial-verify path in `apps/backend/agents/planner.py`.
- Python AST path only. No evaluation of generated code: the gate reads the syntax tree and never executes it.
- No cluster change, no deployment step, no new dependency.

## Open questions

None. The value 201 of the same #1619 criterion belongs to a different case (POST success) and is not derivable from the 422 test. Whether to add a rule for it is a design decision for the spec.
