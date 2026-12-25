---
status: approved
issue: 1911
tiers:
  1: "standard - local logic in gen_functional and the rerun reset, with a regression test"
  2: "standard - ledger and traceability grading with a regression test"
  3: "light - changelog"
reviewers:
  - agy (plan)  # independent check of the grading rules
  - agy (diff)  # a provider other than the implementer
files:
  - plan/2026-12-25-1911-lost-subtasks-visible.md
  - apps/backend/agents/gen_functional.py
  - apps/backend/agents/ac_fidelity.py
  - apps/backend/agents/traceability.py
  - apps/backend/agents/triager.py
  - apps/backend/agents/handback/rerun.py
  - tests/test_lost_subtasks.py
  - CHANGELOG.md
dependencies: []
---

# Plan: a subtask lost to a session error stays visible, and earlier tests still count (#1911)

## Why

Both claims of the issue hold on `dev`.

- `run_gen_functional` counts only the tests of the current pass. A pass after a
  replan whose pending subtasks all get a session error ends
  `gen_functional_failed` with `no tests generated`. The files of earlier passes
  are on disk and are never evaluated.
- A session error marks the subtask `failed` in `test_plan.json`. Nothing else
  reads that. The status is `generated` with no warning, and the AC ledger
  grades the criterion `verified` from the tests that did run.

## Proposed outcome

- **O1.** A later pass counts and verifies the tests of earlier passes.
- **O2.** A lost subtask is named with its reason in `status.json` and in the AC
  report.
- **O3.** A criterion that lost a planned test does not read as verified or
  passed.
- **O4.** A run where every subtask succeeds in one pass gives the same output
  as before.

## Design

The record is the one that exists: `test_plan.json` keeps `status: failed` and
`actual_output` with the reason. No new file, field in the plan, or setting.

Decided by the manager on the owner's pre-approval of 2026-12-23:

- After the loop, `_committed_test_subtasks` decides. The pass fails when it
  generated nothing and no generated (non `source_suite`) test is committed.
  Source-suite subtasks are `completed` from the start, so they must not turn a
  pass that lost everything into `generated`; that stays
  `gen_functional_failed`, as today. `tests_generated` is the number of
  committed subtasks without `source_suite`.
- Every `failed` subtask of the plan, from any pass, gives one line in
  `gen_functional_warnings`. The status stays `generated`, the phase is
  `gen_functional_partial_verify`. The lines are also written when the pass
  stops on a rejection: the replan budget can end there and go straight to the
  Evaluator, with no later pass. They go in the same `replan_needed` write.
- A patch that adds lost lines keeps the earlier warning lines, without
  duplicates. This also holds in the no-pending branch and on
  `assertion_drift_rejected`, which already counts committed tests. With
  nothing lost, every branch writes what it writes today (the no-pending
  branches still write their own list, which can be `[]`).
- `rerun_pipeline` drops `gen_functional_warnings`. A rerun makes a new plan
  that reuses subtask ids.
- A `failed` subtask with no verdict under its base id (without `-rN`) is lost.
  The same rule covers the Planner error `no files_to_create`.
- The criterion of a lost subtask (same base id, so a replan retry counts) grades
  `unverified` instead of `verified` or `flagged_only`, even when another test of
  it was accepted. The ledger entry gets `lost_tests`, the summary gets the
  count of distinct base ids (a lost original and its retry are one). Both keys exist only when something is lost.
- The traceability row of such a criterion reads `not_run`, not `failed`,
  unless every test that did run was rejected. An accept plus a reject passes
  without the loss, so the loss must not turn it into `failed`. An
  `unverifiable` criterion stays `failed`. The row stays at `VAL-0`.
- The triager keeps its `0/N acceptance criteria verified` warning. When tests
  were lost it says how many were never generated, in place of "no committed
  test exercises any acceptance criterion".
- Out of scope: the PR comment, the triage report and the portal do not list
  lost tests, and the completion event carries no lost count. They are in
  `status.json` and `findings/ac_fidelity.md`. A subtask
  still `pending` when the replan budget ends is not lost in this sense (#1910).

Rejected: generating a lost subtask again in a later pass (a retry policy, and
`STUCK` accounting belongs to #1910); a new grade such as `incomplete` (every
reader of the grades would have to learn it).

Risks: a criterion with one lost test and one accepted test now reads
`unverified`. That is the point. A criterion whose original subtask was accepted
in a later pass keeps its grade even if its retry was lost.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 Earlier passes' tests are counted and verified | `pytest tests/test_lost_subtasks.py` | pre-merge |
| O2 A lost subtask is named with its reason | `pytest tests/test_lost_subtasks.py` | pre-merge |
| O3 Its criterion is not verified or passed | `pytest tests/test_lost_subtasks.py` | pre-merge |
| O4 A successful run is unchanged: no warnings key, no `lost_tests` in any criterion or in `summary` | `test_clean_run_adds_no_warnings_and_no_lost_tests` and the existing gen_functional, ledger, traceability and triager tests | pre-merge |

## Steps

1. `apps/backend/agents/gen_functional.py`, with the step 1 tests (below) in
   the new file `tests/test_lost_subtasks.py`:
   - add `_lost_subtask_warnings(plan)` and `_lost_patch(spec_dir, plan, *own)`,
     which returns nothing when nothing is lost, else `gen_functional_warnings`
     as earlier lines, then `own`, then lost lines;
   - after the loop, use `_committed_test_subtasks` for the failure condition and
     for `tests_generated`, and add `_lost_patch` to the failed, the
     `assertion_drift_rejected` and the `generated` patch;
   - in `_reject_subtask_for_replan`, add `_lost_patch` to the `replan_needed`
     write (no second status write after the replan is scheduled);
   - in the no-pending branch, a lost subtask makes the run partial, and both
     patches add `_lost_patch` to their own lines (the "stuck" sentence is left
     out when nothing is stuck and the loss alone makes it partial);
   - `handback/rerun.py`: pop `gen_functional_warnings` with the other per-run
     keys.

   Verify by `pytest tests/test_lost_subtasks.py -k "clean_run or later or drift or suite or no_pending or rejection or rerun"`
   and `pytest tests/test_gen_functional*.py tests/test_handback_rerun.py`.
   Deps: none
   Traps: add `gen_functional_warnings` only when something is lost
   Skills: none
2. `apps/backend/agents/ac_fidelity.py`, `traceability.py`, `triager.py`, with
   the other tests:
   - `_base_id` helper; collect lost subtasks over all phases, replan phases
     included; downgrade the grade; add `lost_tests` and the summary count; list
     them in `render_markdown` as `never generated`, without also printing
     `(no test covers this criterion)` for a criterion that has only lost tests;
   - `build_traceability`: for an `unverified` criterion with lost tests,
     `failed` becomes `not_run` unless all its verdicts are rejects;
   - `_triaged_empty_warnings`: change the end of the 0/N line when `lost_tests`
     is set.

   Verify by `pytest tests/test_lost_subtasks.py tests/test_ac_fidelity.py tests/test_traceability.py tests/test_triager*.py`.
   Deps: none
   Traps: new keys only when something is lost
   Skills: none
3. `CHANGELOG.md`, Unreleased, Fixed: one entry. No guide describes the ledger
   grades or these status fields.
   Deps: 1, 2
   Traps: none
   Skills: none

## Tests

`tests/test_lost_subtasks.py` (15 tests). On `dev` ten fail and five pass.

Step 1:

- `clean_run_adds_no_warnings_and_no_lost_tests` (passes on `dev`)
- `drift_rejection_names_the_lost_subtask` (fails)
- `later_pass_with_only_session_errors_keeps_earlier_tests` (fails)
- `later_successful_pass_counts_earlier_tests` (fails)
- `suite_does_not_hide_that_nothing_was_generated` (passes)
- `no_pending_pass_names_the_lost_subtask`, keeps an earlier line (fails)
- `rejection_names_the_lost_subtask_and_keeps_earlier_lines` (fails)
- `rerun_drops_the_previous_runs_warnings` (fails)

Step 2:

- `lost_subtask_is_reported_and_criterion_is_not_verified`, with the report
  lines (fails)
- `lost_replan_retry_counts_against_its_criterion` (fails)
- `failed_subtask_covered_by_a_replan_verdict_is_not_lost` (passes)
- `traceability_of_a_criterion_with_a_lost_test`, three cases: accept plus
  reject (fails), reject only (passes), `unverifiable` (passes)
- `zero_verified_warning_stays_when_tests_were_lost` (fails)

With the fix all pass. Run them with the test files of gen_functional, ledger,
traceability, triager, planner, evaluator, verify pipeline and hand-back.

## Rollback

Revert the commits. No stored data changes shape except the optional
`lost_tests` keys in `findings/ac_fidelity.json`.

## Deviations

- Steps 1 and 2: the added branches pushed two functions over the lint limits,
  so `_lost_tests` (`ac_fidelity.py`) and `_finish_without_pending`
  (`gen_functional.py`) hold that code now. The behaviour is the same.

## Evidence

- 1 red: `pytest tests/test_lost_subtasks.py` on dev → 10 failed, 5 passed
- 1: `pytest tests/test_lost_subtasks.py` → 16 passed
- 1: `pytest` on every root test that names the generator, ledger, triager, planner or evaluator → 3797 passed, 5 skipped
- 2: `pytest tests/test_lost_subtasks.py tests/test_ac_fidelity.py tests/test_gen_functional*.py` → 203 passed
- 2: `ratchet_lint.py --base origin/dev` → no changed file regressed
- 3: CHANGELOG.md
- O1: `pytest tests/test_lost_subtasks.py` → 16 passed
- O2: `pytest tests/test_lost_subtasks.py` → 16 passed
- O3: `pytest tests/test_lost_subtasks.py` → 16 passed
- O4: `pytest tests/test_lost_subtasks.py` → 16 passed

## Review triage

- agy-plan r1: 4 findings
- agy-plan r1 F1 no clean-run key-absence check; tests not listed per step => fixed (tests/test_lost_subtasks.py; plan/2026-12-25-1911-lost-subtasks-visible.md)
- agy-plan r1 F2 no-pending branch drops earlier warning lines; drift patch lacks lost lines => fixed (apps/backend/agents/gen_functional.py). The drift patch already wrote the committed count, so only the lost lines were missing there
- agy-plan r1 F3 rejection writes status a second time after the replan is scheduled => fixed (apps/backend/agents/gen_functional.py: lost lines are now in the replan_needed write)
- agy-plan r1 F4 lost-only criterion also prints 'no test covers this criterion' => fixed (apps/backend/agents/ac_fidelity.py)
- agy-diff r1: 1 finding
- agy-diff r1 F1 two places that write the warning have no test => fixed (tests/test_lost_subtasks.py)
