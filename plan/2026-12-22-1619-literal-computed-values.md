---
status: approved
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

- **O1.** Every Gen-Functional prompt, on every language lane, asks for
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
> padding), write the resulting number itself: `title = "a" * 101`, then
> `assert len(title) == 101`, not `"a" * (LIMIT + 1)`. The number comes from
> the criterion, never from the implementation. Use the test's own language.
> The length check only confirms your input: the test must still assert the
> behaviour (here, the 422 response). Do not add an assertion only to mention
> a number.

It goes next to the existing "assert the criterion AS WRITTEN" rule, which
says not to recompute a stated value; the "from the criterion" sentence keeps
the two consistent.

`apps/backend/agents/copilot_dispatch.py` builds its own prompt and is out of
scope: nothing under `apps/` imports it.

Rejected:
- Put it in the 17 `frameworks/*/descriptor.yaml` context blocks: 17 copies,
  and misses the no-framework path.
- Append it from `prompts.py`: code for what is prompt text, and the legacy
  body already carries its own literal-check section.
- Add it to the planner or replan prompt: the planner does not write test code.

Risks:
- A prompt is a request, not a guarantee. The waiver covers the rest.
- `assert len(title) == 101` (the owner's example) checks the test's own
  input and cannot fail on the application. The text says the behaviour
  assertion is still required; the gate already counts `"a" * 101` alone, so
  this is no weaker than today.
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

1. Measure. Each task's `status.json` records every rejection in
   `replan_reasons` (`phase`, `subtask_id`, `at`) and, for spec-ingest tasks,
   `created_at` and `updated_at`, so no new code is needed. The measure is:
   **of all subtask lineages, how many were rejected at least once by the
   literal gate** (a lineage is `x`, `x-r1`, `x-r2`). Counting first
   rejections means the waiver, which only acts from the third, does not
   change the number. Waivers themselves are not counted:
   `gen_functional_warnings` is overwritten when generation completes.

   `DEPLOY` is the UTC time the change went live, in the same ISO form as
   `created_at`. "before" is tasks last written before it, "after" is tasks
   created after it; a task that spans it is dropped. Run read-only against
   the workspace root (on the server only with the owner's OK):

   ```bash
   python3 - "$WORKSPACE_ROOT" "$DEPLOY" <<'EOF'
   import json, pathlib, re, sys
   lineage = lambda i: re.sub(r"(-r\d+)+$", "", i or "")
   root, deploy = pathlib.Path(sys.argv[1]), sys.argv[2]
   rows = {"before": [], "after": []}
   for st in root.glob("workspaces/*/specs/*/status.json"):
       s = json.loads(st.read_text())
       plan = st.with_name("test_plan.json")
       made, last = s.get("created_at"), s.get("updated_at")
       if not (plan.exists() and made and last):
           continue
       side = "before" if last < deploy else "after" if made >= deploy else None
       if side is None:
           continue
       lit = {lineage(r.get("subtask_id")) for r in s.get("replan_reasons") or []
              if r.get("phase") == "gen_functional_criterion_literal_rejected"}
       ids = lit | {lineage(t.get("id"))
                    for p in json.loads(plan.read_text()).get("phases", [])
                    for t in p.get("subtasks", [])}
       rows[side].append((made, st.parent.name, len(lit), len(ids)))
   for side, got in rows.items():
       got = sorted(got)
       got = got[-10:] if side == "before" else got[:10]
       lit, ids = sum(r[2] for r in got), sum(r[3] for r in got)
       print(side, f"tasks={len(got)} literal={lit} lineages={ids}",
             f"share={lit / ids:.2f}" if ids else "share=n/a")
   EOF
   ```

   Success: the share after is at most half the share before. Fewer than 10
   tasks on either side means not enough data yet. Ten is a small sample;
   read it as a direction, not a proof. If the share does not drop, reopen
   #1619 with the rejected tests.

## Tests

`PYTHONPATH=apps/backend pytest tests/test_gen_functional_prompts.py
tests/test_literal_gate_waiver.py tests/test_gen_functional.py` all pass.

## Rollback

Revert the commit. Prompt text only; no data or state changes.

## Deviations

- Steps 1 and 2 are one commit, because the test fails without the prompt text.
- The legacy (no-framework) prompt is its own test, not a row of the
  framework and step matrix.
- Post-merge 1 (after diff reviews r1 to r4): the approved measurement can
  report success falsely, because it counts tasks and lineages that never
  reached the literal gate. The approved text is left as it was. Run the script
  below instead. A lineage counts only if the gate ran on it: its subtask is
  `completed`, or it has a literal rejection, or an authority rejection (that
  check runs after the literal gate, so the gate passed). Subtasks with
  `source_suite` are not lineages. A task counts if its `status` is `generated`
  or later, or it stopped (`generated_empty`, `gen_functional_failed`,
  `planner_failed`, `failed`), and it has at least one counted lineage, so
  `assertion_drift_rejected` and budget-exhausted tasks count whether or not
  the gate rejected. Cohorts, the success rule and the 10-task minimum are
  unchanged, with two conditions on reading the result. A `before` share of 0
  is not a success: there was nothing to reduce, so report it as inconclusive
  and leave #1619 open. The gate is off when
  `TFACTORY_CRITERION_LITERAL_CHECK=0`, which the workspace does not record:
  confirm it was not set to 0 in either period, or report the result as
  unverified. A subtask with no criterion text passes the gate unchecked and is
  still counted. Limit: a passed lineage is missed if a later planner replan did
  not keep its `completed` status in `test_plan.json`.

   ```bash
   python3 - "$WORKSPACE_ROOT" "$DEPLOY" <<'EOF'
   import json, pathlib, re, sys
   lineage = lambda i: re.sub(r"(-r\d+)+$", "", i or "")
   root, deploy = pathlib.Path(sys.argv[1]), sys.argv[2]
   ended = {"generated", "evaluating", "evaluated", "evaluated_empty",
            "evaluator_failed", "triaging", "triaged", "triaged_empty",
            "triager_failed", "generated_empty", "gen_functional_failed",
            "planner_failed", "failed"}
   rows = {"before": [], "after": []}
   for st in root.glob("workspaces/*/specs/*/status.json"):
       s = json.loads(st.read_text())
       plan = st.with_name("test_plan.json")
       made, last = s.get("created_at"), s.get("updated_at")
       if not (plan.exists() and made and last):
           continue
       side = "before" if last < deploy else "after" if made >= deploy else None
       if side is None or s.get("status") not in ended:
           continue
       rejected = lambda gate: {
           lineage(r.get("subtask_id")) for r in s.get("replan_reasons") or []
           if r.get("phase") == f"gen_functional_criterion_{gate}_rejected"}
       lit = rejected("literal")
       ids = lit | rejected("authority") | {
           lineage(t.get("id"))
           for p in json.loads(plan.read_text()).get("phases", [])
           for t in p.get("subtasks", [])
           if t.get("status") == "completed" and not t.get("source_suite")}
       if not ids:
           continue
       rows[side].append((made, st.parent.name, len(lit), len(ids)))
   for side, got in rows.items():
       got = sorted(got)
       got = got[-10:] if side == "before" else got[:10]
       lit, ids = sum(r[2] for r in got), sum(r[3] for r in got)
       print(side, f"tasks={len(got)} literal={lit} lineages={ids}",
             f"share={lit / ids:.2f}" if ids else "share=n/a")
   EOF
   ```
- The test loads the framework registry once (diff review r1).

## Evidence

- Before step 1: `tests/test_gen_functional_prompts.py` 52 failed, 38 passed.
- After: that file, `test_literal_gate_waiver.py`, `test_gen_functional.py`
  and `test_cache_blocks.py`, 163 passed (includes the prompt size guards).
- `ruff check` and `ruff format --check` (0.14.10) clean.
- `pytest tests/ -m "not slow"` (without `tests/postgres`): 7331 passed,
  3 failed locally, none on a touched path (`docker/test_p0_multi_arch.py`
  registry 401, `rmux/test_wrapper.py` temp dir,
  `test_project_authz_route_table.py`).

- Measurement script (after diff review r3), run from this file on throwaway
  workspaces with a true rate of 0.20, half of the `before` lineages in
  drift-rejected tasks, plus pending lineages, a `no_tests_generated` task, a
  source-suite subtask and an authority-rejected budget failure: `before` and
  `after` both read 0.20. The 96f77a7c script on the same data read
  `before` 0.22 on 5 tasks, `after` 0.20.

## Review triage

- codex r1: 3 findings
- codex r1 F1 [blocker] the waiver count can read zero because `gen_functional_warnings` is overwritten at completion => fixed (`plan/2026-12-22-1619-literal-computed-values.md`: waiver count dropped)
- codex r1 F2 [blocker] cohorts by status.json mtime cannot select runs on each side of a deploy => fixed (`plan/2026-12-22-1619-literal-computed-values.md`: cohorts by `created_at`/`updated_at`)
- codex r1 F3 [blocker] the example asserts the test's own input, a tautology => fixed (`plan/2026-12-22-1619-literal-computed-values.md`: behaviour assertion required; the length check is kept because it is the owner's example)
- codex diff r1: 2 findings
- codex diff r1 F1 the measurement counts tasks that never reached generation, so it can report success falsely => fixed (`plan/2026-12-22-1619-literal-computed-values.md`: count by `status`)
- codex diff r1 F2 the test reloads the framework registry per case => fixed (`tests/test_gen_functional_prompts.py`: loaded once)
- codex diff r2: 2 findings
- codex diff r2 F1 source-suite subtasks dilute the literal-gate denominator, so the measure can report success falsely => fixed (`plan/2026-12-22-1619-literal-computed-values.md`: script under Deviations leaves them out)
- codex diff r2 F2 [blocker] Post-merge changed after approval without re-approval => fixed (`plan/2026-12-22-1619-literal-computed-values.md`: Post-merge restored to the approved text)
- codex diff r3: 1 finding
- codex diff r3 F1 a stopped task counts only with a literal rejection, so eligibility depends on the measured outcome => fixed (`plan/2026-12-22-1619-literal-computed-values.md`: a task counts when the gate ran on a lineage; unattempted lineages left out)
- codex diff r4: 2 findings
- codex diff r4 F1 a counted lineage does not show the literal gate was enabled, so a disabled gate reads as success => fixed (`plan/2026-12-22-1619-literal-computed-values.md`: result unverified unless the setting is confirmed; no-criterion subtasks stated as a limit)
- codex diff r4 F2 a zero share on both sides meets the success rule => fixed (`plan/2026-12-22-1619-literal-computed-values.md`: a `before` share of 0 is inconclusive)
