---
status: approved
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
- **O3.** The loop stays bounded: 12 rejections, at most 11 replan sessions and
  41 subtasks. No session is paid for once the budget is spent.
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
- The budget is checked before the Planner session, in `_run_planner_replan`.
  If the stored counts plus this rejection reach 12, no session starts. The
  original is retired and the run stops the way it does today: it verifies the
  committed tests or fails. The same holds for stored counts already at or over
  12 (old doubled counts). So the 12th rejection is never paid for. A
  replacement paid for earlier can still be left unrun if the budget ends before
  its turn; nobody can know that when the session starts.
- After a replan the cap is `30 + min(total_replans, 12)`. Each counted
  rejection gives room for one replacement. Nothing older is evicted. The
  initial plan is still cut to 30.
- Stored counts are not repaired: a stored 2 does not say whether it was one
  rejection or two. Runs resumed with such a plan count new rejections once.

- The session only adds. After it, every subtask that existed before is taken
  from the plan as read before the session; only new subtask ids are taken from
  the model. Otherwise a later rewrite can drop an earlier rejection's count or
  status, generate that subtask again, lower the cap and loosen the budget.
  So a model edit to an existing subtask is discarded.
- A replan that adds a new subtask id retires the rejected one: status `failed`, with
  "rejected, not generated again" in `actual_output`. Left `pending`, it would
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
so a bad run can spend up to 11 replan sessions. A retired subtask shows as
`failed`, not `stuck`.

## Done when

All tests are in `tests/test_replan_count.py` unless a file is named.

| Outcome | Proven by | When |
|---|---|---|
| O1 one rejection adds one | `test_rejection_writes_the_count_it_saw`, `test_one_rejection_counts_once` (model edit, and the replan run a second time as after a restart) | pre-merge |
| O1 the prompt leaves the count alone | `test_replan_prompt_leaves_the_count_to_the_code` | pre-merge |
| O2 the replacement is kept | `test_full_plan_keeps_one_replacement`, `test_replan_loop_ends_at_the_budget` | pre-merge |
| O3 the loop stays bounded | `test_replan_loop_ends_at_the_budget` (12 rejections, 11 sessions, 41 subtasks), `test_spent_budget_starts_no_planner_session` (stored 11, 12, 22), `test_doubled_stored_counts_do_not_raise_the_cap_past_42` (lands on 42 exactly) | pre-merge |
| O4 no retry of the original | `test_one_rejection_counts_once`, `test_replan_loop_ends_at_the_budget`, `test_spent_budget_starts_no_planner_session`, `test_model_rewrite_keeps_earlier_rejections` | pre-merge |
| O5 no replacement, no drop | `test_replan_without_a_replacement_keeps_the_original` | pre-merge |
| A rejected subtask makes a verify partial | `tests/test_source_suite.py::test_stuck_generation_is_reported_with_a_source_suite` (rejected case) | pre-merge |

## Steps

1. Code and tests, test first.
   - `tests/test_replan_count.py` (new, nine tests; one has three cases).
   - `tests/test_source_suite.py`: the stuck-with-suite test also runs with a
     rejected `failed` subtask.
   - `agents/gen_functional.py`: `_write_replan_request` (line 310) takes
     `replan_count: int` and writes it. `_reject_subtask_for_replan` (line 779)
     passes `subtask.replan_count`.
   - `agents/planner.py`: `_bump_replan_count_and_maybe_stuck` (line 663) takes
     `seen_count: int | None = None`, `reason: str | None = None` and
     `replaced: bool = True`. "No field" is tested with `is None`, so 0 counts.
     `_finalize_replan` takes keyword-only `replaced: bool = True`, so the
     direct call in `tests/test_planner.py` stays as it is.
     A new `_total_replans(plan)` holds the sum. `_run_planner_replan` adds this
     rejection to it before the session; at 12 or more it calls
     `_finalize_replan` with the current plan and returns.
     `_finalize_replan` (line 965) passes
     `replan_request.get("replan_count")`, sums `total_replans` before the cut
     instead of after, and cuts to the new cap. Update the two docstrings. Below a count
     of 2 the bump calls `subtask.fail(...)`, only when `replaced`.
     `_run_planner_replan` sets `replaced` by comparing subtask ids before and
     after the session. The bump also restores a missing `replan_reason`.
     A new `_restore_existing_subtasks(plan_before, plan_after)` runs after the
     phase check and before `_finalize_replan`: `plan_after.phases` becomes the
     phases of `plan_before`, each with the new ids the model added to it, then
     the model's new phases with new ids only.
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
   - `guides/planner-manual-smoke.md:12`: replans can add up to 11 subtasks. Step 5
     repeats on the new subtask, not on `s0`, and expects its `replan_count` 1,
     `status` `failed` and `last_replan_stuck: false`; `s0` stays at 1.
   - `guides/e2e-smoke.md`, "Replan loop bound": state the budget of 12, and that the last rejection starts no session.
   - `techdocs/architecture/pipeline.md`, `docs/technical-spec.md`,
     `docs/tests.md`: drop "2 replans then stuck"; a rejected subtask is `failed`
     and replaced; 12 rejections per task; at most 41 subtasks.
   - `CHANGELOG.md`, Unreleased, Fixed.
   - Check: `pytest tests/test_planner_prompts.py tests/test_replan_count.py`.

## Merge with #1911

#1911 (lost subtasks, its own branch) treats every `failed` subtask as a planned
test nobody wrote. This change marks a replaced original `failed`. Merged as
they are, a replan that worked is reported as `gen_functional_partial_verify`
with "subtask s0 produced no test". The manager fixes this in whichever of the
two merges second:

- Two conflict hunks in `run_gen_functional`, both in the partial-verify block.
  Hunk 1: keep #1911's `stuck = any(` and add this change's rejected-`failed`
  condition inside it. Hunk 2: take #1911's `own` and `_lost_patch` lines, and
  change its warning text to "stuck or rejected".
- In #1911's `_lost_subtask_warnings`, skip a `failed` subtask whose
  `actual_output` starts "FAILED: rejected, not generated again" when a later
  subtask in plan order has the same base id (the id without `-rN` suffixes).
  The last one of a chain is still listed.
- Add to `tests/test_lost_subtasks.py`: a retired `s0` with a generated `s0-r1`
  gives phase `gen_functional_complete` and no warnings; a retired `s0` with
  nothing after it is listed.

`ac_fidelity` in #1911 already finds the `-rN` verdict under the base id, so it
needs no change. A replacement whose id does not follow `<original_id>-rN` is
still counted as lost; the prompt requires that form.

Out of scope: how lost subtasks are counted otherwise (#1911).

## Tests

In a trial of this design the planner, planner prompts, suite, gen_functional
and new tests give 323 passed. On `dev` the new tests and the suite case give
12 failed and 23 passed. The 65 test files that mention the planner or
gen_functional give 2101 passed and 2 failed. The two failures are in
`tests/test_spec_ingest_workspace.py` (`checkout_failed`) and also happen on
`dev` when the copy is a git repo. `ruff check` and `ruff format --check` are
clean on the changed Python files. `ratchet_lint.py` was not run. No live model
was run.

The merge with #1911 was tried in a scratch copy with the rule above: a
successful replan gave `gen_functional_complete` (without the rule it did not),
and the lost-subtask, replan, suite, planner and gen_functional tests gave 389
passed.

## Rollback

Revert the commit. Older code ignores the extra field in
`replan_request.json`. A stored plan above 30 subtasks still loads, but the
old code cuts it to 30 at its next replan, so an in-flight run loses the extra
replacements, also ones with committed tests.

## Deviations

- Merge with #1911 is smaller than planned. `_finish_without_pending` stays as
  #1911 has it: a rejected subtask nothing replaced is already named there as
  lost, so the extra condition and the changed warning text are not needed. Only
  `_lost_subtask_warnings` changes, and `tests/test_lost_subtasks.py` (two cases)
  and `tests/test_source_suite.py` (the expected line) with it.
- After the diff review: new subtasks from the model always go last, start pending and
  uncounted, whichever phase the model put them in. Before, one placed in an older phase
  could push an older subtask past the cap and lower the replan count.
- After the diff review: a rejected test is still named as lost when its replacement
  got stuck.

## Evidence

- 1 red: `pytest tests/test_lost_subtasks.py tests/test_replan_count.py tests/test_source_suite.py` on dev → 12 failed, 41 passed
- 1: `pytest tests/test_lost_subtasks.py tests/test_replan_count.py tests/test_source_suite.py` → 56 passed
- 1: `pytest` on every test file that names the planner or the generator → 2895 passed, 1 skipped
- 2: apps/backend/prompts/planner_replan.md
- O1: `pytest tests/test_replan_count.py` → passed within the 56
- O2: `pytest tests/test_replan_count.py` → passed within the 56
- O3: `pytest tests/test_replan_count.py` → passed within the 56
- O4: `pytest tests/test_replan_count.py` → passed within the 56
- O5: `pytest tests/test_replan_count.py` → passed within the 56

## Review triage

- agy-plan r1: 4 findings
- agy-plan r1 F1 12th replan session paid for but replacement never runs => fixed (apps/backend/agents/planner.py: _run_planner_replan checks the budget before the session; tests/test_replan_count.py::test_spent_budget_starts_no_planner_session with stored 11, 12 and 22)
- agy-plan r1 F2 done-when table omits the 7th test and restart case; cap test may only bound from above => fixed (plan/2026-12-25-1910-replan-count-once.md: all tests mapped, restart case is test_one_rejection_counts_once; the cap test asserts == 42)
- agy-plan r1 F3 smoke guide step 5 expectation wrong for the replacement subtask => fixed (guides/planner-manual-smoke.md: count 1, failed, last_replan_stuck false; plan step 2 says the same)
- agy-plan r1 F4 plan does not state the default of replaced or the None check => fixed (plan/2026-12-25-1910-replan-count-once.md step 1; the code has replaced: bool = True and 'is None')
- agy-diff r1: 3 findings
- agy-diff r1 F1 [blocker] new subtasks in an older phase push older ones past the cap, which loses tests and lowers the replan count => fixed (apps/backend/agents/planner.py; tests/test_replan_count.py::test_new_subtasks_never_push_out_an_older_one)
- agy-diff r1 F2 a stuck or already completed replacement hides the lost test => fixed (apps/backend/agents/gen_functional.py; tests/test_replan_count.py::test_a_stuck_replacement_does_not_hide_the_lost_test)
- agy-diff r1 F3 some new cases pass without the change => rejected: they guard the merge with #1911; 12 other cases fail without the change
- agy-diff r2: 1 finding
- agy-diff r2 F1 tests/test_lost_subtasks.py is not in the files list => rejected: it is recorded under Deviations, which covers a file the approved list does not name
