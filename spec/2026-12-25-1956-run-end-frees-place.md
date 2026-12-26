---
status: approved
issue: 1956
intent: intent/2026-12-25-1956-run-end-frees-place.md
---

# Spec: a run that has ended gives its admission place back (#1956)

Decided by the manager on the owner's pre-approval of 2026-12-23.

## Design

1. `DbJobStateStore.end_run(job_id, keep=None)`: only for a row that is
   `queued` or `running` and has no Job ref set during this attempt. It marks
   it `stuck` (no verdict is known, the store's rule of #464) with `ended_at`,
   `error` and `result`. `service_status` is kept, so the row still says
   `planned`.
2. A start of an ended row is a new attempt. `try_admit` and `grant_slot` clear
   `result`, `error` and `ended_at`, and note the old `worker_ref` in
   `admission.stale_ref`. A ref equal to it is history; a different one is a
   Job of this attempt. `row_to_record` hides the key, because the hub schema
   closes `admission`. `worker_ref` itself is left alone, so dispatch, reaper
   and restore read what they read today.
3. `_monitor_process` calls `end_run` in a `finally`, when the process has
   exited. It keeps the row when another process runs under the task id or a
   new start is waiting or spawning (`_starting`), asked under the row lock.
   This covers normal end, kill, Stop, plan review and a monitor
   error.
4. `start_task_execution` calls it too when the spawn itself raises, under the
   same conditions (its own mark removed first), and raises again.
5. The existing `record_terminal` call is awaited instead of fired as a task.
   A late write would map `planned` back to `running`.
   `record_started` is awaited for the same reason.
6. At startup a background task waits until no other replica is alive (it looks
   every heartbeat interval), then calls `release_dead_runs()` once. A rolling
   update starts the new pod while the old one still beats, so a single look at
   boot would skip the release. It ends every active row without a current Job
   ref whose id is `project:spec` (not `spec-ingest:`), except ids this process
   has asked a place for or runs. `APP_INLINE_ORPHAN_RECONCILE_ENABLED=0` turns
   it off.

A held row is recognised by those facts alone: active, no current Kubernetes
Job, a web run id, not started by this process, and no other server alive.

## Other readers of these states

- `try_admit` / `running_count` / `promote_next` / `admission_status`: they see
  fewer held rows. No change.
- Verify reconcile, reaper and workspace restore: act on rows with a
  `worker_ref`. This change never writes or clears `worker_ref`.
- Delete (#1942): uses `is_running`, `is_queued` and `status.json`. Unchanged.
- Rerun guard: uses `worker_ref.json` and the cluster. Unchanged.
- Stop: `stop_task` is unchanged; the monitor's `finally` releases.

## Alternatives rejected

- Add `planned` and friends to the status taxonomy: the sets mirror the hub,
  and Stop, plan review and `pending` would still hold the place.
- A periodic reaper over `running` rows: a start in flight is not yet in
  `running_tasks`, so it could release a live run.
- Clear `worker_ref` when an ended row starts again: dispatch and restore
  compare it with the spec folder's `worker_ref.json`.
- Tell own runs from old ones by `admission.started_at`: a start on a row that
  is already `running` does not renew it.
- An owner column and heartbeat per row: a migration for one restart case.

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

## Verification

`tests/test_job_state_held_places.py`, 20 tests: 17 fail on dev, all pass with
the change. The three that pass on dev are "keeps its place" cases.
