---
status: approved
issue: 1744
author: olafkfreund
---

# Intent: TFactory's handback names the commit it tested

## Problem

AIFactory's `POST /api/tasks/{id}/apply-correction` accepts an optional `tested_sha`, the commit the failing run tested (AIFactory#2178). With it, AIFactory refuses a late handback for a commit that is already behind the task head, instead of starting a fixer on a moved branch. TFactory does not send it yet (`apps/backend/agents/handback/send.py`), so AIFactory cannot tell a stale handback from a current one.

## Proposed outcome

- **O1.** Every live handback POST carries `tested_sha`: the 40-hex commit the failing run verified.
- **O2.** `tested_sha` is the commit the failing run tested, read from the planner's record. It is never taken from TFactory's write-back record (`status.json["git_writer"]`). When the tested commit is unknown or malformed, the field is null, not guessed.

## Affected users and systems

The TFactory to AIFactory handback loop.

## Constraints

- AIFactory accepts requests without `tested_sha` until it makes the field required, so omitting it stays safe.
- No change to AIFactory.

## Open questions

None.
