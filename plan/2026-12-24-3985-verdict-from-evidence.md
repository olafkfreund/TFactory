---
status: draft
issue: 3985
tiers:
  1: "standard: a local change to how one verdict file is filled in; it changes verdict outcomes and what the judge may write; new regression tests"
  2: "light: a changelog line and one guide paragraph"
reviewers:
  - agy (plan)   # does any lane lose a fair accept, is anything else the model's claim
  - agy (diff)   # the two callers of the enrich step and the changed test fixture
files:
  - plan/2026-12-24-3985-verdict-from-evidence.md
  - apps/backend/agents/evaluator.py
  - tests/test_verdict_from_evidence.py
  - tests/test_evaluator_regeneration.py
  - guides/testing-model.md
  - CHANGELOG.md
dependencies: []
---

# Plan: the verdict text reports recorded runs (Factory#3985)

## Why

The hub half of Factory#3985 is merged. This is the TFactory half: the verdict
text must come from records, and a verdict without evidence must not read as
finished.

The verdict text is `findings/triage_report.md`, which is also the pull request
comment (`agents/triage_report.py`, written by `agents/triager.py`
`_render_and_write_report`). The completion event takes its counts from the same
verdicts.

Much of it is already built from records: the bucket counts, test file paths,
delivery result, evidence links, the `flaky history:` line and the
failing-output quote. The judge's reasons are printed as
`model (LLM-authored)`, and `semantic` is by design the model's own judgement.

The rest is not. In `findings/verdicts.json` the judge model can type:

- `signals_summary.stability`, `.mutation` and `.ci_parity`. The Evaluator
  computes them, puts them in the prompt and never writes them back. So a test
  whose stability run never happened can be posted as
  `stability=stable, mutation=killed, ci_parity=yes`, accepted.
- `coverage_new_lines`, `coverage_delta_pct` and `lint_promotion`, which the
  confidence score reads. Coverage is measured later (Factory#1024), after the
  score, and not at all for regenerated tests.
- `red_proof` (kept when that check is off), `test_changes` (kept when nothing
  was declared), `signals_summary.flaky` (kept when there is no history; it
  feeds the score) and `reasons_source`, which prints a model line as
  `measured:`.

Trial on the current code: 8 of the 10 new tests fail. The other two guard
behaviour that must stay.

## Proposed outcome

- **O1.** The signal values in a verdict, and the confidence score built from
  them, come from records; with no record they say so.
- **O2.** A verdict with no recorded stable run is not shown as accepted.
- **O3.** The judge cannot write a field that is shown as measured.

## Design

All decisions below were Decided by the manager on the owner's pre-approval of
2026-12-23.

- In `agents/evaluator.py`, a new
  `_stamp_measured_signals(spec_dir, doc, bundles)` runs in
  `_enrich_evaluator_verdicts` before `enrich_verdicts`. Both callers (first
  vote and regeneration) pass through there, so confidence, the report, the
  gate and the completion counts all see the recorded values.
- `stability` and `mutation` are the bundle result's verdict, else `not_run`.
  `ci_parity` is the bundle's `status` and `lint_promotion` its `summary()`,
  else the key is removed. Coverage is `_measured_coverage` for the bundle,
  else null. The later lane-attribution coverage stamp stays.
- The bundle is found by `test_id`, else through `_resolve_subtask`, so a
  paraphrased id keeps its record (Factory#1258). With neither, the verdict has
  no record.
- A new `_drop_claimed_records(doc)` runs in `_judge_once`, which every judge
  answer passes through. It removes `red_proof`, `test_changes`,
  `reasons_source` and `signals_summary.flaky`, and writes the file back for
  the one-vote path. The vote merge, flaky history and red proof add their own
  afterwards.
- An `accept` whose recorded stability is not `stable` becomes `flag`, with a
  system reason (printed as `measured:`). It works like the existing flaky
  override. It never raises a verdict. A flagged test is still committed for
  review.
- Mutation does not decide this: some lanes never run it (browser, shell).

Rejected: a new finish gate or a copy of the hub's `finish.py` (the report
already is the generated summary); a new signals file (`verdicts.json` is the
record); only labelling the values as the model's claim (an unrun test would
still read as accepted).

Left as they are: the model's reasons and `semantic` value. When nothing is
recorded, `confidence` can be scored from `semantic` alone and read 1.00. The
line shows `not_run` beside it and the verdict is a flag, so this is not
changed here.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 The values are the recorded ones | `tests/test_verdict_from_evidence.py` | pre-merge |
| O2 No accept without a stable run | the same file | pre-merge |
| O3 The judge writes no measured field | the same file | pre-merge |

## Steps

1. `apps/backend/agents/evaluator.py`: add `_stamp_measured_signals` above
   `_enrich_evaluator_verdicts` and call it just before the `enrich_verdicts`
   call there. Add `_drop_claimed_records` above `_judge_once` and call it
   there, then write the file back. Add
   `tests/test_verdict_from_evidence.py` (10 cases: no record and unknown test
   id with the confidence score, recorded values win, a stable accept stays, a
   reject stays, no `signals_summary`, claimed coverage and lint, recorded
   lint, paraphrased id, claimed records through `_judge_once`). In
   `tests/test_evaluator_regeneration.py`, the fixture's first-pass bundles
   give `StabilityVerdict.STABLE` to the ids in `state.accepted`: it marked its
   "passing" test as failing three times, which is now a flag and stops the
   discard rule that needs one accepted test.
   Check: the Tests commands below.
2. `CHANGELOG.md` under `## Unreleased`, `### Fixed`, and one paragraph in
   `guides/testing-model.md` section 5.

## Tests

Run from the repo root with a temporary HOME:

- `pytest tests/test_verdict_from_evidence.py` (old code: 8 fail, 2 pass).
- `pytest tests/test_evaluator*.py tests/test_confidence*.py
  tests/test_quality_gate.py tests/test_lane_progress.py
  tests/test_run_output_persistence.py tests/test_regeneration*.py
  tests/test_triage*.py tests/test_triager*.py
  tests/test_reason_provenance.py tests/test_red_proof*.py`
- `pytest` on `tests/test_ci_native_lane.py`, `test_handback_no_verdict.py`,
  `test_run_guard.py`, `test_services_gate.py`, `test_source_identity.py`,
  `test_source_suite.py`, `test_terminal_completion_wiring.py`,
  `test_verdict_vote.py` and `test_verify_pipeline.py`.
- `ruff check` and `ruff format --check` on the changed Python files.

## Rollback

Revert the commit. No data, setting or format changes. Stored verdicts are not
rewritten.

## Evidence

## Review triage

## Deviations
