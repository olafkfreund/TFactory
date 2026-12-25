---
status: approved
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

The judge answers two prompts. The first vote and every further vote get
`prompts/evaluator.md` with the context block. A replacement gets the same text
plus the `## REPLACEMENTS` instruction (`_replacement_prompt`), once per vote.
No other judge prompt exists: there is no repair prompt, and no lane changes the
asked fields.

| Field asked | Asked by | Kept | Read later by |
|---|---|---|---|
| `evaluator_version`, `mode`, `generated_at` | both | yes | no code. They label the run and claim no result. |
| `verdicts` | both | yes | every later step |
| `test_id` | both | yes, then set from the generated test | vote, Triager, report, web view |
| `test_file` | both | yes, then set from the generated test, relative to the spec folder | Triager (reads the source, git writer), report, handback |
| `verdict` | both | yes | vote, val block, Triager, report |
| `reasons` | both | yes, one line each | Triager, report, handback, web view |
| `spec_contradiction.criterion` | both | yes | regeneration |
| `semantic_relevance` | both | only `high`, `medium`, `low` | confidence, template harvest, web view |
| `semantic_notes` | both | yes | the replacement generator's judge note |
| `acceptance_criterion` | replacement, on accept, split evidence | on `accept`, text only, one line | `regeneration.split_replacement_quote`, handback |
| `signals_summary` (`stability`, `mutation`, `coverage_new_lines`, `coverage_delta_pct`, `lint_promotion`, `ci_parity`) | both | no: written by code from the recorded runs | confidence, val block, report, lane progress, web view |

Every other key is dropped. A test takes the asked keys from the two rendered
prompts and fails when one is not kept (`signals_summary` excepted, and only for
the keys the code writes).

A refused answer (invalid, halted or crashed session) is deleted, so the Triager
cannot read it.

### The code adds the records

`_stamp_measured_signals` runs in `_enrich_evaluator_verdicts`, for the first
vote and for regeneration.

- The test is found by `test_id`, else through `_resolve_subtask` (Factory#1258).
- A row that matches no generated test is removed and logged.
- `test_id` and `test_file` are set from the generated test. The bundle holds an
  absolute path. The row gets it relative to the spec folder, because the git
  writer refuses an absolute path.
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

### Lane progress

`lane_progress` reads `not_run` like `error`. A lane whose verdicts all have no
recorded run is not shown as `executed`.

### Failure

The enrichment call is no longer swallowed. If it raises, `verdicts.json` is
deleted and the error goes on. `run_evaluator` then records `evaluator_failed`.
(Lane attribution logs and swallows its own I/O errors; this does not.) Regeneration already runs it strictly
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

- The judge is asked for `acceptance_criterion` only on accept. A value typed on
  a reject is dropped, so the handback no longer sorts a judge's reject into
  category `c` from it.
- A good test whose runner raised is now a flag and grades no level. It had no
  run to show.
- An enrichment bug now fails the run instead of being logged.
- A judge row with an invented id but a real `test_file` still resolves to that
  test (Factory#1258) and is counted beside the real row. This is unchanged.
- The model's reasons and relevance stay its own. `confidence` can read high from
  relevance alone when nothing else is recorded.

## Verification

- O1, O2, O3, O4: `tests/test_verdict_from_evidence.py`.
