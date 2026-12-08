---
status: approved
issue: 1707
spec: spec/2026-12-05-1707-ac-ledger-regen-mapping.md
coders:
  1: claude # wave rule: Fable-only team; the implementer member takes it
  2: claude # wave rule: Fable-only team; the implementer member takes it
  3: claude # wave rule: Fable-only team; the implementer member takes it
tiers:
  1: "standard — small fallback lookup, covered by the step 3 regression tests"
  2: "standard — small local change to the rows the triager builds, covered by step 3"
  3: "standard — eight regression tests in an existing test file"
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

- The existing lookup (`vby` by `test_id`, then `_find_verdict` with its
  replan-suffix rule) is unchanged and runs first. A second lookup, from
  origin ID to the row whose `regenerated_from` names it, is used only for a
  subtask the existing lookup finds nothing for. So a subtask that had a
  verdict before keeps exactly that verdict; only one that had none can gain
  one.
- If two or more rows name the same origin, that origin is dropped from the
  second lookup. The evaluator never produces this, and dropping it gives the
  same result whatever order the rows arrive in (the two callers pass rows in
  different orders).
- Why the guards: the verdict validator does not strip `regenerated_from`, so
  a judge-written row could carry it. With them, such a link cannot change a
  criterion that already had a verdict. (`evaluator._plan_row`,
  `evaluator.py:4034-4037`, replaces the key instead; do not copy that, do not
  import the evaluator, and do not edit `evaluator.py`.)
- No `-regen1` suffix stripping. A row without `regenerated_from` stays
  unmatched.
- The ledger entry keeps the replacement's own `test_id`, `test_file` and
  `verdict`, so the report shows `<id>-regen1` under the original criterion.
- Two call sites reach `build_ac_ledger`. `triager.py:1092` (traceability)
  passes `verdicts.json` rows as they are and needs no change.
  `_write_ac_fidelity` (`triager.py:1544`) rebuilds rows from candidates and
  drops `regenerated_from`; it must carry the field over, or
  `ac_fidelity.json` stays wrong.
- Rows without `regenerated_from` produce the same ledger as before.
- Not changed: the two report paths can differ in the verdict label, for any
  test. Traceability reads the evaluator's rows; `ac_fidelity.json` uses the
  triager's label, which turns an accept into a reject when the test source
  is missing or empty. This plan makes both paths map a replacement to the
  same criterion and leaves the labels alone.

## Steps

1. `apps/backend/agents/ac_fidelity.py`: leave `_find_verdict` (68-76), the
   `vby` comprehension (127) and the emitted entry (141-147) unchanged. Add a
   module helper next to `_find_verdict`, for example
   `_regen_lookup(verdicts) -> dict`: for each row with a truthy `test_id`
   and an `origin = row.get("regenerated_from")` where
   `isinstance(origin, str) and origin`, map `origin -> row`; an origin named
   by more than one row is removed from the result (collect duplicates in a
   set, delete them after the loop). Call it once after line 127
   (`regen = _regen_lookup(verdicts or [])`) and change line 137 to
   `v = _find_verdict(vby, s.get("id", "")) or _find_verdict(regen, s.get("id", ""))`.
   One-line docstring or comment: a regenerated replacement answers for its
   original subtask when nothing else does (#1707).
   → verify by step 3 tests (a), (b), (c), (e), (f), (g), (h).
   Deps: none
   Traps: `regenerated_from` may be any JSON type, so check
   `isinstance(origin, str) and origin` before using it as a key (an
   unhashable list would raise). Do not add origin keys to `vby`: an exact
   key there is found before the replan-suffix fallback and can change an
   existing match. Do not resolve competing origins by row order: the two
   callers order rows differently. Do not import from `agents.evaluator`.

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

3. `tests/test_ac_fidelity.py`: add eight tests after
   `test_replan_suffix_matches_base_ac` (line 147), each with a small inline
   plan (do not change `_PLAN` or `_VERDICTS`). Add
   `from agents.traceability import build_traceability` to the imports.
   - (a) plan subtask `a` under `AC#1: x`; verdicts
     `[{"test_id": "a-regen1", "test_file": "tests/a_regen1.py",
     "regenerated_from": "a", "verdict": "accept"}]` → status `verified`;
     `tests[0]["test_id"] == "a-regen1"` and
     `tests[0]["test_file"] == "tests/a_regen1.py"`;
     `"Verified 1/1" in render_markdown(ledger)`; and
     `build_traceability(ledger, {"target_level": "VAL-2", "achieved_level":
     "VAL-2", "levels": []})[0]` has `status == "passed"` and
     `"tests/a_regen1.py::a-regen1"` in its `tests` (same block and reference
     form as `tests/test_traceability.py:88,113-121`).
   - (b) two criteria, both subtasks regenerated and accepted →
     `summary["total"] == 2`, `summary["verified"] == 2`,
     `summary["verified_fraction"] == "2/2"`,
     `summary["all_acs_verified"] is True`.
   - (c) row `{"test_id": "a-regen1", "verdict": "accept"}` without
     `regenerated_from` → status `unverified`.
   - (d) `_write_ac_fidelity(spec_dir, committed, [], [])` in `tmp_path` with
     `committed = [SimpleNamespace(test_id="a-regen1", test_file="f",
     verdict={"regenerated_from": "a"})]` and a one-criterion
     `test_plan.json` → returned summary has `all_acs_verified is True`, and
     `findings/ac_fidelity.json` lists `a-regen1` under the criterion. Model
     it on `test_triager_hands_the_ingested_spec_to_the_ledger` (line 128).
   - (e) as (a) with verdict `flag` → status `flagged_only`.
   - (f) plan with `AC#1` subtask `a` and `AC#2` subtask `b`; verdicts
     `[{"test_id": "b", "regenerated_from": "a", "verdict": "accept"},
     {"test_id": "a", "verdict": "reject"}]` (the linked row first) → `AC#1`
     is `unverified` with `tests[0]["test_id"] == "a"`, `AC#2` is `verified`.
   - (g) plan subtask `a`; verdicts
     `[{"test_id": "a-r1", "verdict": "reject"},
     {"test_id": "b", "regenerated_from": "a", "verdict": "accept"}]` →
     status `unverified`, `tests[0]["test_id"] == "a-r1"` (the replan match
     keeps priority over the link).
   - (h) plan subtask `a`; rows
     `{"test_id": "b", "regenerated_from": "a", "verdict": "reject"}` and
     `{"test_id": "a-regen1", "regenerated_from": "a", "verdict": "accept"}`,
     checked in both orders → each time status `unverified` and `tests == []`.
   → verify by the command under Tests. Before steps 1 and 2 are applied,
   (a), (b), (d) and (e) must fail and (c), (f), (g) and (h) must pass;
   record that red run in Evidence.
   Deps: 1, 2 (write the tests first if you want the red run; they land in
   the same commit as the code)
   Traps: run pytest from the repo root, not from `apps/backend`. In a
   worktree, `apps/backend/.venv` is missing: symlink it from the main clone
   (`ln -sfn /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv
   apps/backend/.venv`); it is git-ignored. Never skip the husky pre-commit
   hook. Codex's read-only sandbox could not run these suites (no writable
   temp directory), so the red and green runs are the implementer's to record.

## Post-merge

1. None. No deployment step; the next TFactory release carries the fix.

## Tests

From the repo root:

```
apps/backend/.venv/bin/python -m pytest tests/test_ac_fidelity.py tests/test_criterion_conflict.py tests/test_traceability.py tests/test_evaluator_regeneration.py tests/test_triager.py -q
```

Expected: all pass, including the eight new tests. `tests/test_ac_fidelity.py`
has 9 tests on `origin/dev` (9780e493) and 17 after this change.

## Rollback

Revert the implementation commit. No data, schema or config is changed;
ledgers already written are regenerated on the next triage of a run.

## Draft review

Codex plan review, `codex exec --sandbox read-only`, two rounds (the limit).
Codex marks a plan claim it disproved as REFUTED.

Round 1 (draft f2825cb5), verdict NOT READY:

- F1 [blocker] Keying rows by `regenerated_from` lets a judge-written link
  move an accepted row onto another test's subtask, so a run without real
  regeneration can change. Confirmed (the validator does not strip the
  field). Fixed: the existing lookup is kept and the link is only a fallback.
- F2 [blocker] `ac_fidelity.json` and traceability can show different verdict
  labels for a replacement whose source is missing at triage. Confirmed, but
  it is the existing behaviour for every test. Not fixed here: stated under
  the approved decisions and in the spec's Risks as out of scope.
- F3 Step 3 missed a regenerated `flag`, the replacement's file path, the
  Markdown and the traceability row. Confirmed. Fixed: tests (a) and (e).

Round 2 (draft 224d2ab9, which added the origin to `vby` with `setdefault`),
verdict NOT READY:

- F1 [blocker] The added exact key is found before the replan-suffix
  fallback, so subtask `a` matched through a rejected `a-r1` could switch to
  an accepted row linked to `a`. Confirmed (Codex reproduced it in memory).
  Fixed: separate fallback lookup, used only when the existing one finds
  nothing; test (g).
- F2 [blocker] With two rows naming one origin, first-row-wins depends on row
  order, and the two callers order rows differently. Confirmed. Fixed: an
  origin named by more than one row is dropped; test (h) checks both orders.

Both rounds: the call-site analysis (traceability passes rows through,
`_write_ac_fidelity` drops the field, candidates keep it) was confirmed. The
red and green test runs are unverified: Codex's read-only sandbox had no
writable temporary directory, so pytest could not start there.

The round 2 fixes were not reviewed again (two-round limit). The diff review
(`codex (diff)`) is the next independent check.

## Deviations

- Steps 1, 2 and 3 land in one commit, as step 3 says (tests in the same
  commit as the code), instead of one commit per step.
- Step 1: the lookup line reads the subtask ID into a local `sid` first, so
  the line fits the formatter's width. Behaviour is as planned.
- Step 2: `_row` is annotated `(c: Any, label: str) -> dict[str, Any]`. The
  plan's untyped form added two `mypy --strict` errors to `triager.py`, which
  the ratchet blocks (base 45, head 47; 45 after the annotation).
- Step 1 (diff review F1): the fallback uses a new `_find_regen` instead of
  `_find_verdict(regen, ...)`. `_find_verdict` strips replan suffixes and
  takes the first match, so two links naming replan variants of one origin
  (`a-r1`, `a-r2`) were resolved by row order, which the approved decision
  forbids. `_find_regen` takes an exact origin first, and a replan-variant
  match only when exactly one exists. Step 3 gains a ninth test,
  `test_replan_variants_of_one_origin_are_dropped_in_either_order`;
  `tests/test_ac_fidelity.py` now has 18 tests.
- Step 1 (diff review round 2, F2): `_regen_lookup` keeps an origin named by
  more than one row with the value `None` instead of deleting it. Deleted, a
  doubly named `a-r1` left a single `a-r2` link looking unique to
  `_find_regen`. The result for the planned cases is the same (no match).
  The ninth test also covers this mixed case.

## Evidence

- Red run (step 3 tests added, steps 1 and 2 not applied):
  `apps/backend/.venv/bin/python -m pytest tests/test_ac_fidelity.py -q` →
  exit 1, `4 failed, 13 passed`. Failed: (a), (b), (d), (e). Passed: (c), (f),
  (g), (h) and the nine existing tests, as the plan predicted.
- Green run (steps 1 and 2 applied): the command under Tests → exit 0,
  `183 passed`.

- Diff review F1, red run (ninth test added, fix not applied):
  `apps/backend/.venv/bin/python -m pytest tests/test_ac_fidelity.py -q` →
  exit 1, `1 failed, 17 passed` (the new test, `flagged_only` instead of
  `unverified`). Green run (fix applied): the command under Tests → exit 0,
  `184 passed`.
- Diff review round 2 F2, red run (mixed case added to the ninth test, fix
  not applied): `tests/test_ac_fidelity.py` → exit 1, `1 failed, 17 passed`.
  Green run (fix applied): the command under Tests → exit 0, `184 passed`.

## Review triage

Codex diff review, `codex exec --sandbox read-only`, round 1 on 91a2b050,
verdict NOT READY. Each finding was checked against the code.

- F1 [high] Two links naming replan variants of one origin are resolved by
  row order, so the two reports can cite different tests. Confirmed
  (`_find_verdict` takes the first replan match). Fixed: `_find_regen`, see
  Deviations.
- F2 [high] Two accepted rows naming the same origin with identical test
  source: traceability sees both and drops the origin (`not_run`); the
  triager's dedup removes one before `_write_ac_fidelity`, so
  `ac_fidelity.json` reports `verified`. Confirmed, not fixed. The evaluator
  never writes two rows for one origin, a single judge-written link gets the
  same credit under the approved decisions, and the two paths already see
  different row sets after dedup for any test. Making both read one verdict
  set is a change to the triager's inputs, outside this issue.
- F3 [low] The branch diff holds `intent/` and `spec/`, which the plan's
  `files:` does not list. Refuted as a defect: they are the required workflow
  documents, committed before the plan was approved.
- Codex confirmed steps 1 to 3 are present and reproduced 17 passed at HEAD
  and 13 passed, 4 failed on the merge base. The 183-test run and the mypy
  ratchet were unverified in its read-only sandbox.

Round 2 on 8b593fe2, verdict NOT READY. Round 1 F1 no longer reproduced.

- F1 [high] Same as round 1 F2 (dedup hides a doubly named origin from
  `ac_fidelity.json`). Confirmed, not fixed, for the reasons above. Left for
  the owner to accept or to open as a follow-up issue.
- F2 [medium] Two rows naming `a-r1` and one naming `a-r2`: deleting the
  ambiguous `a-r1` left `a-r2` as the only replan match, so subtask `a` was
  `verified`. Confirmed. Fixed: see Deviations.

The round 2 fix was not reviewed again (two-round limit).
