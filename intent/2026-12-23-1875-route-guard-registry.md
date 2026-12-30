---
status: approved
issue: 1875
author: Olaf Krasicki-Freund
---

# Intent: the route authorization test uses a guard registry

## Problem

`tests/test_project_authz_route_table.py` decides what a guard is by reading
bytecode. It skips 27 path prefixes and 17 single routes without a reason per
route. It accepts any project guard on a task route. So a route can pass
although nothing shows that its project or task is authorized. No file uses a
guard registry (checked on `dev` at abb09c72).

## Proposed outcome

- **O1.** Every mounted REST and WebSocket route has a registered guard, a `guarded_by` declaration, or a listed reason. A new route with none fails the test.
- **O2.** A guard counts only for what it authorizes: a project guard does not pass a task route, and a declared guard is one the handler refers to. A declaration is checked by name only, not by what it covers or how its result is used.
- **O3.** Each route without a guard is named on its own with a reason, and an entry whose route is gone or now guarded fails the test.
- **O4.** Who may do what does not change.

## Affected users and systems

TFactory web server code and its test. No host, deploy or API change.

## Constraints

Port AIFactory's design and names (olafkfreund/AIFactory#2183, merged in #2362).
No run-time change. No new dependency.

## Open questions

None.
