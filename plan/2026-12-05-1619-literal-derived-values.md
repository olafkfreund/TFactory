---
status: approved
issue: 1619
spec: spec/2026-12-05-1619-literal-derived-values.md
coders:
  1: claude # independent: no Deps, passes its own check (the twelve named tests fail, the rest pass); wave is Claude-only by owner decision
  2: claude # independent once step 1 is done; wave is Claude-only by owner decision
  3: claude # independent once step 2 is done; wave is Claude-only by owner decision
tiers:
  1: "standard — test-only, but three files and about 120 lines; defines the acceptance check for step 2, checked by pytest"
  2: "standard — local new logic in one pure function, regression tests from step 1"
  3: "light — run the existing checks, no code"
reviewers:
  - codex (plan) # default plan reviewer; step 2 is standard
  - codex (diff) # provider other than the implementer
files:
  - apps/backend/agents/criterion_literals.py
  - tests/test_criterion_literals.py
  - tests/test_literal_gate_waiver.py
  - tests/test_gen_functional_two_step.py
  - plan/2026-12-05-1619-literal-derived-values.md
dependencies: []
---

# Plan: Count values a generated test derives from its own literals

The criterion-literal gate (#888) compares the numbers a criterion states with the numbers in the generated test's code. For Python it reads numeric constants from the AST, so a value the test computes (`LIMIT + 1`) is reported missing and the subtask is replanned (#1619, symptom 1).

Approved decisions, copied from the spec:

- Change one function: `_python_code_values` in `apps/backend/agents/criterion_literals.py`. It also returns the results of `+`, `-` and `*` over numeric constants and names bound to numeric constants.
- A name counts only when the whole file binds it exactly once and that binding is `NAME = <numeric constant>` (`ast.Assign` with a single `ast.Name` target, or `ast.AnnAssign` with a value). Every binding form is counted: `ast.Name` with `Store` context, parameters (`ast.arg`), and any node with an identifier in a `name`, `asname` or `rest` field (function and class names, import aliases, `except ... as` names, `match` captures, type parameters). A shadowed or rebound name is never folded. A binding written directly in a class body is never collected. Booleans are not numbers.
- Arithmetic is done in `Decimal`, exact and bounded: precision 15 with the `Inexact` trap on, and a result of magnitude 10^15 or more is dropped. Any `ArithmeticError` drops that one expression only.
- Folding is iterative (innermost expression first) and adds no new way to raise. The second caller of `code_values` (`gen_functional.py:1291`, `:1315`) does not catch exceptions.
- Known and accepted: a function-local constant used in another function is folded (that test raises `NameError` when run). `code_values` can already raise on extreme input (`RecursionError` in `ast.parse` at about 10,000 chained operators, `ValueError` on an integer literal over 4,300 digits); that is not changed here.
- No other operator, no function call, no attribute, no import is evaluated. The gate never executes generated code.
- Go, JavaScript and TypeScript keep the text fallback (`_stripped_code_values`). No change.
- The waiver in `apps/backend/agents/gen_functional.py` (`_waive_repeated_literal_rejection`, lines 732-772) is not changed. It stays the backstop.
- Cross-case value: the #1619 criterion "POST /notes returns 201; a title of 101 chars returns 422" still fails for the 422 test with `missing == ["201"]`. No rule is added for it; the waiver handles it. A rule would let a dropped value through and weaken #888.
- #888 must hold: a value that is neither written nor derivable is rejected. The existing tests `test_rewritten_criterion_is_rejected` and `test_dropping_the_literal_flips_the_verdict` in `tests/test_criterion_literals.py` must pass unchanged.
- Out of scope: the partial-verify path in `apps/backend/agents/planner.py` (#1619 symptom 2; see #1620 and #1634), `CHANGELOG.md`, and any other issue.

Work in the team worktree on branch `fix/1619-literal-derived-values` (base `dev`). All commands run from the worktree root.

## Steps

1. `tests/test_literal_gate_waiver.py:13-29`, `tests/test_gen_functional_two_step.py` and `tests/test_criterion_literals.py` (append after `test_code_values_excludes_booleans`, lines 293-295, before `test_enabled_opt_out`): write the tests first.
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
     - `test_annotated_name_minus_constant_is_asserted`: source `"CAP: int = 100\ndef test_x():\n    assert left() == CAP - 1\n"`, criterion `"99 remain"` → `ok is True`.
     - `test_nested_expression_is_asserted`: source `"A = 100\ndef test_x():\n    assert total() == (A + 25) * 2\n"`, criterion `"total is 250"` → `ok is True`.
     - `test_shadowed_name_is_not_folded`, parametrized over two sources, criterion `"limit is 101"` → `missing == ["101"]`: a parameter (`"N = 100\ndef test_x(N):\n    assert f(N + 1)\n"`) and a `match` capture (`"N = 100\ndef test_x():\n    match 5:\n        case N:\n            assert f(N + 1)\n"`).
     - `test_inexact_arithmetic_is_not_credited`: source `"def test_x():\n    y = (10000000000000000000000000000 + 13) - 10000000000000000000000000000\n"` (the large literal is 1 followed by 28 zeros), criterion `"result is 10"` → `missing == ["10"]`.
     - `test_arithmetic_error_drops_only_that_expression`: source `"def test_x():\n    a = 1e999 - 1e999\n    b = 1 + 2\n"`, criterion `"sum is 3"` → `ok is True`.
     - `test_long_chain_folds_without_recursion`: source `"def test_x():\n    x = " + " + ".join(["1"] * 1101) + "\n"`, criterion `"sum is 1101"` → `ok is True` (must not raise `RecursionError`).
     - `test_function_local_constant_is_folded`: source `"def test_x():\n    n = 100\n    assert f(n + 1)\n"`, criterion `"limit is 101"` → `ok is True`.
     - Add two sources to the `test_shadowed_name_is_not_folded` parameters: a class-body constant (`"class T:\n    N = 100\n    def test_x(self):\n        assert f(N + 1)\n"`) and a type parameter (`"N = 100\ndef test_x[N]():\n    assert f(N + 1)\n"`).
     - `test_large_product_does_not_match_a_rounded_criterion_number`: source `"def test_x():\n    y = 100000000000000 * 100000000000000\n"`, criterion `"id is 10000000000000000000000000001"` → `ok is False`.
     - `test_code_values_holds_a_derived_value_only_while_it_is_derived`: with the `LIMIT = 100` / `LIMIT + 1` source, `Decimal("101") in code_values(source)`; after `source.replace(" + 1", "")` it is not. This is the ingredient of the #1516 locked-value check (`locked - code_values(final)`).
     - `test_derivation_does_not_rescue_the_888_case`: `check_criterion_literals(AC3_DESCRIPTION, REWRITTEN_TEST)` (existing module constants, lines 27-58) → `missing == ["11.76"]`.
   - In `tests/test_gen_functional_two_step.py`, after `test_wiring_that_adopts_the_implementation_value_is_rejected` (lines 150-158), add the constant `_DERIVED = "from shop import total\n\nNET = 10\n\n\ndef test_total():\n    assert total() == NET + 1.76\n"` next to the other source constants (lines 18-25) and two tests using the existing `spec`, `project` and `sdk` fixtures:
     - `test_a_value_derived_in_the_draft_may_be_written_out_by_wiring`: `sdk(_DERIVED, _WIRED_KEEPS)`; `await run_gen_functional(spec, project) is True`.
     - `test_a_value_derived_in_the_draft_is_locked`: `sdk(_DERIVED, _ASSERT_IMPL)`; the run returns `False` and `json.loads((spec / "status.json").read_text())["phase"] == "gen_functional_assertions_changed"`. Before the fix the phase is `gen_functional_criterion_literal_rejected`, because the draft's 11.76 is not seen and nothing is locked.
   → verify by `env -u PYTHONPATH apps/backend/.venv/bin/pytest -q tests/test_criterion_literals.py tests/test_literal_gate_waiver.py tests/test_gen_functional_two_step.py`: exactly these twelve fail and every other test passes: `test_function_local_constant_is_folded`, `test_a_value_derived_in_the_draft_is_locked`, `test_derived_value_passes_the_gate`, `test_cross_case_value_is_still_flagged_so_the_waiver_ends_that_loop` (today `missing` is `["201", "101"]`), `test_name_plus_constant_is_asserted`, `test_constant_times_constant_is_asserted`, `test_decimal_sum_is_exact`, `test_annotated_name_minus_constant_is_asserted`, `test_nested_expression_is_asserted`, `test_arithmetic_error_drops_only_that_expression`, `test_long_chain_folds_without_recursion`, `test_code_values_holds_a_derived_value_only_while_it_is_derived`. The negatives (unrelated value, rebound, the four shadowed cases, division, inexact, large product, #888) and `test_a_value_derived_in_the_draft_may_be_written_out_by_wiring` pass before and after. Do not commit a red tree: commit steps 1 and 2 together.
   Deps: none
   Traps: `tests/test_literal_gate_waiver.py` is read as text by the criterion-authority corpus scan (see the comment at line 66 of that file); do not write phrases such as "the spec is wrong" in comments or strings. If `apps/backend/.venv` is missing in the worktree, symlink it: `ln -sfn /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv apps/backend/.venv`. The shell's `PYTHONPATH` (set by the pre-commit Nix wrapper) breaks the venv's pytest with `ImportError: cannot import name '_console_main'`; always prefix `env -u PYTHONPATH`.

2. `apps/backend/agents/criterion_literals.py:50-55` (imports), `:161-188` (`_python_code_values`) and `:27-40` (module docstring): add the folding.
   - Imports: add `import operator`, `from collections import Counter`, `from collections.abc import Callable`, and extend the decimal import to `from decimal import Decimal, Inexact, InvalidOperation, localcontext`.
   - Above `_python_code_values`, add this code. It was type-checked with `mypy --strict` and passes `ruff check` with `standards/ruff.toml` and `ruff format --check` as written:

     ```python
     _FOLD_OPS: dict[type[ast.operator], Callable[[Decimal, Decimal], Decimal]] = {
         ast.Add: operator.add,
         ast.Sub: operator.sub,
         ast.Mult: operator.mul,
     }


     def _number(node: ast.AST) -> Decimal | None:
         """Exact value of a numeric constant node; ``None`` for anything else (bools too)."""
         if (
             isinstance(node, ast.Constant)
             and not isinstance(node.value, bool)
             and isinstance(node.value, int | float)
         ):
             try:
                 return Decimal(str(node.value))
             except (ArithmeticError, ValueError):  # e.g. an int too long for str()
                 return None
         return None


     def _binding_counts(tree: ast.AST) -> Counter[str]:
         """How often each identifier is bound anywhere in the file, by any form.

         Read generically so a binding form added by a later Python is still seen:
         assignment targets, parameters, and every node that carries an identifier in
         ``name`` (def, class, except, match capture, type parameter, import),
         ``asname`` or ``rest``. Over-counting is the safe direction.
         """
         counts: Counter[str] = Counter()
         for node in ast.walk(tree):
             if isinstance(node, ast.Name):
                 if isinstance(node.ctx, ast.Store):
                     counts[node.id] += 1
             elif isinstance(node, ast.arg):
                 counts[node.arg] += 1
             else:
                 for attr in ("name", "asname", "rest"):
                     ident = getattr(node, attr, None)
                     if isinstance(ident, str):
                         counts[ident.split(".")[0]] += 1
         return counts


     def _constant_names(tree: ast.AST) -> dict[str, Decimal]:
         """Names the file binds exactly once, to a numeric constant.

         Class-body bindings are skipped: a method cannot read them as bare names.
         """
         counts = _binding_counts(tree)
         in_class_body = {
             id(stmt)
             for cls in ast.walk(tree)
             if isinstance(cls, ast.ClassDef)
             for stmt in cls.body
         }
         names: dict[str, Decimal] = {}
         for node in ast.walk(tree):
             target: ast.expr
             bound: ast.expr
             if id(node) in in_class_body:
                 continue
             if isinstance(node, ast.Assign) and len(node.targets) == 1:
                 target, bound = node.targets[0], node.value
             elif isinstance(node, ast.AnnAssign) and node.value is not None:
                 target, bound = node.target, node.value
             else:
                 continue
             if isinstance(target, ast.Name) and counts[target.id] == 1:
                 value = _number(bound)
                 if value is not None:
                     names[target.id] = value
         return names


     # Derived values are credited only up to this many significant digits and this
     # magnitude. ``_norm`` rounds longer criterion numbers to the default 28-digit
     # context, so a larger exact product could equal a criterion value it is not.
     _FOLD_DIGITS = 15


     def _derived_values(tree: ast.AST) -> set[Decimal]:
         """Results of ``+ - *`` over numeric constants and constant names (#1619).

         A test that asserts ``LIMIT + 1`` asserts 101 although no ``101`` is in the
         source. Kept narrow on purpose: every operator added here widens what counts
         as asserted. Exact arithmetic only: a result that would need rounding, or
         that exceeds ``_FOLD_DIGITS``, is dropped, never credited.
         """
         names = _constant_names(tree)
         folded: dict[int, Decimal] = {}

         def operand(node: ast.expr) -> Decimal | None:
             if isinstance(node, ast.Name):
                 return names.get(node.id)
             if isinstance(node, ast.BinOp):
                 return folded.get(id(node))
             return _number(node)

         binops = [n for n in ast.walk(tree) if isinstance(n, ast.BinOp)]
         with localcontext() as ctx:
             ctx.prec = _FOLD_DIGITS
             ctx.traps[Inexact] = True
             # ast.walk is breadth-first, so reversed order visits operands before
             # the expression that uses them: no recursion, however long the chain.
             for node in reversed(binops):
                 op = _FOLD_OPS.get(type(node.op))
                 left, right = operand(node.left), operand(node.right)
                 if op is None or left is None or right is None:
                     continue
                 try:
                     result = op(left, right).normalize()
                 except ArithmeticError:  # inexact, or e.g. inf - inf
                     continue
                 if result.adjusted() < _FOLD_DIGITS:
                     folded[id(node)] = result
         return set(folded.values())
     ```

   - In `_python_code_values`, change the final `return values` to `return values | _derived_values(tree)` and add one sentence to its docstring: values derived by `+`, `-`, `*` from numeric constants and constant names count too (#1619).
   - Module docstring, list "What it deliberately does NOT do" (lines 27-40): add one bullet saying that derived values count only for Python and only for `+ - *` over numeric constants and names bound once to a numeric constant; anything else derived (division, calls, Go/JS arithmetic) is still reported and left to the #1619 waiver in `gen_functional`.
   → verify by `env -u PYTHONPATH apps/backend/.venv/bin/pytest -q tests/test_criterion_literals.py tests/test_literal_gate_waiver.py tests/test_gen_functional_two_step.py`: all pass.
   Deps: 1
   Traps: do not edit `code_values`, `check_criterion_literals`, `_stripped_code_values` or anything in `gen_functional.py`. `code_values` has a second caller, the locked-value check of two-step generation (`gen_functional.py:1291` and `:1315`, #1516); it uses the same function on the draft and on the final test, so it needs no change, and `tests/test_gen_functional_two_step.py` must stay green. The ratchet runs `mypy --strict` on this file and blocks any new error: keep the annotations above (`target: ast.expr`, `bound: ast.expr`, the `_FOLD_OPS` type); passing `node.value` of the joined `Assign | AnnAssign` branches straight to `_number` fails mypy. `_number` must not call `_norm`: `_norm` catches only `InvalidOperation` and `ValueError`, so under the trapping context a long literal would raise `Inexact` out of it. Do not name `ast.TypeVar` or other version-specific node classes in `_binding_counts`; keep the generic field read. Keep `_FOLD_DIGITS` and the `adjusted()` check: without them `100000000000000 * 100000000000000` satisfies a 29-digit criterion number that `_norm` rounds to 10^28. Do not replace the reversed breadth-first loop with a recursive fold. Do not add a `noqa`. Never skip the pre-commit hook.

3. Manager check of the whole change, no code:
   - `env -u PYTHONPATH apps/backend/.venv/bin/pytest -q tests/test_criterion_literals.py tests/test_literal_gate_waiver.py tests/test_gen_functional*.py tests/test_criterion_authority.py` → all pass (baseline before this change: 152 passed for the first three globs).
   - `apps/backend/.venv/bin/ruff check apps/backend tests scripts` and `apps/backend/.venv/bin/ruff format --check apps/backend/agents/criterion_literals.py tests/test_criterion_literals.py tests/test_literal_gate_waiver.py` → clean.
   - `env -u PYTHONPATH apps/backend/.venv/bin/python scripts/ratchet_lint.py --base origin/dev --package apps/backend` → exit 0.
   - `git diff --stat origin/dev...HEAD` lists only the paths in `files:` plus the intent and spec files.
   - Open the pull request against `dev`. The body links `intent/`, `spec/` and `plan/` for this slug, says "Fixes #1619", names the `code_values` exception hardening (Draft review, round 2 F3) as follow-up work, and states that symptom 2 (partial verify after the replan budget) was handled by #1620 and #1634 and is not changed here. Never merge it.
   Deps: 2
   Traps: `gh` watch commands need `--interval 60`. A CI failure shared by every pull request (for example a base-image advisory) is reported as blocked, not polled. Do not touch the cluster, gitops or secrets.

## Post-merge

1. None required. The change ships with the next TFactory release. On the next Python verify run whose test derives a criterion value, `status.json` should show no `gen_functional_criterion_literal_rejected` entry for that subtask.

## Tests

- `env -u PYTHONPATH apps/backend/.venv/bin/pytest -q tests/test_criterion_literals.py tests/test_literal_gate_waiver.py tests/test_gen_functional*.py tests/test_criterion_authority.py` → all pass.
- Red before the fix (step 1 alone): the twelve tests named in step 1 fail; nothing else does.
- `ruff check`, `ruff format --check` and `scripts/ratchet_lint.py --base origin/dev --package apps/backend` → no new finding.

## Rollback

Revert the implementation commit. The change is one pure function and its tests; there is no data, schema or configuration to undo. With the commit reverted the gate rejects derived values again and the #1620 waiver ends the loop after two rejections, as before.

## Draft review

Codex plan review, read-only, two rounds on 2026-12-05 (`codex exec --sandbox read-only`). Both ended NOT READY. The cap is two rounds, so the round 2 fixes below were not reviewed again; the diff review is the next independent check. Review output is advice and approves nothing.

Round 1 (5 findings):

- F1 CONFIRMED, blocker: the proposed `_constant_names` failed `mypy --strict` (`arg-type` on `node.value`). Fixed: `target` and `bound` are assigned together in each branch. Checked with `mypy --strict`.
- F2 CONFIRMED, high: a `match` capture shadowing a module constant was folded with the module value, and inexact `Decimal` arithmetic credited a wrong value. Fixed: every binding form is counted and the `Inexact` trap is on. Spec revised and re-approved.
- F3 CONFIRMED, high: a recursive fold raised `RecursionError` on a chain of 1,100 additions, and the locked-value caller does not catch it. Fixed: folding is iterative.
- F4 (marked REFUTED by the reviewer, meaning the plan's claim was wrong): step 1 named four red tests, the cross-case test is red too. Fixed: the red list is exact.
- F5 CONFIRMED, medium: no tests for subtraction, nesting, annotated assignment, error isolation, or the two-step lock. Fixed: cases added.

Round 2 (4 findings):

- F1 CONFIRMED, blocker: the exact product 10^28 satisfied the criterion number 10000000000000000000000000001, which `_norm` rounds. Fixed: folding is bounded to 15 digits and magnitude below 10^15; regression test added.
- F2 CONFIRMED, blocker: a class-body constant was folded in a method, and a type parameter (`def test_x[N]`) was not counted as a binding. Fixed: class-body bindings are skipped and bindings are counted through the generic `name`/`asname`/`rest` fields; two regression cases added. Not taken: full use-site scope resolution. A function-local constant used in another function is still folded; that test raises `NameError` when run, so it cannot pass silently.
- F3 CONFIRMED, blocker: `code_values` can raise before folding starts (`RecursionError` in `ast.parse` at about 10,000 chained operators; `ValueError` in the existing `str(raw)` for an integer literal over 4,300 digits). Rejected for this plan: both exist today on `dev`, folding adds no new exception path, and hardening the entry point is outside #1619. The plan's earlier claim "must not raise on valid Python" was wrong and is corrected. The pull request must name this as follow-up work.
- F4 CONFIRMED, verification gap: the two-step lock had no derived-value integration test. Fixed: two tests in `tests/test_gen_functional_two_step.py`, tried against the candidate code (pass) and against `dev` (the lock test fails with phase `gen_functional_criterion_literal_rejected`).

Unverified by the reviewer in both rounds: the full pytest run (its sandbox had no writable temporary directory) and the ratchet. The author ran the baseline (152 passed) and checked the step 2 code with `mypy --strict`, `ruff check --config standards/ruff.toml` and `ruff format --check`; all clean. The step 1 test list was not run as written; its cases were run as a script against the candidate code and gave the stated results.

## Deviations

- Steps 1 and 2, tests: the `LIMIT = 100` / `LIMIT + 1` source is one module constant (`_LIMIT_PLUS_ONE`) used by the three tests that share it, and the four `test_shadowed_name_is_not_folded` cases carry `ids=`. No case, source or expected value differs from the plan.
- Step 2: the docstring of `_python_code_values` was re-wrapped around the added sentence. The folding code is the plan's block, unchanged.

- Diff review round 1 (two confirmed blockers): `_constant_names` returns no names when the file has `from x import *`; `_number` refuses ints above 2**53 so a float-mixed result is never credited by exact Decimal arithmetic. Two tests added (`wildcard-import` case, `test_int_beyond_float_precision_is_not_folded`).

- Follow-up diff review `ed211e9c-443a-4e80-b9ca-c283772c5a32`, steps 1 and 2. Python arithmetic folding checks float token spellings before using them. At and above 2**53 it compares against the exact float value, so the reported subtraction credits 128. Integer-only subtraction can use operands above 2**53. Mixed arithmetic still rejects integers beyond that bound. Constant collection tracks class scope through control-flow blocks and resumes collection inside methods. Each fix has a regression test in `tests/test_criterion_literals.py`.
- Exact criterion matching for values such as `101.00000000000000000000000001` needs the owner to approve a scope change for criterion normalization or comparison in both the gate and the two-step lock. `env -u PYTHONPATH apps/backend/.venv/bin/python -c 'import sys; sys.path.insert(0, "apps/backend"); from agents.criterion_literals import check_criterion_literals; token = "101.00000000000000000000000001"; result = check_criterion_literals(f"total is {token}", "x = 100 + 1"); assert result.missing == [token], result'` → exit 1. The gate still returns `ok=True` and `missing=[]`.
- Before the fixes, `env -u PYTHONPATH apps/backend/.venv/bin/python -m pytest -q tests/test_criterion_literals.py -k 'float_conversion or large_integer_subtraction or class_control_flow'` → exit 1, 3 failed and 60 deselected. Folding credited 100 for the float subtraction, missed 7 for the integer subtraction, and credited 101 from the class binding. The same command after the fixes → exit 0, 3 passed and 60 deselected.
- `env -u PYTHONPATH apps/backend/.venv/bin/python -m pytest -q tests/test_criterion_literals.py tests/test_literal_gate_waiver.py tests/test_gen_functional*.py tests/test_criterion_authority.py` → exit 0, 199 passed.
- `apps/backend/.venv/bin/ruff check apps/backend/agents/criterion_literals.py tests/test_criterion_literals.py` → exit 0, both files clean. The same check with `--config standards/ruff.toml` → exit 0. `apps/backend/.venv/bin/ruff format --check apps/backend/agents/criterion_literals.py tests/test_criterion_literals.py` → exit 0, 2 files already formatted.
- `env -u PYTHONPATH apps/backend/.venv/bin/python -m mypy --strict apps/backend/agents/criterion_literals.py` → exit 1, 158 errors across 13 imported files. The file-scoped check `env -u PYTHONPATH apps/backend/.venv/bin/python -m mypy --strict --follow-imports=silent apps/backend/agents/criterion_literals.py` → exit 0, 1 source file checked with no issues.

- 2026-12-12 (manager): merged `origin/dev` into the branch (no rebase, so no force push). The open diff-review finding about values beyond float precision is a low-impact, fail-open edge case outside this plan's files, so it is deferred to #1780 instead of extending the plan. Symptom 2 of #1619 (the partial-verify path leaving lanes pending) is not in this plan, so the PR says `Refs #1619`.

## Evidence

Implementer, 2026-12-05, in the team worktree:

- Step 1 alone (tests only, before the fix): `env -u PYTHONPATH apps/backend/.venv/bin/pytest -q tests/test_criterion_literals.py tests/test_literal_gate_waiver.py tests/test_gen_functional_two_step.py` → 12 failed, 65 passed; the failures are exactly the twelve tests named in step 1.
- Step 2 (same command) → 77 passed, exit 0.
- Step 3: `env -u PYTHONPATH apps/backend/.venv/bin/pytest -q tests/test_criterion_literals.py tests/test_literal_gate_waiver.py tests/test_gen_functional*.py tests/test_criterion_authority.py` → 194 passed, exit 0. `ruff check apps/backend tests scripts` → exit 0. `ruff format --check` on the four changed Python files → exit 0.
- Step 3, after the implementation commit `6ffc1edd`: `env -u PYTHONPATH apps/backend/.venv/bin/python scripts/ratchet_lint.py --base origin/dev --package apps/backend` → "ratchet PASSED: no changed file regressed (ruff + mypy)", exit 0. The pre-commit hook's critical lane → 801 passed, 1 skipped. `git diff --stat origin/dev...HEAD` lists the five paths in `files:` plus the intent and spec files, nothing else.

## Review triage

- codex-plan r1: not obtained (plan review ran before the triage format was used; its findings are in the spec and plan revision commits)
- codex-diff r1: 2 findings
- codex-diff r1 F1 [blocker] `_constant_names` misses rebinding under a wildcard import => fixed (`wildcard-import` case in tests/test_criterion_literals.py)
- codex-diff r1 F2 [blocker] ints above 2**53 credited through float rounding => fixed (`test_int_beyond_float_precision_is_not_folded`)
- codex-diff r2: 1 finding
- codex-diff r2 F1 exact criterion matching for values beyond float precision (`101.00000000000000000000000001`) needs a rule shared by the gate and the two-step lock => deferred: #1780
- codex-diff r3: 4 findings (2026-12-12; NOT READY, returned to the owner under the batch rules)
- codex-diff r3 F1 [blocker] Decimal folding over float operands can credit an exact integer criterion that Python's float result does not equal (`(1000000000000.01 - 1000000000000.0) * 10000` credited as 100) => deferred: #1619
- codex-diff r3 F2 a constant replaced by `patch.object`/monkeypatch is still folded => deferred: #1619
- codex-diff r3 F3 class-private name mangling (`__N` inside `TestX`) folds the wrong binding => deferred: #1619
- codex-diff r3 F4 `from x import LIMIT as DEFAULT_LIMIT` counts both names, so a valid later `LIMIT = 100` is rejected => deferred: #1619
