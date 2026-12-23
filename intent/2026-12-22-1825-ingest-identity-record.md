---
status: approved
issue: 1825
author: olafkfreund
---

# Intent: repository identity recorded at ingest, outside the task workspace

## Problem

The pipeline reads the provider, repository and branch of a task from
`context/source.json` in the task workspace. Build steps from the repository
under test run beside that file and can rewrite it. A later stage or rerun
would then push tests, comment, or send corrections to a different place than
the one the task was created for.

## Proposed outcome

- **O1.** Every ingest path writes the task's repository identity to a record in the control plane, outside the task workspace.
- **O2.** Every consumer takes repository identity from that record, and a workspace file that disagrees stops the run with a clear error before any outward action.
- **O3.** Inside the verify Job the identity comes from the control plane, never from a file in the Job.
- **O4.** A task with no record still runs and reports to disk, but takes no repository action chosen from the workspace.
- **O5.** The control plane's own changes (attaching a PR, moving to a fix branch) update the record and do not stop the run.

## Affected users and systems

TFactory web-server, the verify Job, the AIFactory and PFactory handoffs, and
every task created before this change.

## Constraints

- Fail closed, lose no data.
- No database migration, no new secret, no chart or cluster change.
- The AIFactory and PFactory request formats do not change.

## Open questions

None. Decided under the owner's pre-approval: the record lives in the control
plane and is the only authority.
