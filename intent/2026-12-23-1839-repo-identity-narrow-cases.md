---
status: approved
issue: 1839
author: Olaf Krasicki-Freund
---

# Intent: four narrow cases of the repository identity check

## Problem

The check from #1825 (PR #1836) has four cases it gets wrong. All four were
reproduced by failing tests on `33f28ef9`.

1. `ssh://[2001:db8::1]:2222/g/p` and `ssh://[2001:db8::1:2222]/g/p` can be
   written as the same text once the brackets are dropped.
2. An origin with a transport the check does not know (`ftp`, `ext::...`) is
   compared by host and path only, so it can equal an HTTPS repository.
3. A branch name holding `$(JOB_ID)` is expanded by Kubernetes on its way into
   a verify Job, so the check refuses a task that was not changed.
4. The merge route can answer 404 or 400 about verdicts before it reports an
   identity mismatch (409).

## Proposed outcome

- **O1.** An IPv6 origin keeps its brackets in the compared form.
- **O2.** An origin with an unknown transport or a remote helper is refused.
- **O3.** A verify Job sees the branch name exactly as recorded.
- **O4.** A merge of a task with an identity mismatch answers 409, whatever its verdicts say.

## Affected users and systems

TFactory web server, pipeline and verify Jobs. No host or cluster change.

## Constraints

- Security check: an unclear case is refused.
- A legitimate origin that works today keeps working.
- No new dependency, setting or service. Never contact a cluster to test.

## Open questions

None. Decided by the manager on the owner's pre-approval of 2026-12-23:

- Transports are matched in exact lower case, as git matches them.
- `ftp` and `ftps` are refused. Git cannot push over them, and TFactory pushes.
- No migration of old records. A record that held a bracket-less IPv6 origin is
  refused at push until the task is ingested again.
