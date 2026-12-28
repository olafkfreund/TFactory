---
status: approved
issue: 1973
author: olafkfreund
---

# Intent: Start leaves a handed-over task alone (#1973)

## Problem

Auto-Fix writes the delegation flags only to `requirements.json`; the Start route
reads only `task_metadata.json`. Start on a task that Copilot or GitLab Duo
already has therefore starts a local run, which fails, and the task shows as
failed. After the planner-only run of a delegation the process monitor records
the task as completed although nobody has built anything.

## Proposed outcome

- **O1.** Start on a handed-over task is refused with 409 and a reason, and starts
  nothing. An unknown hand-over counts as handed over: no second paid run.
- **O2.** A failed or declined hand-over can be started again, and Start delegates
  it again. An unconfirmed one can be released from the page with Recover, after
  checking the issue.
- **O3.** A planner-only run does not end as completed.

## Affected users and systems

Portal users with delegation on; the TFactory web server.

## Constraints

No new setting or dependency. No exception text in an HTTP answer.

## Open questions

None. Decided by the manager on the owner's pre-approval of 2026-12-23.
