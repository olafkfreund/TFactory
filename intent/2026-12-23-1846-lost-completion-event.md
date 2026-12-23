---
status: approved
issue: 1846
author: olafkfreund
---

# Intent: A committed terminal result is always announced

## Problem

TFactory saves a task's final result in `status.json` first and announces it
to CFactory afterwards. If the process dies in between, no completion event is
ever sent. Nothing looks for such tasks after a restart, and ingesting the
task again is refused because the task exists.

This is not only failed ingest. The same gap exists for every final result:
pipeline stages (passed or failed), the stall watchdog, the orphan sweep and
the reaping of dead verify jobs. The reaper's retry receipt does not help: it
sees the task is already final, sends nothing and deletes the receipt.

Two things make it worse:

- Production does not switch on the durable outbox
  (`TFACTORY_COMPLETION_OUTBOX`). A failed send loses the event even without
  a crash. Packed-verify completions are the exception.
- Each notification of the same result gets a new id.

What the receivers do:

- **CFactory** drops a repeat only when the `id` is the same. With a new id it
  records the result again, and a late one overwrites a newer result (for
  example `failed` over `triaged`). It may then mark a newer run of a card as
  failed. Its polling refreshes the work item's status, but does not finish a
  card's stage record; only an event does (read from code).
- **AIFactory** does not receive TFactory completion events. It asks TFactory
  for the verdict, so it is not left waiting by this gap. The issue says
  otherwise.

## Proposed outcome

- **O1.** After a kill at any point following a saved final result, CFactory
  receives that result once TFactory is running again.
- **O2.** The same holds when CFactory is unreachable at the time of the send.
- **O3.** Every send of the same result of the same attempt carries the same
  `id`, so CFactory records it once.
- **O4.** A new attempt (rerun or new ingest) with the same status gets a new
  `id` and is recorded.
- **O5.** A late send of an older attempt never replaces the result of a newer
  one.
- **O6.** Upgrading does not re-announce results that were already final.

## Affected users and systems

TFactory (web server, verify jobs, backend stages), CFactory (work items,
card stages), factory-gitops (TFactory settings). AIFactory is not affected.

## Constraints

- Keep the event's wire format. CFactory's dedup on `id` must keep working.
- Sending must not block the API event loop (#1366).
- Saving the result must never fail because announcing it failed.
- Several replicas and job pods write the same workspaces.
- Packed-verify completions already survive this; do not send them twice.

## Open questions

The owner accepted every recommendation below on 2026-12-23.

1. Switch on the durable outbox in production? **Recommend: yes.** Without it
   O1 and O2 cannot hold. It needs a factory-gitops change.
2. All final results, or only failed ingest? **Recommend: all.** They share
   one cause.
3. An attempt is replaced before its result was ever sent: still send it?
   **Recommend: no.** CFactory orders by arrival, so it could overwrite the
   newer result (O5).
4. Send events lost before this change? **Recommend: no.** Old tasks would all
   look new to CFactory.
5. CFactory's polling does not finish a card's stage. Fix that too?
   **Recommend: separate CFactory issue.**
