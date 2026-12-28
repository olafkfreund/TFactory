---
status: approved
issue: 1981
author: olafkfreund
---

# Intent: a ticked delegate box hands the task over or says why not (#1981)

## Problem

A person ticks "Delegate coding to the project's autonomous agent" and presses
Start. The wizard cannot link an issue, so Start logs a warning and runs the task
locally, which is paid. A hand-over by Start writes no queue record, so the server
never follows it. `TaskMetadata` also lacks the field: `POST /api/tasks` and the
update route drop it, and the task answer never shows it.

The issue says the wizard's own save drops the field. It does not: the wizard
posts to `POST /api/projects/{id}/tasks`, which keeps it.

## Proposed outcome

- **O1.** The choice is kept on create, and on update when it is sent.
- **O2.** A task Start hands over has exactly one queue record, which the server
  follows, written only after the assignment was accepted.
- **O3.** The Auto-Fix round never imports or starts that task's issue again, and
  an issue already handed over is not handed over from a second task.
- **O4.** A ticked task that cannot be handed over gets a 409 with a fixed text,
  and nothing is started.
- **O5.** Approving the plan of a task to delegate does not start a local run.
- **O6.** The page shows the server's reason when a start is refused.

## Affected users and systems

Portal users with delegation; the TFactory web server and web page.

## Constraints

Built on #1979, whose follower is not changed. No new setting. A project default
(`delegateByDefault`) is stored like a tick, so both are treated alike: it is only
written for GitHub projects with an issue number, so it differs only if the
project's provider was changed afterwards.

## Open questions

None. Decided by the manager on the owner's pre-approval of 2026-12-23.
