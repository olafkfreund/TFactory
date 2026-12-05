---
status: draft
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
- Excerpt: first failing run; `stdout_tail` then `stderr_tail`, each cut to its last `_RUN_TAIL_CHARS` and scrubbed with `scrub_log_text` before anything else; stripped non-empty lines; the first 3 lines matching a failure marker, else the last 3 lines; joined with ` | ` into one line; cut to 400 characters.
- Hook: inside `_enrich_evaluator_verdicts`, after `enrich_verdicts(...)`. Both judge passes (first pass and regeneration) call this function with their bundles.
- Renderers need nothing: `reason_lines` tags the line `system`, the report prints `measured:`, the hand-back sends `source: system`. No schema caps reasons (checked `apps/backend/contracts/handback-triage-contract.v1.schema.json` and `agents/evaluator_verdicts.py`).
- Accepted side effects: the excerpt appears in the regeneration brief and `regeneration_plan` rows (they copy a row's reasons); in shared-run lanes the excerpt is the run's output, not only this test's, hence the label "failing run output". Source-suite rows are not touched.

Line numbers are for `origin/dev` at `9780e493`.

## Steps

1. `tests/test_run_output_persistence.py` (append after `test_a_passing_test_writes_nothing`, line 91; extend the import on line 14): add tests for the excerpt, reusing `_Bundle` and `_result` from the same file. Import `_enrich_evaluator_verdicts` and `_failing_output_excerpt` from `agents.evaluator`. Each test builds `doc = {"verdicts": [{"test_id": "t1", "verdict": "reject", "reasons": [<model text>]}]}` and calls `_enrich_evaluator_verdicts(tmp_path, doc, [bundle])`.
   - `test_a_failing_run_is_quoted_beside_the_model_reason`: one run, `returncode=1`, `stdout_tail="=== RUN   TestRunTotal\n    run_total_test.go:12: got 3, want 4\n--- FAIL: TestRunTotal (0.00s)\nFAIL\n"`, model reason `"duplicate declarations in _tfgen1_test.go"`. Assert the model reason is still first, exactly one reason starts with `failing run output: `, it contains `--- FAIL: TestRunTotal` and `run_total_test.go:12: got 3, want 4`, it has no newline, and `reason_lines(verdict)[-1][1] == "system"` with `len(reasons) == len(reasons_source)`.
   - `test_the_excerpt_scrubs_secrets`: stdout `"--- FAIL: TestX\nAWS_SECRET_ACCESS_KEY=wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY\nError: boom"`; the key value is not in `json.dumps(doc)`.
   - `test_a_passing_test_gets_no_excerpt`: `returncode=0`; `reasons` unchanged and no `reasons_source` entry equal to `system`.
   - `test_the_excerpt_is_bounded`: stdout of 10 lines each `"--- FAIL " + "x" * 500`; the added reason is at most `len("failing run output: ") + 400` characters.
   - `test_output_without_markers_falls_back_to_its_last_lines`: stdout `"one\ntwo\nthree\nfour"`, `returncode=127`; `_failing_output_excerpt(bundle.stability) == "two | three | four"`.
   → verify by `apps/backend/.venv/bin/pytest tests/test_run_output_persistence.py -q` from the repo root: the 4 existing tests pass, the new ones fail with `ImportError` on `_failing_output_excerpt` (the red result; keep its output for the PR).
   Deps: none
   Traps: run pytest from the repo root with the venv binary, as CI does (`.github/workflows/ci.yml:87`); the worktree has no `apps/backend/.venv`, symlink it from the main clone (`ln -sfn /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv apps/backend/.venv`) and do not commit the link. `_enrich_evaluator_verdicts` reads the contract profile from `spec_dir` in a `try` that only warns when `strict` is false, so `tmp_path` with no files is fine; do not pass `strict=True`. The verdict has no `signals_summary`, so the #629 classifier does not replace the model reason. Never skip hooks.

2. `apps/backend/agents/evaluator.py`: two edits.
   - After `_persist_run_output` (ends line 3170), add module constants `_EXCERPT_LINES = 3`, `_EXCERPT_CHARS = 400`, a compiled `_FAILURE_MARKER = re.compile(r"--- FAIL|\bFAIL|\w*Error\b|\bassert|\bpanic\b|_test\.go:\d+:")`, and `def _failing_output_excerpt(stability: Any) -> str | None` implementing the excerpt rule above: `None` when `stability` is `None` or has no run with `returncode != 0`; text is `scrub_log_text(run.stdout_tail[-_RUN_TAIL_CHARS:]) + "\n" + scrub_log_text(run.stderr_tail[-_RUN_TAIL_CHARS:])`; `None` when no non-empty line remains. `re`, `scrub_log_text` and `_RUN_TAIL_CHARS` are already in the module (lines 47, 64, 3129).
   - In `_enrich_evaluator_verdicts` (lines 3599-3653), directly after `enrich_verdicts(doc, flaky_by_test_id, failure_kind_by_test_id)` (line 3642) and before the contract-scope `try`: build `by_id = {b.test_id: b for b in bundles}`; for each `v` in `doc.get("verdicts") or []` that is a dict, compute `_failing_output_excerpt(getattr(by_id.get(v.get("test_id")), "stability", None))` and, when it is not `None`, call `add_system_reason(v, f"failing run output: {excerpt}")`. Wrap the loop in `try/except Exception` that re-raises when `strict` and otherwise logs `_eval_log.warning("failing output excerpt skipped: %s", exc)`, the same shape as the contract-scope block below it.
   → verify by `apps/backend/.venv/bin/pytest tests/test_run_output_persistence.py tests/test_reason_provenance.py -q`: all pass.
   Deps: 1
   Traps: write `reasons` only through `add_system_reason` (already imported, line 60) — `tests/test_reason_provenance.py` parses this file and fails on any direct `["reasons"]` write or `.get("reasons")` followed by a mutation. Scrub the whole tail before picking or cutting lines, so a secret is never cut into a shape the patterns miss. The excerpt must be one line: a reason is rendered as one Markdown list item in the PR comment. Keep the literal prefix `failing run output: `: `triager._extract_candidate_ac` (`triager.py:131-135`) takes the first reason that starts with `AC` as the acceptance criterion. Append after `enrich_verdicts`, never before: `apply_consistent_fail_reason` calls `set_system_reasons`, which would discard the line. Do not change `_persist_run_output` or `lane_runs.json`. Other teams are editing `evaluator.py` in this wave: touch only these two places and rebase on `origin/dev` before pushing. No CHANGELOG, version or prompt edits.

3. No file: run the wider suites and linters → verify by
   `apps/backend/.venv/bin/pytest tests/test_run_output_persistence.py tests/test_reason_provenance.py tests/test_triage_report.py tests/test_triager.py tests/test_evaluator.py tests/test_evaluator_regeneration.py tests/test_verdict_vote.py tests/test_evaluator_integration.py -q` (all pass) and `apps/backend/.venv/bin/ruff check apps/backend/agents/evaluator.py tests/test_run_output_persistence.py && apps/backend/.venv/bin/ruff format --check apps/backend/agents/evaluator.py tests/test_run_output_persistence.py`.
   Deps: 1, 2
   Traps: if an existing test fails because it asserts an exact `reasons` list for a verdict with a failing run, update that assertion to expect the extra `failing run output:` line and record the file under `## Deviations` (it is then outside `files:`); do not weaken the new behaviour to keep an old assertion. If `ruff` is not in the venv, use the repo's pre-commit hook result instead and say so in Evidence.

## Post-merge

1. None on the cluster. The next verify run with a failing test shows a `measured: failing run output: …` line in the triage report; the owner may re-verify `olafkfreund/factory-lab-go` to confirm.

## Tests

- `apps/backend/.venv/bin/pytest tests/test_run_output_persistence.py -q` → 9 passed (4 existing + 5 new).
- The step 3 command → all pass, no new warnings from `evaluator.py`.

## Rollback

Revert the implementation commit. No data migration: older and newer `verdicts.json` differ only by one extra reason line, which every reader already tolerates.

## Draft review

Pending.

## Deviations

None yet.

## Evidence

None yet.

## Review triage

None yet.
