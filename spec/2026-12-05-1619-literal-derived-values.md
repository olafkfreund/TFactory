---
status: approved
issue: 1619
intent: intent/2026-12-05-1619-literal-derived-values.md
---

# Spec: Count values a generated test derives from its own literals

## Design

One change, in `apps/backend/agents/criterion_literals.py`, function `_python_code_values` (lines 161-188). Today it returns every numeric `ast.Constant` in the test plus the numbers inside string constants. It will also return the values of simple arithmetic the test writes out.

1. **Names.** Collect a name when the whole file binds it exactly once and that binding is `NAME = <numeric constant>` (`ast.Assign` with one `ast.Name` target, or `ast.AnnAssign` with a value). "Exactly once" counts every form of binding of that identifier anywhere in the file: assignment targets (`ast.Name` with `Store` context, which covers loops, `with`, unpacking, augmented assignment and `:=`), function parameters (`ast.arg`), function and class names, import aliases, `except ... as` names and `match` captures. A name with a second binding of any kind is not collected, so a parameter or a `case N` capture that shadows a module constant is never folded with the module value. Booleans are not numbers here, as in the existing code.
2. **Folding.** For every `ast.BinOp` whose operator is `+`, `-` or `*`, evaluate it when both sides are a numeric constant, a collected name, or another such `BinOp`. Add the result to the returned set. Arithmetic is done in `Decimal`, as the rest of the module does, so `0.1 + 0.2` is `0.3`. It is exact: the `Inexact` trap is on while folding, so a result the context would round (operands beyond 28 significant digits) is dropped and never credited. Any other arithmetic error (for example infinity minus infinity) drops that expression too, and only that expression. Folding is iterative, innermost expression first, so a long chain of operators cannot exhaust the recursion limit; this matters because the second caller below does not catch exceptions.
3. Nothing else changes. `code_values`, `check_criterion_literals`, the text fallback for Go, JavaScript and TypeScript, the `TFACTORY_CRITERION_LITERAL_CHECK` switch and the waiver in `apps/backend/agents/gen_functional.py` (lines 732-772) stay as they are.

The #1619 test then passes: `CRITERION_MAX_TITLE_CHARS = 100` is collected, `CRITERION_MAX_TITLE_CHARS + 1` folds to 101, and the outer `"a" * (...)` is skipped because its left side is a string.

`code_values` has a second caller: the locked-value check of two-step generation (`gen_functional.py` lines 1291 and 1315, #1516). It intersects the draft's values with the criterion's values and requires them in the final test. Both sides use the same function, so a value derived in the draft and derived or written in the final test still matches. A draft that derives a criterion value and a final test that drops the derivation is reported as changed, which is the purpose of that check.

**Decision on the cross-case literal (201).** The #1619 criterion "POST /notes returns 201; a title of 101 chars returns 422" was given whole to the 422 subtask. The 422 test neither writes nor derives 201. Decision: no new rule. The gate rejects that test, and the existing waiver (#1620) keeps the third attempt of the lineage. Reason: the gate cannot tell a value that belongs to another case from a value the generator dropped, and that second case is exactly #888. The proper correction is for the planner to give each subtask only its own case's text, which is planner work and not part of this issue.

## Alternatives rejected

- **Execute the test module and read the values.** Runs generated code inside the gate. Rejected on security and on cost.
- **Fold more of Python** (division, powers, `len()`, `range()`, string multiplication length, attribute constants, imported constants). Each one widens what counts as asserted. Division and powers also bring rounding and size problems. Rejected until a real run needs one.
- **Resolve names by scope** instead of "bound exactly once in the file". More code for cases generated tests rarely have. The once-only rule fails safe: an ambiguous name is not folded and the test is rejected as today.
- **A rule for cross-case values** (ignore HTTP status codes, or accept a criterion when any one clause is fully asserted). Both let a dropped value through, which weakens #888.
- **Folding for Go and JavaScript** in the text fallback. No parser is available there. The waiver covers them.
- **Raise or remove the waiver threshold.** The waiver is the backstop for what folding does not cover and stays unchanged.

## Risks

- Folding widens what counts as asserted. A generator could write `11.75 + 0.01` to satisfy a criterion value of 11.76 without asserting it. This is a small step from what is already possible (writing `11.76` in any unused expression), and the criterion-authority check (#995), the verdict and the AC-fidelity ledger still grade the test. Limited by design to three operators and constant-bound names.
- A name rebound through a route the count does not see (`globals()["N"] = 5`, `exec`, a star import) is folded with its constant value. Generated tests do not do this in practice; accepted.
- Decimal arithmetic differs from Python float arithmetic: `0.1 + 0.2` is credited as 0.3 although Python computes 0.30000000000000004. This is intended and matches how the module compares values.
- Cost: one extra pass over the tree, linear in its size.
- No host, cluster or data risk. The change is a pure function with unit tests.

## Revision

Revised on 2026-12-05 after the Codex plan review: the binding rule now counts every binding form, arithmetic is exact, and folding is iterative.

## Verification

Run from the repository root with the backend virtualenv:

- `apps/backend/.venv/bin/pytest tests/test_criterion_literals.py tests/test_literal_gate_waiver.py tests/test_gen_functional*.py` passes.
- New tests in `tests/test_criterion_literals.py`: `NAME + 1` passes; constant `*` constant passes; `NAME - 1` with an annotated assignment passes; a nested expression passes; an unrelated value next to a derivation is still missing; a name bound twice, shadowed by a parameter or captured by `match` is not folded; division is not folded; an inexact result is not credited; an arithmetic error in one expression does not hide another; a chain of more than 1,000 additions folds without an error.
- `tests/test_literal_gate_waiver.py`: the notes-api test passes for "a title of 101 chars returns 422", and for the full criterion the result is not ok with `missing == ["201"]`.
- The existing #888 tests (`test_rewritten_criterion_is_rejected`, `test_dropping_the_literal_flips_the_verdict`) pass unchanged.
- `ruff check` and `ruff format --check` on the changed files, and `scripts/ratchet_lint.py`, report nothing new.
