---
status: approved
issue: 1927
tiers:
  1: "standard - a derived response field and one display key kept by the restore; what is sent does not change, and tests go through the real restore"
reviewers:
  - agy (plan)  # independent check of the claim and the ceiling rule
  - agy (diff)  # a provider other than the implementer
files:
  - plan/2026-12-25-1927-list-halt-reason.md
  - apps/web-server/server/routes/tfactory_tasks.py
  - apps/backend/agents/verify_workspace.py
  - tests/test_tfactory_routes_tasks.py
  - tests/test_verify_workspace.py
  - tests/test_replay_ceiling.py
  - CHANGELOG.md
dependencies: []
---

# Plan: the task list says why a run stopped (#1927)

## Why

A client that reads `GET /api/tfactory/tasks` (CFactory#716) cannot tell a
rejected run from one that stopped for another reason.

Checked at `f9754a4b`. The claim is half true:

- The list already sends `outcome` (#1706). `_summary_row` and `get_task` both
  call `_derived_outcome`.
- Neither route sends `halt_reason`. `_derived_outcome` gets it from
  `_status_verdict` and throws it away (`outcome, _ =`). Nothing writes
  `halt_reason` to `status.json`, so the detail route's `status_json` does not
  have it either.

## Proposed outcome

- **O1.** For a finished task with a reason, the list row and the detail
  response carry the same `halt_reason`. Finished means `triaged`,
  `triaged_empty` or `triager_failed`, with a `verdicts_count`: the gate
  `outcome` already has.
- **O2.** Such a task stopped at its token ceiling reads as that, not as a
  rejected or passed run. This holds for a kubejob run too, whether the restore
  or a later replay sends the completion.
- **O3.** A run with nothing to say has no `halt_reason` key, and no route reads
  more files than today.

## Design

`_derived_outcome` returns `halt_reason` beside `outcome`. It also applies
the token ceiling: `recorded_ceiling(status_doc)`, or else the new
`restored_ceiling(status_doc)`. It reads only the status already loaded. Both
routes get it from the one function.

The restore needs a change for that. When it publishes the completion itself
(kubejob with a webhook), `_leave_one_announcer` pops `completion_id` and
`completion_ceiling` before copying the status, and the marker is not restored.
So the reason was gone, while the event still had it. Now that branch stores the
marker's reason, which is the one the event uses, as `restored_ceiling`.

- The send is untouched: `completion_id` is still popped, so nothing is owed.
- Every restore first drops an earlier `restored_ceiling`.
- `restored_ceiling` counts only while there is no `completion_id` and the status
  is a final one, as for `recorded_ceiling`. A later result mints an id, so the
  key cannot speak for it.
- Only the exact ceiling sentence is taken.

Rejected: keeping `completion_id` and marking it sent. It changes the announce
path and what `test_verify_workspace.py` pins there.

Decided by the manager on the owner's pre-approval of 2026-12-23:

- The detail route gains `halt_reason` too, since it did not send it either.
- The ceiling override is included. Without it a run stopped for cost shows
  `product_failed` or `success`. This changes `outcome` to `failure` for such a
  run on both routes.
- The key is left out when there is no reason, as `outcome` is when unknown and
  as the completion event does.

Rejected: rebuilding the whole completion envelope per row (reads many files).

Limits.

- A run that ended `evaluator_failed`, `planner_failed`, `stuck` or in any other
  status outside the three above shows neither field, even with a recorded
  ceiling. A ceiling that halts a session mid-stage can end that way. Widening
  the gate is more than this issue needs.
- A kubejob run restored before this change has already lost the reason. There
  is no backfill.

These overrides need files or the Job result, so the routes still do not
apply them: `identity_mismatch`, `dependency_review`, `criterion_conflict`,
`verify_job_failed`, and a ceiling found only in the usage file. A task with no
`verdicts_count` still has neither field. The completion event stays the full
answer.

Risk: the reason text comes from `status.json`, which the sandbox writes. The
same text already goes out in the completion event, and the detail route already
sends the whole status to the same viewers. Clients must show it as plain text.

No model changes (both routes return a plain dict), so
`techdocs/specs/tfactory-web-api.openapi.json` stays as it is.

## Done when

| Outcome | Proven by (`tests/test_tfactory_routes_tasks.py`) | When |
|---|---|---|
| O1 list and detail carry the same reason | `test_list_and_get_task_say_why_a_run_stopped` | pre-merge |
| O2 a ceiling stop says so | the `token_ceiling` cases of the same test; `test_a_token_ceiling_stop_is_named_in_the_restored_completion` (real restore, `test_verify_workspace.py`) | pre-merge |
| O3 no reason, no key | `test_a_successful_run_has_no_halt_reason` | pre-merge |

## Steps

1. Tests, code and changelog.
   - `tests/test_tfactory_routes_tasks.py`, before
     `test_list_and_get_task_filter_by_visible_projects`: add
     `test_list_and_get_task_say_why_a_run_stopped` (cases: all rejected, no
     verdicts, recorded ceiling, restored ceiling with rejected and with passed
     verdicts, both keys for another
     result's id) and `test_a_successful_run_has_no_halt_reason`. See the first
     fail with `KeyError: 'halt_reason'`. A ceiling reason must be exactly
     `token_ceiling: run used N tokens, ceiling M`.
   - `tests/test_verify_workspace.py`,
     `test_a_token_ceiling_stop_is_named_in_the_restored_completion`: the Job's
     status carries an old `restored_ceiling`; after the restore,
     `vw.restored_ceiling` of the spec's status equals the event's
     `halt_reason`, or None when under the ceiling.
   - `tests/test_replay_ceiling.py`: rename
     `test_a_published_restore_drops_the_id_and_the_reason` to
     `test_a_published_restore_keeps_only_a_display_reason` and expect
     `restored_ceiling`; in
     `test_a_restore_without_a_marker_reason_adds_nothing` also see an old key
     dropped.
   - `apps/backend/agents/verify_workspace.py`: add `restored_ceiling(status)`
     after `recorded_ceiling`. In `_leave_one_announcer`, pop `restored_ceiling`
     first, read `pushed_back_ceiling(src)` for both branches, and in the
     publishing branch store it as `restored_ceiling`. Write the file only when
     something changed.
   - `apps/web-server/server/routes/tfactory_tasks.py`, `_derived_outcome`
     (lines 187-216):
     - import `recorded_ceiling` and `restored_ceiling` from
       `agents.verify_workspace` inside the same `try` as the triager import;
     - `outcome, halt_reason = _status_verdict(...)`;
     - after the `except`, if either gives a ceiling:
       `outcome, halt_reason = "failure", ceiling`;
     - return `{"outcome": outcome}`, plus `halt_reason` when it is not None;
     - say so in its docstring.
   - Same file, `list_tasks` docstring: a finished task has `outcome` and, when
     there is one, `halt_reason`, as the detail response does.
   - `CHANGELOG.md`, `## Unreleased` / `### Fixed`: one bullet (#1927), naming
     the new field on both routes, the ceiling change and that
     `evaluator_failed` and `stuck` runs still show neither, and that there is no
     backfill.
   Verify with the command under Tests.
   Deps: none
   Traps: run tests with a temporary HOME. `ruff check` already reports I001 on
   the import block of `tfactory_tasks.py`; leave it.
   Skills: none

## After merge

Tell the CFactory#716 team that the list now carries `halt_reason` and can read
`outcome: failure` for a ceiling stop. Their plan says it never does.

## Tests

`pytest tests/test_tfactory_routes_tasks.py tests/test_task_list_repo.py apps/web-server/tests/test_tfactory_tasks_scope.py apps/web-server/tests/test_project_rename_aliases.py tests/test_mcp_stdio_authz.py tests/test_verify_workspace.py tests/test_completion_owed.py tests/test_replay_ceiling.py tests/test_stuck_generated.py`
all pass.

## Rollback

Revert the commit. A `restored_ceiling` key left in a `status.json` is then
ignored.

## Deviations

None yet.

## Evidence

- 1 red: `pytest` on the three changed test files on dev → 11 failed, 270 passed
- 1: `pytest` on the three changed test files → 281 passed
- 1: `pytest -n 4` on the related tests → 1823 passed
- O1: `pytest tests/test_tfactory_routes_tasks.py` → passed within the 281
- O2: `pytest tests/test_tfactory_routes_tasks.py tests/test_verify_workspace.py` → passed within the 281
- O3: `pytest tests/test_tfactory_routes_tasks.py` → passed within the 281

## Review triage

- agy-plan r1: 3 findings
- agy-plan r1 F1 restored_ceiling lacks the FINAL_STATUSES guard of its sibling => fixed (apps/backend/agents/verify_workspace.py)
- agy-plan r1 F2 the ceiling cases do not cover a passed base status => fixed (tests/test_tfactory_routes_tasks.py)
- agy-plan r1 F3 no automated check that no extra file is read => rejected: the function takes only the already loaded status, as the review says itself
- agy-diff r1: 0 findings
