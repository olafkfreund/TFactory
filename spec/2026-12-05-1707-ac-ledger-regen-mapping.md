---
status: approved
issue: 1707
intent: intent/2026-12-05-1707-ac-ledger-regen-mapping.md
---

# Spec: Map regenerated tests to their acceptance criterion in the AC ledger

## Design

The evaluator replaces a regenerated test's verdict row in
`findings/verdicts.json`: it removes the original and appends a row with
`test_id: "<id>-regen1"` and `regenerated_from: "<id>"`
(`apps/backend/agents/evaluator.py:4020-4031`). `test_plan.json` keeps the
original subtask ID. The evaluator already resolves such a row to its subtask
through `regenerated_from` (`_plan_row`, `evaluator.py:4034-4037`). The ledger
gets the same rule in two places.

1. **Ledger key** (`apps/backend/agents/ac_fidelity.py:127`).
   `build_ac_ledger` builds `vby`, the lookup from subtask ID to verdict row.
   Keep every row keyed by its `test_id` as today. Then, for each row whose
   `regenerated_from` is a non-empty string, add that origin ID as a second
   key for the row, but only when no row already owns the ID
   (`vby.setdefault(origin, row)`). The change only adds keys, so every
   lookup that matched before matches the same row now. `_find_verdict` and
   the replan-suffix matching are unchanged. The entry the ledger reports
   (`ac_fidelity.py:141-147`) still uses the row's own `test_id`, `test_file`
   and `verdict`, so the report shows `<id>-regen1` under the original
   criterion.

2. **Rows the triager hands to the ledger**
   (`apps/backend/agents/triager.py:1565-1578`). There are two call sites:
   - `triager.py:1092` (traceability) passes `verdicts.json` rows as they are,
     so change 1 fixes it.
   - `_write_ac_fidelity` (`triager.py:1544`), which writes
     `ac_fidelity.json` and `.md`, does not. It rebuilds rows from the
     committed, flagged and rejected candidates with only `test_id`,
     `test_file` and `verdict`, which drops `regenerated_from`. Each candidate
     keeps the full `verdicts.json` row in `c.verdict`
     (`apps/backend/agents/triage_dedup.py:46`), so copy `regenerated_from`
     from there into the rebuilt row when it is a non-empty string. Read it
     with `getattr(c, "verdict", None)`, because the existing test passes
     objects that have no `verdict` attribute.

   The scout's note said both call sites pass rows straight through. That is
   wrong for `_write_ac_fidelity`; without change 2 the report in the issue
   would stay at 0/N.

If a row with the origin's own `test_id` is present, it keeps the key and the
`regenerated_from` link is ignored. The evaluator removes the original when it
appends the replacement, so a real replacement always gets the key. This
guard exists because `regenerated_from` is not evaluator-owned in every path:
the verdict validator does not strip the field, so a judge-written row could
carry it (plan review, round 1). A forged link can then never take a
criterion away from a test that has its own verdict; it can at most fill a
subtask that had no verdict row at all. Closing that last gap needs the
evaluator to strip or own the field, which is outside this issue.

## Alternatives rejected

- **Strip a `-regenN` suffix in `_find_verdict`.** It guesses from a naming
  convention and would match a test whose real ID ends in `-regen1`. The issue
  asks for the `regenerated_from` mapping.
- **Import `_plan_row` from the evaluator.** The evaluator is a heavy module
  and the ledger must stay cheap to import; the rule is one expression.
- **Pass `c.verdict` rows whole from `_write_ac_fidelity`.** The triager's own
  accept/flag/reject label can differ from the row's verdict (an empty source
  file turns an accept into a reject), so the rebuilt rows must stay.
- **Key the row by `regenerated_from` instead of `test_id`** (the first
  draft, and what `evaluator._plan_row` does). It lets a row that names another
  test's ID as its origin take that test's place in the ledger, and removes
  the row's own key.
- **Rename the replacement to the original ID in the report.** It would hide
  that the evidence came from a regenerated test.

## Risks

- A malformed `regenerated_from` (not a string, or empty) is ignored and the
  row falls back to its `test_id`, which is today's behaviour.
- The two report paths can still differ in the verdict label, as they do
  today for any test: traceability reads the evaluator's rows, while
  `ac_fidelity.json` uses the triager's label, which turns an accept into a
  reject when the test source is missing or empty. This change makes both
  paths map a replacement to the same criterion; it does not unify the labels.
- Other teams in this wave change `evaluator.py` regeneration code. This
  change does not touch that file, but it depends on the `regenerated_from`
  field name staying as it is (`tests/test_evaluator_regeneration.py:837`
  asserts it).

## Verification

New tests in `tests/test_ac_fidelity.py`:

- A subtask `a` with a verdict row `{test_id: "a-regen1", test_file: ...,
  regenerated_from: "a", verdict: "accept"}` gives status `verified`, with
  the replacement's own `test_id` and `test_file` in `tests[0]`; the Markdown
  summary says 1/1 and the traceability row is `passed` and references
  `<file>::a-regen1`.
- The same with verdict `flag` gives `flagged_only`.
- A run where every subtask was regenerated and accepted reports N/N verified.
- A row named `a-regen1` without `regenerated_from` leaves the criterion
  `unverified`.
- A rejected row `a` plus an accepted row `b` with `regenerated_from: "a"`,
  plan subtasks `a` and `b` under two criteria: `a`'s criterion stays
  `unverified` and `b`'s stays `verified` (same as before the change).
- `_write_ac_fidelity` given candidates whose `verdict` carries
  `regenerated_from` writes an `ac_fidelity.json` that is fully verified.

Run from the repo root; all pass:

```
apps/backend/.venv/bin/python -m pytest tests/test_ac_fidelity.py tests/test_criterion_conflict.py tests/test_traceability.py tests/test_evaluator_regeneration.py tests/test_triager.py -q
```
