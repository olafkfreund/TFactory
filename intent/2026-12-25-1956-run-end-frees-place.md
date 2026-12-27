---
status: approved
issue: 1956
author: olafkfreund
---

# Intent: a run that has ended gives its admission place back (#1956)

## Problem

Confirmed on dev with a test. A portal run takes a place under
`TFACTORY_MAX_CONCURRENT_VERIFIES` (a `job_states` row in `running`). The only
release is the monitor's `record_terminal`, which maps the task's
`status.json` status, not the fact that the process ended.

- `planned`, `planned_empty`, `generated_empty` and `planning` are unknown to
  the taxonomy or running tokens, so the row stays `running`. `pending` stays
  `queued`, and `promote_next` can later turn it into `running`.
- The monitor returns before `record_terminal` after a Stop and when a plan
  waits for review. Those rows stay `running` too.

After as many such rows as the cap, new tasks wait for good, also after a
restart, because the rows are in the database.

## Proposed outcome

- **O1.** When a run's process ends, however it ends, or cannot be started,
  its place is free.
- **O2.** A run that goes on keeps its place: a restarted process, a newer run
  of the task, or a verify in a Kubernetes Job.
- **O3.** Rows already held are released once after startup, when no other
  replica is alive, without touching a live run. A row that carries a Job ref
  from before the change is not one of them: it cannot be told from a live Job.

## Affected

The web server (admission, run monitor, startup). Operators who set the cap.

## Constraints

- Never release a live run's place on a guess. Doubt keeps it.
- No schema change, no new setting.
- #1951 merges first; it changes `agent_service.py` in other places.

## AIFactory

Read at `origin/dev` (41dc3718): it does not have this fault. Its exit handler
in `agent_service.py` marks the row terminal from the run's outcome, not from
`status.json`, and leaves rows a Kubernetes Job owns. No change there.

## Open questions

None.
