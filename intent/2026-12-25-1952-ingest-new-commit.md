---
status: approved
issue: 1952
author: olafkfreund
---

# Intent: a new commit of a handed-over task is tested (#1952)

## Problem

AIFactory hands a build over under the task's id. When the build gets a new
commit, the hand-over comes with the same id, and `POST /api/specs/ingest`
answers `409` because TFactory knows the id. The new commit is never tested.

Confirmed on current `dev` with tests, for the same task id:

| Case | Today |
| ---- | ----- |
| (a) same commit | 409, nothing changes |
| (b) newer commit, first run goes on | 409, nothing changes |
| (c) newer commit, first run has ended | 409: the bug |

The one exception is a stopped attempt, which is replaced (#1785). The cause is
that `create_spec_ingest_workspace` refuses every other existing workspace and
never looks at the commit: the request model has no `source_sha` field, so the
value AIFactory sends is dropped.

## Proposed outcome

- **O1.** A new commit handed over after the earlier run has ended is tested.
- **O2.** The same commit stays a `409` and changes nothing.
- **O3.** While a run goes on, a new commit is refused and nothing the run uses
  is replaced.
- **O4.** The earlier run's verdicts and reports stay readable.
- **O5.** An ended run is not given up for a commit that cannot be tested, and
  that commit can be sent again.

## Affected users and systems

AIFactory's build hand-over, and anyone who calls `POST /api/specs/ingest` with
a `source_sha`. The MCP `task_create_from_spec` tool sends none and behaves as
today.

## Constraints

- A live run, including its verify Job, loses nothing.
- A killed or failed replacement gives the earlier attempt back (#1861).
- Old results stay readable without a new folder layout.
- A new commit must not restart the correction loop from round 1.

## Open questions

None. Settled here. Decided by the manager on the owner's pre-approval of
2026-12-23:

- A new commit during a run is refused, not queued. The sender sends it again.
- A commit that the branch checkout does not contain is refused after the run
  has ended, and the run is left as it was.
- "Earlier result" is the verdicts and reports, kept as the previous run, as a
  rerun already does (#1852).
