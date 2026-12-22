---
status: draft
issue: 1619
tiers:
  1: "standard — prompt wording in three files; behaviour of the model has no deterministic check"
  2: "light — one parametrized prompt-assembly test"
reviewers:
  - codex   # plan review before approval, diff review after step 2
files:
  - plan/2026-12-22-1619-literal-computed-values.md
  - apps/backend/prompts/gen_functional.md
  - apps/backend/prompts/gen_functional_assertions.md
  - apps/backend/prompts/gen_functional-v01-legacy.md
  - tests/test_gen_functional_prompts.py
dependencies: []
---

# Plan: ask the test generator to write computed values as literals (#1619)

## Why

The criterion-literal gate (`apps/backend/agents/criterion_literals.py`) wants
every number in the criterion to appear in the test code. A test that computes
one (`"a" * (CRITERION_MAX_TITLE_CHARS + 1)` for "101 chars") is rejected and
replanned, which burns the replan budget. Owner decision 2026-12-22 (option B):
do not evaluate derived values in the gate (PR #1746 is closed, its folding
code is not reused); tell the generator to write them as literals. The waiver
in `gen_functional.py` (`_waive_repeated_literal_rejection`, after 2
rejections of one lineage) stays as the backstop.

## Proposed outcome

- **O1.** Every prompt the generator is given, on every language lane, asks for
  computed values to be written as literals.
- **O2.** Literal-gate replans can be counted before and after.

## Design

One short paragraph in each of the three prompt bodies. No code change: the
gate, the waiver, the planner and the framework descriptors stay as they are.

All lanes go through `get_tfactory_gen_functional_prompt`
(`apps/backend/prompts_pkg/prompts.py`), which picks one of three bodies, so
the three files cover every framework in `frameworks/` (python, typescript,
go, rust, java, kotlin, shell, cloud) and the evaluator's `regenerate_test` path:

| Prompt used | When |
|---|---|
| `gen_functional_assertions.md` | first of two steps (default) |
| `gen_functional.md` | wiring step, and single-session generation |
| `gen_functional-v01-legacy.md` | subtask with no `framework` |

Text (same in all three, the key sentence on one line so the test can find it):

> **Write computed values as literals.** When the criterion states a number
> and your test would build it by calculation (`limit + 1`, repetition,
> padding), write the resulting number itself: `title = "a" * 101` and
> `assert len(title) == 101`, not `"a" * (LIMIT + 1)`. The number comes from
> the criterion, never from the implementation. This is in the test's own
> language. It never replaces an assertion on the behaviour, and do not add an
> assertion only to mention a number.

It goes next to the existing "assert the criterion AS WRITTEN" rule, which
says not to recompute a stated value; the "from the criterion" sentence keeps
the two consistent.

Rejected:
- Put it in the 17 `frameworks/*/descriptor.yaml` context blocks: 17 copies,
  and misses the no-framework path.
- Append it from `prompts.py`: code for what is prompt text, and the legacy
  body already carries its own literal-check section.
- Add it to the planner or replan prompt: the planner does not write test code.

Risks:
- A prompt is a request, not a guarantee. The waiver covers the rest.
- `assert len(title) == 101` checks the test's own input and passes the gate
  without proving behaviour. The text says it never replaces the behaviour
  assertion; the gate already counted `"a" * 101` alone, so this is no weaker
  than today.
- This does not help where a subtask is asked for a number from another case
  in the same criterion (the issue's `201` on the 422 test). The waiver
  covers that.
- The issue's second symptom (partial verify leaving lanes pending) is not
  touched here.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 computed-values rule reaches every generated prompt | `pytest tests/test_gen_functional_prompts.py` | pre-merge |
| O2 replans can be compared before and after | the measurement under Post-merge | post-merge |

## Steps

1. Add the paragraph to `apps/backend/prompts/gen_functional.md` (after rule
   4, near line 52), `gen_functional_assertions.md` (after rule 1) and
   `gen_functional-v01-legacy.md` (section "3. Criterion-literal check",
   near line 92) → verify by step 2's test.
   Deps: none
   Traps: `tests/test_gen_functional_prompts.py` has a combined prompt size
   guard; `gen_functional_assertions.md` must stay free of any pointer to the
   diff or project source.
   Skills: none
2. `tests/test_gen_functional_prompts.py`: add one test that builds the real
   prompt and asserts the sentence `Write computed values as literals` is in
   it, for every framework in the registry with `step` = `single`, `assert`
   and `wire`, and once with `framework_descriptor=None`. Run it before step 1
   (must fail) and after (must pass).
   Deps: none
   Traps: the `None` path emits `DeprecationWarning`; wrap it in
   `pytest.warns`.
   Skills: none

## Post-merge

1. Measure. Each task's `status.json` already records every rejection in
   `replan_reasons` (`phase`, `subtask_id`, `at`), so no new code is needed.
   The measure is: **of all subtask lineages, how many were rejected at least
   once by the literal gate** (a lineage is `x`, `x-r1`, `x-r2`). Counting
   first rejections means the waiver, which only acts from the third, does not
   change the number.

   Run read-only against the workspace root (on the server only with the
   owner's OK), once for runs before the deploy and once after:

   ```bash
   python3 - "$WORKSPACE_ROOT" <<'EOF'
   import json, pathlib, re, sys, time
   lineage = lambda i: re.sub(r"(-r\d+)+$", "", i or "")
   for st in pathlib.Path(sys.argv[1]).glob("workspaces/*/specs/*/status.json"):
       s = json.loads(st.read_text())
       plan = st.with_name("test_plan.json")
       if not plan.exists():
           continue
       ids = {lineage(t.get("id")) for p in json.loads(plan.read_text()).get("phases", [])
              for t in p.get("subtasks", [])}
       rej = s.get("replan_reasons") or []
       lit = {lineage(r.get("subtask_id")) for r in rej
              if r.get("phase") == "gen_functional_criterion_literal_rejected"}
       waived = sum("criterion-literal gate waived" in w
                    for w in s.get("gen_functional_warnings") or [])
       day = time.strftime("%F", time.localtime(st.stat().st_mtime))
       print(day, st.parent.name, f"lineages={len(ids)} literal={len(lit)}",
             f"replans={len(rej)} waived={waived}")
   EOF
   ```

   Compare the 10 runs before with the 10 after: `sum(literal) / sum(lineages)`,
   and waivers per run. Success: the share at least halves. The date is the
   file's last change, so drop runs rerun across the deploy. Ten runs is a
   small sample; read it as a direction, not a proof. If the share does not
   drop, reopen #1619 with the rejected tests.

## Tests

`PYTHONPATH=apps/backend pytest tests/test_gen_functional_prompts.py
tests/test_literal_gate_waiver.py tests/test_gen_functional.py` all pass.

## Rollback

Revert the commit. Prompt text only; no data or state changes.

## Deviations

None yet.

## Evidence

## Review triage
