---
status: approved
issue: 1981
spec: spec/2026-12-28-1981-wizard-delegate.md
tiers:
  1: "heavy - money and concurrency: a wrong fall-through or a second record pays twice"
  2: "standard - page state after a refused start, and the changelog"
reviewers:
  - agy (plan)  # the refusal, the record and the claim
  - agy (diff)  # provider other than the implementer
files:
  - intent/2026-12-28-1981-wizard-delegate.md
  - spec/2026-12-28-1981-wizard-delegate.md
  - plan/2026-12-28-1981-wizard-delegate.md
  - apps/web-server/server/routes/tasks.py
  - apps/web-server/server/routes/execution.py
  - apps/web-server/server/routes/tasks_plan.py
  - apps/web-server/server/services/delegation_runner.py
  - apps/web-server/server/services/auto_fix_service.py
  - apps/web-server/server/services/agent_service.py
  - apps/frontend-web/src/lib/api-adapter.ts
  - apps/frontend-web/src/shared/types/ipc.ts
  - apps/frontend-web/src/stores/task-store.ts
  - apps/frontend-web/src/stores/__tests__/task-store.test.ts
  - tests/test_wizard_delegate_1981.py
  - CHANGELOG.md
dependencies: []
---

# Plan: a ticked delegate box hands the task over or says why not (#1981)

Decided by the manager on the owner's pre-approval of 2026-12-23.

## Design

As in the spec, including its table of every caller of a local run.

## Done when

Backend tests are in `tests/test_wizard_delegate_1981.py`, page tests in
`stores/__tests__/task-store.test.ts`.

| Outcome | Proven by | When |
|---|---|---|
| O1 | `test_create_and_update_keep_the_choice` | pre-merge |
| O2 | `test_a_start_hand_over_is_recorded_once_and_followed`, `test_a_refused_assignment_leaves_no_record`, `test_create_start_approve_start_hands_over` | pre-merge |
| O3 | `test_the_round_does_not_import_the_issue_again`, `test_an_issue_another_task_handed_over_is_refused`, `test_two_tasks_on_one_issue_at_once_make_one_hand_over` | pre-merge |
| O4 | `test_a_task_that_cannot_be_handed_over_is_refused`, `test_only_a_positive_number_is_a_linked_issue`, `test_a_task_without_a_spec_never_reaches_spec_creation`, `test_create_start_approve_start_hands_over`, `test_the_end_of_a_spec_creation_starts_no_second_run`, `test_the_end_of_a_spec_creation_writes_only_its_own_task` | pre-merge |
| O5 | `test_approving_the_plan_of_a_task_to_delegate_runs_nothing`, `test_recover_with_restart_builds_nothing` | pre-merge |
| O6 | the five page tests: reason shown, card read back, no status write, duplicate click, other project open | pre-merge |

## Steps

1. Tests, then `tasks.py`, `execution.py`, `tasks_plan.py`, `agent_service.py`,
   `auto_fix_service.py` and `delegation_runner.py`.
   Red line: a task with the box ticked never starts a local build, a refusal
   writes nothing, and a queue record is written only under the hand-over claims
   after an accepted assignment.
   - Deps: none.
   - Traps: spec creation runs `run.py`, so a ticked task never reaches it; its
     end reads only its own folder; #1979's follower is not changed.
   - Skills: none.
2. `task-store.ts`, `api-adapter.ts`, `ipc.ts`, the page tests, `CHANGELOG.md`.
   - Deps: 1.
   - Traps: a duplicate click returns no answer; the changelog has more than one
     "### Fixed" heading.
   - Skills: none.

## Tests

`tests/test_wizard_delegate_1981.py`, every test file that names a changed module,
and the page's vitest suite and type check. `project-routing.test.tsx` has no
`getByTestId` on a lazy page right after a `waitFor` on the pathname, so it is not
changed.

## Rollback

Revert the commit. No stored format changes; added queue records stay and are
followed as before.

## Deviations

- The log lines at the end of spec creation clean the task's id: CodeQL flagged them once the id came from the request.

## Evidence

- 1 red: `pytest tests/test_wizard_delegate_1981.py` with the new tests on dev's code → 25 failed, 2 passed
- 1: `pytest tests/test_wizard_delegate_1981.py` → 27 passed
- 1: `pytest` on the tests/ files that name delegation, auto_fix, the providers or the settings → 905 passed, 26 skipped
- 1: `pytest` on apps/web-server/tests → 625 passed, 1 xfailed
- 2: `vitest run task-store.test.ts` with the new tests on dev's page → 5 failed
- 2: `npm test`, `npm run typecheck`, `npm run build` → 604 passed, exit 0
- 2: CHANGELOG.md
- O1: `pytest tests/test_wizard_delegate_1981.py` → 27 passed
- O2: `pytest tests/test_wizard_delegate_1981.py` → 27 passed
- O3: `pytest tests/test_wizard_delegate_1981.py` → 27 passed
- O4: `pytest tests/test_wizard_delegate_1981.py` → 27 passed
- O5: `pytest tests/test_wizard_delegate_1981.py` → 27 passed
- O6: `npm test` → 604 passed

## Review triage

- agy-plan r1: 3 findings
- agy-plan r1 F1 [blocker] Approve then Start refused a ticked task with no valid plan => fixed (apps/web-server/server/routes/execution.py)
- agy-plan r1 F2 [blocker] Spec creation ran run.py for a ticked task, review lost on create => fixed (apps/web-server/server/routes/execution.py, apps/web-server/server/routes/tasks.py)
- agy-plan r1 F3 No test for the Approve-Start chain or the review path => fixed (tests/test_wizard_delegate_1981.py)
- agy-diff r1: 3 findings
- agy-diff r1 F1 [blocker] Auto-Fix queued an issue without its claim, so Start and Auto-Fix could both hand it over => fixed (apps/web-server/server/services/auto_fix_service.py)
- agy-diff r1 F2 [blocker] An unconfirmed hand-over of another task on the issue was not seen => fixed (apps/web-server/server/services/auto_fix_service.py)
- agy-diff r1 F3 A review asked for only in requirements.json was skipped => fixed (apps/web-server/server/routes/execution.py)
- agy-diff r2: 1 finding
- agy-diff r2 F1 The review test accepted any refusal => fixed (tests/test_wizard_delegate_1981.py)
