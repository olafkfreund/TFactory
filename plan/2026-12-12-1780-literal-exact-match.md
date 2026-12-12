---
status: draft
issue: 1780
spec: spec/2026-12-12-1780-literal-exact-match.md
tiers:
  1: "standard — local logic in one module (two small edits) with regression tests; not security, secrets or deploy"
reviewers:
  - claude (plan) # batch 2026-12-12d: the manager session reviews the plan; the step is not light
files:
  - intent/2026-12-12-1780-literal-exact-match.md
  - spec/2026-12-12-1780-literal-exact-match.md
  - plan/2026-12-12-1780-literal-exact-match.md
  - apps/backend/agents/criterion_literals.py
  - tests/test_criterion_literals.py
  - tests/test_gen_functional_two_step.py
dependencies: []
---

# Plan: the criterion-literal gate matches long values exactly

TFactory, branch `fix/1780-literal-exact-match` off `dev`. The team lead implements the step itself (batch 2026-12-12d brief), so there is no `coders:` entry.

## Decisions carried from the spec

- **D1** `apps/backend/agents/criterion_literals.py`, `_norm` (line 109): return `Decimal(token)`. Remove `.normalize()`, which rounds to the 28-digit default context. `Decimal` equality and hashing are by value, so `10.00`, `10.0` and `10` stay one set member and one dict key. Update the docstring: the value is exact and compares by value.
- **D2** Same file, `_python_code_values` (lines 182-185): a float constant adds two values, `_norm(str(raw))` as today and `_norm(ast.get_source_segment(source, node) or "")`. An int constant keeps `_norm(str(raw))` only. Skip a `None` from `_norm`, as today. The two values keep every test accepted today and also credit a float literal written with the criterion's digits. Update the function docstring with one sentence on this.
- **D3** `apps/backend/agents/gen_functional.py` is not changed. Its lock (`locked = _code_values(draft) & set(criterion_literals(...))`, then `locked - _code_values(final)`, about lines 1291 and 1315) takes both sides from this module, so it follows D1 and D2. A test proves it.
- Not done: no folding of arithmetic (#1619, PR #1746), no change to `criterion_conflict.py`, no max-precision context (it raises `Overflow` on `1e999999999`), no source-spelling-only rule (it would reject tests accepted today).
- Independent of the open owner question on #1619: that question is about how far to fold derived values. This plan folds nothing.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 A criterion value is credited only by a test value exactly equal to it, however many digits it has | tests/test_criterion_literals.py: 29-digit value against 101, 101.0, a float literal differing in the last digit and a Go source saying 101 reports it missing; the same value in a code string and in a Go source passes | pre-merge |
| O2 A Python float literal written with the same digits as the criterion counts as stating that value | tests/test_criterion_literals.py: 19-digit and 29-digit values against a float literal with the same digits pass; the nearest float repr does not | pre-merge |
| O3 The two-step lock uses the same rule and rejects a wiring step that replaces a long criterion value with a nearby one | tests/test_gen_functional_two_step.py: wiring that writes 101.0 is rejected and the replan reason names the value; wiring that keeps it is committed | pre-merge |

## Steps

1. Tests first, then D1 and D2 in `apps/backend/agents/criterion_literals.py`.
   - `tests/test_criterion_literals.py`, after the "Numeric, not textual, comparison" block (about line 155). Use a module constant `_LONG = "101.00000000000000000000000001"` (29 significant digits) and `_LONG19 = "0.1234567890123456789"`.
     - (a) Parametrized, `check_criterion_literals(f"total is {_LONG}", source)` has `missing == [_LONG]` for the sources `x = 101`, `x = 101.0` and `x = 101.00000000000000000000000002`.
     - (b) The same criterion with `language="go"` and source `const x = 101;` has `missing == [_LONG]`. With source `const x = 101.00000000000000000000000001;` it is `ok`.
     - (c) `ok` for the Python sources `x = 101.00000000000000000000000001` and `x = "101.00000000000000000000000001"`.
     - (d) `check_criterion_literals(f"v {_LONG19}", f"x = {_LONG19}")` is `ok`. With `x = 0.12345678901234568` it has `missing == [_LONG19]`.
     - (e) Still accepted: criterion `total is 101` with source `x = 101.00000000000000000000000001`, and criterion `is 1000.5` with source `x = 1_000.5`.
   - `tests/test_gen_functional_two_step.py`: let `_make_spec` take the criterion text (`extra.pop("description", "the order total is 11.76")`). Add two tests on a spec whose description is `f"the order total is {_LONG}"`, with sources built from `_ASSERT_CRITERION` by replacing `11.76`:
     - (f) draft states `_LONG`, wiring writes `101.0` → `run_gen_functional` is `False` and `_LONG` is in the replan reason.
     - (g) draft and wiring both state `_LONG` → `run_gen_functional` is `True`.
   - Run the tests before the code change and record the red result: (a), (b) first half, (d) first half and (f) fail. (c), (e) and (g) may already pass.
   - Apply D1 and D2.

   → verify by:
   ```bash
   V=/mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin
   env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server $V/python -m pytest -q -p no:cacheprovider tests/test_criterion_literals.py tests/test_gen_functional_two_step.py tests/test_literal_gate_waiver.py tests/test_gen_functional.py tests/test_criterion_authority.py tests/test_criterion_conflict.py
   PATH=$V:$PATH env -u PYTHONPATH $V/python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts
   ```
   Expected: all pass (130 on `dev` plus the new cases), ratchet PASSED.
   Deps: none
   Traps: new test functions need `-> None` and typed arguments (mypy strict); `ast.get_source_segment` can return `None`, so pass `or ""` to `_norm`; `bool` constants are skipped before the int/float branch, keep that order; do not edit `gen_functional.py` (D3); `git commit --no-verify` (stale `mcp` in the venv breaks the pre-commit hook).

## Post-merge

1. Released with the next TFactory image. Nothing else.

## Tests

The step 1 commands: all pass, ratchet PASSED. Red run before the fix: the new cases (a), (b), (d) and (f) fail.

## Rollback

Revert the merge commit.

## Deviations

None yet.

## Evidence

## Review triage
