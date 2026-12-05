---
status: draft
issue: 1619
spec: spec/2026-12-05-1619-literal-derived-values.md
coders:
  1: claude # independent: no Deps, passes its own check (the new tests fail for the stated reason); wave is Claude-only by owner decision
  2: claude # independent once step 1 is done; wave is Claude-only by owner decision
  3: claude # independent once step 2 is done; wave is Claude-only by owner decision
tiers:
  1: "light — test-only edits in two files, about 45 lines, checked by pytest"
  2: "standard — local new logic in one pure function, regression tests from step 1"
  3: "light — run the existing checks, no code"
reviewers:
  - codex (plan) # default plan reviewer; step 2 is standard
  - codex (diff) # provider other than the implementer
files:
  - apps/backend/agents/criterion_literals.py
  - tests/test_criterion_literals.py
  - tests/test_literal_gate_waiver.py
  - plan/2026-12-05-1619-literal-derived-values.md
dependencies: []
---

# Plan: Count values a generated test derives from its own literals

The criterion-literal gate (#888) compares the numbers a criterion states with the numbers in the generated test's code. For Python it reads numeric constants from the AST, so a value the test computes (`LIMIT + 1`) is reported missing and the subtask is replanned (#1619, symptom 1).

Approved decisions, copied from the spec:

- Change one function: `_python_code_values` in `apps/backend/agents/criterion_literals.py`. It also returns the results of `+`, `-` and `*` over numeric constants and names bound to numeric constants.
- A name counts only when the whole file binds it exactly once (one `ast.Name` with `Store` context) and that binding is `NAME = <numeric constant>` (`ast.Assign` with a single `ast.Name` target, or `ast.AnnAssign` with a value). Booleans are not numbers.
- Arithmetic is done in `Decimal`. An `ArithmeticError` drops that expression.
- No other operator, no function call, no attribute, no import is evaluated. The gate never executes generated code.
- Go, JavaScript and TypeScript keep the text fallback (`_stripped_code_values`). No change.
- The waiver in `apps/backend/agents/gen_functional.py` (`_waive_repeated_literal_rejection`, lines 732-772) is not changed. It stays the backstop.
- Cross-case value: the #1619 criterion "POST /notes returns 201; a title of 101 chars returns 422" still fails for the 422 test with `missing == ["201"]`. No rule is added for it; the waiver handles it. A rule would let a dropped value through and weaken #888.
- #888 must hold: a value that is neither written nor derivable is rejected. The existing tests `test_rewritten_criterion_is_rejected` and `test_dropping_the_literal_flips_the_verdict` in `tests/test_criterion_literals.py` must pass unchanged.
- Out of scope: the partial-verify path in `apps/backend/agents/planner.py` (#1619 symptom 2; see #1620 and #1634), `CHANGELOG.md`, and any other issue.

Work in the team worktree on branch `fix/1619-literal-derived-values` (base `dev`). All commands run from the worktree root.

## Steps

1. `tests/test_literal_gate_waiver.py:13-29` and `tests/test_criterion_literals.py` (append after `test_code_values_excludes_booleans`, lines 293-295, before `test_enabled_opt_out`): write the tests first.
   - In `test_literal_gate_waiver.py`: change the comment on lines 13-14 to say that 101 is derived and now folded, and that 201 belongs to another case. Keep `NOTES_CRITERION` and `NOTES_TEST` as they are. Add `NOTES_DERIVED_CRITERION = "a title of 101 chars returns 422"`. Replace the test on lines 26-29 with two tests:
     - `test_derived_value_passes_the_gate`: keeps the Go assertion (`check_criterion_literals(GO_CRITERION, GO_TEST, language="go").ok`) and asserts `check_criterion_literals(NOTES_DERIVED_CRITERION, NOTES_TEST).ok`.
     - `test_cross_case_value_is_still_flagged_so_the_waiver_ends_that_loop`: `result = check_criterion_literals(NOTES_CRITERION, NOTES_TEST)`; assert `not result.ok` and `result.missing == ["201"]`.
   - In `test_criterion_literals.py`, add under a comment `# --- derived values (#1619) ---`:
     - `test_name_plus_constant_is_asserted`: source `"LIMIT = 100\ndef test_x():\n    assert len(make(LIMIT + 1)) > 0\n"`, criterion `"a title of 101 chars is rejected"` → `ok is True`.
     - `test_constant_times_constant_is_asserted`: source `"def test_x():\n    assert ttl() == 60 * 60\n"`, criterion `"the token lives 3600 seconds"` → `ok is True`.
     - `test_decimal_sum_is_exact`: source asserts `x == 0.1 + 0.2`, criterion `"total is 0.3"` → `ok is True`.
     - `test_unrelated_value_next_to_a_derivation_is_still_missing`: the `LIMIT = 100` / `LIMIT + 1` source, criterion `"a title of 102 chars is rejected"` → `ok is False`, `missing == ["102"]`.
     - `test_rebound_name_is_not_folded`: source `"N = 100\nN = 5\ndef test_x():\n    assert f(N + 1)\n"`, criterion `"limit is 101"` → `missing == ["101"]`.
     - `test_division_is_not_folded`: source asserts `x == 100 / 2`, criterion `"half is 50"` → `missing == ["50"]`.
     - `test_derivation_does_not_rescue_the_888_case`: `check_criterion_literals(CRITERION, REWRITTEN_TEST)` (use the existing module constants for the #888 criterion and the rewritten test; read their names at the top of the file, lines 28-58) → `missing == ["11.76"]`.
   → verify by `env -u PYTHONPATH apps/backend/.venv/bin/pytest -q tests/test_criterion_literals.py tests/test_literal_gate_waiver.py`: exactly the four folding tests fail (`test_derived_value_passes_the_gate`, `test_name_plus_constant_is_asserted`, `test_constant_times_constant_is_asserted`, `test_decimal_sum_is_exact`); every other test passes, including the four negatives. Do not commit a red tree: commit steps 1 and 2 together.
   Deps: none
   Traps: `tests/test_literal_gate_waiver.py` is read as text by the criterion-authority corpus scan (see the comment at line 66 of that file); do not write phrases such as "the spec is wrong" in comments or strings. If `apps/backend/.venv` is missing in the worktree, symlink it: `ln -sfn /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv apps/backend/.venv`. The shell's `PYTHONPATH` (set by the pre-commit Nix wrapper) breaks the venv's pytest with `ImportError: cannot import name '_console_main'`; always prefix `env -u PYTHONPATH`.

2. `apps/backend/agents/criterion_literals.py:50-55` (imports), `:161-188` (`_python_code_values`) and `:27-40` (module docstring): add the folding.
   - Imports: add `import operator`, `from collections import Counter`, `from collections.abc import Callable`.
   - Above `_python_code_values`, add:

     ```python
     _FOLD_OPS: dict[type[ast.operator], Callable[[Decimal, Decimal], Decimal]] = {
         ast.Add: operator.add,
         ast.Sub: operator.sub,
         ast.Mult: operator.mul,
     }


     def _number(node: ast.AST) -> Decimal | None:
         """Value of a numeric constant node; ``None`` for anything else (bools too)."""
         if (
             isinstance(node, ast.Constant)
             and not isinstance(node.value, bool)
             and isinstance(node.value, int | float)
         ):
             return _norm(str(node.value))
         return None


     def _constant_names(tree: ast.AST) -> dict[str, Decimal]:
         """Names the file binds exactly once, to a numeric constant."""
         stores = Counter(
             n.id
             for n in ast.walk(tree)
             if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
         )
         names: dict[str, Decimal] = {}
         for node in ast.walk(tree):
             if isinstance(node, ast.Assign) and len(node.targets) == 1:
                 target: ast.expr = node.targets[0]
             elif isinstance(node, ast.AnnAssign) and node.value is not None:
                 target = node.target
             else:
                 continue
             if isinstance(target, ast.Name) and stores[target.id] == 1:
                 value = _number(node.value)
                 if value is not None:
                     names[target.id] = value
         return names


     def _derived_values(tree: ast.AST) -> set[Decimal]:
         """Results of ``+ - *`` over numeric constants and constant names (#1619).

         A test that asserts ``LIMIT + 1`` asserts 101 although no ``101`` is in
         the source. Kept narrow on purpose: every operator added here widens what
         counts as asserted.
         """
         # shortcut: a parameter shadowing a module constant folds with the module
         # value (ast.arg is not counted as a binding); resolve scopes if it misfires.
         names = _constant_names(tree)

         def fold(node: ast.AST) -> Decimal | None:
             if isinstance(node, ast.Name):
                 return names.get(node.id)
             if isinstance(node, ast.BinOp) and type(node.op) in _FOLD_OPS:
                 left, right = fold(node.left), fold(node.right)
                 if left is None or right is None:
                     return None
                 try:
                     return _FOLD_OPS[type(node.op)](left, right)
                 except ArithmeticError:  # e.g. inf - inf
                     return None
             return _number(node)

         derived: set[Decimal] = set()
         for node in ast.walk(tree):
             if isinstance(node, ast.BinOp):
                 value = fold(node)
                 if value is not None:
                     derived.add(value.normalize())
         return derived
     ```

   - In `_python_code_values`, change the final `return values` to `return values | _derived_values(tree)` and add one sentence to its docstring: values derived by `+`, `-`, `*` from numeric constants and constant names count too (#1619).
   - Module docstring, list "What it deliberately does NOT do" (lines 27-40): add one bullet saying that derived values count only for Python and only for `+ - *` over numeric constants and names bound once to a numeric constant; anything else derived (division, calls, Go/JS arithmetic) is still reported and left to the #1619 waiver in `gen_functional`.
   → verify by `env -u PYTHONPATH apps/backend/.venv/bin/pytest -q tests/test_criterion_literals.py tests/test_literal_gate_waiver.py`: all pass.
   Deps: 1
   Traps: do not edit `code_values`, `check_criterion_literals`, `_stripped_code_values` or anything in `gen_functional.py`. `code_values` has a second caller, the locked-value check of two-step generation (`gen_functional.py:1291` and `:1315`, #1516); it uses the same function on the draft and on the final test, so it needs no change, and `tests/test_gen_functional_two_step.py` must stay green. The ratchet runs `mypy --strict` on this file and blocks any new error: keep the annotations above (`target: ast.expr`, the `_FOLD_OPS` type). If the ratchet's ruff set rejects the nested `fold` for complexity, move it to a module-level function taking `names`; do not add a `noqa`. Never skip the pre-commit hook.

3. Manager check of the whole change, no code:
   - `env -u PYTHONPATH apps/backend/.venv/bin/pytest -q tests/test_criterion_literals.py tests/test_literal_gate_waiver.py tests/test_gen_functional*.py tests/test_criterion_authority.py` → all pass (baseline before this change: 152 passed for the first three globs).
   - `apps/backend/.venv/bin/ruff check apps/backend tests scripts` and `apps/backend/.venv/bin/ruff format --check apps/backend/agents/criterion_literals.py tests/test_criterion_literals.py tests/test_literal_gate_waiver.py` → clean.
   - `env -u PYTHONPATH apps/backend/.venv/bin/python scripts/ratchet_lint.py --base origin/dev --package apps/backend` → exit 0.
   - `git diff --stat origin/dev...HEAD` lists only the paths in `files:` plus the intent and spec files.
   - Open the pull request against `dev`. The body links `intent/`, `spec/` and `plan/` for this slug, says "Fixes #1619", and states that symptom 2 (partial verify after the replan budget) was handled by #1620 and #1634 and is not changed here. Never merge it.
   Deps: 2
   Traps: `gh` watch commands need `--interval 60`. A CI failure shared by every pull request (for example a base-image advisory) is reported as blocked, not polled. Do not touch the cluster, gitops or secrets.

## Post-merge

1. None required. The change ships with the next TFactory release. On the next Python verify run whose test derives a criterion value, `status.json` should show no `gen_functional_criterion_literal_rejected` entry for that subtask.

## Tests

- `env -u PYTHONPATH apps/backend/.venv/bin/pytest -q tests/test_criterion_literals.py tests/test_literal_gate_waiver.py tests/test_gen_functional*.py tests/test_criterion_authority.py` → all pass.
- Red before the fix (step 1 alone): the four folding tests named in step 1 fail with `assert False is True` or `assert False`.
- `ruff check`, `ruff format --check` and `scripts/ratchet_lint.py --base origin/dev --package apps/backend` → no new finding.

## Rollback

Revert the implementation commit. The change is one pure function and its tests; there is no data, schema or configuration to undo. With the commit reverted the gate rejects derived values again and the #1620 waiver ends the loop after two rejections, as before.

## Draft review

Pending.

## Deviations

None yet.

## Evidence

None yet.

## Review triage

None yet.
