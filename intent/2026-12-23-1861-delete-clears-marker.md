---
status: approved
issue: 1861
author: olafkfreund
---

# Intent: deleting a task ends an interrupted ingest

## Problem

When an ingest is killed while it replaces a task, the marker of #1843
(`workspaces/<project>/.locks/<spec>.ingest.json`) stays at `done: false` and
the task folder can be absent. Since #1844 that project still holds the spec
id, so a bare id that another project also has is refused (409).

The only way out is to ingest the same task again. `DELETE` on `project:spec`
answers 404 because the folder is absent. Confirmed on `dev` (`33f28ef9`) with
a failing test.

## Proposed outcome

- **O1.** `DELETE /api/tasks/project:spec` ends an interrupted ingest: it
  answers 204, nothing of that task is left, and a bare id then reaches the one
  other project's task.
- **O2.** While an ingest is running, the same call is refused (409) and
  nothing changes.
- **O3.** A bare id never clears a marker.
- **O4.** The marker is never removed while a saved older attempt still needs
  it: a delete that dies part way leaves the attempt restored or still guarded.

## Affected users and systems

TFactory web server, `DELETE /api/tasks/{task_id}`. CFactory sends bare ids, so
it benefits from a freed id but cannot free one itself.

## Constraints

- Write rules of #1843: under the task lock, refused while an ingest is alive.
- No new route, setting, table or file.

## Open questions

None. Settled: decided by the manager on the owner's pre-approval of 2026-12-23
(a qualified id only; recover first, then delete).
