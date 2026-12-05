---
status: draft
issue: 1707
spec: spec/2026-12-05-1707-ac-ledger-regen-mapping.md
coders:
  1: claude # wave rule: Fable-only team; the implementer member takes it
  2: claude # wave rule: Fable-only team; the implementer member takes it
  3: claude # wave rule: Fable-only team; the implementer member takes it
tiers:
  1: "standard — one-expression key rule, covered by the step 3 regression tests"
  2: "standard — small local change to the rows the triager builds, covered by step 3"
  3: "standard — four regression tests in an existing test file"
reviewers:
  - codex (plan) # independent check of the call-site analysis before approval
  - codex (diff) # provider other than the implementer checks the diff against this plan
files:
  - apps/backend/agents/ac_fidelity.py
  - apps/backend/agents/triager.py
  - tests/test_ac_fidelity.py
  - plan/2026-12-05-1707-ac-ledger-regen-mapping.md
dependencies: []
---

# Plan: Map regenerated tests to their acceptance criterion in the AC ledger

Issue #1707. When the evaluator regenerates a test it removes the original
verdict row from `findings/verdicts.json` and appends a replacement with
`test_id: "<id>-regen1"` and `regenerated_from: "<id>"`
(`apps/backend/agents/evaluator.py:4020-4031`). `test_plan.json` keeps the
original subtask ID. The AC ledger keys verdicts by `test_id` only, so the
replacement matches no subtask and a fully regenerated run can report 0/N
acceptance criteria verified.

Approved decisions (from the spec):

- Key the ledger's lookup by `regenerated_from` when it is a non-empty
  string, else by `test_id`. This is the evaluator's own rule (`_plan_row`,
  `evaluator.py:4034-4037`), written again in the ledger: do not import the
  evaluator (heavy module) and do not edit `evaluator.py`.
- No `-regen1` suffix stripping. A row without `regenerated_from` stays
  unmatched.
- The ledger entry keeps the replacement's own `test_id`, `test_file` and
  `verdict`, so the report shows `<id>-regen1` under the original criterion.
- Two call sites reach `build_ac_ledger`. `triager.py:1092` (traceability)
  passes `verdicts.json` rows as they are and needs no change.
  `_write_ac_fidelity` (`triager.py:1544`) rebuilds rows from candidates and
  drops `regenerated_from`; it must carry the field over, or
  `ac_fidelity.json` stays wrong.
- Runs without regenerated tests produce the same ledger as before.

## Steps

1. `apps/backend/agents/ac_fidelity.py:127`: change the `vby` comprehension so
   each row's key is `regenerated_from` when that is a non-empty `str`, else
   `test_id`; rows with neither are still skipped. Suggested form:
   `vby = {k: v for v in (verdicts or []) if (k := _plan_key(v))}` with a
   three-line module helper `_plan_key(v)` next to `_find_verdict` (line 68),
   or the same rule inline if it stays readable. Add a one-line comment that
   it mirrors `evaluator._plan_row` (#1707). Leave `_find_verdict` (68-76) and
   the emitted entry (141-147) unchanged.
   → verify by step 3 tests (a), (b), (c).
   Deps: none
   Traps: `regenerated_from` may be any JSON type, so check
   `isinstance(origin, str) and origin` before using it as a key (an unhashable
   list would raise). Do not import from `agents.evaluator`. A later row wins a
   duplicate key; keep the plain dict comprehension so that stays true.

2. `apps/backend/agents/triager.py:1565-1578` (inside `_write_ac_fidelity`):
   the three list comprehensions build `{"test_id", "test_file", "verdict"}`
   from `committed`, `flagged` and `rejects`. Add `regenerated_from` to a
   built row when the candidate's `verdict` dict has it as a non-empty `str`.
   Smallest form: a local helper inside the `try`, for example
   `def _row(c, label)` that builds the dict and reads
   `origin = (getattr(c, "verdict", None) or {}).get("regenerated_from")`,
   then use it in the three comprehensions. Keep the label argument
   (`"accept"`, `"flag"`, `"reject"`) as the row's verdict; do not pass
   `c.verdict` through whole. Do not touch `verdicts.extend(source_suites)`
   (1579) or the traceability call at 1092.
   → verify by step 3 test (d) and the existing
   `test_triager_hands_the_ingested_spec_to_the_ledger`.
   Deps: 1
   Traps: `tests/test_ac_fidelity.py:135-140` passes `SimpleNamespace`
   candidates with no `verdict` attribute, so `c.verdict` raises
   `AttributeError`, which the function's broad `except` turns into an empty
   summary: use `getattr`. `c.verdict` is the full `verdicts.json` row
   (`apps/backend/agents/triage_dedup.py:46`); `_build_candidates`
   (`triager.py:1357`) may copy it with the verdict changed to `reject`, and
   the copy keeps `regenerated_from`.

3. `tests/test_ac_fidelity.py`: add four tests after
   `test_replan_suffix_matches_base_ac` (line 147), each with a small inline
   plan (do not change `_PLAN` or `_VERDICTS`):
   - (a) plan subtask `a`; verdicts
     `[{"test_id": "a-regen1", "test_file": "tests/a_regen1.py",
     "regenerated_from": "a", "verdict": "accept"}]` → status `verified`,
     `tests[0]["test_id"] == "a-regen1"`.
   - (b) two criteria, both subtasks regenerated and accepted → 
     `summary["verified"] == 2`, `summary["total"] == 2`,
     `summary["all_acs_verified"] is True` (read the summary keys from the
     existing `test_summary_is_honest_fraction`, line 58, and use the same
     ones).
   - (c) row `{"test_id": "a-regen1", "verdict": "accept"}` without
     `regenerated_from` → status `unverified`.
   - (d) `_write_ac_fidelity(spec_dir, committed, [], [])` in `tmp_path` with
     `committed = [SimpleNamespace(test_id="a-regen1", test_file="f",
     verdict={"regenerated_from": "a"})]` and a one-criterion
     `test_plan.json` → returned summary has `all_acs_verified is True`, and
     `findings/ac_fidelity.json` lists `a-regen1` under the criterion. Model
     it on `test_triager_hands_the_ingested_spec_to_the_ledger` (line 128).
   → verify by the command under Tests. Before steps 1 and 2 are applied,
   (a), (b) and (d) must fail and (c) must pass; record that red run in
   Evidence.
   Deps: 1, 2 (write the tests first if you want the red run; they land in
   the same commit as the code)
   Traps: run pytest from the repo root, not from `apps/backend`. In a
   worktree, `apps/backend/.venv` is missing: symlink it from the main clone
   (`ln -sfn /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv
   apps/backend/.venv`); it is git-ignored. Never skip the husky pre-commit
   hook.

## Post-merge

1. None. No deployment step; the next TFactory release carries the fix.

## Tests

From the repo root:

```
apps/backend/.venv/bin/python -m pytest tests/test_ac_fidelity.py tests/test_criterion_conflict.py tests/test_traceability.py tests/test_evaluator_regeneration.py tests/test_triager.py -q
```

Expected: all pass, including the four new tests. `tests/test_ac_fidelity.py`
has 9 tests on `origin/dev` (9780e493) and 13 after this change.

## Rollback

Revert the implementation commit. No data, schema or config is changed;
ledgers already written are regenerated on the next triage of a run.

## Draft review

Pending.

## Deviations

None yet.

## Evidence

None yet.

## Review triage

None yet.
