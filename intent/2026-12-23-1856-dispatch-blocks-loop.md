---
status: approved
issue: 1856
author: olafkfreund
---

# Intent: starting a verify Job must not stop the server from answering

## Problem

When TFactory starts a verify Job, the whole server waits until the Job is
created: packing the workspace, the database writes and the create. In
production this took 5 to 6 seconds, and a health check was missed. Three
missed checks restart the container. A test with a 3 second fake dispatch
stopped the server's loop for 4.2 seconds.

Only this wait keeps other actions away from a task while its Job is being
started. Once the server answers during that time, these can happen. Each was
forced in a test:

- A stop is accepted, and the Job is still created and runs.
- A rerun is accepted, and a Job is still created for the old attempt.
- A review that writes its progress at the same moment can put the task back
  from `evaluating` to `generated`, while the Job runs.
- The AIFactory handback does not count `generated` as busy, so it can start a
  rerun during a dispatch (read from code; the web rerun route does refuse it).

Separately, and already true today: a task whose server dies during a dispatch
stays at `generated`. No sweep and no shutdown step gives it an end.

## Proposed outcome

- **O1.** While a verify Job is being dispatched, however slow, the health
  check answers within its 1 second limit.
- **O2.** A stop accepted before the Job is created means no Job is created,
  and the task stays stopped.
- **O3.** A rerun is either refused while a dispatch runs, or no Job is created
  for the old attempt.
- **O4.** A stop is never reported as done while a Job for that attempt goes on
  running unnoticed.
- **O5.** A dispatched task's status is not put back to an earlier stage by the
  review lane or any other writer.
- **O6.** The guarantees of #1850 hold: no verify inside the server container
  in kubejob mode, and exactly one completion event for each failure.

## Affected users and systems

- TFactory server in kubejob mode (production).
- Tasks reaching verify from Gen-Functional and from a Planner replan.
- Stop, rerun, the AIFactory handback and the opt-in review lane.

## Constraints

- Both callers use the answer "dispatched or run in-pod". The in-pod fallback
  must still start, and only once.
- The guarantees of `plan/2026-12-23-1850-verify-job-name-clash.md`.
- The liveness probe settings stay as they are.

## Open questions

The owner accepted every recommendation below on 2026-12-23.

1. What should a stop do when it arrives while the Job is being created, too
   late to prevent it? Recommendation: answer "stopping" as a slow planner stop
   does today, wait for the create to end, then remove that attempt's Job. If
   removing Jobs is too much for this task, refuse the stop with a clear reason
   instead.
2. Should a rerun or a handback during a dispatch be refused or allowed to take
   over? Recommendation: refuse with "busy", as for other writers. The window is
   seconds and the caller can retry.
3. Should this task also give an end to a task left at `generated` by a dead
   server? Recommendation: no, open a follow-up issue. It happens today too, and
   `generated` is also a normal resting state when auto-verify is off, so it
   needs its own rule.
