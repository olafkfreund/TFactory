---
status: draft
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
   while all of these hold: the receipt's worker ref has a `workspace_uri`; it is not a
   registration failure or a rejected create; the spec's `worker_ref.json` still equals
   it; and `restore_outcome(spec_dir, job_id)` is `None`. On a later tick it calls
   `_mark_spec_reaped` as before. That is a no-op when the restore copied a terminal
   status, so no `failed` event goes out. When the restore found no result, the spec is
   marked failed as before.
2. **A reaper's row is not a verdict.** The three reap reasons become constants. In the
   restore sweep, a row whose `error` is one of them counts like `done`. The result
   keeps its own outcome. A token ceiling still fails it (the marker carries the
   reason), and a failed status still fails it.

3. **Relay off.** `APP_COMPLETION_RELAY_ENABLED` is off by default. Then the sweep
   does not publish packed results, so holding the reaper back would leave no event at
   all. For a reaped row only, the restore hands the archived result to a new
   `on_result` callback, and it is sent once, directly, after the restore. It is built
   by `build_archived_completion`, so it equals the relay-on event, token ceiling
   included (the marker is never copied to the PVC, so a send from the spec dir would
   report a stopped run as a success). The owed `completion_id` is dropped, so a relay
   enabled later does not send it again. Delivery is best effort, as the old `failed`
   send was. An archive whose status is not final is copied as before and not sent.
4. **`status.json` is copied last.** A copy that fails part-way used to leave a final
   status with no `completion_id` and no announcer. Now the spec stays not final, and
   the reaper marks it `failed` and sends that one event.

Unchanged: which archives are restored (the marker, `dispatch_id` and sentinel rules
of #1823), refs without `dispatch_id`, the Job's environment (no webhook, no token),
and rows the Job wrote itself.

## Alternatives rejected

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
  `<data root>/workspaces/*/specs/*`, which is where packed specs live. A spec that the
  sweep refuses for a durable ownership mismatch (it logs a warning on each tick) now
  also stays without the `failed` mark, with its receipt on disk.
- A result pushed back by a Job that was then killed is trusted as a success when its
  status says so. It is the same archive, checked by the same marker rules, as for a
  Job that wrote its row. The push-back is the last step that touches the workspace.
- The durable row stays `stuck` with the reaper's reason, while the spec shows the
  result. That was already so.

- Rows the Job closed itself (`done`) still send nothing with the relay off. That is
  older than this change and a separate follow-up.

## Verification

- New tests in `tests/test_verify_workspace.py`, three reconcile ticks, fake object
  storage, each with the relay on and off: a Job dies after its push-back (Job failed,
  Job gone, Job exited 0 with no row) and before it; a token-ceiling stop; a restore
  that keeps failing part-way. One event in every case, and never both.
- Existing tests of the reconciler and of the completions stay green.
