---
status: draft
issue: 3985
intent: intent/2026-12-24-3985-verdict-from-evidence.md
---

# Spec: the verdict text reports recorded runs (Factory#3985)

All decisions here are Decided by the manager on the owner's pre-approval of 2026-12-23.

## Design

### Allow-list at the one door

Every judge answer is read by `_judge_once` in
`apps/backend/agents/evaluator.py`. It rebuilds the answer from an allow-list
and writes the file back. Every other key is dropped, top level and per verdict.

| Kept | Why |
|---|---|
| `evaluator_version`, `mode`, `generated_at` | The prompt asks for them. They label the run and claim no result. |
| `test_id` | Says which test is judged. The code replaces it with the generated test's id. |
| `test_file` | The prompt asks for it, and it resolves a paraphrased id. The code replaces it with the recorded path. |
| `verdict` | The judge's decision. |
| `semantic_relevance` | The judge's own signal. Only `high`, `medium` or `low`, because it is printed beside measured values. |
| `semantic_notes` | The judge's own text. |
| `reasons` | The judge's own text, printed as the model's. Each is made one line, so it cannot forge a report section. |
| `spec_contradiction.criterion` | The judge's quote. Regeneration checks it against the criteria. |

`signals_summary` is dropped whole, although the prompt shows it. All its values
are computed by the Evaluator.

A refused answer (invalid, halted or crashed session) is deleted, so the Triager
cannot read it.

### The code adds the records

`_stamp_measured_signals` runs in `_enrich_evaluator_verdicts`, for the first
vote and for regeneration.

- The test is found by `test_id`, else through `_resolve_subtask` (Factory#1258).
- A row that matches no generated test is removed and logged.
- `test_id` and `test_file` are set from the generated test.
- `rationale`, `framework` and `language` are copied from the plan subtask. The
  Triager reads them and the judge was never asked for them.
- `signals_summary` holds `stability` and `mutation` (else `not_run`), measured
  coverage (else null), and `lint_promotion` and `ci_parity` (else absent).
  Later steps add `flaky`, `failure_kind` and `confidence` as before.
- An `accept` without a `stable` run becomes `flag`, with a system reason.

### Verification level

`val_block.py` treats an `accept` or `flag` whose recorded stability is
`not_run` or `error` as `not_run`. A `reject` still fails its level. Rows written
by code carry no `stability` key and are graded as before.

### Failure

The enrichment call is no longer swallowed. If it raises, `verdicts.json` is
deleted and the error goes on. `run_evaluator` then records `evaluator_failed`,
as it does for a lane attribution error. Regeneration already runs it strictly
and restores the first pass.

### Lanes

| Lane | Stability record | A good test gets |
|---|---|---|
| unit, Python | 3 runs (pytest, or the Nix batch) | accept |
| unit, Jest, Go, Kotlin, Java, shell, Rust | 3 runs, per file, class or target | accept |
| api | 3 runs against the served app | accept |
| browser | one run from the Nix Job junit (`browser_evidence.json`), else 3 runs | accept |
| source suite | its own row, written by code | as before |
| equivalence, ci-native, security | their own rows, written by code | as before |
| integration, mutation | no test is built or judged | a judge row naming one is removed |
| mobile | not in the code | nothing |

No judged lane records no run by design. A missing record therefore means the
run did not happen. Mutation and coverage are absent by design in some lanes, so
they do not decide the verdict.

## Alternatives rejected

- Removing single claimed keys. Each missed key was a new forged claim.
- A new finish gate, or a copy of the hub's `finish.py`. The report is already
  the generated summary.
- Keeping a failed run going with accepts lowered to flag. A flag is still
  committed and published.

## Risks

- A good test whose runner raised is now a flag and grades no level. It had no
  run to show.
- An enrichment bug now fails the run instead of being logged.
- A judge row with an invented id but a real `test_file` still resolves to that
  test (Factory#1258) and is counted beside the real row. This is unchanged.
- The model's reasons and relevance stay its own. `confidence` can read high from
  relevance alone when nothing else is recorded.

## Verification

- O1, O2, O3, O4: `tests/test_verdict_from_evidence.py`.
