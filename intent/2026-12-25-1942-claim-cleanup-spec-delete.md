---
status: approved
issue: 1942
author: olafkfreund
---

# Intent: finished claims go away, and a handed-over spec can be deleted (#1942)

## Problem

Both faults were confirmed on dev.

- Every hand-back from a verify Job leaves an empty claim file in
  `<data>/.handback-claims/`. Nothing removes it.
- The portal's page for a handed-over spec has no way to delete it. The API
  (`DELETE /api/tasks/{id}`) can, but it also deletes a spec that is running,
  queued or waiting for its verify Job.

## Proposed outcome

- **O1.** A claim older than a week is removed. A younger one, one whose age
  cannot be read, and anything reached through a link stay.
- **O2.** A spec at rest can be deleted from its page in the portal.
- **O3.** Deleting a spec that runs, is queued or waits for its result is
  refused with a reason, in the portal and in the API.
- A spec resting between two stages, with nothing left to start the next one,
  counts as at rest once it has been quiet for the stall deadline.

## Affected users and systems

Portal users, API callers of the delete route (the cockpit's Remove action),
the control plane's data folder.

## Constraints

Deleting cannot be undone, so doubt means keep. No link is followed out of the
workspace. No new dependency, setting, table or service.

## Open questions

None. Decided by the manager on the owner's pre-approval of 2026-12-23:

- A week is the keep time for a claim.
- A verify result that is still not restored a week after dispatch no longer
  blocks a delete.
- Lock files (`.locks/`, `.completion-locks/`) are not claims and stay.
  Removing a `flock` file while another process may hold it breaks the lock.
