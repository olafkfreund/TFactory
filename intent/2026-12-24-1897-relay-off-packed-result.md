---
status: approved
issue: 1897
author: Olaf Krasicki-Freund
---

# Intent: with the relay off, a packed verify Job that ends normally sends its result (#1897)

## Problem

A packed verify Job has no webhook. The web-server restores its result. With
`APP_COMPLETION_RELAY_ENABLED` off (the default) and `TFACTORY_COMPLETION_WEBHOOK`
set, it sends that result only when the reaper closed the Job (#1718, #1894). When
the Job wrote its own terminal row, nobody tells CFactory.

Confirmed on `origin/dev` at 8fcac2a9 with a failing test: the result is restored,
`status.json` keeps an unsent `completion_id`, and nothing is queued or sent. Only
the relay loop replays an unsent `completion_id`, and it does not run with the relay off.

A second gap, relay on or off: `evaluator_failed` is a final status that owes a
completion, but the restore rejects it as not final. The Job ends with it when it
stops after the evaluator and before the triager writes. With the relay on the
archive is refused; with the relay off nothing is sent.

## Proposed outcome

- **O1.** With a webhook set, a restored result of a packed Job is sent, relay on or
  off, `TFACTORY_COMPLETION_OUTBOX` set or unset.
- **O2.** It is sent once: repeated ticks, a relay pass and a replay after a restart
  add no second send. A refused send is retried.
  A reap after a good restore never overwrites the result or sends a second event.
- **O3.** A result restored before this change is not sent by the sweep.
- **O4.** With no webhook nothing is queued. The Job gets no webhook and no token.

## Affected

CFactory (now gets these events), the TFactory web-server's verify reconcile loop.

## Constraints

No new setting, column, file or dependency. The relay-on path changes only for
`evaluator_failed`.

## Open questions

None. Decided by the manager on the owner's pre-approval of 2026-12-23:

- Results restored before this change are not backfilled.
- Delivery stays at least once. CFactory deduplicates on the event `id`.
- With the relay off, an archive with no final status is still restored, as today.
- A result that was restored is never overwritten or sent again by the reaper.
