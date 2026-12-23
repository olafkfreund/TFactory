---
status: approved
issue: 1846
intent: intent/2026-12-23-1846-lost-completion-event.md
---

# Spec: A committed terminal result is always announced

## Revised after the plan review

Changes from the approved version (545a99b1). Everything else stands.

1. Outbox entries with a final status are never dead-lettered; 400 and 422 go
   straight to `dead/` with a warning; the backoff exponent is capped. The
   approved version left packed events to die after 20 attempts.
2. A packed receipt is skipped when the task has a newer result. Older entries
   are dropped only when the receipt's job is still the task's current one, and
   before the enqueue, not after it.
3. The watchdog, both sweeps and the handback write through
   `write_status_patch`, not plain `write_text`.
4. An unfinished task creation is not sent. A failed ingest is announced after
   the task lock is released.
5. The identity-mismatch refusal owes its own event.
6. A replay sends only a document that carries a mark.
7. `phase: needs_human` applies only to a `stuck` result.
8. A warning says how many events are still waiting.
9. Size: from about +115/-15 to +259/-115 source lines (net +144). Most of it
   is item 3 (+108/-89, mostly the same code re-indented as arguments).
10. A third existing test file changes (`test_completion_outbox.py`).

## Design

`status.json` is the queue. The write that saves a final result also writes a
new `completion_id`. After a receiver accepts the event, `completion_sent` gets
the same value. While they differ, the event is owed and the existing relay
loop sends it again. No new setting, table, service or dependency.

Final results (`FINAL_STATUSES`): `TERMINAL_STATUSES`, `evaluator_failed`,
`stuck`. The id is random, so it needs no derivation. An attempt ends when the
status leaves the final value (rerun) or the folder is replaced (re-ingest).

### Changes (under `apps/`, by function)

- `backend/agents/workspace_status.py`: `owe_completion(status, previous)` sets
  the id on a change into a final status; `write_status_patch` calls it under
  `worker_ref_lock`. `_send_completion` takes a per-task send lock in
  `<project>/.completion-locks/`, re-reads, and skips an unfinished creation,
  a non-final or an already sent result. It marks `completion_sent` under the
  task and worker-ref locks if the id is unchanged. Only a live notification
  may send a document without an id. New `replay_completions(root)`.
- `backend/agents/triager.py`: the event `id` is `completion_id`; older queued
  events are dropped; `_deliver_completion` returns whether it was accepted
  (2xx, durable enqueue, no correlation key, or 400/422 with a warning);
  `needs_human` phase only for `stuck`.
- `backend/agents/completion_outbox.py`: `discard_superseded(envelope)` (same
  `correlation_key`, `project_id`, `spec_id`, another `id`); the retry rules of
  item 1. Entries without a final status still die after 20 attempts.
- `liveness.py` `mark_stalled`, `liveness_sweep.py` `drain_own_inline_stages`
  and `reconcile_inline_orphans`, `routes/handback.py` `_mark_stuck`: write
  through `write_status_patch` with a condition checked under the lock.
- `verify_dispatch.py`: `_mark_spec_reaped` owes; `_deliver_packed_completion`
  follows item 2.
- `verify_workspace.py`: `_refuse_archived_identity` owes;
  `restore_spec_from_workspace` removes the job's id when the receipt publishes.
- `tools_pkg/tools/task_control.py`: ingest owes, and announces a failure from
  outside the task lock.
- `web-server/server/background/completion_relay.py`: `run_one_relay` replays
  after the outbox pass.

### Orders of events

| Event | What happens | Enforced by |
|---|---|---|
| Kill after the save, or during the send | Still owed; next pass sends | mark in the same atomic write |
| Kill after acceptance, before the mark | Resent, same id, dropped | CFactory dedup on `id` |
| Receiver down, 401, 404, 5xx | Owed until accepted | no `completion_sent`; no dead-letter |
| 400 or 422 | Not resent, warning | the two send paths |
| Rerun before the send | Not final: nothing sent | final-status check |
| Rerun finishes during the old send | New send waits, arrives second | send lock |
| Re-ingest over a stopped task | Old folder is never scanned; new id | lock outside the folder |
| Creation not finished | Not sent | task marker |
| Old event queued when a newer is ready | Removed | `discard_superseded` |
| Old packed receipt retried late | Skipped | the task carries a newer mark |
| Two sweepers or two replicas | One transition, one id | condition under the lock, send lock |
| Upgrade | Unmarked files are never replayed | only new writes set a mark |
| Packed verify | The receipt alone sends it | the job's id is removed |

### Production and go-live

The `tfactory-data` volume is mounted at `/home/nonroot/.tfactory`, so status
files and the outbox survive restarts. Job pods do not mount it and get no
webhook setting (read from manifests and code). Code only: replay runs where
`APP_COMPLETION_RELAY_ENABLED` is true, as in production.
`TFACTORY_COMPLETION_OUTBOX` stays unset; no gitops change.

### An outage that does not end

Nothing is given up, so events pile up: about one per task.

- Outbox entries (packed results): wait 5 s, doubling to at most 3600 s
  (`TFACTORY_COMPLETION_OUTBOX_BACKOFF_CAP`), taken by the next 30 s pass.
- Owed status marks: tried every pass (30 s), without backoff. A hanging
  receiver costs 5 s per owed event, so passes get long.
- To see them: the warning `N completion events are still waiting to be sent`
  each pass; `outbox/*.json` with `attempts` and `last_error`; `status.json`
  files whose `completion_id` and `completion_sent` differ.

## Alternatives rejected

- Option B: keep the four writers and only add `worker_ref_lock`, a re-read and
  an atomic write. Smaller (estimate about +175/-40 in total, not built), but it
  keeps four copies of the lock, mark, stage-event and notify steps, and the
  next writer can miss one.
- Depend on the durable outbox for every event: the enqueue still follows the
  save, and it needs the gitops change.
- A re-check just before the outbox POST: the read and the POST already follow
  each other directly, so it closes nothing.
- Id derived from status and `updated_at`: later writes change `updated_at`.
- A receipt file plus an install-time cut-off: new state to keep for O6.
- Replay only at start-up: misses O2. Ordering by time in CFactory: other repo.

## Limits

- A send in progress cannot be recalled, and one that timed out here may be
  applied late. Either can arrive after a newer result (O5).
- Packed `evaluator_failed` and `stuck` results are not restored, as today.
  Proposed follow-up, not part of this change.
- Entries already in `dead/` stay there and are not resent. An operator can
  move one back into `outbox/`.
- A handback holds the task lock while notifying, so its mark can be skipped:
  one more send with the same id.
- The portal inspection adapter writes `triaged` without a mark and is left
  out: it announces nothing today, so covering it would add a new event.
- With the relay off (the code default) nothing is replayed, as today.

## Dependency

TF#1856 changes `review_lane._write_status_patch`. Until it merges, a stale
review write can erase a final result and its mark. TF#1856 merges first; this
change does not touch `review_lane.py`.

## Risks

- `evaluator_failed` written outside a job pod is not announced today; it is now.
- A handback now emits a stage event and sends off the event loop.
- Three existing test files change; the plan says how and why.
- Rollback: revert. The old code ignores the two keys, and dead-letters pending
  outbox entries after its usual 20 attempts.

## Verification

In a scratch clone, with `tests/test_completion_owed.py` (new, a local HTTP
receiver): 36 pass. On today's code 32 fail and the 4 guards pass. The affected files pass
(1280 on `dev` with #1860). No real CFactory is used.

- O1: killed after the save, during the send, after acceptance; every writer.
- O2: 401, 404, 503 then 200; relay off then on; past the outbox attempt limit.
- O3: every accepted POST of one result has one id.
- O4: rerun and replacement ingest get new ids.
- O5: queued older events and old packed receipts are dropped, within the limit
  above.
- O6: an unmarked finished task is never replayed.

## Open questions

None.
