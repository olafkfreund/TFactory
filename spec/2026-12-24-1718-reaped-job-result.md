---
status: approved
issue: 1718
intent: intent/2026-12-22-1718-verify-attempt-identity.md
---

# Spec: a reaped verify Job that pushed back a result sends that result only (#1718, epic outcome O3)

This is one slice of the epic's approved intent. It covers O3 only. The intent is not
changed. O5 (event order in CFactory) is a later part. The PR says `Refs #1718`.

## Design

Decided by the manager on the owner's pre-approval of 2026-12-23.

The defect is still present after #1823. A packed Job pushes back its archive and
then writes its terminal row. If it dies between the two, the row stays `running` and
the reaper takes it. Two things then go wrong, both in
`apps/backend/agents/verify_dispatch.py`:

1. `_finish_orphan_retry` calls `_mark_spec_reaped` at once. That writes
   `status: failed` and sends a `failed` event. The restore runs later in the same
   tick and sends the result as a second event.
2. `restore_packed_workspaces_once` passes `job_succeeded=False` for a `stuck` row,
   so `build_archived_completion` turns a `triaged` result into `outcome: failure`
   (`verify_job_failed: Job ended without a valid verdict`).

Fix:

1. **The restore decides first.** `_finish_orphan_retry` keeps the receipt and returns
   while all of these hold. The receipt's worker ref has a `workspace_uri`. It is not a
   registration failure or a rejected create. The spec's `worker_ref.json` still equals
   it. `restore_outcome(spec_dir, job_id)` is `None`. On a later tick it calls
   `_mark_spec_reaped` as before. That is a no-op when the restore copied a final
   status, so no `failed` event goes out.
2. **A reaper's row is not a verdict.** The three reap reasons become constants. A row
   whose `error` is one of them counts like `done`. A token ceiling still fails the
   result, and so does a failed status or a forged identity.
3. **Relay off.** `APP_COMPLETION_RELAY_ENABLED` is off by default. Then the sweep
   does not publish packed results. A reaped row, with a webhook set, takes the same
   durable path as with the relay on: it refuses a non-final archive, writes the retry
   file, checks under `worker_ref_lock` that the attempt is still current and the event
   not replaced, and queues the event in the completion outbox. The sweep then calls
   `relay_once` once. The retry sweep also runs with the relay off.
4. **The event is built before the copy.** `stage_completion(src, status)` now builds
   the envelope and returns the call that saves it after the copy. An error in building
   it leaves the spec untouched and counts as a restore attempt.
5. **`status.json` is copied last.** A copy that fails part-way leaves no final status.

Unchanged: which archives are restored (the marker, `dispatch_id` and sentinel rules
of #1823), refs without `dispatch_id`, the Job's environment (no webhook, no token),
and rows the Job wrote itself.

Point 4 also changes the relay-on path for every packed Job. A build error used to
happen after the copy and was retried without limit. Now it happens before the copy and
ends after the restore attempts.

## How each verify Job ends

"Result" is the restored event. "Failed" is the reaper's event. A webhook is set unless
the row says otherwise. All tests are in `tests/test_verify_workspace.py`.

| End of the Job | Relay | Events | Test |
|---|---|---|---|
| Wrote its own row, pushed back | on | one result | the existing `test_sweep_*` tests |
| Wrote its own row (`done`, `failed` or `stuck` with its own reason) | off | none, as before | `..._a_row_the_job_wrote_still_sends_nothing` |
| Reaped (failed, gone, exit 0), pushed a final result | on, off | one result | `..._with_a_pushed_back_result_sends_that_result_only` |
| Same, stopped by the token ceiling | on, off | one result, a failure | `..._stopped_by_the_token_ceiling_sends_a_failure` |
| Same, forged identity | on, off | one result, a failure | `..._with_a_forged_final_result_sends_one_failure` |
| Reaped (failed or gone), nothing pushed | on, off | one failed | `..._that_pushed_nothing_keeps_the_reapers_answer` |
| Exit 0, no row, nothing pushed | on, off | none: a successor may own the spec (#1014) | same |
| Reaped, status not final, own or forged identity | on, off | one failed | `..._with_no_final_status_sends_the_reapers_failure` |
| Reaped, restore fails to the limit (storage down, copy or build error) | on, off | one failed, late | `..._whose_restore_keeps_failing_...` |
| Result could not be queued, then it can | off | one result, late | `..._goes_out_on_a_later_tick` |
| CFactory is down | on | one result, retried by the relay | `tests/test_completion_outbox.py` |
| CFactory is down | off | one result, held in the outbox | `..._stays_in_the_outbox` |
| Rerun accepted or dispatched before the restore | on, off | none for the old attempt | `..._a_rerun_before_the_restore_...` |
| Rerun between the copy and the send | on, off | none for the old attempt | `..._a_rerun_between_the_copy_and_the_send_...` |
| Two replicas | off | one result | `test_two_replicas_send_one_result_with_the_relay_off` |
| Two replicas | on | one result (same id) | the existing sweep and outbox tests |
| No webhook | off | none | `test_with_no_webhook_and_the_relay_off_nothing_is_queued` |

An exit-0 Job whose restore fails, or whose status is not final, also sends none.

## Alternatives rejected

- **A direct send with the relay off**, through a new `on_result` callback (the first
  draft). It needed its own current-attempt check, its own ordering against the copy,
  and it lost a refused event. The existing durable path already has all three.
- **Publish every packed row with the relay off.** It also fixes rows the Job wrote,
  but that is a different change.
- **The reaper reads the archive itself.** A second download and a second copy of the
  marker checks, inside the reaper.
- **Send the reaper's event and drop it when the result arrives.** The send is direct,
  so it may already be delivered.
- **A new column or status field for "reaped".** The row's error string already says it.

## Risks

- The `failed` event for a Job with no result is later: one tick (15 s). With object
  storage unreachable it waits for the restore attempts to run out (default 20, about
  5 minutes). Before, it went out at once.
- The wait ends only when the restore sweep reaches the spec. The sweep walks
  `<data root>/workspaces/*/specs/*`, where packed specs live. A spec that the sweep
  refuses for a durable ownership mismatch (it logs a warning on each tick) now also
  stays without the `failed` mark, with its receipt on disk.
- With the relay off, an event that could not reach CFactory stays queued. It goes out when the
  relay is turned on, or with the next send when `TFACTORY_COMPLETION_OUTBOX` is set. A
  crash between queueing and sending ends the same way.
- With the relay off, `relay_once` also sends other due entries in the outbox.
- With the relay off, a retry file left from a time with the relay on is now delivered.
- Two replicas can send the same queued entry twice, with the same id, as with the
  relay on.
- A result pushed back by a Job that was then killed is trusted as a success when its
  status says so. It is the same archive, checked by the same marker rules.
- The durable row stays `stuck` with the reaper's reason, while the spec shows the
  result. That was already so.
- Rows the Job closed itself still send nothing with the relay off. That is older than
  this change and a separate follow-up.

## Verification

- The tests in the table, three reconcile ticks each, with fake object storage and a
  fake sender.
- Existing tests of the reconciler and of the completions stay green.
