---
status: approved
issue: 1956
spec: spec/2026-12-25-1956-run-end-frees-place.md
tiers:
  1: "heavy - concurrency: releases admission places, must never release a live run"
  2: "light - documentation"
reviewers:
  - agy (plan)  # independent check of what may be released
  - agy (diff)  # a provider other than the implementer
files:
  - intent/2026-12-25-1956-run-end-frees-place.md
  - spec/2026-12-25-1956-run-end-frees-place.md
  - plan/2026-12-25-1956-run-end-frees-place.md
  - apps/web-server/server/services/job_state_store.py
  - apps/web-server/server/services/agent_service.py
  - apps/web-server/server/main.py
  - apps/web-server/tests/test_agent_service_failover.py
  - tests/test_job_state_held_places.py
  - docs/environment-reference.md
  - CHANGELOG.md
dependencies: ["#1951"]
---

# Plan: a run that has ended gives its admission place back (#1956)

A portal run holds a place (a `job_states` row in `running`) until the run
monitor records a status that maps to an ended state. It maps `status.json`,
so `planned`, `planned_empty`, `generated_empty`, `planning` and `pending`
keep the place; Stop and "waiting for plan review" record nothing. Enough such
rows and new tasks wait for good.

Decided by the manager on the owner's pre-approval of 2026-12-23:

- Release on process exit, only for a row with no Job ref set during this
  attempt (such a row belongs to the verify reaper).
- Every release is `stuck`: no verdict is known (#464). This replaces the
  first draft's "exit 0 is `done`". `service_status` is kept.
- Keep the place when the process has not exited, another process runs under
  the task id, or the task waits for a place.
- A start of an ended row drops the last outcome and notes the old Job ref in
  `admission.stale_ref`, hidden from the record. `worker_ref` is not cleared.
- Rows already held: after startup, once no other replica is alive, end every
  active row with no current Job ref and an id `project:spec` (not
  `spec-ingest:`) that this process has not started. Off with
  `INLINE_ORPHAN_RECONCILE_ENABLED=0`.
- AIFactory (`origin/dev` 41dc3718) does not have this fault: its exit handler
  frees the row from the run's outcome. No change there.

Merge #1951 first. It edits `agent_service.py` elsewhere (auto-continue, env)
and `delegation_runner.py`; this change applies on top with no conflict.

## Done when

- **O1.** When a run's process ends, however it ends, or cannot be started,
  its place is free. Limits: see Risks.
- **O2.** A restarted process, a newer run of the task and a Kubernetes Job row
  keep their place.
- **O3.** Rows held before the change are released once after startup, when no
  other replica is alive; other rows are left alone.

## Steps

Line numbers are of dev at a8f91a5e; #1951 shifts those in `agent_service.py`.

1. Release the place (test first: add `tests/test_job_state_held_places.py`,
   17 of 20 fail before the change).
   - `job_state_store.py`: add `_grant(row)` before `DbJobStateStore`: when the
     row is not in `_ACTIVE_STATES`, clear `result_json`, `error`, `ended_at`
     and set `admission["stale_ref"]` to the current `worker_ref`; then set
     `running`, `started_at`, `queue_position`. `try_admit` and `grant_slot`
     use it. `row_to_record` drops `stale_ref` from `admission`.
   - Same file, before `mark_stuck`: `async def end_run(job_id, *, keep=None)
     -> bool`. Under `_locked_row`, return False when the row is missing, not in
     `_ACTIVE_STATES`, `keep(job_id)` is true, or its `worker_ref` is set and
     differs from `stale_ref`. Else set `stuck`, `ended_at`, `error`,
     `result_json`; commit.
   - Same file, before `record_terminal`: `release_run(job_id)`, best-effort
     like `record_terminal` (log, never raise), with a `keep` it passes to
     `end_run`; and `release_dead_runs(keep=
     None) -> list[str]`, which walks `recover_in_flight()` in id order, skips
     ids without `:` or starting `spec-ingest:`, calls `end_run` and returns
     the released ids. Import `Callable`.
   - `agent_service.py`: `asyncio.create_task(_jss.record_terminal(...))`
     becomes `await _jss.record_terminal(...)`.
   - Same file, `_monitor_process`: a `finally` on the outer `try`. When
     `proc.returncode is not None`, await `release_run(task_id, keep=lambda i:
     self._place_kept(i, proc))`.
   - Same file: a set `_starting`, filled in `_await_verify_admission` and
     emptied when `running_tasks[task_id] = proc` is set or the spawn raises.
     `_place_kept(task_id, ended=None)` is true when the id is in `_starting`
     or `running_tasks` holds a process other than `ended`. It is asked under
     the row lock.
   - Same file: the `record_started` call is awaited instead of fired as a
     task, so it cannot land after the run has ended and take the place back.
   - Same file: a set `_admitted_ids`, filled in `_await_verify_admission`, and
     `ran_here(task_id)` (in that set or in `running_tasks`).
   - Same file, `start_task_execution`: move `pty.openpty()` next to the spawn
     and wrap both. On `Exception`, drop the id from `_starting`, await
     `release_run(task_id, keep=self._place_kept)`; re-raise.
   - `main.py`: `_release_dead_places(retry_seconds)` waits while
     `_other_replica_alive()` (one warning), then calls
     `release_dead_runs(keep=get_agent_service().ran_here)` and logs the ids;
     errors are logged. `lifespan` starts it as `app.state.dead_places_task`
     before the worktree GC block, when `INLINE_ORPHAN_RECONCILE_ENABLED`,
     every `INSTANCE_HEARTBEAT_SECONDS`; shutdown cancels it first.
   - `apps/web-server/tests/test_agent_service_failover.py`: `DummyProcess`
     also sets `self.returncode`, as a real process has.
   - Check: the tests below.
2. `CHANGELOG.md`: one bullet under `## Unreleased` / `### Fixed`.
   `docs/environment-reference.md` line 521: the
   `APP_INLINE_ORPHAN_RECONCILE_ENABLED` row also says it frees places held by
   the previous server's runs. No API or OpenAPI change.

Traps: run tests with a temp `HOME`. `agent_service.py` and
`job_state_store.py` already have ruff findings (UP041, UP017); leave them.

## Tests

- `pytest tests/test_job_state_held_places.py` (20):
  - O1: the five statuses, Stop, plan review, a failing spawn, an old Job ref
    on a re-run (with the old outcome cleared).
  - O2: a newer run, a process not yet exited, a task waiting for a place, a
    Job dispatched by this attempt, own runs at startup, an old monitor ending
    while the new run is inside its spawn or registers during the release, the
    start record written before the start returns.
  - O3: the release itself; a peer that goes away; server start with the
    setting on and off.
- `pytest tests/test_job_state_store.py tests/test_verify_dispatch.py
  tests/test_delegation_v1_gaps.py tests/test_verify_pipeline.py
  tests/test_dispatch_off_loop.py tests/test_process_hardening.py
  apps/web-server/tests/`.

## Risks

The owner is asked to accept these, the second one in particular.

- A held row that already carries a Job ref when the change arrives looks like
  a live Job row and keeps its place. The verify reaper may end it; with
  `kubejob` off nothing does, and someone must end the row by hand.
- Outside a container, a `run.py` that outlives its server loses its place
  after the next start, though it still runs. This goes against "doubt keeps
  the place"; nothing on the row shows the process.
- With two or more replicas the startup release never runs: one of them always
  has a live peer.
- If starting a run fails after the process exists but before its monitor does,
  the place is held until the server restarts.
- Replicas that share a database but not the workspace volume cannot see each
  other. The chart does not set that up.
- A start that arrives while a release is committing (after `keep` was asked):
  on Postgres its admission waits for the row lock and is counted normally; on
  SQLite it may see the old `running` row, and `record_started` sets it running
  again, so one extra task can be admitted in between.
- A start cancelled while waiting or spawning leaves its `_starting` mark, so
  the place stays until a later start of the task or a restart.
- Two starts of one task at the same moment share one mark; a failing one
  removes it. Dev does not guard against the double start either.
- Unchanged here: in `kubejob` mode the reaper probes the old Job of a re-run
  task and can end the row while the portal run lives.

After merge: look for the `#1956 startup reconcile` log line. A single
"another replica looks alive" line with no release after it means a peer is
still beating.

## Rollback

Revert the commit. No schema or data format change; released rows are ended
rows like any other. `APP_INLINE_ORPHAN_RECONCILE_ENABLED=0` turns off only
the startup release.

## Deviations

- Step 1: a start that has to wait for a free place crashed on dev and in 0.14.17, because the waiting code logged through a name that does not exist. `agent_service.py` now has a module logger; test: `test_a_start_that_waits_for_a_place_gets_one`.

## Evidence

- 1 red: `pytest tests/test_job_state_held_places.py` with this branch's test file on dev's code → 18 failed, 3 passed
- 1: `pytest tests/test_job_state_held_places.py` → 24 passed
- 1: `pytest` on the 6-worker set of tests that name agent_service, job_state, admission, agent_kubejob or server.main → 1059 passed, 26 skipped, before the diff review; the 847 closest tests again after it
- 1: `pytest apps/web-server/tests` → 625 passed, 1 xfailed
- 1: `python scripts/ratchet_lint.py`, banned constructs and security lint → no regression
- 2: CHANGELOG.md
- O1: `pytest tests/test_job_state_held_places.py` → 24 passed (ended, stopped, review pause and failed spawn cases)
- O2: `pytest tests/test_job_state_held_places.py` → 24 passed (live run, newer run and Kubernetes Job cases)
- O3: `pytest tests/test_job_state_held_places.py` → 24 passed (startup release cases)

Not run: the PostgreSQL tests, which CI runs.

## Review triage

Three reviews of the first draft. All findings held on reading the code and are
folded in: the startup release skipped on a rolling update, the old Job ref,
the failing spawn, stale result and error, `done` without a verdict, untested
guards and wiring, and missing risks. Not taken as proposed: clearing
`worker_ref` (restore compares it) and filtering by `started_at` (not renewed).

A second check found that a run inside its spawn, or one registering during the
release, could lose its place, and that a late `record_started` could take one
back. All three were reproduced as failing tests and fixed. Also taken: the
CHANGELOG and guide now name the Kubernetes Job exception; the lazy imports
say why.

- agy-plan r1: 2 findings
- agy-plan r1 F1 the refusal paths of end_run do not say that they release the row lock => fixed (apps/web-server/server/services/job_state_store.py commits before it returns False)
- agy-plan r1 F2 a start that is cancelled while it waits keeps its place until a later start or a restart => rejected: the plan's risks already say so; it is not made worse here
- agy-diff r1: 2 findings
- agy-diff r1 F1 a stored admission value that is not an object breaks the record => fixed (apps/web-server/server/services/job_state_store.py)
- agy-diff r1 F2 a failed spawn leaves two terminal handles open => fixed (apps/web-server/server/services/agent_service.py)
