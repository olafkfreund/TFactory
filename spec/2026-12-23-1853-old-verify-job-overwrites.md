---
status: approved
issue: 1853
intent: intent/2026-12-23-1853-old-verify-job-overwrites.md
---

# Spec: refuse a rerun while the earlier verify Job is unfinished

## Design

Paths are under `apps/`. Line numbers are at `afd8f647`.

1. `backend/agents/handback/rerun.py`: `refuse_while_verify_job_runs(spec_dir)`,
   async. It reads `worker_ref.json`. No `k8s-job` ref: it returns. Otherwise it
   probes the Job with `verify_dispatch._probe_job` under a 10 s timeout. It
   raises `VerifyJobUnfinishedError` (a `RerunRefusedError`) when:
   - the Job is present and not finished;
   - the probe fails or times out (`_probe_job` already reports an error other
     than 404 as running), or the ref cannot be read;
   - the Job is absent but `create_pending_until` is in the future, so an
     unanswered create may still land.
2. All three entries call it under the task lock, before the first write of a rerun:
   - web route `_rerun_route`: 409 with the reason;
   - handback `_complete_task_locked`: 409, `detail.action` =
     `verify_job_running`, before the worktree moves and the cycle is counted;
   - `task_rerun` tool: takes `task_lock.writer_lock`, probes, then calls
     `rerun_pipeline(..., locked=True)`; answers with a tool error.
3. A dispatch holds the same task lock (#1856), so no new Job can start between
   the probe and the reset. A rerun during a dispatch is refused as busy, as
   today. `DISPATCHING` needs no change.
4. The verify dispatch adds `rerun_count` to the worker ref.
   `_mark_spec_reaped` uses it when the caller passes none, so the reaper does
   not fail a rerun for the old attempt's vanished Job.
5. `restore_spec_from_workspace` compares `rerun_count` in the task's
   `status.json` with the one in the archive. A higher one records "superseded by
   a rerun" and copies nothing. A new dispatch already clears that record.

`rerun_pipeline` itself does not change. It writes no new status, so
`patch_status_if` is not needed; the reaper keeps using `owe_completion` (#1846).

With #1852: it changes `rerun.py` inside `rerun_pipeline` (298-318) and
`tfactory_tasks.py` 546-580. This design changes `rerun.py` imports (15-22) and
adds a block before line 254, and `tfactory_tasks.py` 1301-1316. The ranges do
not overlap, so either can merge first.

## Alternatives rejected

- **End the old Job when the rerun is accepted.** The row and worker ref still
  name the old attempt until the new dispatch, so the reaper finds the Job gone
  and fails the new attempt. It also needs a cluster delete in the rerun path.
- **Let both run and fence each attempt.** The Job name depends only on the task,
  so it needs per-attempt Job names, archive keys and row checks, and it still
  does not stop direct writes to a shared volume.
- **Probe inside `rerun_pipeline`.** It is synchronous and its callers are on the
  event loop; it also runs after the handback has already moved the worktree.

## Risks

- A rerun now waits for the old Job: at most its deadline (3600 s by default).
- Without cluster access, or with `get jobs` removed, a task with a k8s-job ref
  cannot be rerun until access is back. This also holds after kubejob mode is
  switched off.
- After a failed dispatch a rerun can be refused until the create window (60 s)
  has passed.
- The task lock is held for up to 10 s during a probe; other writers of that task
  get "busy".
- An accepted rerun discards an old result that was not yet restored; that result
  is never announced.
- A refused handback counts no cycle, but the fix is retested only if its sender
  sends it again. No caller of the endpoint was found in AIFactory (checkout
  `aa3fd398`).
- A Job that is deleted while its pod is still ending reads as gone.
- A Job dispatched before this change has no `rerun_count` in its ref. If it
  vanishes and a rerun is accepted before the next reaper pass, the reaper can
  still fail that rerun.
- Not covered: an in-pod evaluator task, and re-ingest of a stopped task. Neither
  was examined.
- No cluster was used; the probe is tested against a fake API.

## Verification

In `tests/test_rerun_old_verify_job.py`:

- O1: the web route, the handback and the tool all refuse for a running,
  unreadable and hanging probe and a corrupt ref, and the task folder is byte-identical; an
  unanswered create refuses.
- O2: the dispatch records `rerun_count`; the reaper leaves a rerun alone; an old
  archive is not restored over a rerun.
- O3: a finished and a vanished Job both allow a rerun.

## Open questions

None.
