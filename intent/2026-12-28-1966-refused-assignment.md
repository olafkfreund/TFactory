---
status: approved
issue: 1966
author: olafkfreund
---

# Intent: a refused assignment is not a delegation (#1966)

## Problem

GitHub and GitLab Duo can answer a refused assignment without an error, for
example when Copilot is not enabled for the repository. The shared provider copy
now says so (`False`), but `run_delegation` ignores the answer. A provider with
no agent (`NotImplementedError`) is ignored too. Both times the task shows as
delegated, nobody works on it, and Auto-Fix does not start the issue again.

## Proposed outcome

- **O1** A refused assignment is never shown or queued as delegated. An answer
  that cannot be told (`None`) still counts, so no second paid run follows it.
- **O2** The task and the queue item say why, in plain language.
- **O3** Start works again, and the plan comment is not posted a second time.

## Affected users and systems

Portal users with delegation on; the TFactory web server. AIFactory had the same
fault (olafkfreund/AIFactory#2557).

## Constraints

- No change in `apps/backend/runners/github/providers` (shared copy).
- No new setting or dependency. No exception text in an HTTP answer.

## Open questions

None. Decided by the manager on the owner's pre-approval of 2026-12-23.
