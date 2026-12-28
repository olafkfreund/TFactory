---
status: approved
issue: 1857
spec: spec/2026-12-23-1857-stuck-generated.md
tiers:
  1: "heavy — concurrency: restart recovery fails tasks across replicas"
  2: "light — one changelog entry"
reviewers:
  - agy (plan)  # read-only review of the draft; step 1 is heavy
  - agy (diff)  # another provider than the implementer
files:
  - apps/backend/agents/gen_functional.py
  - apps/backend/agents/liveness_sweep.py
  - apps/backend/agents/workspace_status.py
  - apps/backend/agents/handback/rerun.py
  - tests/test_stuck_generated.py
  - tests/test_dispatch_off_loop.py
  - CHANGELOG.md
  - intent/2026-12-23-1857-stuck-generated.md
  - spec/2026-12-23-1857-stuck-generated.md
  - plan/2026-12-23-1857-stuck-generated.md
dependencies: []
---

# Plan: a task must not stay at generated after a server death (#1857)

A server that dies while creating a verify Job leaves the task at `generated`.
The restart sweep only knows `planning` and `generating`.

Approved decisions:

- The stuck task is **failed** with a reason, not dispatched again. Decided by
  the manager under the owner's delegation of 2026-12-23.
- A field `verify_pending` in `status.json` separates "a verify is starting" from
  a resting `generated`. No new status, setting, table or dependency.
- The owner follows `write_status_patch`'s rule: none without a heartbeat.
- The sweep takes the task lock first, so a running dispatch is never failed.
  The shutdown drain is unchanged.
- The completion event is sent only after that lock is released, so it is sent
  once.
- A task owned by a live replica is never failed.
- Out of scope: tasks already stuck before this change (no marker, handle by
  hand), and in-server verifies at `evaluating` or `triaging` (own issue).

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 After a restart, a task whose verify was about to start fails with a reason | `test_task_killed_while_dispatching_is_failed` | pre-merge |
| O2 A task resting at `generated` on purpose is left alone | `test_resting_generated_is_left_alone`, `test_live_owner_is_left_alone`, `test_unregistered_process_claims_no_owner`, `test_running_dispatch_is_not_failed` | pre-merge |
| O3 Both have a test | `pytest tests/test_stuck_generated.py` | pre-merge |

## Steps

1. Mark the hand-off and reconcile it. Write `tests/test_stuck_generated.py`
   first and see it fail (6 of 10 on the old code) → verify by
   `pytest tests/test_stuck_generated.py tests/test_dispatch_off_loop.py tests/test_liveness_sweep.py`.
   - `workspace_status.py`, `write_status_patch` (140): stamp the owner when
     `fields.get("status") in INLINE_STATUSES or fields.get("verify_pending")`.
     Under the status lock, before `status.update`, pop `verify_pending` when
     `"status" in fields`. New argument `notify: bool = True`; false skips
     `notify_terminal`.
   - `handback/rerun.py`, `rerun_pipeline`: pop `verify_pending` with the other
     fields of the earlier attempt.
   - `gen_functional.py`: import `patch_status_if`. In `_advance_to_evaluator`
     (495), before the gate: `enabled = TFACTORY_AUTO_EVALUATE != "0"`, then
     `patch_status_if(spec_dir, "gen_functional",
     lambda s: s.get("status") == "generated", verify_pending=enabled)`, then
     return if not enabled. Keep it before `_dispatch_off_loop`.
   - `liveness_sweep.py`:
     - add `_in_process(status)`: `status == "generated"` gives
       `verify_pending is True`, else `status in INLINE_STATUSES`.
     - `_still_owned` also requires `_in_process(status)`.
     - `reconcile_inline_orphans` (376): skip unless `_in_process(status)`. For
       prior `generated`, patch inside `task_lock.writer_lock(spec_dir)` and
       skip the task when the lock cannot be taken. Pass `notify=False`, and
       call `notify_terminal(spec_dir)` after the lock is released.
     - `drain_own_inline_stages`: no change.
   - `tests/test_stuck_generated.py`, new: a task killed inside
     `_dispatch_attempt` is failed by a new pod; a live owner is not, even with
     no grace; an unregistered process stamps no owner and gets the grace; a
     gate-off task is left alone; a running dispatch is not failed by a peer; a
     marker cleared during the sweep is left alone; a task that is not
     `generated` is not marked; a new status write and a
     rerun drop a stale marker; the failure is sent once.
   - `tests/test_dispatch_off_loop.py`,
     `test_a_stop_during_the_dispatch_is_refused`: take `before = task.status()`
     after `await _started(task)`, because the hand-off now writes the marker
     before the dispatch. The stop must still change nothing.
   Deps: none
   Traps: run tests with a temporary `HOME`; the suite writes to `~/.tfactory`.
   `verify_pending` is not a status, so status lists need no change.
   Skills: none
2. `CHANGELOG.md`, under `## Unreleased`, add `### Fixed`: a server that dies
   while starting a verify no longer leaves the task at `generated`; it is failed
   with `control_plane_restart` and can be rerun; tasks stuck before the release
   are not changed (#1857) → verify by `grep -n "#1857" CHANGELOG.md`.
   Deps: 1
   Traps: none
   Skills: none

## Tests

- `pytest tests/test_stuck_generated.py`: 10 pass; 6 fail before the change.
- `pytest tests/test_dispatch_off_loop.py tests/test_liveness_sweep.py
  tests/test_planner.py tests/test_gen_functional_routing.py
  tests/test_completion_owed.py`: all pass.
- `test_reruns_are_busy_during_the_dispatch` failed once in a loaded run and
  passed in four others. Rerun it alone if it fails.
- `tests/test_spec_ingest_workspace.py`: `test_scheduler_failure_has_reason` and
  `test_gherkin_creates_workspace` fail with and without the change.
- `ruff check` and `ruff format --check` on the changed files: clean.

## Rollback

Revert the PR. A leftover `verify_pending` field is ignored by the old code. Tasks
already failed by the sweep stay failed and can be rerun.

## Deviations

- Step 1: `anchor_stage_task` passes `notify=True` explicitly, as it already did
  with `condition=None`, and the sweep reads the status as `str(...)`, for the
  type checker. No change in behaviour.

## Evidence

- 1 red: `pytest tests/test_stuck_generated.py` on the old code → 6 failed, 4 passed
- 1 red: `pytest tests/test_stuck_generated.py -k "sent_once or rerun_drops"` on the version before the agy review → 2 failed
- 1: `pytest tests/test_stuck_generated.py` with the liveness and dispatch tests → 172 passed
- 1: `pytest` over the completion, handback, verify, planner and task lock tests → 723 passed
- 2: `grep -n "#1857" CHANGELOG.md` → one entry
- O1: `pytest tests/test_stuck_generated.py -k test_task_killed_while_dispatching_is_failed` → passed
- O2: `pytest tests/test_stuck_generated.py -k "resting or live_owner or unregistered or running_dispatch"` → passed
- O3: `pytest tests/test_stuck_generated.py` → 10 passed

## Review triage

- agy-plan r1: 5 findings
- agy-plan r1 F1 [blocker] the completion is sent while the task lock is held, so it is sent twice => fixed (4e6abe51)
- agy-plan r1 F2 the spec contradicts itself on the shutdown drain => fixed (4e6abe51)
- agy-plan r1 F3 a peer can fail a task in a short shutdown window => rejected: no Job is created then and the task can be rerun; now listed in the spec risks
- agy-plan r1 F4 a rerun does not drop the marker => fixed (4e6abe51)
- agy-plan r1 F5 the resting test should assert that a stale marker is cleared => rejected: it already does, test_resting_generated_is_left_alone starts with a stale true and asserts false
- agy-diff r1: 0 findings
