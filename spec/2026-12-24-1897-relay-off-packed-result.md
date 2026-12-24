---
status: draft
issue: 1897
intent: intent/2026-12-24-1897-relay-off-packed-result.md
---

# Spec: the relay-off result of a packed verify Job goes through the stored outbox (#1897)

## Design

Decided by the manager on the owner's pre-approval of 2026-12-23.

1. `restore_packed_workspaces_once` publishes every restore when a webhook is set
   (`publish=webhook`). The relay setting now only decides who drains the outbox.
2. With the relay off, each sweep calls `completion_outbox.relay_once`, so a refused
   send is retried with the outbox's own backoff.
3. A publishing restore refuses an archive with no final status. With the relay off
   and a row the Job wrote, that would lose the evidence that is restored today. A
   `keep_unfinished` flag restores it and announces nothing. Relay-on and reaped
   rows do not set it.
4. `_archived_terminal_status` also accepts `evaluator_failed`: the Job is over, so
   no triager follows. Its event has outcome `failure`. `stuck` stays out: only the
   web pod writes it (`handback._mark_stuck`), and it sends that result itself.

### Senders of one packed result

| Sender | Why it cannot send a second one |
|---|---|
| The Job | It has no webhook and no token (`test_verify_dispatch.py`, manifest test) |
| Restore receipt to outbox | `worker_ref_lock`, the restore sentinel, event id from job and dispatch |
| Web pod replay (relay loop) | The publishing restore removes `completion_id` from `status.json` |
| Reaper | A terminal row is never reaped; a reaped one is unchanged from #1894 |
| Outbox drain (sweep or relay) | An accepted entry is deleted; entries carry one id |

### Settings

| Webhook | Relay | `TFACTORY_COMPLETION_OUTBOX` | Result |
|---|---|---|---|
| set | on | unset or set | queued, the relay loop sends (unchanged) |
| set | off | unset or set | queued, the sweep sends (new) |
| unset | any | any | nothing queued, `completion_id` stays unsent (unchanged) |

### Upgrade

A spec restored before this change has its sentinel, so the sweep never looks at it
again. Only restores not yet decided take the new path. An `evaluator_failed` archive that
the relay-on sweep was still retrying is restored and sent for the first time; one
whose attempts ran out has its sentinel and stays unsent.

## Alternatives rejected

- Turn the relay on by default: its replay also sends every unsent `completion_id`,
  including results restored long ago.
- Send directly from the sweep: a second delivery path, with no retry.
- Give the Job the webhook: the signing token would be in the Job.
- Use `publish=webhook` alone: loses the evidence of an unfinished archive.
- Backfill old unsent results: sends old results after an upgrade.

## Risks

- A crash after the send and before the receipt is removed can send again, with the
  same id. Two replicas draining one entry can too. CFactory deduplicates on `id`.
- The first sweep after the upgrade drains whatever the outbox still holds. Those
  events were never accepted, or were interrupted just after.
- The drain is awaited inside the reconcile tick. When CFactory is down, each due
  entry can take the webhook timeout (5s). Backoff grows to one hour.
- Known limit: the outbox drain is serial and final events are never dead-lettered,
  so during a long CFactory outage the backlog grows and delays reaping and
  restoring. The call carries a `shortcut:` comment; move it to its own task if
  that shows.
- With the relay off, an error while building the event now counts as a restore
  attempt, as with the relay on (#1718).
- If the relay is switched on later, its replay sends the unsent results of older
  releases once. This is today's behaviour.

## Verification

- O1, O2: `test_a_row_the_job_wrote_sends_its_result_exactly_once`,
  `test_a_refused_result_is_sent_on_a_later_tick_with_the_relay_off`.
  The first covers the archived statuses `triaged` and `evaluator_failed`.
- O3: `test_a_result_restored_before_the_upgrade_is_not_sent_by_the_sweep`.
- O4: `test_with_no_webhook_and_the_relay_off_nothing_is_queued` and the existing
  manifest test.
