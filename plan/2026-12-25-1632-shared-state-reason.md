---
status: approved
issue: 1632
tiers:
  1: "standard - a new branch in the verdict reasons with a regression test"
  2: "light - two prompt blocks, checked by the test of step 1"
reviewers:
  - agy (plan)  # independent check of the signature and the wording
  - agy (diff)  # a provider other than the implementer
files:
  - plan/2026-12-25-1632-shared-state-reason.md
  - apps/backend/agents/evaluator.py
  - frameworks/karate/descriptor.yaml
  - frameworks/junit/descriptor.yaml
  - tests/test_shared_state_reason.py
  - guides/testing-model.md
  - CHANGELOG.md
dependencies: []
---

# Plan: name shared state when an api test passes once and then fails (#1632)

Refs #1632. The issue stays open: its paid rerun on factory-lab-cloud is the
owner's to start, and this plan starts none.

## Why

- The shared-state guidance of PR #1634 is still in
  `frameworks/pytest/descriptor.yaml` (`context_block`, "Shared state"), and
  `prompts_pkg/prompts.py` injects it for every pytest subtask.
- The other two api-lane frameworks, karate and junit, have no such guidance.
- A pytest api test gets three stability runs against one running service (with
  verify Jobs: one pod, one app boot). A test that leaves data behind then
  passes run 1 and fails later runs.
- Nothing deterministic names that. A `flaky` verdict carries the model's reason
  and one quoted output line. A rejected test's reasons go to the regeneration
  pass and to the hand-back, so a fault in the test can read as a fault in the
  product.

- api is the one evaluated lane where generated tests share a running service
  with a database. functional is graded as unit, integration is cloud checks
  only, and browser tests are out of scope.

## Proposed outcome

- **O1.** A pytest api-lane verdict whose first run passed and that then kept
  failing, with no lost connection seen, carries a system reason listing
  shared state as one possible cause.
- **O2.** Every api-lane framework prompt carries the shared-state guidance.

## Design

Decided by the manager on the owner's pre-approval of 2026-12-23:

- No new run. Use the return codes and output the evaluator already records.
- The signature is: subtask lane `api`, exit codes only 0 and 1, in the order
  pass then fail (`[0,1,1]` or `[0,0,1]`). A recovery (`[0,1,0]`) does not
  count: left-over data does not go away. Exit codes other than 0 and 1 (a killed
  run) do not count. Each failing run must show a pytest result (`N failed` or
  `N error(s)`), so a cut-off run does not count. A failing run that shows a lost
  connection or a client timeout (`requests` or `httpx` names) does not count.
  The measured stability must be `flaky`: a runner error after two runs does not count.
- Add the reason in `_stamp_measured_signals`, tagged `system`, so the triage
  report and the hand-back show it under "Measured". The verdict does not change.
- The wording states the measured fact, then possible causes: a test that is not
  isolated, a product fault on a repeated call, a degraded service, or timing.
  It gives no instruction; the hand-back already says to fix the code under test.
- The existing regeneration pass (`agents/regeneration.py`, rejected `stable` or
  `flaky` tests) puts the row's reasons into the generator's brief, so the new
  reason reaches it. No new retry is added. The brief's text is unchanged.
- Karate and junit get the same rules as pytest, in a few lines each.
- Nothing is truncated or reset in the target's database.

Limits:

- The evaluator runs every api subtask with pytest. A karate `.feature` or junit
  `.java` api test is therefore not executed, fails the same way on every run,
  and never gets the new reason; for those two only the prompt text applies.
  This is older than this plan, is read from code and not run, and may deserve
  its own issue.
- Only state left by the test's own earlier run is named. State left by other
  tests, files or earlier verifies fails run 1 too (`[1,1,1]`) and gets no
  reason; for that only the prompt guidance applies. The issue records no run
  codes, so it is not known which pattern the lab-cloud tests had.
- The codes cannot prove the cause. A service that degrades without a connection
  error still matches.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 Pytest api pass-then-fail verdicts list shared state, others do not | `test_api_pass_then_fail_names_shared_state`, `test_other_patterns_get_no_shared_state_reason`, `test_lost_connection_is_not_blamed_on_shared_state`, `test_cut_off_run_is_not_blamed_on_shared_state`, `test_reason_reaches_the_regeneration_brief` | pre-merge |
| O2 All api-lane prompts cover shared state | `test_every_api_lane_framework_prompt_covers_shared_state` | pre-merge |

## Steps

1. The reason, test first. One commit.
   - `tests/test_shared_state_reason.py` (new).
   - `apps/backend/agents/evaluator.py`: in `_stamp_measured_signals`, after the
     "accept lowered to flag" block (about line 3750), add the reason when
     `subtask.get("lane") == "api"` and the new `_passed_then_failed(stability)`
     is true (the signature under Design).
   - `guides/testing-model.md` section 5: one paragraph. `CHANGELOG.md`: one
     bullet under "Unreleased", "Fixed".
   - Check: the lane cases of the new test.
2. The prompts. `frameworks/karate/descriptor.yaml` (before "Do NOT") and
   `frameworks/junit/descriptor.yaml` (before "Coverage"): a "Shared state"
   block. Check: the descriptor case of the new test and
   `tests/test_framework_registry.py`.

## Tests

`tests/test_shared_state_reason.py`, 15 cases. In a trial of this design 4 fail on
the current code (both pass-then-fail reasons, the brief, the karate/junit
prompts) and all pass with the change. With it, `tests/test_shared_state_reason.py`,
`test_run_output_persistence.py`, `test_framework_registry.py`,
`test_evaluator.py`, `test_evaluator_regeneration.py`,
`test_evaluator_java_lane.py`, `test_confidence.py`,
`test_verdict_from_evidence.py`, `test_verdict_vote.py` and
`test_reason_provenance.py` and `test_gen_functional_prompts.py` gave 481 passed.

## Rollback

Revert the commits. No stored format changes.

## Deviations

## Evidence

- 1 red: `pytest tests/test_shared_state_reason.py` on dev's code → 6 failed, 11 passed (the 11 are cases that must get no reason)
- 1: `pytest` on the eleven files under Tests → 582 passed
- 1: f7ece303
- 2: frameworks/karate/descriptor.yaml
- 2: frameworks/junit/descriptor.yaml
- O1: `pytest tests/test_shared_state_reason.py` → 17 passed, with test_api_pass_then_fail_names_shared_state
- O2: `pytest tests/test_shared_state_reason.py` → 17 passed, with test_every_api_lane_framework_prompt_covers_shared_state

## Review triage

- agy-plan r1: 5 findings
- agy-plan r1 F1 a setup error prints "1 error", not "errors" => fixed (tests/test_shared_state_reason.py)
- agy-plan r1 F2 a runner error after two runs matches the codes => fixed (apps/backend/agents/evaluator.py)
- agy-plan r1 F3 test that the verdict stays and the text also names a product fault => fixed (tests/test_shared_state_reason.py)
- agy-plan r1 F4 the JUnit text should be limited to the api lane => fixed (frameworks/junit/descriptor.yaml)
- agy-plan r1 F5 the prompt test comes before the prompt edit => rejected: both steps go in one commit, so no commit is left failing
- agy-diff r1: 5 findings
- agy-diff r1 F1 "0 failed" counts as a failure, and the two outputs are joined without a break => fixed (apps/backend/agents/evaluator.py)
- agy-diff r1 F2 no test that the reason is tagged as measured => fixed (tests/test_shared_state_reason.py)
- agy-diff r1 F3 the prompt test checks only the heading => rejected: it guards that a new framework gets the block; its wording is for review
- agy-diff r1 F4 cleanup after a failure is not mentioned in the new blocks => fixed (frameworks/karate/descriptor.yaml)
- agy-diff r1 F5 the plan's Tests text has the trial's counts => rejected: it describes the trial; Evidence has the counts of the branch
