---
status: approved
issue: 1870
author: Olaf Krasicki-Freund
---

# Intent: actions on an ingested test task get an answer (#1870)

## Problem

An ingested test task lives under `workspaces/<project>/specs`. The cockpit
(CFactory) sends actions to it with the bare `spec_id`. On `dev` (9e29be1a):

- Recover answers 400 for a bare id and 404 for `project_id:spec_id`.
- Reject is `POST /api/tasks/{id}/apply-correction`. TFactory has no such route.
- Approve is `worktree/create-pr` then `worktree/merge`. Both answer that the
  id lacks a project, or that the task is not found.
- Stop answers 404 "Task is not running" while the verify Job is running.

## Proposed outcome

- **O1.** Recover of an ingested task that can be rerun starts it again.
- **O2.** Stop of an ingested task whose verify Job has not ended says it cannot stop it.
- **O3.** Reject of an ingested task is answered with a reason and changes nothing.
- **O4.** Approve of an ingested task is answered with a reason and pushes and merges nothing.
- **O5.** A bare id never acts on a task of another project.

## Affected users and systems

TFactory web-server. CFactory's card actions (no CFactory change).

## Constraints

Reuse the task access check, the task lock and the rerun gate. No new setting,
dependency or table. Keep the overlap with #1861 (`routes/tasks.py`) at zero.

## Open questions

None. Decided by the manager on the owner's pre-approval of 2026-12-23:
recover reruns; reject and approve are refused; stop does not delete the Job;
no status of an ingested task may be merged by the worktree routes.
