---
status: approved
issue: 1960
author: olafkfreund
---

# Intent: Auto-Fix refuses what it cannot do, and pays once per issue (#1960)

## Problem

An Auto-Fix start without delegation runs `run.py` without
`--stop-after-planning`. `run.py` creates the worktree and branch, then raises
`BuildNotSupportedError` (`cli/build_commands.py`, #1114). By then the spec and
a queue entry `building` exist, and nothing updates the entry. Reproduced with
`handle_build_command` in a temporary git repository.

A delegated start is paid. The start route has no lock and does not look at the
queue, so a second click, a reload or a second tab starts the planner and the
Copilot assignment again, during the first run or after it.

## Proposed outcome

- **O1** A start without delegation writes and starts nothing, and says why.
- **O2** An entry left `building` is shown `failed`, and on GitHub can be
  retried.
- **O3** A delegation that raises leaves the entry `failed` and tells the page.
- **O4** One issue has one Auto-Fix run at a time, and none after it was handed
  over. The server refuses; the page is not the guard.
- **O5** The page shows the server state: no stuck spinner after a failure or a
  handover, a retry shown as running, nothing carried to another issue.

## Affected users and systems

Portal users with Auto-Fix on; anyone calling the start or `check-new` route;
the TFactory web server and the issue page. PFactory has the same kind of fault
(PFactory#607); its code was not read and it is not changed here.

## Constraints

- No new setting, table or dependency. Nothing is deleted.
- #1951 and #1955 change the same service and merge first.
- #1958 (one planner per task, whoever starts it) is a separate change.

## Open questions

For the owner: is it acceptable that an issue whose hand-over assigned nobody
(Copilot not enabled, Duo refused) reads as delegated and is not started again
by Auto-Fix? Proposed: yes, with a follow-up issue to check the assignment; the
hand-over can be finished by hand on the issue.

Settled by the manager on the owner's pre-approval of 2026-12-23:

- A `declined` issue is not started again by Auto-Fix.
