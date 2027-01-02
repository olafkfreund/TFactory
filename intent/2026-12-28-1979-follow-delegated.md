---
status: approved
issue: 1979
author: olafkfreund
---

# Intent: delegated tasks are followed with no page open (#1979)

## Problem

A task handed to Copilot or GitLab Duo is followed only by
`scan_delegated_tasks`, whose one caller is the Auto-Fix round the web page asks
for. With no open page, or with Auto-Fix off, a pull request the agent opened or
merged is not noticed, and a hand-over it declined stays `delegated`.

## Proposed outcome

- **O1.** The server follows delegated tasks itself at an interval, with Auto-Fix
  on or off and with no page open, and stops doing so when it stops.
- **O2.** It asks the provider only for projects that have a delegated task.
- **O3.** Two replicas, or the server and the page, do not follow one project at
  once, and a status set meanwhile is kept.
- **O4.** A project or provider that fails does not stop the others.
- **O5.** It starts nothing and pays for nothing.
- **O6.** Work the agent delivered is never marked `declined`, which would allow
  a second paid run.

## Affected users and systems

Portal users with delegation on; the TFactory web server.

## Constraints

One new setting (the interval); no new dependency. The provider files equal the
Factory hub's. Every transition keeps going through the hand-over claim.

## Open questions

None. Decided by the manager on the owner's pre-approval of 2026-12-23.
