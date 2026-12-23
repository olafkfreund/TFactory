---
status: draft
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
  existing at once. That matters, because a Job writes by task and not by attempt:
  the workspace archive has one key per job id (`verify_workspace.py:101`), and
  `record_terminal` updates the row of the job id (`job_state_store.py:611`). An
  old Job that still runs could overwrite both.

## Changed after the first approval

The first version refused a rerun while the previous Job was active or unclear.
Codex showed, and the code confirms, that this is not enough: two dispatches can
both pass the check and then write the same archive, and the refusal could mark
the still running Job as failed. It also showed that more code than the three
named calls runs tests on the event loop, and that the triager would start too
early if only those three were moved.

## Design

1. **One name and one archive per attempt (O1).** The Job name and the key of the
   workspace archive are built from the job id and the `dispatch_id`. The Job gets
   its `dispatch_id` in the environment already, so it writes back to the archive
   it came from. The labels, the full job id annotation and the hub-shared
   `tools/runners/job_dispatch.py` do not change.
2. **Only the current attempt writes the result (O1).** A Job passes its
   `dispatch_id` when it records its result. When the row belongs to another
   attempt, nothing is written and a warning is logged. The restore into the
   workspace already makes this check. So a rerun is never refused, and an old
   Job that is still running cannot harm it.
3. **A taken name means "already created" (O2).** With unique names, a 409 can only
   be our own Job, for example after a repeated request. Other creation errors
   keep the fallback inside the container.
4. **The fallback runs beside the web server, not in it (O3).** It uses the runner
   that the Jobs use (`agents/verify_pipeline.py`), which runs the evaluator and
   the triager to their end on an event loop of its own, in a worker thread. This
   covers every test run, and keeps the order of the stages as it is in a Job.

Jobs started before the upgrade: their stored name and archive key are used, and
a result without a `dispatch_id` is accepted as today.

## Alternatives rejected

- Refuse a rerun while the previous Job may be alive: see above.
- Move single calls to a thread: misses the regeneration and red-proof runs, and
  lets the triager read an unfinished verdict.
- Delete the finished Job before a rerun: one more cluster call that can fail, and
  the logs are gone.
- Shorten the five minutes, or raise the liveness limit: hides the problem.
- Never verify inside the container: a product decision of its own.

## Risks

- An old Job that still runs after a stop keeps costing until it ends, as today.
- Evidence files uploaded next to the archive still have one key per task. A stale
  Job skips the upload when the row is not its own; a very small race remains.
- Database connections belong to one event loop. The runner opens its own in a
  Job; the plan must prove the same inside the container.
- Each attempt leaves its own archive in the object store. The plan must check
  that the existing clean-up covers the new keys.
- A verification inside the container cannot be stopped from the portal. That is
  so today, and it stays out of this task.

## Verification

- O1: two attempts of one task get different names and archive keys; the second Job
  is created while the first still exists; an old Job that ends late changes
  neither the row nor the archive of the new attempt; old-style names, keys and
  results still work. After the release: one new task and a rerun within five
  minutes, which also proves #1823 (about $0.25).
- O2: a 409 on create counts as dispatched, and the in-container path is not called.
- O3: with a slow fake verification inside the container, the server's event loop
  keeps answering, also during regeneration, and the triager starts only after the
  evaluator has ended. The tests must fail on the old code.

## Open questions

None.
