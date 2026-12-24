---
status: draft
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
- A row carrying one of the reaper's own reasons counts like `done` when the restored
  completion is built.
- With the relay off, a reaped row's restored result is sent once, directly, built from
  the archive (`on_result`), so a token ceiling still fails it.
- `status.json` is copied last, so a part-way copy leaves no final status.
- No new setting, column or file. No webhook or token in the Job. Which archives are
  restored, including for refs without `dispatch_id`, does not change.
- Accepted: with no result, the `failed` event is one tick later, or about 5 minutes
  later when object storage is unreachable.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O3 A reaped Job that had already pushed back a result produces that result only, with no competing `failed` event | `test_a_reaped_job_sends_its_pushed_back_result_or_a_failure_never_both`, with the token-ceiling and failing-restore tests beside it | pre-merge |

## Steps

1. One commit. The tried diff does exactly this.
   - `apps/backend/agents/verify_dispatch.py`:
     - Above `reap_if_orphaned` (about line 1630): constants `_REAPED_VANISHED`,
       `_REAPED_HANDOFF`, `_REAPED_NO_VERDICT` with the present reason texts, unchanged,
       and `_REAP_REASONS` holding the three. `reap_if_orphaned` uses them.
     - `_finish_orphan_retry`, inside `if state == "stuck" and rec["error"] == ...`:
       return without unlinking the receipt when the receipt's `worker_ref` has a
       `workspace_uri`, `registration` is false, `create_rejected` is not true,
       `_read_spec_worker_ref(spec_dir / SPEC_WORKER_REF_FILE)` equals that ref, and
       `verify_workspace.restore_outcome(spec_dir, job_id)` is `None`.
     - `restore_packed_workspaces_once` passes `reaped=record.get("error") in
       _REAP_REASONS` to `_restore_current_packed_spec`.
     - `_restore_current_packed_spec`: `job_succeeded` is true for a reaped row. When
       reaped and not publishing, pass `on_result`, which builds the envelope with
       `build_archived_completion` (`job_succeeded=True`). After a true restore, call
       `completion_outbox.discard_superseded` and `triager._deliver_completion`.
   - `apps/backend/agents/verify_workspace.py`:
     - `restore_spec_from_workspace` takes `on_result`. It reads the archived final
       status for it (a non-final one is not refused), drops the owed `completion_id`,
       and calls it after the copy.
     - `_copy_spec_tree` copies the root `status.json` last (helper `_copy_file`).
   - `tests/test_verify_workspace.py`: `_ReapableRows`, `_reap_packed_job`, a
     `ceiling_reason` argument on `_job_runs`, and three tests with the relay on and
     off (12 cases: push-back outcomes, token ceiling, failing restore).
   - `tests/test_verify_dispatch.py`: `_dispatch_spec` puts the spec under
     `workspaces/p/specs/verify`; `test_uncertain_create_error_is_ended_by_the_reconciler`
     and `test_orphan_retry_after_stuck` set `ENV_RESTORE_MAX_ATTEMPTS` to 1.
   - `docs/completion-event-envelope.md`: one paragraph after the token-ceiling one.
   - `CHANGELOG.md`, `## Unreleased`, `### Fixed`: one line.

   → verify by `pytest tests/test_verify_workspace.py tests/test_verify_dispatch.py
   tests/test_rerun_old_verify_job.py tests/test_completion_owed.py
   tests/test_handback_rerun.py tests/test_completion_envelope.py
   tests/test_completion_outbox.py`
   Deps: none
   Traps: the replaced-attempt case (`test_orphan_retry_after_stuck[workspace]`) must
   still drop its receipt, so keep the ref comparison. Tests use a temporary HOME.
   Skills: none

## Post-merge

1. Nothing to run. The change takes effect with the next TFactory release.

## Tests

The command in step 1. All pass (390 in the trial). On the old code 10 of the 12 new
cases fail. The two "nothing pushed" cases pass there, as they should.

## Rollback

Revert the commit. No data or schema changes. A receipt left waiting is finished by the
old code on its next tick.

## Deviations

## Evidence

## Review triage
