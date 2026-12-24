---
status: approved
issue: 3985
spec: spec/2026-12-24-3985-verdict-from-evidence.md
tiers:
  1: "heavy: it protects the verdict against claims the judge model forges"
  2: "light: a changelog line and one guide paragraph"
reviewers:
  - agy (plan)   # does any lane lose a fair accept, is anything else the model's claim
  - agy (diff)   # the allow-list, the failure path and the changed test fixtures
files:
  - intent/2026-12-24-3985-verdict-from-evidence.md
  - spec/2026-12-24-3985-verdict-from-evidence.md
  - plan/2026-12-24-3985-verdict-from-evidence.md
  - apps/backend/agents/evaluator.py
  - apps/backend/agents/val_block.py
  - apps/backend/agents/lane_progress.py
  - tests/test_verdict_from_evidence.py
  - tests/test_evaluator_regeneration.py
  - tests/test_reason_provenance.py
  - tests/test_run_output_persistence.py
  - guides/testing-model.md
  - CHANGELOG.md
dependencies: []
---

# Plan: the verdict text reports recorded runs (Factory#3985)

The verdict text is `findings/triage_report.md`, also the pull request comment.
It is built from `findings/verdicts.json`, which the judge model writes. The
model can type run results, a lane, red proof and more, and they are printed as
measured. This plan reads only the judge's own decision and adds the rest from
records.

## Decisions

All are Decided by the manager on the owner's pre-approval of 2026-12-23.

- Allow-list, not a remove-list. Read in `_judge_once`, which every judge answer
  passes. Kept at top level: `evaluator_version`, `mode`, `generated_at`,
  `verdicts`. Kept per verdict: `test_id`, `test_file`, `verdict`,
  `semantic_relevance` (only `high`, `medium`, `low`), `semantic_notes`,
  `reasons` (one line each, shown as the model's), `spec_contradiction.criterion`,
  `acceptance_criterion` (on `accept` only, a string, one line).
- `acceptance_criterion` stays because the replacement prompt asks for it.
  `split_replacement_quote` rejects every split-evidence replacement without it.
- `signals_summary` is asked for, dropped, and written by code.
- A test reads the asked keys from both judge prompts. A new asked key that is
  not kept fails it.
- A refused judge answer is deleted.
- The code writes `test_id`, `test_file` (relative to the spec folder, as the git
  writer needs), `signals_summary`, and `rationale`,
  `framework`, `language` from the plan subtask.
- A row that names no generated test is removed.
- An `accept` without a recorded `stable` run becomes `flag`.
- `val_block` grades no pass for stability `not_run` or `error`. A reject still
  fails.
- `lane_progress` does not count `not_run` as executed.
- If enrichment raises, delete `verdicts.json` and let the error fail the run.
- Every judged lane records a stability run: unit (Python, Jest, Go, Kotlin,
  Java, shell, Rust) and api run 3 times; browser uses the Nix Job junit (one
  run), else 3 times. A good test stays accepted. Source suite, equivalence,
  ci-native and security rows are written by code and are unchanged. Integration
  and mutation build no test. There is no mobile lane.
- Mutation and coverage do not decide the verdict: some lanes never record them.
- Heavy work: intent, spec and plan.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 Measured values come from records | `tests/test_verdict_from_evidence.py` | pre-merge |
| O2 No pass without a recorded run; unknown tests are not counted | the same file | pre-merge |
| O3 The judge writes only its own decision | the same file | pre-merge |
| O4 A failed enrichment leaves no accept | the same file | pre-merge |

## Steps

1. Code and tests.
   - `apps/backend/agents/evaluator.py`: add `_keep_judge_opinion` above
     `_judge_once`; call it there and write the file back.
     The kept keys are the list under Decisions.
     In `_collect_judge_docs`, delete `verdicts.json` when a call returns no doc.
   - Same file: add `_recorded_signals` and `_stamp_measured_signals` above
     `_enrich_evaluator_verdicts`; call the second before `enrich_verdicts`.
   - Same file, `_run_evaluator_session`: on an enrichment error delete the file
     and re-raise. Take the verdict count after enrichment.
   - `apps/backend/agents/val_block.py`, `_never_executed`: also true for an
     accept or flag with stability `not_run` or `error`.
   - `apps/backend/agents/lane_progress.py`, `derive_lane_progress`: a verdict
     with stability `not_run` does not mark its lane executed. Say so in the
     module docstring.
   - Add `tests/test_verdict_from_evidence.py` (26 cases). It covers both prompts'
     asked keys, and a stamped row through the Triager, its report and the git
     writer (dry run).
   - `tests/test_evaluator_regeneration.py`: the fixture gives
     `StabilityVerdict.STABLE` to the ids in `state.accepted`.
   - `tests/test_reason_provenance.py`: allow `_keep_judge_opinion`, which only
     copies the model's own lines.
   - `tests/test_run_output_persistence.py`: the unusable row is now removed.

   red: `pytest tests/test_verdict_from_evidence.py` on the old code: 22 fail, 4
   pass. The 4 guard behaviour that must stay.

   Check: the Tests commands below.
   Deps: none. Traps: tests need a temporary HOME.
2. `CHANGELOG.md` under `## Unreleased`, `### Fixed`, and one paragraph in
   `guides/testing-model.md` section 5.
   Check: `git diff` of the two files.
   Deps: 1.

## Tests

Run from the repo root with a temporary HOME.

- `pytest tests/test_verdict_from_evidence.py`: 26 pass.
- `pytest tests/test_evaluator*.py tests/test_verdict*.py`: 335 pass, the new
  file included.
- `pytest tests/test_triage*.py tests/test_triager*.py tests/test_handback*.py
  tests/test_backstage_integration.py tests/test_mcp_catalog.py
  tests/test_tests_catalog.py tests/test_browser_verdict_signal.py`: 538 pass.
- `pytest tests/test_git_writer*.py tests/test_regenerate*.py`: 46 pass.
- `pytest` on the confidence, quality gate, val block, lane progress, run, source,
  services gate, completion, pipeline, provenance, reason provenance, red proof,
  regeneration select, equivalence, ci-native, empty verdict and disposable
  target files: 710 pass.
- `ruff check` and `ruff format --check` on the changed Python files.

## Rollback

Revert the commit. No data or setting changes. Stored verdicts are not rewritten.

## Deviations

- From the code review: a judge row gets its generated test's id, or is removed,
  before the votes are merged and not only when the records are added
  (`_keep_generated_tests`). Otherwise an invented test stayed in the vote counts.

## Evidence

- 1 red: `pytest tests/test_verdict_from_evidence.py` with the code of dev → 23 failed, 4 passed
- 1: bcde3a5a
- 1: `pytest` on the test files that name the evaluator, triage, verdicts, regeneration, VAL block or lane progress → 3955 passed, 5 skipped
- 2: guides/testing-model.md
- 2: CHANGELOG.md
- O1: `pytest tests/test_verdict_from_evidence.py` → 27 passed
- O2: `pytest tests/test_verdict_from_evidence.py` → 27 passed
- O3: `pytest tests/test_verdict_from_evidence.py` → 27 passed
- O4: `pytest tests/test_verdict_from_evidence.py` → 27 passed

## Review triage

- agy-plan r1: 5 findings
- agy-plan r1 F1 [blocker] high plan/2026-12-24-3985-verdict-from-evidence.md:62-65 (apps/backend/agents/triager.py:1244-1276, 1945; apps/backend/agents/triage_report.py:555-565, 603-611): `_drop_c => fixed (0bcc038441)
- agy-plan r1 F2 [blocker] high plan/2026-12-24-3985-verdict-from-evidence.md:66-69 (apps/backend/agents/val_block.py:45, 130-134, 165-168, 185-230; apps/backend/agents/triager.py:1532; apps/backen => fixed (0bcc038441)
- agy-plan r1 F3 medium plan/2026-12-24-3985-verdict-from-evidence.md:51-54 (apps/backend/agents/evaluator.py:4295-4300): `_enrich_evaluator_verdicts` is called inside a swallowing `try . => fixed (0bcc038441)
- agy-plan r1 F4 medium plan/2026-12-24-3985-verdict-from-evidence.md:62-65 (apps/backend/agents/evaluator.py:4385; apps/backend/agents/triage_report.py:390): `_drop_claimed_records` says => fixed (0bcc038441)
- agy-plan r1 F5 low plan/2026-12-24-3985-verdict-from-evidence.md:59-61 (apps/backend/agents/evaluator.py:3625-3669, 4295-4302; apps/backend/agents/confidence.py:482-492): `_stamp_measur => fixed (0bcc038441)
- agy-plan r2: 4 findings
- agy-plan r2 F1 [blocker] high spec/2026-12-24-3985-verdict-from-evidence.md:19-30, plan/2026-12-24-3985-verdict-from-evidence.md:35-40 (apps/backend/agents/evaluator.py:3892-3897, 4050-4058; apps => fixed (4b4af624b2)
- agy-plan r2 F2 medium spec/2026-12-24-3985-verdict-from-evidence.md:42, plan/2026-12-24-3985-verdict-from-evidence.md:42 (apps/backend/agents/evaluator.py:1671, 2090, 2111, 2235, 2795,  => fixed (4b4af624b2)
- agy-plan r2 F3 low spec/2026-12-24-3985-verdict-from-evidence.md:51-54 (apps/backend/agents/lane_progress.py:124-129): `lane_progress.derive_lane_progress` marks a lane `"executed"` whe => fixed (4b4af624b2)
- agy-plan r2 F4 low spec/2026-12-24-3985-verdict-from-evidence.md:60 (apps/backend/agents/evaluator.py:1018-1037): Spec states `run_evaluator` records `evaluator_failed` "as it does for  => fixed (4b4af624b2)
- agy-diff r1: 2 findings
- agy-diff r1 F1 medium apps/backend/agents/evaluator.py:3560-3565, 3668-3676, 4496-4549 (also apps/backend/agents/triager.py:806-825; tests/test_verdict_from_evidence.py:293-307): On the => fixed (48af8f8ecc)
- agy-diff r1 F2 low apps/backend/agents/val_block.py:130-133: `_never_executed` compares `summary.get("stability") in ("not_run", "error")` without `.strip().lower()`, unlike `lane_progr => fixed (48af8f8ecc)
