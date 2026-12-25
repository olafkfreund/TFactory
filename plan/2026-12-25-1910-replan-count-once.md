---
status: draft
issue: 1910
tiers:
  1: "standard - local logic in the replan loop; a multi-pass test checks the loop and cost bounds"
  2: "light - prompt, guide and changelog text"
reviewers:
  - agy (plan)  # independent check of the loop limits
  - agy (diff)  # a provider other than the implementer
files:
  - plan/2026-12-25-1910-replan-count-once.md
  - apps/backend/agents/planner.py
  - apps/backend/agents/gen_functional.py
  - apps/backend/prompts/planner_replan.md
  - tests/test_replan_count.py
  - tests/test_source_suite.py
  - techdocs/architecture/pipeline.md
  - docs/technical-spec.md
  - docs/tests.md
  - guides/planner-manual-smoke.md
  - guides/e2e-smoke.md
  - CHANGELOG.md
dependencies: []
---

# Plan: a replan counts a rejection once and keeps its replacement (#1910)

## Why

Both faults are in the current `dev`. The new tests fail on it.

- `prompts/planner_replan.md` rule 4 tells the model to raise `replan_count`.
  `_bump_replan_count_and_maybe_stuck` (`agents/planner.py:663`) raises it
  again. One rejection reads 2: the subtask is stuck at once and the budget of
  12 ends after 6 rejections. The code also adds one more on every re-run of
  the same replan.
- `_finalize_replan` (`agents/planner.py:991`) cuts to 30 from the end. The
  replacement is the last phase, so on a full plan it is dropped.

## Proposed outcome

- **O1.** One rejection adds one, also when the model edits the field or the
  replan is run again after a restart.
- **O2.** A full plan keeps the replacement subtask.
- **O3.** The loop stays bounded: 12 rejections, and at most 42 subtasks.
- **O4.** A rejected subtask is not generated again beside its replacement.
- **O5.** A replan that adds no replacement does not drop the criterion.

## Design

Rules, all decided by the manager on the owner's pre-approval of 2026-12-23:

- The rejection records the count. `_write_replan_request` stores
  `replan_count` (the value before this rejection). The planner sets the
  subtask to that value plus one. It does not add to what is on disk.
- A request without the field (written before this change) keeps the old
  "add one".
- The prompt no longer asks the model to edit `replan_count`.
- After a replan the cap is `30 + min(total_replans, 12)`. Each counted
  rejection gives room for one replacement. Nothing older is evicted. The
  initial plan is still cut to 30.
- Stored counts are not repaired: a stored 2 does not say whether it was one
  rejection or two. Runs resumed with such a plan count new rejections once.

- A replan that adds a new subtask id retires the rejected one: status `failed`, with
  "rejected, replaced by a replan" in `actual_output`. Left `pending`, it would
  run before its replacement, could be replaced twice and could commit a second
  test for one criterion. Until now the double count made it `stuck`, so it was
  never retried; that stays true. `stuck` still applies at a count of 2, which
  now only an already stored count, or a replan without a replacement, can reach.
- A session that adds no new subtask id (nothing appended, or the plan not
  rewritten) leaves the original as it is and writes a warning. The count still
  rises, so it is generated once more, is `stuck` at 2, and the budget holds.
- The model rewrites the plan and can drop `replan_reason`. The code restores it
  from the request when it is missing.
- The partial-verify check in `gen_functional` counts a rejected `failed`
  subtask like a `stuck` one.
- There is no limit per criterion. Each replacement has a new id and starts at
  0, so one criterion can use the whole budget of 12.

Known limit: the same replan run twice can append a second replacement, and
both are generated (the count stays right). Old code does the same. The only
caller is the rejection in `gen_functional`, so this takes a crash between the
planner session and the finalize step. Not handled here.

Rejected: retrying the original once. It costs a second planner session per bad
subtask and duplicates tests.

What changes for an operator: the budget now lasts 12 rejections instead of 6,
so a bad run can spend up to 12 planner sessions. A retired subtask shows as
`failed`, not `stuck`.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 one rejection adds one | `test_one_rejection_counts_once`, `test_rejection_writes_the_count_it_saw` | pre-merge |
| O2 the replacement is kept | `test_full_plan_keeps_one_replacement`, `test_replan_loop_ends_at_the_budget` (every later one too) | pre-merge |
| O3 the loop stays bounded | `test_replan_loop_ends_at_the_budget` (12 sessions, 42 subtasks), `test_doubled_stored_counts_do_not_raise_the_cap_past_42` | pre-merge |
| O4 no retry of the original | `test_one_rejection_counts_once`, `test_replan_loop_ends_at_the_budget` | pre-merge |
| O5 no replacement, no drop | `test_replan_without_a_replacement_keeps_the_original` | pre-merge |
| A rejected subtask makes a verify partial | `test_stuck_generation_is_reported_with_a_source_suite` (rejected case) | pre-merge |

## Steps

1. Code and tests, test first.
   - `tests/test_replan_count.py` (new, seven tests).
   - `tests/test_source_suite.py`: the stuck-with-suite test also runs with a
     rejected `failed` subtask.
   - `agents/gen_functional.py`: `_write_replan_request` (line 310) takes
     `replan_count: int` and writes it. `_reject_subtask_for_replan` (line 779)
     passes `subtask.replan_count`.
   - `agents/planner.py`: `_bump_replan_count_and_maybe_stuck` (line 663) takes
     `seen_count: int | None`. `_finalize_replan` (line 965) passes
     `replan_request.get("replan_count")`, sums `total_replans` before the cut
     instead of after, and cuts to the new cap. Update the two docstrings. Below a count
     of 2 the bump calls `subtask.fail(...)`, only when `replaced`.
     `_run_planner_replan` sets `replaced` by comparing subtask ids before and
     after the session. The bump also restores a missing `replan_reason`.
   - `agents/planner.py`, partial-verify warning: "rejected or not generated",
     not "stuck".
   - `agents/gen_functional.py`, partial-verify check: also count `failed`
     subtasks that have a `replan_reason`; say "stuck or rejected".
   - Check: `pytest tests/test_replan_count.py tests/test_planner.py
     tests/test_source_suite.py tests/test_gen_functional*.py`.
2. Text.
   - `prompts/planner_replan.md`: rule 4 says not to change `replan_count`
     and that the original is marked `failed`;
     rule 6 says a full plan still takes the one replacement; drop "bumped
     `replan_count`" from workflow step 5 and from the anti-patterns.
   - `guides/planner-manual-smoke.md:12`: replans can add up to 12 subtasks. Step 5
     repeats on the new subtask, not on `s0`.
   - `guides/e2e-smoke.md`, "Replan loop bound": state the budget of 12.
   - `techdocs/architecture/pipeline.md`, `docs/technical-spec.md`,
     `docs/tests.md`: drop "2 replans then stuck"; a rejected subtask is `failed`
     and replaced; 12 rejections per task; at most 42 subtasks.
   - `CHANGELOG.md`, Unreleased, Fixed.
   - Check: `pytest tests/test_planner_prompts.py tests/test_replan_count.py`.

Out of scope: how lost subtasks are counted (#1911, another branch).

## Tests

In a trial of this design the seven new tests and the new suite case fail on
`dev` and pass with the change. The planner, gen_functional, suite and new tests
give 316 passed. The 35 test files that import the planner or gen_functional,
with the new one, give 1170 passed and 2 failed. The two failures are in
`tests/test_spec_ingest_workspace.py` (`checkout_failed`) and happen without
the change too. `ruff check` and `ruff format --check` are clean on the changed
Python files. `ratchet_lint.py` was not run. No live model was run.

## Rollback

Revert the commit. Older code ignores the extra field in
`replan_request.json`. A stored plan above 30 subtasks still loads, but the
old code cuts it to 30 at its next replan, so an in-flight run loses the extra
replacements, also ones with committed tests.

## Deviations

## Evidence

## Review triage
