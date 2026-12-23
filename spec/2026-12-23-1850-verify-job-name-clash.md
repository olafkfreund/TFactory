---
status: approved
issue: 1850
intent: intent/2026-12-23-1850-verify-job-name-clash.md
---

# Spec: a quick rerun must not restart TFactory

## Why this is the third version

Version 1 refused a rerun while the old Job might be alive. Version 2 gave each
attempt its own name, archive and result, and moved the fallback into a child
process. The reviews of both plans found blockers, because each design took over
more of the ownership rules between attempts. Most of those problems exist today,
do not cause this incident, and are now #1853. This version fixes the incident.

## Findings

- The Job name depends only on the task. The finished Job of the first run still
  had it, so the rerun's create got a 409.
- After any failed create, `dispatch_verify_job` returns `None`, and the caller
  verifies inside the TFactory container. `run_evaluator` runs the tests there on
  the event loop, so the health check gets no answer.
- One case is handled well already: when the create times out, the attempt counts
  as dispatched. The reconciler looks for the Job, and when it is not there after
  60 seconds, it marks the task failed and sends the completion event.

## Design

1. **Remove the finished Job, then create again (O1).** On a 409, dispatch reads the
   Job that has the name. If it has finished, dispatch deletes exactly that Job (by
   its uid), waits a short, limited time until it is gone, and creates the new one
   once more. TFactory's service account may already do this.
2. **A failed create never verifies inside the container (O2, O3).** Every other
   outcome is treated like the timeout today: old Job still active, second 409,
   cluster error. The attempt counts as dispatched, and the reconciler ends it as
   failed when no Job of its own appears. The user can rerun it.

The Job name stays as it is, so two Jobs of one task still cannot run at once.
The fallback inside the container stays only where no Job can be used at all:
`TFACTORY_VERIFY_EXEC` is not `kubejob`, or no runner image is set.

## What this changes in the intent

O3 said that the health check answers while a verification runs inside the
container. Now production no longer verifies there after a failed create. In a
setup that is configured to verify in the container, the tests still block it.

## Alternatives rejected

- Versions 1 and 2: see above.
- Shorten the five minutes or raise the liveness limit: hides the problem.

## Risks

- When the cluster refuses new Jobs, a verification now fails after about a minute,
  where it used to run inside the container. A failed task that can be rerun is
  better than a restart that ends every other task in the container.
- With an old Job that is still active, the attempt stays `evaluating` until that
  Job ends, at most its own time limit. Then it fails.
- The logs of the finished Job are gone after a quick rerun, up to five minutes
  earlier than today.

## Verification

- O1: with a finished Job of the same name, dispatch deletes it by uid and creates
  the new one; it waits until the old one is gone. After the release: one new task
  and a rerun within five minutes, which also proves #1823 (about $0.25).
- O2, O3: for an active old Job, a second 409 and a 500, the in-container evaluator
  is not started and no Job is deleted that still runs; one reconcile pass after the
  grace period marks the task failed with one completion event.

## Open questions

None.
