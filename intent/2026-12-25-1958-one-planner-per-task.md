---
status: approved
issue: 1958
author: olafkfreund
---

# Intent: One task has at most one starting or running planner

## Problem

`start_task_execution` refuses a task only when it is in `running_tasks`.
A run enters that set after the wait for a free place and after the process
start. A second click in that gap starts a second paid planner. The claim holds
on current `dev`: a test with a parked spawn counts two spawns.
`start_spec_creation` has the same check and the same gap, shorter.

The second call of a delegation also forgets the first run's `planned` mark,
and the first run may be judged before its files are there.

Found while testing: a start that has to wait for a free place crashes with
`NameError: name 'logger' is not defined` (`_poll_verify_admission`; the module
has no `logger`, since b8e72203).

## Proposed outcome

- **O1.** Two starts of one task make one process. The second is refused.
- **O2.** A refused start records no failure and changes no task file. `/start`
  and a delegating Auto-Fix start answer 409. A plain Auto-Fix start answers
  `started`, as before, and starts nothing more.
- **O3.** A failed or cancelled start leaves no claim and no held place; the
  task can be started again.
- **O4.** A start that must wait for a free place waits.

## Affected users and systems

The TFactory web server: task start, delegation, Auto-Fix, spec creation.

## Constraints

- One task never has two paid planners.
- No new setting, table, service or dependency.
- #1956 merges first. #1951's wait on the monitor stays as it is.

## Open questions

None. Decided by the manager on the owner's pre-approval of 2026-12-23:
the second call is refused, not joined, while the first is starting; a
delegation still joins a planner that is already running (#1951). The
`logger` fault is fixed here.
