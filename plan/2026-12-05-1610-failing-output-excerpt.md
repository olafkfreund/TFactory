---
status: approved
issue: 1610
spec: spec/2026-12-05-1610-failing-output-excerpt.md
coders:
  1: claude # Fable-only wave; independent: the tests fail on their own before step 2.
  2: claude # Fable-only wave; heavy: moves test output into PR comments and hand-backs.
  3: claude # Fable-only wave; runs after 1 and 2 by the same team.
tiers:
  1: "standard — new regression tests in an existing test file"
  2: "heavy — scrubbed test output reaches PR comments and hand-backs (secret exposure path)"
  3: "light — run the existing suites and linters, no edits expected"
reviewers:
  - codex (plan) # Check hook point, ordering against the #629 classifier, and line references.
  - codex (diff) # Independent check of scrubbing, bounds and provenance alignment.
files:
  - apps/backend/agents/evaluator.py
  - tests/test_run_output_persistence.py
  - plan/2026-12-05-1610-failing-output-excerpt.md
dependencies: []
---

# Plan: Show the real failing output next to the judge's rationale

Issue #1610: a Go verdict's rationale (LLM-written) claimed duplicate `_tfgen1_test.go` declarations while the lane output showed assertion failures in `run_total_test.go`. Approved decisions, complete here:

- Deterministic fix only. Do **not** edit `apps/backend/prompts/evaluator.md`, any prompt builder, `triage_report.py`, `triager.py`, `confidence.py` or `handback/`.
- For every verdict whose bundle has a run with `returncode != 0`, append exactly one reason through `agents.confidence.add_system_reason`: `failing run output: <excerpt>`. Lane-agnostic.
- Excerpt: first failing run; `stdout_tail` then `stderr_tail`, each cut to its last `_RUN_TAIL_CHARS` and scrubbed with `scrub_log_text` before anything else; stripped non-empty lines; the first 3 lines matching a failure marker, else the last 3 lines; joined with ` | ` into one line; cut to 400 characters; backticks replaced by `'`; wrapped in one pair of backticks so Markdown shows it literally (no links, HTML or `@mentions` from test output).
- Publication policy (owner must acknowledge before merge): the excerpt goes where reasons already go — triage report, PR comment, hand-back, regeneration brief, replacement judge prompt, copied original row in `verdicts.json`. This widens what is published: today the only output line in reasons is `failure_detail` (#892), limited to `ImportError`/`ModuleNotFoundError` lines. `scrub_log_text` masks key-shaped secrets and `KEY=value` assignments; a bare secret with no key name is not recognisable and would be published. The issue asks for this output, so the design keeps it; the PR description must state the risk and ask the owner to accept it before merge.
- Known limit, left out: the hand-back Markdown joins measured reasons with `; ` on one line (`handback/render.py:28`), so an earlier reason with an odd number of backticks can break the excerpt's code span there. The PR comment (one list item per reason) is not affected.
- Hook: inside `_enrich_evaluator_verdicts`, after `enrich_verdicts(...)`. Both judge passes (first pass and regeneration) call this function with their bundles.
- Renderers need nothing: `reason_lines` tags the line `system`, the report prints `measured:`, the hand-back sends `source: system`. No schema caps reasons (checked `apps/backend/contracts/handback-triage-contract.v1.schema.json` and `agents/evaluator_verdicts.py`).
- Accepted side effects: the excerpt appears in the regeneration brief and `regeneration_plan` rows (they copy a row's reasons); in shared-run lanes the excerpt is the run's output, not only this test's, hence the label "failing run output". Source-suite rows are not touched.

Line numbers are for `origin/dev` at `9780e493`.

## Steps

1. `tests/test_run_output_persistence.py` (import on line 13; append after `test_a_passing_test_writes_nothing`, which ends the file at line 90): add tests for the excerpt, reusing `_Bundle` and `_result` from the same file. Add only `_enrich_evaluator_verdicts` to the `agents.evaluator` import (it exists today, so the file still collects) and import `reason_lines` from `agents.confidence`. Do not import the new helper: every test goes through `_enrich_evaluator_verdicts(tmp_path, doc, [bundle])` with `doc = {"verdicts": [{"test_id": "t1", "verdict": "reject", "reasons": [<model text>]}]}`. `PREFIX = "failing run output: "`.
   - `test_a_failing_run_is_quoted_beside_the_model_reason`: one run, `returncode=1`, `stdout_tail="=== RUN   TestRunTotal\n    run_total_test.go:12: got 3, want 4\n--- FAIL: TestRunTotal (0.00s)\nFAIL\n"`, model reason `"duplicate declarations in _tfgen1_test.go"`. Assert the model reason is still first, exactly one reason starts with `PREFIX`, it contains `--- FAIL: TestRunTotal` and `run_total_test.go:12: got 3, want 4`, it has no newline, `reason_lines(verdict)[-1][1] == "system"`, `reason_lines(verdict)[0][1] == "model"` and `len(reasons) == len(reasons_source)`.
   - `test_the_excerpt_masks_a_secret_on_a_quoted_line`: stdout `"--- FAIL: TestX\nError: AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY leaked"`; the added reason contains `Error: AWS_SECRET_ACCESS_KEY=` (the line is kept) and `wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY` is not in `json.dumps(doc)`. This must fail if scrubbing is removed.
   - `test_a_passing_test_gets_no_excerpt`: `returncode=0`, `StabilityVerdict.STABLE`; `reasons` unchanged and no reason starts with `PREFIX`.
   - `test_the_excerpt_is_bounded`: stdout of 10 lines each `"--- FAIL " + "x" * 500`; the added reason is at most `len(PREFIX) + 402` characters (400 plus the two backticks).
   - `test_output_without_markers_falls_back_to_its_last_lines`: stdout `"one\ntwo\nthree\nfour"`, `returncode=127`; the added reason equals ``PREFIX + "`two | three | four`"``.
   - `test_the_excerpt_survives_the_failure_classifier`: `StabilityVerdict.CONSISTENT_FAIL`, one run `returncode=1`, stdout `"E   AssertionError: assert 3 == 4\nFAILED tests/test_x.py::test_total"` (classifies as `assertion`, checked), and the verdict also carries `"signals_summary": {"stability": "consistent_fail"}`. Assert the model reason is gone, `reasons` has exactly 2 lines, the first starts with `consistent test failure`, the last starts with `PREFIX` and contains `AssertionError`, and `reasons_source == ["system", "system"]`. This catches an excerpt appended before `enrich_verdicts`.
   - `test_markdown_in_the_output_stays_literal`: stdout ``"Error: [x](https://example.com) @someone `tick`"``; the added reason is ``PREFIX + "`Error: [x](https://example.com) @someone 'tick'`"`` — one code span, no backtick inside it. Then render the verdict through the report path: build a `TriageCandidate` the way `_cand` does in `tests/test_triage_report.py:37-48`, call `agents.triage_report._candidate_md_block(candidate)`, and assert the output has the line ``"  - measured: " + PREFIX + "`Error: [x](https://example.com) @someone 'tick'`"`` exactly, with the model reason on its own `  - model (LLM-authored): ` line.
   - `test_a_row_with_an_unhashable_test_id_does_not_stop_later_rows`: `doc["verdicts"] = [{"test_id": ["bad"], "verdict": "reject", "reasons": ["m"]}, {"test_id": "t1", "verdict": "reject", "reasons": ["m"]}]` with the failing `t1` bundle; the first row gains nothing, the second gains the `PREFIX` line.
   - `test_the_first_failing_run_is_used_stdout_first_three_lines`: `StabilityVerdict.FLAKY` with runs `[StabilityRun(returncode=0, stdout_tail="--- FAIL: ignored"), StabilityRun(returncode=1, stdout_tail="noise\n--- FAIL: A\nFAIL one", stderr_tail="panic: boom\nError: four"), StabilityRun(returncode=1, stdout_tail="--- FAIL: later")]`; the added reason equals ``PREFIX + "`--- FAIL: A | FAIL one | panic: boom`"``.
   → verify by `apps/backend/.venv/bin/pytest tests/test_run_output_persistence.py -q` from the repo root: the 4 existing tests pass; the new tests that expect a line fail on their assertions (no `failing run output:` reason yet); `test_a_passing_test_gets_no_excerpt` passes already. Keep this red output for the PR.
   Deps: none
   Traps: run pytest from the repo root with the venv binary, as CI does (`.github/workflows/ci.yml:87`); the worktree has no `apps/backend/.venv`, symlink it from the main clone (`ln -sfn /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv apps/backend/.venv`) and do not commit the link. `_enrich_evaluator_verdicts` reads the contract profile from `spec_dir` in a `try` that only warns when `strict` is false, so `tmp_path` with no files is fine; do not pass `strict=True`. `StabilityResult.failure_kind` is a property computed from the runs (`stability_runner.py:232`), not a constructor argument. Never skip hooks.

2. `apps/backend/agents/evaluator.py`: two edits.
   - After `_persist_run_output` (ends line 3170), add module constants `_EXCERPT_LINES = 3`, `_EXCERPT_CHARS = 400`, a compiled `_FAILURE_MARKER = re.compile(r"--- FAIL|\bFAIL|\w*Error\b|\bassert|\bpanic\b|_test\.go:\d+:")`, and `def _failing_output_excerpt(stability: Any) -> str | None` implementing the excerpt rule above: `None` when `stability` is `None` or has no run with `returncode != 0`; text is `scrub_log_text(run.stdout_tail[-_RUN_TAIL_CHARS:]) + "\n" + scrub_log_text(run.stderr_tail[-_RUN_TAIL_CHARS:])`; `None` when no non-empty line remains; the result is ``"`" + joined[:_EXCERPT_CHARS].replace("`", "'") + "`"``. `re`, `scrub_log_text` and `_RUN_TAIL_CHARS` are already in the module (lines 47, 64, 3129).
   - In `_enrich_evaluator_verdicts` (lines 3599-3653), directly after `enrich_verdicts(doc, flaky_by_test_id, failure_kind_by_test_id)` (line 3642) and before the contract-scope `try`: build `by_id = {b.test_id: b for b in bundles}`; for each `v` in `doc.get("verdicts") or []` that is a dict **and whose `test_id` is a `str`** (the validator accepts a list or object there, `evaluator_verdicts.py:75`, and a list is unhashable; `enrich_verdicts` uses the same guard, `confidence.py:478`), compute `_failing_output_excerpt(getattr(by_id.get(v["test_id"]), "stability", None))` and, when it is not `None`, call `add_system_reason(v, f"failing run output: {excerpt}")`. Wrap the loop in `try/except Exception` that re-raises when `strict` and otherwise logs `_eval_log.warning("failing output excerpt skipped: %s", exc)`, the same shape as the contract-scope block below it.
   → verify by `apps/backend/.venv/bin/pytest tests/test_run_output_persistence.py tests/test_reason_provenance.py -q`: all pass.
   Deps: 1
   Traps: write `reasons` only through `add_system_reason` (already imported, line 60) — `tests/test_reason_provenance.py` parses this file and fails on any direct `["reasons"]` write or `.get("reasons")` followed by a mutation. Scrub the whole tail before picking or cutting lines, so a secret is never cut into a shape the patterns miss. The excerpt must be one line inside one code span: a reason is interpolated raw into the PR comment (`triage_report.py:478-480`) and the hand-back Markdown (`handback/render.py:34`). Keep the literal prefix `failing run output: `: `triager._extract_candidate_ac` (`triager.py:131-135`) takes the first reason that starts with `AC` as the acceptance criterion. Append after `enrich_verdicts`, never before: `apply_consistent_fail_reason` calls `set_system_reasons`, which would discard the line. Do not change `_persist_run_output` or `lane_runs.json`. Other teams are editing `evaluator.py` in this wave: touch only these two places and rebase on `origin/dev` before pushing. No CHANGELOG, version or prompt edits.

3. No file: run the wider suites and linters → verify by
   `apps/backend/.venv/bin/pytest tests/test_run_output_persistence.py tests/test_reason_provenance.py tests/test_triage_report.py tests/test_triager.py tests/test_evaluator.py tests/test_evaluator_regeneration.py tests/test_verdict_vote.py tests/test_evaluator_integration.py -q` (all pass) and `apps/backend/.venv/bin/ruff check apps/backend/agents/evaluator.py tests/test_run_output_persistence.py && apps/backend/.venv/bin/ruff format --check apps/backend/agents/evaluator.py tests/test_run_output_persistence.py`.
   Deps: 1, 2
   Traps: if an existing test fails because it asserts an exact `reasons` list for a verdict with a failing run, update that assertion to expect the extra `failing run output:` line and record the file under `## Deviations` (it is then outside `files:`); do not weaken the new behaviour to keep an old assertion. If `ruff` is not in the venv, use the repo's pre-commit hook result instead and say so in Evidence. The PR description must carry the publication-policy note from the summary above (the excerpt widens what is published; a bare secret is not recognisable by the scrubber) and ask the owner to accept it before merge. This team never merges.

## Post-merge

1. None on the cluster. The next verify run with a failing test shows a `measured: failing run output: …` line in the triage report; the owner may re-verify `olafkfreund/factory-lab-go` to confirm.

## Tests

- `apps/backend/.venv/bin/pytest tests/test_run_output_persistence.py -q` → 13 passed (4 existing + 9 new).
- The step 3 command → all pass, no new warnings from `evaluator.py`.

## Rollback

Revert the implementation commit. No data migration: older and newer `verdicts.json` differ only by one extra reason line, which every reader already tolerates.

## Draft review

Codex plan review (`codex exec --sandbox read-only`, 2026-12-05), round 1: NOT READY, 5 findings. Review output is advice, not approval.

- F1 [blocker] CONFIRMED: `scrub_log_text` leaves a bare value (`Error: syntheticAA11`) intact, and the excerpt is published to the PR comment and hand-back. Round 1 answer (same exposure as `failure_detail`) was wrong, see round 2 F1.
- F2 CONFIRMED: the secret test passed without scrubbing, because the secret line was not selected. Fixed: the assignment now sits on a marker line and the test asserts the line is kept with its value masked.
- F3 CONFIRMED: output joined on one line could still render as Markdown (links, mentions). Fixed in spec and plan: the excerpt is wrapped in one code span with inner backticks replaced; test added.
- F4 (reviewer marked REFUTED against the plan's claim): a module-scope import of the new helper would stop the whole file collecting, so "4 pass, 5 fail" was wrong. Fixed: tests import only the existing `_enrich_evaluator_verdicts`, so the red run fails on assertions.
- F5 CONFIRMED: the Go fixture could not catch an excerpt appended before the #629 classifier. Fixed: `test_the_excerpt_survives_the_failure_classifier` added.
- Claims the reviewer confirmed: both judge passes reach the hook with their own bundles; provenance alignment and renderer labels; no schema cap on reasons; regeneration copies reasons into its brief and plan rows. UNVERIFIED: test results (its sandbox had no writable temp directory).

Round 2: NOT READY, 5 findings. This was the last round allowed for this wave; the fixes below were not reviewed again.

- F1 [blocker] CONFIRMED: `failure_detail` only extracts `ImportError`/`ModuleNotFoundError` lines, so the excerpt does widen what is published; the reviewer asks for an owner decision. Outcome: the false "same exposure" claim is removed from spec and plan; the widened exposure and the scrubber's limit are stated in both; step 3 makes the PR ask the owner to accept it before merge. Not settled by this plan: the design is kept because the issue asks for the failing output beside the rationale, and the approval of this document was given unseen, so the owner's acknowledgement at PR review is the real gate.
- F2 [blocker] CONFIRMED: in the hand-back, measured reasons are joined on one line, so an unmatched backtick in an earlier reason can break the code span. Outcome: partly fixed — the Markdown test now renders through the report path with exact-line assertions, which is the PR comment. The hand-back join case is recorded as a known limit and left out: the fix belongs to `handback/render.py`, outside this issue.
- F3 [blocker] CONFIRMED: a non-string `test_id` (allowed by the validator) would raise in the lookup. Fixed: string guard in step 2 and a test that a later valid row still gets its excerpt.
- F4 CONFIRMED: single-run, stdout-only fixtures could not prove first-failing-run selection, stream order or the three-line limit. Fixed: `test_the_first_failing_run_is_used_stdout_first_three_lines`.
- F5 CONFIRMED: a duplicated fragment at the end of the draft. Fixed.
- Also noted by the reviewer: reasons reach the replacement judge prompt as well; added to the publication list. Test and lint results stayed UNVERIFIED (read-only sandbox had no temp directory).

## Deviations

- Step 1: the new tests share three small helpers in the test file (`_doc`, `_failing`, `_excerpts`) instead of repeating the fixture in each test. Tests whose stability verdict the plan did not fix use `StabilityVerdict.FLAKY`, so the #629 classifier leaves the model reason in place; the unhashable-row test uses stdout `--- FAIL: TestX`.
- Steps 1-3: pytest was run as `env -u PYTHONPATH apps/backend/.venv/bin/pytest …`. The implementer's shell exports a Nix `PYTHONPATH` that shadows the venv's pytest (`ImportError: cannot import name '_console_main'`); CI has no such variable, so the command there is unchanged.
- No existing test needed a changed assertion; no file outside `files:` was touched.
- Step 2, after diff review round 1 (F1): the helper scrubs each tail whole instead of first cutting it to its last `_RUN_TAIL_CHARS`, then removes the truncation marker that capture inserts (`stability_runner._clip` keeps both ends) together with the line before it and the line after it. Both the slice and the capture cut could leave a secret's value without the key name the scrubber needs. New test `test_a_secret_cut_by_the_capture_clip_is_not_quoted` (14 tests in the file, 311 in the step 3 command). Not covered: the Nix lane hands over a `tail` that may already start mid-line with no marker, so its first line cannot be told apart from a whole one.
- Step 2, follow-up to F1: the capture marker and the two lines beside it are now removed before scrubbing, not after. When the kept head ended on `KEY=`, the scrubber took the marker as the value, the marker no longer matched, and the rest of the secret after it was quoted. The same test gained that case (`key_then_cut`); it failed before the change.
- Step 2, after diff review round 2: stdout and stderr are scrubbed separately again (the follow-up above had joined them first), so a `KEY=` at the end of stdout cannot redact the first stderr line. New test `test_a_key_ending_stdout_does_not_redact_the_stderr_failure` (15 tests in the file).
- Step 2, after diff review round 3: the two sides of a capture cut are scrubbed separately as well (split on the cut instead of deleting it), for the same reason inside one stream. The round 2 test gained that case.

## Evidence

Implementer run, 2026-12-05, on `origin/dev` `9780e493`.

- Step 1 (commit `aa2c492f`), red: `pytest tests/test_run_output_persistence.py -q` → exit 1, `8 failed, 5 passed`. The 4 existing tests and `test_a_passing_test_gets_no_excerpt` pass; the 8 tests that expect a line fail on their assertions (no `failing run output:` reason).
- Step 2 (commit `ddcec835`): `pytest tests/test_run_output_persistence.py tests/test_reason_provenance.py -q` → exit 0, `28 passed`.
- Scrubbing check: with `scrub_log_text` removed from the stdout tail, `test_the_excerpt_masks_a_secret_on_a_quoted_line` fails (`1 failed, 12 passed`); restored afterwards.
- Step 3: the eight-file pytest command → exit 0, `310 passed`. `ruff check apps/backend/agents/evaluator.py tests/test_run_output_persistence.py` → exit 0. `ruff format --check` on the same files → exit 0, `2 files already formatted`.
- Ratchet, after committing: `python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts` → exit 0, `ratchet PASSED: no changed file regressed (ruff + mypy)`.
- Pre-commit hook on the step 2 commit: `801 passed, 1 skipped`, `All pre-commit checks passed!`.

## Review triage

Codex diff review (`codex exec --sandbox read-only`, 2026-12-05), round 1: NOT READY. Review output is advice, not approval.

- F1 [blocker] CONFIRMED, reproduced, fixed: an `AWS_SECRET_ACCESS_KEY=` assignment cut by the capture clip or by the helper's own slice lost its key name, and the value was quoted in the excerpt. See Deviations, step 2.
- F2 CONFIRMED, not fixed: an earlier reason with an unmatched backtick can break the code span in the hand-back's joined line (`handback/render.py:28`). Already the plan's known limit; the fix is outside this issue.
- F3 UNVERIFIED: the PR description must state the wider publication and the owner must accept it before merge. Open until the PR exists.
- REFUTED by the reviewer: intent and spec in the diff are workflow files, not a `files:` violation.
- Reviewer confirmed: hook order after the classifier in both judge passes, provenance alignment, the nine tests, the red run against step 1, and the scrub mutation. Its sandbox could not run the 310-test suite.

Round 2 (after commit `abf7aa91`): NOT READY, 1 finding.

- F1 [blocker] CONFIRMED, fixed: scrubbing the joined streams let `Error: API_TOKEN=` on stdout redact the assertion on stderr. See Deviations, step 2, round 2.
- Reviewer confirmed `git diff --check`, ruff check and ruff format. Pytest stayed UNVERIFIED (read-only sandbox).

Round 3 (after commit `48ffb97d`), the last round allowed: NOT READY, 1 finding. The fix below was not reviewed again.

- F1 [blocker] CONFIRMED, fixed: with the cut lines removed, `Error: API_TOKEN=` before the gap redacted an intact assertion after it in the same stream. See Deviations, step 2, round 3.
- Final checks on the fix: the step 3 pytest command, `ruff check` and `ruff format --check` pass (15 tests in the file).
