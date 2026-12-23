---
status: draft
issue: 1850
spec: spec/2026-12-23-1850-verify-job-name-clash.md
tiers:
  1: "heavy — concurrency: two attempts must not share a Job or an archive"
  2: "heavy — concurrency: an old Job must not write a new attempt's result"
  3: "heavy — deployment: decides whether a Job counts as created"
  4: "heavy — concurrency: moves the fallback into a child process"
reviewers:
  - codex  # first plan review
  - codex  # second plan review, after the spec changed
  - codex  # diff review; Claude implements
files:
  - intent/2026-12-23-1850-verify-job-name-clash.md
  - spec/2026-12-23-1850-verify-job-name-clash.md
  - plan/2026-12-23-1850-verify-job-name-clash.md
  - apps/backend/agents/verify_dispatch.py
  - apps/backend/agents/verify_workspace.py
  - apps/backend/agents/verify_pipeline.py
  - apps/backend/agents/evaluator.py
  - apps/backend/agents/liveness_sweep.py
  - apps/web-server/server/services/job_state_store.py
  - tests/**
  - apps/web-server/tests/**
dependencies: []
---

# Plan: a quick rerun must not restart TFactory (#1850)

A finished verify Job stays for five minutes, and its name depends only on the
task. A rerun in that time cannot create its Job, verifies inside the TFactory
container on the event loop, and the health check restarts the container.

Approved decisions:

- Each attempt has its own Job name and its own workspace archive, from the job id
  and the `dispatch_id`.
- Only the current attempt records a result. A rerun is never refused because of
  an old Job.
- A 409 on create counts as created. Other creation errors keep the fallback.
- The fallback runs `python -m agents.verify_pipeline` as a child process.
- Hub-shared files (`tools/runners/job_dispatch.py`, `artifact_store.py`), labels
  and the job id annotation do not change. Old names, archive keys and results
  without a `dispatch_id` keep working.
- Not in this task: the lost first verdict (#1852), stopping an in-container
  verification from the portal, the liveness limit.

Found while planning:

- The object store has no expiry rule for `role=workspace`; it has rules only for
  logs and evidence. Today each task keeps one archive for ever. With this change
  each attempt does. A rule belongs in factory-gitops and would also delete old
  archives, so it is a separate issue for the owner to decide.
- The startup recovery covers only `planning` and `generating`. A task that was
  verified inside the container when it restarted stays `evaluating`. Step 4
  closes that gap.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 A rerun started right after a finished run gets its own verify Job and ends with its own verdict. | new tests for steps 1 and 2; after the release one new task and a rerun within five minutes | post-merge |
| O2 A verify Job name that is already taken never leads to a verification inside the TFactory container. | new tests for step 3 | pre-merge |
| O3 While a verification runs inside the TFactory container, the health check still answers in time. | new tests for step 4 | pre-merge |

## Steps

1. Own name and archive. `verify_dispatch.py:550,749,1029`: the name comes from
   the job id and the `dispatch_id`; create the id before the pack at line 1009.
   `verify_workspace.py:101,203,299`: `_workspace_ref` takes the `dispatch_id` as
   the sub-path that `ArtifactRef` already supports; the Job reads it from
   `TFACTORY_DISPATCH_ID`. `verify_workspace.py:470`: the restore uses the
   `workspace_uri` stored in the ref → verify by tests: two attempts have
   different names and archives, and the second is created while the first Job
   exists; two dispatches that pack at the same time leave the winner's archive
   intact and create one Job; an old-style ref is probed and restored as stored
   Deps: none
   Traps: a Job and its archive must agree on the key when pushing back; names stay within 63 characters; the loser of the ownership check must create no Job
   Skills: none
2. Fenced result. `job_state_store.py`: `update_status` and `record_terminal` take
   an optional `dispatch_id`; when the row's `worker_ref` holds another one,
   nothing is written, under the same row lock. `verify_pipeline.py:122`: pass
   `TFACTORY_DISPATCH_ID`, and skip the evidence upload when the row belongs to
   another attempt → verify by tests: a late result of an old attempt changes
   neither the row nor the queue; the current one is recorded; a result or a row
   without a `dispatch_id` behaves as today
   Deps: 1
   Traps: `record_terminal` also promotes the next queued job, which must not happen for a refused write; `agent_service.py:2452` calls it without an attempt and must not change
   Skills: none
3. A taken name. `verify_dispatch.py:1112`, before the general `except`: an
   exception with `status == 409` is logged and counts as dispatched → verify by
   tests: 409 returns a `VerifyDispatch` and keeps the ref; through
   `_dispatch_verify_as_job_if_enabled` no fallback is started; a 500 still falls
   back
   Deps: 1
   Traps: without step 1 a 409 can be the old Job, so all steps ship in one PR
   Skills: none
4. Fallback as a child process. `evaluator.py:4844`: `_run_in_pod` starts
   `sys.executable -m agents.verify_pipeline --spec ... --project ... --mode ...`
   without a job id, waits without blocking, and marks the task `evaluator_failed`
   and notifies when the child ends without a final status. A cancelled task ends
   the child's process group. While the child runs, `status.json` holds
   `inline_verify_owner` with this server's instance id. `liveness_sweep.py:386`:
   a task with that mark is recovered by the same owner rules as `planning`
   → verify by tests: with a slow fake child a ticker on the server's loop keeps
   running; a child that crashes gives `evaluator_failed` and one notification; a
   successful child gives no second notification; after a restart the task is
   failed, while a live owner's task is left alone; a real child process on a
   small task reaches a final status
   Deps: none
   Traps: the child clears `owner_instance` in its status writes, so the mark needs its own field and must survive them; the server's `TFACTORY_AUTO_*` values must not change; the completion event is sent by the triager in the child, so the parent notifies only on failure; `tests/test_terminal_completion_wiring.py:101` and `tests/test_evaluator.py:632` patch `run_evaluator` in-process and must move to the new seam
   Skills: none

## Post-merge

1. With the next TFactory release (needs its own approval): one new small task and
   one rerun within five minutes, about $0.25 (approved by the owner on
   2026-12-23). Check: a second Job with another name, a new verdict, no container
   restart, and a second completion in CFactory. This also closes #1823.

## Tests

- The new tests, which must fail on the old code, and the existing tests of the
  changed modules.
- The full suites with a temporary HOME; `scripts/ratchet_lint.py`.

## Rollback

Revert the commit. There is no migration. The old version still follows a new
Job, because it uses the stored name. It looks for the archive under the old key,
so a verification that is running during a rollback ends as failed and must be
rerun.

## Deviations

None yet.

## Evidence

## Review triage

- codex r1: 6 findings
- codex r1 F1 [blocker] two dispatches can overwrite the same archive => fixed (spec/2026-12-23-1850-verify-job-name-clash.md)
- codex r1 F2 [blocker] refusing a rerun can fail the live Job => fixed (spec/2026-12-23-1850-verify-job-name-clash.md)
- codex r1 F3 the triager could read an unfinished verdict => fixed (spec/2026-12-23-1850-verify-job-name-clash.md)
- codex r1 F4 regeneration and red-proof still run tests on the event loop => fixed (spec/2026-12-23-1850-verify-job-name-clash.md)
- codex r1 F5 the stop test bypasses the portal's stop => rejected: the portal cannot stop an in-container verification today, and the revised spec leaves that out
- codex r1 F6 a 404 for a Job without a stored namespace is ambiguous => fixed (spec/2026-12-23-1850-verify-job-name-clash.md)
