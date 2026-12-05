---
status: approved
issue: 1610
intent: intent/2026-12-05-1610-failing-output-excerpt.md
---

# Spec: Show the real failing output next to the judge's rationale

## Design

Take the issue's second option: a deterministic excerpt appended after the judge has written its reasons. No prompt changes, so no LLM eval is needed.

1. **Excerpt helper** in `apps/backend/agents/evaluator.py`, next to `_persist_run_output` (which already writes the same data to `findings/lane_runs.json`): `_failing_output_excerpt(stability) -> str | None`.
   - Input: a bundle's `StabilityResult` (or `None`). Uses the first run with `returncode != 0`; returns `None` when there is none.
   - Text: `stdout_tail` then `stderr_tail` of that run, each cut to the last `_RUN_TAIL_CHARS` and passed through `scrub_log_text` **before** any line is picked or cut, exactly as `_persist_run_output` does.
   - Lines: stripped, non-empty. Pick the first 3 that match a failure marker (`--- FAIL`, `FAIL`, a word ending in `Error`, `assert`, `panic`, `_test.go:<n>:`); if none match, the last 3 lines.
   - Output: the picked lines joined with ` | ` on one line (a reason is rendered as one Markdown list item), cut to 400 characters, backticks replaced by `'`, then wrapped in one pair of backticks. `None` when there are no lines.
   - The code span makes the PR comment and hand-back Markdown show the output literally: test output is untrusted text and must not render as links, HTML or `@mentions`.
2. **Hook** in `_enrich_evaluator_verdicts` (`evaluator.py`), right after the `enrich_verdicts(...)` call. For each verdict dict, look up its bundle by `test_id` and, when the helper returns an excerpt, call `add_system_reason(verdict, f"failing run output: {excerpt}")`.
   - This function is the one place both the first judge pass (`_run_evaluator_session`) and the regeneration pass (`_judge_replacements`) go through with the bundles in scope, so both get the line with their own evidence.
   - It runs after `enrich_verdicts` because the #629 classifier there replaces all reasons with `set_system_reasons`; appending earlier would lose the excerpt.
   - A verdict whose `test_id` is not a string is skipped (the validator allows it; a list would be unhashable), the same guard `enrich_verdicts` uses.
   - It is wrapped like the contract-scope block below it: an exception is logged and swallowed unless `strict=True`.
3. **No renderer change.** `agents.confidence.reason_lines` already tags the line `system`; `triage_report._candidate_md_block` prints it as `measured:` and `handback/request.py` sends it as `{"text", "source": "system"}`. Neither `handback-triage-contract.v1.schema.json` nor `evaluator_verdicts.py` caps the number or length of reasons (checked: no `maxItems`/`maxLength` on reasons).
4. **Tests** added to `tests/test_run_output_persistence.py`, reusing its `_Bundle` stand-in.

The line says "failing run output", not "this test's failure": in lanes where one shared run is attributed per class or per file (`_per_class_stability`, the bats path), the tail is the whole run's output.

## Alternatives rejected

- **Feed the output into the judge prompt and require a quote** (the issue's first option): changes judge behaviour, needs an eval; the issue itself defers it.
- **Edit `prompts/evaluator.md` to allow raw stdout in model reasons**: same reason, and it would blur the model/measured split #1195 introduced.
- **Hook in `run_evaluator` after `_run_evaluator_session`**: verdicts are already written and the Triager already scheduled by then; regeneration rows would be missed.
- **Render the excerpt in `triage_report.py` from `lane_runs.json`**: three renderers (report, PR comment, hand-back) would each need the change; a system reason reaches all three for free.
- **Go-only marker matching**: the same contradiction can happen in any lane; the marker list plus the last-lines fallback is lane-agnostic.
- **Filter the excerpt to lines naming the test's file**: more code, lane-specific naming rules; the honest label covers it.

## Risks

- Publication policy (owner must acknowledge before merge): the excerpt goes where reasons already go — triage report, PR comment, hand-back, the regeneration brief, the replacement judge's prompt and the copied original row in `verdicts.json`. This **widens** what is published: today the only output line in reasons is `failure_detail` (#892), which extracts `ImportError`/`ModuleNotFoundError` lines only. The excerpt is scrubbed with `scrub_log_text`, which masks key-shaped secrets and `KEY=value` assignments; a bare secret printed with no key name (`Error: s3cr3tvalue`) is not recognisable and would be published. The issue asks for exactly this output beside the rationale, so the design keeps it; the residual risk is the owner's to accept at PR review.
- Hand-back Markdown joins all measured reasons on one line with `; ` (`handback/render.py:28`). If an earlier measured reason holds an odd number of backticks, it can pair with the excerpt's opening backtick and the excerpt is no longer a code span there. The PR comment renders each reason as its own list item and is not affected. Fixing the join belongs to `handback/render.py` and is left out; the hand-back is read by AIFactory's fixer, not rendered publicly.
- Shared-run lanes may quote another test's failure line in the excerpt. Mitigated by the label; `lane_runs.json` has the full tail.
- The regeneration brief (`Rejection reasons: ...`) and `regeneration_plan` rows now include the excerpt. It is scrubbed and bounded; it gives the regenerator real output, but it is new prompt input for that pass.
- `triager._extract_candidate_ac` falls back to the first reason starting with `AC`. The fixed prefix `failing run output:` keeps the new line from matching.
- Existing tests that assert an exact `reasons` list for a verdict with failing runs would need the extra line; none were found (`tests/test_evaluator*.py`, `tests/test_verdict_vote.py` use passing or runless bundles), to be confirmed by the test run.
- Source-suite verdict rows (`source_verdict`) do not pass through `_enrich_evaluator_verdicts` and get no excerpt; they are already fully system-written.

## Verification

- New unit tests: a failing Go-style run (`--- FAIL: TestRunTotal` plus an assertion line) with a model reason claiming duplicate `_tfgen1_test.go` declarations gains exactly one `system` reason quoting the `--- FAIL` line; `reasons_source` stays aligned; a secret assignment on a quoted line is masked while the line is kept; a passing test gains nothing; the line is bounded; output without markers falls back to its last lines; the excerpt survives the #629 classifier replacing the model reasons; Markdown in the output stays inside one code span in the rendered report; a row with a non-string `test_id` does not stop later rows; with several runs the first failing one is used, stdout before stderr, at most three lines.
- `apps/backend/.venv/bin/pytest tests/test_run_output_persistence.py tests/test_reason_provenance.py tests/test_triage_report.py tests/test_triager.py tests/test_evaluator.py tests/test_evaluator_regeneration.py tests/test_verdict_vote.py -q` passes from the repo root.
- `ruff check` and `ruff format --check` on the two touched files.
