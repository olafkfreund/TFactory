---
status: approved
issue: 1846
intent: intent/2026-12-23-1846-lost-completion-event.md
---

# Spec: A committed terminal result is always announced

## Design

`status.json` is the queue. The write that saves a final result also writes a
new `completion_id`. After a receiver accepts the event, `completion_sent` is
set to the same value. While the two differ, the event is owed, and the
existing relay loop sends it again. No new setting, table, service or
dependency.

Final results: `TERMINAL_STATUSES` plus `evaluator_failed` and `stuck`.

### Changes (under `apps/`; line numbers at d0cb0444)

`backend/agents/workspace_status.py`

- New `owe_completion(status, previous)`: a final status that differs from the
  previous one gets `completion_id = uuid4()`.
- `write_status_patch` (128) calls it inside `worker_ref_lock`.
- `_send_completion` (183): take `flock` on
  `<project>/.completion-locks/<spec_id>`, re-read `status.json`, then skip if
  not final or already sent. Otherwise send the current document and, if
  accepted, set `completion_sent` under `task_lock.writer_lock` and
  `worker_ref_lock`, only if `completion_id` is unchanged. With no
  `completion_id`, send as today.
- New `replay_completions(root)`: for each
  `workspaces/*/specs/*/status.json` that owes an event, `_send_completion`.

The other writers of a final result call `owe_completion` before writing:

- `backend/agents/liveness.py` `mark_stalled` (230).
- `backend/agents/liveness_sweep.py` (228 and 426).
- `backend/agents/verify_dispatch.py` `_mark_spec_reaped` (1810).
- `backend/agents/tools_pkg/tools/task_control.py` ingest (1463).
- `web-server/server/routes/handback.py` (153). It also switches from a direct,
  blocking `_notify_completion` to `notify_terminal`.

`backend/agents/triager.py`

- `_notify_completion` (1147): use `completion_id` as the event `id`, drop
  queued older events of the task, return whether it was accepted.
- `_deliver_completion` (1167): return true for a 2xx or a durable enqueue,
  and for "no correlation key" (it can never be sent). False without a webhook.
  A 400 or 422 counts as final (open question 2).
- `_build_completion_envelope` (859): `phase` is `needs_human` when
  `status.needs_human` is set, as the handback route sends today.

`backend/agents/completion_outbox.py`: new `discard_superseded(envelope)`
removes pending entries with the same `correlation_key`, `project_id` and
`spec_id` but another `id`. `verify_dispatch.py` (2060) calls it after its
enqueue.

`backend/agents/verify_workspace.py` (before 554): when a packed receipt will
publish the result, remove `completion_id` from the archived `status.json`
before copying it in.

`web-server/server/background/completion_relay.py` `run_one_relay` (57): call
`replay_completions` after `relay_once`, so a slow receiver does not delay the
outbox.

Callers checked: all of `notify_terminal` (liveness 247, liveness_sweep 231
and 429, verify_dispatch 1812, workspace_status 159 and 236, evaluator 4848,
task_control 1495); `_notify_completion` (the notifier, handback.py);
`_deliver_completion` (also `emit_usage_snapshot`, which ignores the result).

### Id and attempt

The id is random and stored with the result, so it needs no derivation. An
attempt ends when the status leaves the final value (rerun) or the folder is
replaced (re-ingest of a stopped task). `rerun_count` and `created_at` are not
used: a re-ingest resets the first, and neither covers all writers.

### Orders of events

| Event | What happens | Enforced by |
|---|---|---|
| Kill after the save, before or during the send | Still owed; next relay pass sends | mark in the same atomic write |
| Kill after the receiver accepted, before the mark | Resent, same id, dropped | CFactory dedup on `id` |
| Receiver down or 5xx | Owed until accepted | no `completion_sent` |
| Rerun before the send | Status is not final: nothing sent | final-status check |
| Rerun finishes while the old send is running | New send waits, arrives second | per-task send lock |
| Re-ingest over a stopped task | Old folder moves out of `specs/`, never scanned; lock file stays | lock outside the task folder |
| Old event still queued when a newer one is ready | Old entry removed | `discard_superseded` |
| Two replicas replay at once | Second waits, then sees it sent | send lock, re-read |
| Rerun or dismiss writes while marking | Mark waits or is skipped; resend, same id | task lock |
| Upgrade | Old files have no `completion_id`: never replayed | mark only set by new writes |
| Old and new replica during a rolling update | Old writes owe nothing and behave as today | same |
| Packed verify | Receipt sends it once; the job's mark is removed | verify_workspace change |

### Production storage

The volume `tfactory-data` (ReadWriteOnce, local-path) is mounted at
`/home/nonroot/.tfactory`, and `TFACTORY_WORKSPACE_ROOT` is unset, so status
files and the outbox survive restarts. Verify job pods do not mount it (the
workspace is packed to object storage) and get no webhook setting, so only the
web server sends (read from manifests and code). Replicas on one node share the
volume, and `worker_ref_lock` already relies on `flock` there.

### Order of go-live

Code only. Replay runs where `APP_COMPLETION_RELAY_ENABLED` is true, which
production already sets. `TFACTORY_COMPLETION_OUTBOX` may stay unset; if set
later (before or never before the code), the same rules hold.

## Alternatives rejected

- Depend on the durable outbox: the enqueue still happens after the save, it
  needs the gitops change, and its entries are delivered in id order, not age.
- Id derived from status and `updated_at`: later writes to a finished task
  change `updated_at`, so one result would get two ids.
- A receipt file plus an install-time cut-off: new state to keep for O6.
- Replay only at start-up: misses O2.
- Change CFactory to order by time: another repo, another wire rule.

## Risks

- With the relay off (the code default) nothing is replayed: as today.
- A send that times out here but is applied late by CFactory can still arrive
  after a newer one.
- A queued event already being delivered by the relay cannot be withdrawn.
- A receiver outage with many owed events makes a relay pass slow (5 s each).
- 401, 403 and 404 are retried every pass until the settings are fixed.
- `evaluator_failed` written outside a job pod is not announced today; it is now.
- Existing tests change: `test_verify_dispatch.py` expects both attempts'
  packed events queued (now only the newer, per intent question 3), and
  `test_handback_webhook.py` must wait for the background send.
- Rollback: revert the commit. The two extra keys in `status.json` are ignored.

## Verification

A prototype in a throwaway copy passed one test per outcome (real TFactory
code, a local HTTP receiver, real CFactory store), outbox off unless stated.

- O1: kill at the notify call, then two relay passes: one event.
- O2: receiver answers 503, then 200: one event.
- O3: repeated write, repeated notify, lost mark: one id.
- O4: final, rerun, same final again: two ids.
- O5: queued older events are dropped, outbox on and off; a replaced attempt
  is not sent.
- O6: an old finished task is not replayed; a later new result is.
- Two or more drainers: covered by a forked-processes test.

On today's code all of these fail except "a replaced attempt is not sent" with
the outbox off. O4's and the drainer test fail there only because the mark does
not exist: today every send already has a new id. O6 fails there on its second
half.

## Open questions

1. The intent accepted switching the durable outbox on in production. This
   design meets O1 and O2 without it, and with it on an event is given up after
   20 attempts (about 10 hours). **Recommend: leave it off; no gitops change.**
2. Stop retrying when CFactory rejects the body (400 or 422)? It can never
   succeed unchanged. **Recommend: yes, with a warning in the log.**
