---
status: approved
issue: 1850
intent: intent/2026-12-23-1850-verify-job-name-clash.md
---

# Spec: a quick rerun must not restart TFactory

## Findings

- **The name.** `verify_job_name(job_id)` depends only on the task. Each attempt
  already has its own `dispatch_id`, stored in `worker_ref` together with
  `job_name`. The reconciler, the reaper and the liveness sweep use the stored
  name; none of them derives it again.
- **The blocked health check.** `run_evaluator` calls `_build_all_bundles`
  directly on the event loop (`agents/evaluator.py:4758`). That function runs the
  tests of every subtask in turn. In the failed run there were two subtasks and
  two silent gaps, 39 s and 33 s, each starting right after a flake was written
  for the task. `_maybe_run_build` and `_maybe_run_equivalence_lane` are called
  the same way.
- **A hidden protection.** The shared name also stops two Jobs of one task from
  existing at once. That matters: both use the same workspace archive
  (`.../<job id>/workspace/workspace.tar.gz`), so an old Job that is still
  running could overwrite the new one's archive.

## Design

1. **One name per attempt (O1).** `dispatch_verify_job` builds the name from the
   job id and the `dispatch_id`. `build_verify_job_manifest` uses the same name.
   The labels and the full job id annotation stay as they are.
   `tools/runners/job_dispatch.py`, shared with the hub, does not change.
2. **No second live Job (O1).** Before it packs the workspace, dispatch probes the
   Job of the previous attempt, by its stored name. If that Job is still active,
   or the cluster gives no clear answer, the rerun ends as failed with the reason
   "the previous verify Job is still running". It does not run inside the
   container.
3. **A taken name means "already created" (O2).** With unique names, a 409 from
   the cluster can only be our own Job, for example after a repeated request. It
   counts as created. The reconciler still compares the attempt annotation.
   Other creation errors keep the fallback inside the container.
4. **Verification off the event loop (O3).** `run_evaluator` runs the three calls
   above in a worker thread. When the task is stopped meanwhile, it waits for the
   thread to end before it reports the stop, so that old work never writes into a
   newer attempt.

Jobs started before the upgrade keep working, because their stored name is used.

## Alternatives rejected

- Delete the finished Job before a rerun: needs one more cluster call that can
  fail, and removes the logs people look at after a failure.
- Shorten the five minutes: makes the clash rarer, does not remove it.
- Never verify inside the container: a cluster problem would then fail every run.
  That is a product decision of its own.
- Raise the liveness limit: excluded by the intent.

## Risks

- An unclear answer from the cluster now fails a rerun, where it used to run
  inside the container. That is the safe side, and the rerun can be repeated.
- Code in the worker thread that needs the event loop would break. The existing
  evaluator tests and a new test through `run_evaluator` cover this.
- During an in-container run the other requests now really run at the same time.
  The task lock and the "already active" check guard the same task.

All steps are in the `heavy` tier where they touch dispatch (1 to 3) and the
stop behaviour (4).

## Verification

- O1: two dispatches of one task get different names, and the second Job is
  created while the first finished one still exists; a still active or unclear
  previous Job refuses the rerun; a stored old-style name is still followed.
  After the release: one new task and a rerun within five minutes, which also
  proves #1823 (about $0.25).
- O2: a 409 on create counts as dispatched, and the in-container path is not called.
- O3: while a slow fake verification runs through `run_evaluator`, the event loop
  keeps answering; a stop during it waits for the thread. Both tests must fail on
  the old code.

## Open questions

None.
