---
status: approved
issue: 1988
author: olafkfreund
---

# Intent: a verify started from the portal runs again, and Java numbers count

Decided by the manager on the owner's pre-approval of 2026-12-23.

## Problem

Two faults showed in the first paid runs on 0.15.0 (2026-12-28).

1. Every verify that a request starts ends with `verify_workspace_pack_failed`: no Job starts (#1988).
2. A correct Java test is rejected when it writes a number as `1300L`. One run planned nine subtasks anew and spent $7 without one accepted test (#1989).

## Proposed outcome

- **O1.** A run that a request started is packed for its Job, and its result can be unpacked.
- **O2.** A request still cannot write into `.git` of a project or task folder, also not through a link in the server's temporary folder.
- **O3.** A number with a type suffix or digit separators counts as its value in the check of generated tests.

## Affected users and systems

Everyone who starts a verify from the portal or over MCP; projects in Java, Kotlin, C#, Rust, JavaScript.

## Constraints

The file guard of 0.15.0 stays as strict as it is for project and task folders.

## Open questions

None.
