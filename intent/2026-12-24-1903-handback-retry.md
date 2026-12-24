---
status: approved
issue: 1903
author: Olaf Krasicki-Freund
---

# Intent: a hand-back AIFactory refuses for now is sent again

## Problem

TFactory sends a confirmed correction to AIFactory once. AIFactory can refuse it
for a while: 409 while the task waits in its build queue (AIFactory#2472), or 503
when its queue cannot be read. TFactory then keeps the error in a result that the
Triager ignores. The correction is lost until a person runs
`python -m agents.handback <spec> --send`, and nothing tells that person to.

Reproduced with a fake AIFactory that answers 409, then 503, then accepts: the
current code posts once.

## Proposed outcome

- **O1.** A hand-back refused with the queued 409 or with 503 is sent again,
  unchanged, until AIFactory accepts it or answers that it already has it.
- **O2.** The retries end: a limit on their number and at most 24 hours.
- **O3.** A newer run, verdict or send of the task stops the older retry.
- **O4.** A waiting retry survives a restart of the TFactory web server.
- **O5.** A correction that is waiting, or that will never arrive, is shown on the
  task in the portal.

## Affected users and systems

People who run TFactory with hand-back sending on. The TFactory web server, the
Triager, the `agents.handback` CLI and the portal's task detail. AIFactory is not
changed.

## Constraints

- One retry mechanism: the completion outbox (#281, #1846, #1897).
- AIFactory must apply one hand-back at most once.
- No new setting, dependency, table or service.
- Final answers stay final: duplicate, plan review, refused triage, other 4xx.

## Open questions

None. Decided by the manager on the owner's pre-approval of 2026-12-23:

- Only 503 and the queued 409 are tried again. A dropped connection or a timeout
  is not: AIFactory may have accepted the request. It is shown as not delivered.
- The limits are the outbox's attempt bound (20 by default, about ten hours of
  backoff) and a fixed 24 hours.
