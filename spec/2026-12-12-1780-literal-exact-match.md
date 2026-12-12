---
status: approved
issue: 1780
intent: intent/2026-12-12-1780-literal-exact-match.md
---

# Spec: the criterion-literal gate matches long values exactly

## Design

The change is in `apps/backend/agents/criterion_literals.py`. `gen_functional.py` is not changed: its lock already takes both sides from this module (`code_values` and `criterion_literals`), so it gets the same rule.

- **D1** `_norm` returns `Decimal(token)` and no longer calls `.normalize()`. `Decimal(token)` is exact at any length. `.normalize()` is what rounds to the 28-digit default context. Nothing else is needed for `10.00 == 10.0 == 10`: `Decimal` equality and hashing are by value, so set membership and dict keys already treat them as one value.
- **D2** Dropped after plan review (claude-plan r1 F1). A Python float constant keeps counting as one value, the float Python reads (`str(raw)`, as today). A test that needs a value longer than a float holds states it as a string or `Decimal("...")`; the string path already credits that, exactly, through D1.
- **D3** The lock in `gen_functional.py` (`locked = code_values(draft) & criterion_literals(...)`, then `locked - code_values(final)`) needs no code change. A test proves it follows D1.

Visible side effect of D1: a value keeps the spelling it was first seen with, so the lock's rejection message prints `10.00` where it printed `1E+1`. Reasons that quote the criterion token (`missing`) are unchanged.

## Alternatives rejected

- `normalize()` under a context with maximum precision: keeps the old key form, but raises `Overflow` on a huge exponent (`1e999999999`). Dropping the call is shorter and cannot raise.
- Credit the source spelling of a float literal, alone or next to the value Python reads: the test executes the float, not the digits. `0.1234567890123456789` runs as `0.12345678901234568`, so the test cannot check the value it would be credited for. That is a fail-open.
- Compare as strings: breaks `10.00` against `10.0`.
- A second comparison rule in `gen_functional.py` for the lock: two rules can drift apart. That is what the issue warns about.

## Risks

- A test that relied on the rounding is now rejected: a criterion value with more than 28 digits, and a test that states only its rounded value or writes it as a float literal. That is the fail-open case being closed.
- A criterion value of 18 to 28 digits written as a float literal with the same digits is rejected today and stays rejected. The fix for such a test is a string or `Decimal("...")`.
- PR #1746 (#1619) edits the same module. Its folded values are `Decimal`s compared by value, so D1 does not change its results for values within its 15-digit limit. A textual conflict is possible for whichever merges second.
- The issue's own repro (`x = 100 + 1`) already reports the value missing on `dev`, because folding exists only in PR #1746. It is kept as a test so it guards that PR once it merges.

## Verification

- O1: `tests/test_criterion_literals.py`. The 29-digit criterion value against `x = 101`, `x = 101.0`, `x = 100 + 1` (the issue's repro) and a Go source saying `101`: each reports the value as missing. The same value inside a code string, in `Decimal("...")` and in a Go source passes. Criterion `0.1` against `x = 0.10000000000000000001` passes (Python reads `0.1`). The existing equal-values tests pass unchanged.
- O2: `tests/test_criterion_literals.py`. A 19-digit and the 29-digit criterion value against a float literal with the same digits report the value as missing.
- O3: `tests/test_gen_functional_two_step.py`. Criterion with the 29-digit value: a draft that states it as `Decimal("...")` and a wiring step that writes `101.0` is rejected and the replan reason names the value. A wiring step that keeps it is committed.
