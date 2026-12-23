---
status: approved
issue: 1857
author: olafkfreund
---

# Intent: a task must not stay at generated after a server death

## Problem

A task is `generated` while the server creates its verify Job. If the server
dies then, nothing ends the task. The restart sweep and the shutdown drain look
only at `planning` and `generating`. CFactory never gets a result.

Since #1856 a clean shutdown also waits for running dispatches. So only a hard
death, or a dispatch longer than the grace period, leaves the task stuck.

The status alone cannot tell this apart from a task that rests at `generated`
because automatic verify is off.

## Proposed outcome

- **O1.** After a restart, a task whose verify was about to start ends: it fails
  with a reason.
- **O2.** A task resting at `generated` on purpose is left alone.
- **O3.** Both have a test.

## Affected users and systems

People waiting for a verdict, and CFactory. A failed task can be rerun.

## Constraints

- A task owned by a live server replica is never failed.
- No new status, setting, table or dependency.
- Out of scope: tasks already stuck at `generated` before this change. They have
  no marker and stay as they are. Handle them by hand.
- Out of scope: restart recovery for a verify running inside the server at
  `evaluating` or `triaging`. It needs its own issue.

## Open questions

None.

- Fail the stuck task or dispatch it again? Decided by the manager under the
  owner's delegation of 2026-12-23: fail it with a reason, as the sweep does for
  `planning` and `generating`. The user can rerun.
