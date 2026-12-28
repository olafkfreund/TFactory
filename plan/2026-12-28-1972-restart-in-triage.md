---
status: approved
issue: 1972
spec: spec/2026-12-28-1972-restart-in-triage.md
tiers:
  1: "heavy - concurrency and money: decides whether a running or paused task is failed"
  2: "light - changelog and one guide line"
reviewers:
  - agy (plan)  # which runs may be failed
  - agy (diff)  # provider other than the implementer
files:
  - intent/2026-12-28-1972-restart-in-triage.md
  - spec/2026-12-28-1972-restart-in-triage.md
  - plan/2026-12-28-1972-restart-in-triage.md
  - apps/backend/agents/liveness_sweep.py
  - tests/test_reconcile_verify_restart_1972.py
  - CHANGELOG.md
  - docs/environment-reference.md
dependencies: []
---

# Plan: a restart during evaluation or triage does not leave the task stuck (#1972)

Decided by the manager on the owner's pre-approval of 2026-12-23.

A restart leaves an in-process `evaluating` or `triaging` task stuck for good.

## Design

As in the spec: the existing reconcile also takes these two statuses when the
run has an owner and no `k8s-job` reference. The worktree clean-up skips a task
whose phase is `control_plane_restart`, so the rerun still has its source.

## Done when

| Outcome | Proven by (`tests/test_reconcile_verify_restart_1972.py`) | When |
|---|---|---|
| O1 marked, says why, runs again | `test_an_interrupted_verify_fails_and_can_run_again` | pre-merge |
| O2 live owner and Job left alone | `test_a_live_owner_keeps_its_run`, `test_a_verify_job_is_left_to_its_own_reaper`, `test_an_unreadable_job_reference_fails_nothing`, `test_a_run_outside_the_server_is_not_failed` | pre-merge |
| O3 nothing starts by itself | `test_an_interrupted_verify_fails_and_can_run_again` | pre-merge |

## Steps

1. Add the tests, then `agents/liveness_sweep.py` (`_verify_in_server`,
   `_in_process`, `_still_owned`, and `gc_terminal_worktrees`) → verify by the new file and the tests that
   name the sweep.
   Deps: none
   Traps: a Job keeps the web server's owner stamp, so the owner alone does not
   tell. `INLINE_STATUSES` stays as it is: it also decides who is stamped.
   Skills: none
2. `CHANGELOG.md` (Unreleased, Fixed) and the
   `APP_INLINE_ORPHAN_RECONCILE_ENABLED` line in `docs/environment-reference.md`
   → verify by `tests/test_verify_job_settings.py` and `git diff`. The guide line also says the reconcile repeats on a timer.
   Deps: 1
   Traps: none.
   Skills: none

## Tests

`pytest tests/test_reconcile_verify_restart_1972.py` and every test file that
names `liveness_sweep`, `reconcile_inline` or `drain_own`.

## Rollback

Revert the PR. No data migration. Tasks already marked `failed` stay so, and
their kept worktrees are reclaimed at the next boot.

## Risks

- A task a restart failed keeps its worktree until it is rerun or deleted, so
  abandoned ones use workspace disk. This includes `planning` and `generating`.

## Deviations

None yet.

## Evidence

- 1 red: `pytest tests/test_reconcile_verify_restart_1972.py` with the new tests on dev's code → 2 failed, 6 passed
- 1: `pytest tests/test_reconcile_verify_restart_1972.py` → 8 passed
- 1: `pytest` on the tests/ files that name liveness, workspace_status, reconcile, gc_terminal or rerun → 2018 passed
- 2: CHANGELOG.md
- 2: docs/environment-reference.md
- O1: `pytest tests/test_reconcile_verify_restart_1972.py` → 8 passed
- O2: `pytest tests/test_reconcile_verify_restart_1972.py` → 8 passed
- O3: `pytest tests/test_reconcile_verify_restart_1972.py` → 8 passed

## Review triage

- agy-plan r1: 3 findings
- agy-plan r1 F1 No-paid-run outcome only partly verified: receiver unchecked, notice and hand-back untested => fixed (spec/2026-12-28-1972-restart-in-triage.md)
- agy-plan r1 F2 Same-boot clean-up deletes the interrupted task's worktree before rerun => fixed (apps/backend/agents/liveness_sweep.py)
- agy-plan r1 F3 Guide calls the reconcile one-shot, but it also repeats => fixed (docs/environment-reference.md)
- agy-diff r1: 0 findings
