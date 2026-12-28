---
status: approved
issue: 1972
author: olafkfreund
---

# Intent: a restart during evaluation or triage does not leave the task stuck (#1972)

## Problem

With verification running in the server's own process (the default), the
evaluator and the triager run there too. The clean-up after a restart only
covers `planning` and `generating`. A task in `evaluating` or `triaging` when the
server restarts stays there, and a rerun answers "Task is already active". The
liveness sweep would move it to `stalled`, but it is off by default.

## Proposed outcome

- **O1** Such a task is marked as interrupted, says why, and can be run again.
- **O2** A run whose owner is alive, and a run in a Kubernetes Job, are not failed.
- **O3** No paid run starts by itself.

## Affected users and systems

Portal users; the TFactory web server with in-process verification.

## Constraints

- No new setting or dependency.
- Kubernetes Jobs keep their own reaper.

## Open questions

None. Decided by the manager on the owner's pre-approval of 2026-12-23.
