---
status: approved
issue: 1780
spec: spec/2026-12-12-1780-literal-exact-match.md
tiers:
  1: "standard — local logic in one module (one small edit) with regression tests; not security, secrets or deploy"
reviewers:
  - claude (plan) # batch 2026-12-12d: the manager session reviews the plan; the step is not light
  - claude (diff) # batch 2026-12-12d: the manager session reviews the diff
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
- **D2** Dropped (plan review F1). A Python float constant keeps counting as one value, the float Python reads (`_norm(str(raw))`, unchanged). The source spelling is not credited: the test executes the float, so `0.1234567890123456789` runs as `0.12345678901234568` and cannot check the longer value. A test that needs a value longer than a float holds writes it as a string or `Decimal("...")`, which the string path credits exactly through D1.
- **D3** `apps/backend/agents/gen_functional.py` is not changed. Its lock (`locked = _code_values(draft) & set(criterion_literals(...))`, then `locked - _code_values(final)`, about lines 1291 and 1315) takes both sides from this module, so it follows D1. A test proves it.
- Not done: no folding of arithmetic (#1619, PR #1746), no change to `criterion_conflict.py`, no max-precision context (it raises `Overflow` on `1e999999999`).
- Independent of the open owner question on #1619: that question is about how far to fold derived values. This plan folds nothing.
- The issue's own repro (`x = 100 + 1`) already reports the value missing on `dev`, because folding exists only in unmerged PR #1746. It is kept as a test case, so it guards #1746 once that merges. The fail-open that exists on `dev` is `x = 101`.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 A criterion value is credited only by a test value exactly equal to it, or a literal Python reads as it, however many digits it has | tests/test_criterion_literals.py: 29-digit value against 101, 101.0, 100 + 1 and a Go source saying 101 reports it missing; the same value in a code string, in Decimal("...") and in a Go source passes; criterion 0.1 against 0.10000000000000000001 passes | pre-merge |
| O2 A Python float literal is credited only by the value Python reads; a longer criterion value written as a float literal with the same digits is reported missing | tests/test_criterion_literals.py: 19-digit and 29-digit values against a float literal with the same digits report the value missing | pre-merge |
| O3 The two-step lock uses the same rule and rejects a wiring step that replaces a long criterion value with a nearby one | tests/test_gen_functional_two_step.py: wiring that writes 101.0 is rejected and the replan reason names the value; wiring that keeps it is committed | pre-merge |

## Steps

1. Tests first, then D1 in `apps/backend/agents/criterion_literals.py`.
   - `tests/test_criterion_literals.py`, after the "Numeric, not textual, comparison" block (about line 155). Use a module constant `_LONG = "101.00000000000000000000000001"` (29 significant digits) and `_LONG19 = "0.1234567890123456789"`.
     - (a) Parametrized, `check_criterion_literals(f"total is {_LONG}", source)` has `missing == [_LONG]` for the sources `x = 101`, `x = 101.0`, `x = 100 + 1` (the issue's repro) and `x = 101.00000000000000000000000001` (a float literal: Python reads `101.0`).
     - (b) The same criterion with `language="go"` and source `const x = 101;` has `missing == [_LONG]`. With source `const x = 101.00000000000000000000000001;` it is `ok`.
     - (c) `ok` for the Python sources `x = "101.00000000000000000000000001"` and `x = Decimal("101.00000000000000000000000001")`.
     - (d) `check_criterion_literals(f"v {_LONG19}", f"x = {_LONG19}")` has `missing == [_LONG19]`. So does `x = 0.12345678901234568`.
     - (e) Still accepted: criterion `total is 101` with source `x = 101.00000000000000000000000001`, criterion `returns 0.1` with source `x = 0.10000000000000000001`, and criterion `is 1000.5` with source `x = 1_000.5`.
   - `tests/test_gen_functional_two_step.py`: let `_make_spec` take the criterion text (`extra.pop("description", "the order total is 11.76")`). Add two tests on a spec whose description is `f"the order total is {_LONG}"`. The draft imports `Decimal` and asserts `total() == Decimal("<_LONG>")`.
     - (f) draft states `_LONG`, wiring writes `101.0` → `run_gen_functional` is `False` and `_LONG` is in the replan reason.
     - (g) draft and wiring both state `Decimal("<_LONG>")` → `run_gen_functional` is `True`.
   - Run the tests before the code change and record the red result: (a) except `100 + 1`, (b) first half and (f) fail. The rest already pass.
   - Apply D1.

   → verify by:
   ```bash
   V=/mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin
   env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server $V/python -m pytest -q -p no:cacheprovider tests/test_criterion_literals.py tests/test_gen_functional_two_step.py tests/test_literal_gate_waiver.py tests/test_gen_functional.py tests/test_criterion_authority.py tests/test_criterion_conflict.py
   PATH=$V:$PATH env -u PYTHONPATH $V/python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts
   ```
   Expected: all pass (130 on `dev` plus the new cases), ratchet PASSED.
   Deps: none
   Traps: new test functions need `-> None` and typed arguments (mypy strict); do not edit `gen_functional.py` (D3) or `_python_code_values` (D2 dropped; PR #1746 edits it); `git commit --no-verify` (stale `mcp` in the venv breaks the pre-commit hook).

## Post-merge

1. Released with the next TFactory image. Nothing else.

## Tests

The step 1 commands: all pass, ratchet PASSED. Red run before the fix: the new cases (a) except `100 + 1`, (b) first half and (f) fail.

## Rollback

Revert the merge commit.

## Deviations

None yet.

## Evidence

- 1 red: `env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_criterion_literals.py tests/test_gen_functional_two_step.py tests/test_literal_gate_waiver.py tests/test_gen_functional.py tests/test_criterion_authority.py tests/test_criterion_conflict.py` → 5 failed, 139 passed (tests only, before D1). Failed: the 29-digit value credited by `x = 101`, `x = 101.0`, the 29-digit float literal and the Go `101`; the lock accepted wiring that wrote `101.0`.
- 1: `env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_criterion_literals.py tests/test_gen_functional_two_step.py tests/test_literal_gate_waiver.py tests/test_gen_functional.py tests/test_criterion_authority.py tests/test_criterion_conflict.py` → 144 passed
- 1: `scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts` → ratchet PASSED: no changed file regressed (ruff + mypy); new violations: none.
- O1: tests/test_criterion_literals.py
- O2: tests/test_criterion_literals.py
- O3: tests/test_gen_functional_two_step.py
## Review triage

- claude-plan r1: 3 findings
- claude-plan r1 F1 D2 credits a float literal's source spelling, which the test never executes (fail-open) => fixed (spec)
- claude-plan r1 F2 the issue's repro already returns ok=False on dev; say so and keep it as a test case => fixed (plan)
- claude-plan r1 F3 O1 "exactly equal to it" is too strong for a literal Python reads as the value => fixed (plan)
- claude-diff r1: 1 findings
- claude-diff r1 F1 the `x = 100 + 1` case already passes on dev, so it guards only after #1746 merges => rejected: intended, the plan says so
