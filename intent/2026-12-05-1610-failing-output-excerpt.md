---
status: approved
issue: 1610
author: Olaf Krasicki-Freund
---

# Intent: Show the real failing output next to the judge's rationale

## Problem

A verdict's `reasons` are written by the judge LLM from the candidate verdict, not from what the test printed. Re-verifying `olafkfreund/factory-lab-go` (task `wc-go-pr1-lab-gob-20261119`, TFactory 0.13.0) the triage rationale for a Go test claimed duplicate `_tfgen1_test.go` declarations, while the lane output showed four assertion failures in `run_total_test.go`. A reader of the triage report, the PR comment or the hand-back has no way to see that the rationale contradicts the output without opening `findings/lane_runs.json` in the workspace.

## Proposed outcome

Every verdict whose test had a failing run carries one extra reason line, written by code and not by the model, that quotes a short excerpt of that run's output (for example the `--- FAIL` line and the assertion line). The triage report, PR comment and hand-back already label such lines `measured:` beside `model (LLM-authored):`, so a wrong rationale is visibly contradicted where it is read. This holds for every lane, not only Go.

## Affected users and systems

- TFactory Evaluator (`apps/backend/agents/evaluator.py`), which writes `findings/verdicts.json`.
- Readers of the triage report, the PR comment and the AIFactory hand-back (`failing_tests[].reasons[]`), which gain one line per failing test.
- The regeneration brief, which already receives a rejected test's reasons and so also receives the excerpt.

## Constraints

- Must not change `prompts/evaluator.md` or any judge prompt behaviour: that needs its own eval (the issue says so).
- Must keep `reasons_source` index-aligned with `reasons`; deterministic lines go through `agents.confidence.add_system_reason` (`tests/test_reason_provenance.py` enforces it).
- The excerpt must be secret-scrubbed with the shared `scrub_log_text` and bounded in length, because test output echoes the environment.
- A failure to build the excerpt must never fail the evaluator run.
- Passing tests get no extra line.

## Open questions

None. The owner pre-approved this wave's documents unseen (2026-12-05).
