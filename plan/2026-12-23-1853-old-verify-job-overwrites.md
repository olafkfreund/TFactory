---
status: approved
issue: 1853
spec: spec/2026-12-23-1853-old-verify-job-overwrites.md
tiers:
  1: "heavy — concurrency: the refusal must hold the task lock across a cluster read"
  2: "heavy — concurrency: late writers of an earlier attempt, no cluster check"
  3: "light — two text additions"
reviewers:
  - agy (plan)  # one read-only review of the draft; steps 1 and 2 are heavy
  - agy (diff)  # a provider other than the implementer
files:
  - apps/backend/agents/handback/rerun.py
  - apps/backend/agents/tools_pkg/tools/task_control.py
  - apps/backend/agents/verify_dispatch.py
  - apps/backend/agents/verify_workspace.py
  - apps/web-server/server/routes/handback.py
  - apps/web-server/server/routes/tfactory_tasks.py
  - tests/test_rerun_old_verify_job.py
  - guides/aifactory-handback.md
  - CHANGELOG.md
  - plan/2026-12-23-1853-old-verify-job-overwrites.md
dependencies: []
---

# Plan: an old verify Job must not overwrite a rerun (#1853)

A rerun is accepted while the earlier attempt's verify Job may still run. The
Job name depends only on the task, so the rerun is later failed with "name is
taken", and the old Job or its late results can write over it.

Approved decisions:

- A rerun is **refused** (409) while the earlier verify Job is unfinished.
  Decided by the manager under the owner's delegation of 2026-12-23. No Job is
  deleted.
- The web route, the handback and the `task_rerun` tool refuse the same way,
  under the task lock and before the first write of a rerun.
- A probe that fails or times out (10 s) refuses. So does an absent Job whose
  `create_pending_until` is still in the future. A 404 or a finished Job allows.
- A dispatch holds the same task lock (#1856), so no Job starts between the probe
  and the reset.
- The worker ref records `rerun_count`; the reaper and the archive restore leave
  a newer rerun alone.
- `rerun_pipeline` is not changed. No setting, table, status value or dependency
  is added.

Accepted limits:

- A rerun waits for the old Job: at most its deadline (3600 s by default).
- No cluster access means no rerun for a task with a k8s-job ref, also after
  kubejob mode is switched off.
- A rerun can be refused up to 60 s after a failed dispatch.
- An old result not yet restored is discarded by an accepted rerun.
- A refused handback is retested only if its sender sends it again. No caller of
  the endpoint was found in AIFactory (checkout `aa3fd398`), so nothing there
  resends it.
- A deleted Job whose pod is still ending reads as gone.
- A ref written before this change has no `rerun_count`; the reaper can still
  fail a rerun accepted before its next pass.
- A `worker_ref.json` that cannot be read refuses every rerun until someone
  repairs or removes the file.
- The in-pod evaluator and re-ingest of a stopped task were not examined.

With #1852: it edits `rerun.py:298-318` (inside `rerun_pipeline`) and
`tfactory_tasks.py:546-580`. This plan edits `rerun.py:15-22` and before 254,
and `tfactory_tasks.py:1301-1316`. No overlap; either merges first. After a
rebase, find the places by name, not by line.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 While the earlier verify Job has not ended or cannot be read, every rerun entry refuses and changes nothing | `test_every_entry_refuses_and_writes_nothing` (running, unreadable, hanging, corrupt ref; task lock held at each probe; worktree not advanced), `test_an_unanswered_create_blocks_a_rerun` | pre-merge |
| O2 A late result of an earlier attempt does not change an accepted rerun | `test_dispatch_records_the_attempt_number`, `test_the_reaper_leaves_a_rerun_of_the_old_attempt_alone`, `test_an_old_archive_is_not_restored_over_a_rerun` | pre-merge |
| O3 An ended Job does not block a rerun | `test_an_ended_job_does_not_block_a_rerun` (done, gone; each entry on its own task) | pre-merge |

## Steps

Line numbers are at `afd8f647`. The tests go in the new file
`tests/test_rerun_old_verify_job.py`; it reuses fixtures from
`test_handback_webhook.py`, `test_verify_dispatch.py` and
`test_verify_workspace.py`.

1. Refuse the rerun. → verify by
   `pytest tests/test_rerun_old_verify_job.py -k "refuses or blocks or ended"`
   - `apps/backend/agents/handback/rerun.py`, before `PlannerBusyError` (254):
     add `VerifyJobUnfinishedError(RerunRefusedError)` and
     `async def refuse_while_verify_job_runs(spec_dir)`. Read the ref with
     `verify_dispatch._read_spec_worker_ref`; return unless `kind == "k8s-job"`
     and it has `job_name`. Call `_probe_job(namespace or "factory", job_name)`
     inside `asyncio.timeout(_JOB_PROBE_SECONDS = 10)`. Turn `OSError`,
     `ValueError` and `TimeoutError` into the refusal. Raise it when the Job is
     active, or absent with `time.time() < create_pending_until` (only when that
     field is a number: older refs do not have it). Import
     `verify_dispatch` inside the function.
   - `apps/web-server/server/routes/tfactory_tasks.py`, `_rerun_route`
     (1301-1316): inside `writer_lock`, before the `status.json.lock` flock, call
     it and map `RerunRefusedError` to 409 with `exc.reason`.
   - `apps/web-server/server/routes/handback.py`, `_complete_task_locked`: after
     the `stuck` decision and before `resolve_base_sha` (392), call it and answer
     409 with `action: verify_job_running`, `reason`, `task_id`.
   - `apps/backend/agents/tools_pkg/tools/task_control.py`, `task_rerun`
     (2367-2374): hold `task_lock.writer_lock(spec_dir_for(...))`, await the
     check, then `rerun_pipeline(..., locked=True)`. The existing `except` covers
     the new error.
   Deps: none
   Traps: the task lock is not re-entrant, so the tool must pass `locked=True`.
   Never call the check inside `worker_ref_lock` or the status flock. The
   reconcile loop must keep its own fail-safe: do not change `_probe_job`.
   Skills: none
2. Keep late writers out. → verify by
   `pytest tests/test_rerun_old_verify_job.py tests/test_verify_dispatch.py tests/test_verify_workspace.py`
   - `apps/backend/agents/verify_dispatch.py`, `dispatch_verify_job` worker ref
     (1054): add `"rerun_count"` from the packed baseline status,
     `int((baseline[1] or {}).get("rerun_count") or 0)`.
   - same file, `_mark_spec_reaped` (1810): when `rerun_count` is None, use
     `ref.get("rerun_count")`.
   - `apps/backend/agents/verify_workspace.py`: add `_rerun_count(spec_dir)`
     before `restore_spec_from_workspace` (482). Inside the locks, right after
     `current()` (550), set `reason = "superseded by a rerun"` when the task's
     count is higher than the archive's.
   Deps: 1
   Traps: the count must come from the baseline read with the pack, not from a
   later read. `_mark_spec_reaped` compares the spec ref with the row ref whole,
   so set the field before the ref is stored.
   Skills: none
3. `guides/aifactory-handback.md`, after the response actions: say the endpoint
   answers 409 `verify_job_running` and the caller sends it again later.
   `CHANGELOG.md`, `## Unreleased` / `### Fixed`: one line for #1853 → verify by
   reading the diff.
   Deps: 1
   Traps: the `## Unreleased` section sits below `## 0.14.9`.
   Skills: none

## Tests

`pytest tests/test_rerun_old_verify_job.py tests/test_handback*.py
tests/test_verify*.py tests/test_dispatch_off_loop.py
tests/test_stop_during_ingest.py tests/test_mcp_task_control.py
tests/test_tfactory_mcp_tools.py tests/test_tfactory_routes_tasks.py
tests/test_task_lock.py
tests/test_evaluator_k8s_dispatch.py tests/test_workspace_status_anchor.py`, with `HOME` set to a temporary folder.

Trial at `afd8f647`: new tests on old code 14 failed (the "ended Job" cases
too, because they assert a probe under the lock); on fixed code 14 passed; the
related set 733 passed, 1 skipped. Removing the lock at the web or tool entry,
moving the handback check after the worktree advance, recording attempt 0,
dropping `ValueError` from the refusal, or always refusing in the handback each
fails at least one test.

## Rollback

Revert the merge commit. No data or setting changes. Worker refs that already
carry `rerun_count` are ignored by the old code.

## Deviations

- Step 2: the archive check is a small helper, `_superseded`. Inline it added one
  branch too many for the lint ratchet. Same behaviour.

## Evidence

- 1 red: `pytest tests/test_rerun_old_verify_job.py` on the old code → 14 failed
- 1: `pytest tests/test_rerun_old_verify_job.py` with the handback tests → 286 passed
- 2 red: `pytest tests/test_rerun_old_verify_job.py -k "attempt_number or old_attempt_alone or old_archive"` on the old code → 3 failed
- 2: `pytest` over the verify, dispatch and status tests → 243 passed
- 3: guides/aifactory-handback.md
- O1: `pytest tests/test_rerun_old_verify_job.py -k test_every_entry_refuses` → passed
- O2: `pytest tests/test_rerun_old_verify_job.py -k "attempt_number or old_attempt_alone or old_archive"` → passed
- O3: `pytest tests/test_rerun_old_verify_job.py -k test_an_ended_job_does_not_block_a_rerun` → passed

## Review triage

- agy-plan r1: 2 findings
- agy-plan r1 F1 a ref without create_pending_until must not raise => fixed (178e21c7)
- agy-plan r1 F2 a damaged worker ref blocks reruns, and the limits do not say so => fixed (178e21c7)
- agy-diff r1: 0 findings
