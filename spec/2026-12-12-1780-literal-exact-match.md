---
status: approved
issue: 1780
intent: intent/2026-12-12-1780-literal-exact-match.md
---

# Spec: the criterion-literal gate matches long values exactly

## Design

Both changes are in `apps/backend/agents/criterion_literals.py`. `gen_functional.py` is not changed: its lock already takes both sides from this module (`code_values` and `criterion_literals`), so it gets the same rule.

- **D1** `_norm` returns `Decimal(token)` and no longer calls `.normalize()`. `Decimal(token)` is exact at any length. `.normalize()` is what rounds to the 28-digit default context. Nothing else is needed for `10.00 == 10.0 == 10`: `Decimal` equality and hashing are by value, so set membership and dict keys already treat them as one value.
- **D2** In `_python_code_values`, a float constant counts as two values: the float Python reads (`str(raw)`, as today) and the digits the source wrote (`ast.get_source_segment(source, node)`, through `_norm`). An int constant is exact already and is unchanged.
  - The first keeps every test accepted today (`1e2` for `100`, `10.0` for `10.00`).
  - The second credits a test that writes the criterion's long value digit for digit (O2).
  - Neither credits a nearby value: a criterion value longer than a float holds equals neither the float nor a different spelling.
- **D3** The lock in `gen_functional.py` (`locked = code_values(draft) & criterion_literals(...)`, then `locked - code_values(final)`) needs no code change. A test proves it follows D1 and D2.

Visible side effect of D1: a value keeps the spelling it was first seen with, so the lock's rejection message prints `10.00` where it printed `1E+1`. Reasons that quote the criterion token (`missing`) are unchanged.

## Alternatives rejected

- `normalize()` under a context with maximum precision: keeps the old key form, but raises `Overflow` on a huge exponent (`1e999999999`). Dropping the call is shorter and cannot raise.
- Count only the source spelling of a float: a test that writes a long float for a short criterion value (`101.00000000000000000000000001` for `101`) is accepted today and would be rejected. The gate keeps false rejections at zero.
- Compare as strings: breaks `10.00` against `10.0`.
- A second comparison rule in `gen_functional.py` for the lock: two rules can drift apart. That is what the issue warns about.

## Risks

- A test that relied on the rounding is now rejected: a criterion value with more than 28 digits, and a test that states only its rounded value. That is the fail-open case being closed.
- PR #1746 (#1619) edits the same function. Its folded values are `Decimal`s compared by value, so D1 does not change its results for values within its 15-digit limit. Whichever merges second has a small textual conflict in `_python_code_values`.
- `ast.get_source_segment` re-splits the source on each call. Generated test files are small.

## Verification

- O1: `tests/test_criterion_literals.py`. The 29-digit criterion value against `x = 101`, `x = 101.0`, a 29-digit float literal that differs in the last digit, and a Go source saying `101`: each reports the value as missing. The same value inside a code string and in a Go source passes. The existing equal-values tests pass unchanged.
- O2: `tests/test_criterion_literals.py`. A 19-digit and the 29-digit criterion value against a float literal with the same digits pass. The nearest float repr (`0.12345678901234568`) does not.
- O3: `tests/test_gen_functional_two_step.py`. Criterion with the 29-digit value: a draft that states it and a wiring step that writes `101.0` is rejected and the replan reason names the value. A wiring step that keeps it is committed.
