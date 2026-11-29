---
status: approved
issue: 1722
author: olafkfreund
---

# Intent: isolate verify Jobs across projects

## Problem

Two direct-ingest P1 runs in different TFactory projects used the same Job ID, Kubernetes Job
name and completion event ID because their spec slugs matched. Both live receipts arrived in
sequence. An isolated replay showed that a pending receipt can suppress another project's
receipt under the shared ID. The same identity also keys durable Job state.

[Collision issue](https://github.com/olafkfreund/TFactory/issues/1722) · [P1 rerun evidence](https://github.com/olafkfreund/Factory/issues/3939#issuecomment-7257266212)

## Proposed outcome

Two projects can verify specs with the same slug independently. Each has a distinct Kubernetes
Job, durable record and completion receipt. Retrying the same receipt preserves its identity.
Regression coverage proves that two distinct pending receipts survive in the shared outbox.

## Affected users and systems

TFactory direct spec ingest, detached verify Jobs, durable Job state and restore, and CFactory
completion accounting.

## Constraints

Use the registered project identity. Preserve explicit Job IDs and existing receipt replay.
Keep per-attempt sequencing and stale-attempt ordering within the broader
[verify-attempt epic](https://github.com/olafkfreund/TFactory/issues/1718).

## Open questions

None.
