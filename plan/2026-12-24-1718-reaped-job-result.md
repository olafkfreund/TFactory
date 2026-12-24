---
status: approved
issue: 1718
spec: spec/2026-12-24-1718-reaped-job-result.md
tiers:
  1: "heavy - concurrency: the reaper and the restore decide one event between them"
reviewers:
  - agy (plan)  # independent check of the ordering between reaper and restore
  - agy (diff)  # a provider other than the implementer
files:
  - spec/2026-12-24-1718-reaped-job-result.md
  - plan/2026-12-24-1718-reaped-job-result.md
  - apps/backend/agents/verify_dispatch.py
  - apps/backend/agents/verify_workspace.py
  - tests/test_verify_workspace.py
  - tests/test_verify_dispatch.py
  - docs/completion-event-envelope.md
  - CHANGELOG.md
dependencies: []
---

# Plan: a reaped verify Job that pushed back a result sends that result only (#1718, epic outcome O3)

One slice of the epic. Its approved intent is
`intent/2026-12-22-1718-verify-attempt-identity.md`; do not change it. This plan covers
O3 only. O5 is a later part. The PR says `Refs #1718`, not `Closes`.

A packed verify Job pushes back its archive and then writes its terminal job row. If it
dies between the two, the reaper marks the spec `failed` and sends a `failed` event, and
the restore then sends the result as a second event, itself turned into a failure.

Decided by the manager on the owner's pre-approval of 2026-12-23:

- For a packed attempt that is still current, the reaper's mark on the spec waits until
  the restore has decided (`restore_outcome` is not `None`).
- A row with one of the reaper's own reasons counts like `done`.
- With the relay off, a reaped row takes the existing durable publication path. There is
  no direct send and no `on_result` callback. This is the least new code.
- A non-final archive is refused on that path, so the reaper sends `failed` on the next
  tick.
- The event is built from the archive before the tree is copied.
- The event is queued only when it was built, and only after the current-attempt and
  replaced checks under `worker_ref_lock`.
- `status.json` is copied last.
- No new setting, column or file. No webhook or token in the Job. Which archives are
  restored does not change.
- Accepted: with no result, the `failed` event is one tick later, or about 5 minutes
  later when object storage is unreachable.

The table of every Job end and its one event is in the spec, under "How each verify
Job ends".

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O3 A reaped Job that had pushed back a result produces that result only | `test_a_reaped_job_with_a_pushed_back_result_sends_that_result_only` and the other `_Reaped` tests | pre-merge |

## Steps

1. One commit. The tried diff does exactly this.
   - `apps/backend/agents/verify_dispatch.py`:
     - Above `reap_if_orphaned`: constants `_REAPED_VANISHED`, `_REAPED_HANDOFF`,
       `_REAPED_NO_VERDICT` with the present texts, and `_REAP_REASONS` holding them.
       `reap_if_orphaned` uses them.
     - `_finish_orphan_retry`, inside `if state == "stuck" and rec["error"] == ...`:
       return and keep the receipt when the ref has a `workspace_uri`, `registration`
       is false, `create_rejected` is not true,
       `_read_spec_worker_ref(spec_dir / SPEC_WORKER_REF_FILE)` equals the ref, and
       `verify_workspace.restore_outcome(spec_dir, job_id)` is `None`.
     - `restore_packed_workspaces_once`: `webhook` is the stripped
       `TFACTORY_COMPLETION_WEBHOOK`. `_retry_packed_completions` runs when `webhook`.
       For each row, `reaped = record.get("error") in _REAP_REASONS`; pass
       `publish=publish or (reaped and bool(webhook))` and `job_succeeded` true for `done` or
       `reaped`. Count in `queued` the retry-sweep restores and the reaped restores.
       After the loop, when `queued and webhook and not publish_completion`, run
       `completion_outbox.relay_once` in a thread.
     - `_stage_packed_completion(src, status, ...)` builds the envelope and returns
       `None` or a `save(copied)` call. `save` writes the retry file and returns the
       `_deliver_packed_completion` call.
   - `apps/backend/agents/verify_workspace.py`:
     - `restore_spec_from_workspace`: call `stage_completion(src, status)` before
       `_copy_spec_tree`, outside the inner `try`, so an error is a counted restore
       failure. Call the returned `stage(copied)` after the copy, inside the `try`.
     - `_copy_spec_tree` copies the root `status.json` last (helper `_copy_file`).
   - `tests/test_verify_workspace.py`: `_ReapableRows`, `_Reaped`, a `ceiling_reason`
     argument on `_job_runs`, and the tests in the spec table (38 cases).
   - `tests/test_verify_dispatch.py`: `_dispatch_spec` puts the spec under
     `workspaces/p/specs/verify`. `test_uncertain_create_error_is_ended_by_the_reconciler`
     and `test_orphan_retry_after_stuck` set `ENV_RESTORE_MAX_ATTEMPTS` to 1. The second
     one, for `none`, also blocks the `status.json` write on the tick after the restore
     gave up and checks that the receipt stays.
   - `docs/completion-event-envelope.md`: one paragraph after the token-ceiling one.
   - `CHANGELOG.md`, `## Unreleased`, `### Fixed`: one line.

   red: `pytest tests/test_verify_workspace.py tests/test_verify_dispatch.py -k "reaped or two_replicas or relay_off or later_tick or orphan_retry_after_stuck"`
   Write the tests first. On the old code 21 cases in these two files fail.

   → verify by `pytest tests/test_verify_workspace.py tests/test_verify_dispatch.py
   tests/test_rerun_old_verify_job.py tests/test_completion_owed.py
   tests/test_handback_rerun.py tests/test_completion_envelope.py
   tests/test_completion_outbox.py`
   Deps: none
   Traps: a replaced attempt must still drop its receipt, so keep the ref comparison.
   Tests must not reach a network: patch `completion_outbox._default_deliver`. Tests
   use a temporary HOME.
   Skills: none

## Post-merge

1. Nothing to run. The change takes effect with the next TFactory release.

## Tests

The command in step 1. In the trial, the 21 test files that touch verify dispatch,
restore or the outbox pass (782 cases). On the old code, in the two changed test files,
21 cases fail and 253 pass: 20 of the 38 new cases, and
`test_orphan_retry_after_stuck[none]`. The other 18 new cases hold behaviour that must
not change, or guard the new path. Each guard was removed alone on a copy, and a test
failed each time.

## Rollback

Revert the commit. No data or schema changes. A receipt left waiting is finished by the
old code on its next tick.

## Deviations

- The tried diff was merged by hand onto #1889, which had changed
  `_leave_one_announcer` in the meantime; both behaviours and all tests stay.
- The archive check moved into `_check_archive`, because the strict lint found
  `restore_spec_from_workspace` too long.

## Evidence

- 1 red: `pytest tests/test_verify_workspace.py tests/test_verify_dispatch.py` with the code of dev → 21 failed, 255 passed
- 1: e7baad8d
- 1: `pytest` on the 25 test files that name the changed modules → 754 passed
- 1: `python scripts/ratchet_lint.py --base origin/dev` → no new violations
- O3: `pytest tests/test_verify_workspace.py tests/test_verify_dispatch.py` → all passed

## Review triage

- agy-plan r1: 5 findings
- agy-plan r1 F1 [blocker] High apps/backend/agents/verify_workspace.py:559-584, plan/2026-12-24-1718-reaped-job-result.md:62-64, spec/2026-12-24-1718-reaped-job-result.md:45: => fixed (1f7fee083c)
- agy-plan r1 F2 Medium apps/backend/agents/verify_dispatch.py:2046-2055, plan/2026-12-24-1718-reaped-job-result.md:57-60: => fixed (1f7fee083c)
- agy-plan r1 F3 Medium apps/backend/agents/verify_workspace.py:582-606, plan/2026-12-24-1718-reaped-job-result.md:62-64: => fixed (1f7fee083c)
- agy-plan r1 F4 Low tests/test_verify_dispatch.py:2770-2818, plan/2026-12-24-1718-reaped-job-result.md:71-73: => fixed (1f7fee083c)
- agy-plan r1 F5 Low plan/2026-12-24-1718-reaped-job-result.md:67-70, spec/2026-12-24-1718-reaped-job-result.md:86-90: => fixed (1f7fee083c)
- agy-plan r2: 2 findings
- agy-plan r2 F1 Low [plan/2026-12-24-1718-reaped-job-result.md] / [apps/backend/agents/verify_dispatch.py]: The plan states `publish=publish or (reaped and bool(webhook))` where `webhook` is t => fixed (679261b2c7)
- agy-plan r2 F2 Low [spec/2026-12-24-1718-reaped-job-result.md]: Row 2 of the end-states table reads `Wrote its own row (done or failed)` for relay off, omitting a Job-written `stuck` ro => fixed (679261b2c7)
- agy-diff r1: 3 findings
- agy-diff r1 F1 Medium tests/test_verify_workspace.py:1895-1914: `test_with_the_relay_off_a_row_the_job_wrote_still_sends_nothing` only parametrizes `state` over `["done", "failed"]`, om => fixed (5c7ac2088e)
- agy-diff r1 F2 Low tests/test_verify_workspace.py:1785-1807: `test_a_rerun_between_the_copy_and_the_send_drops_the_old_event` never asserts that the patched `rerun_first` hook actually  => fixed (5c7ac2088e)
- agy-diff r1 F3 Low tests/test_verify_workspace.py:1730-1765: `test_a_reaped_job_whose_restore_keeps_failing_sends_the_reapers_failure` only parametrizes `broken` over `["copy", "build"] => fixed (5c7ac2088e)
