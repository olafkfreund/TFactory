---
status: approved
issue: 1785
intent: intent/2026-12-12-1785-stop-during-ingest.md
---

# Spec: a test stage can be stopped during ingest planning and started again

Revised after plan review r1 (findings F1 to F6): the stop has a time limit, a stopped attempt is recognised by its status and not by a leftover marker, and the old workspace is moved aside atomically before it is deleted.

## Design

### D1. Find and cancel the planner of one spec (`apps/backend/agents/planner.py`)

- `schedule_planner` names the task it creates: `planner:<spec_dir>`, where `<spec_dir>` is `str(spec_dir)`. The task already sits in `_BG_PLANNER_TASKS`; the name is the only new state.
- New `async def stop_planner(spec_dir: Path) -> str | None`, answering `"stopped"`, `"stopping"` or `None`:
  1. Find the task in `_BG_PLANNER_TASKS` with that name that is not done. None: return `None`.
  2. `task.cancel()`, then `await asyncio.wait({task}, timeout=_STOP_TIMEOUT_S)` (module constant, 30 seconds). The agent session's cleanup can hang, so the wait is bounded.
  3. If the task is done and `task.cancelled()` is false (the planner finished, or swallowed the cancel and returned), return `None` and write nothing: the status is the planner's own.
  4. Otherwise write one status patch through `_write_status_patch`: `status="planner_failed"`, `phase="stopped"`, `planner_error="stopped by request"`, `stopped_at=<now_iso()>`, and `stop_state`: `None` when the task is done, `"cancel_pending"` when the wait timed out.
  5. Done: return `"stopped"`. Timed out: remember the task as a planner whose stop was accepted, add a done-callback to it that clears `stop_state` once the task ends, only if the status is still `planner_failed` with `phase == "stopped"`; return `"stopping"`.
- The field is called `stop_state`, not `condition`: `condition` is already a keyword of `write_status_patch` (the guard callable).
- `planner_failed` is an existing terminal status, so `write_status_patch` sends the CFactory completion event as for any failed planner, and no later stage starts: the cancelled `run_planner` never reaches `_advance_to_gen_functional`.
- An accepted stop stands (O2). From the 202 on, the remembered planner task records nothing and starts nothing: its status writes and its scheduling of the next stage (generate, or verify on a replan) are dropped. A plan it finishes later is discarded: the status stays stopped, and once the task has ended a re-ingest or a rerun is allowed as after any stop. Nothing is deleted for it; a rerun of a stopped attempt moves `test_plan.json` to `test_plan.stopped.json` before it schedules the planner (D4), so a new session that writes no plan cannot pass on the discarded one. Step 3 is unchanged: a planner that finishes with a plan inside the time limit was never accepted as stopped (the stop answers 404).
- `run_planner` has no `except BaseException`, no `except CancelledError` and no `finally` that writes a status, so the cancellation unwinds without a competing status write (checked on `origin/dev` at `9e115658`).

### D2. The stop route (`apps/web-server/server/routes/execution.py`, `stop_task`)

- A task that runs as a child process (`agent_service.is_running`) is stopped as today. Nothing in that path changes.
- Otherwise the route resolves the task to `(project_id, spec_id)` the way `TaskAccessChecker` does: `project_id:spec_id` is split; a bare spec id goes through `resolve_task_project(task_id, await visible_project_ids(principal, db))`. The route gains `request: Request` and `db: AsyncSession = Depends(get_db)` for that. Splitting by hand is safe because `require_task_access("member")` has already authorised that project for this caller; a one-line comment says so.
- The spec directory is `<workspace root>/workspaces/<project_id>/specs/<spec_id>`, with both ids through `safe_component` and the workspace root read as `resolve_task_project` reads it (`TFACTORY_WORKSPACE_ROOT`, else `~/.tfactory`).
- `await stop_planner(spec_dir)`:
  - `"stopped"`: answer 200 `{"success": true, "task_id": <task_id>, "message": "Planner stopped"}`.
  - `"stopping"`: answer 202 `{"success": true, "task_id": <task_id>, "status": "stopping"}`.
  - `None`: today's `404 Task is not running`.
- No `emit_task_status`: the cockpit's pipeline view polls the task list (`TFactoryPipelineView`, `setInterval` on `listTasks`), so it shows the stopped status on its next poll. The `task:status` socket event belongs to the child-process task board.
- The access check is unchanged (`require_task_access("member")`).

### D3. Re-ingest of a stopped spec (`apps/backend/agents/tools_pkg/tools/task_control.py`, `create_spec_ingest_workspace`)

- At the existing check (line 811): when `spec_dir` exists, read its `status.json`. The attempt is replaceable only when `status == "planner_failed"`, `phase == "stopped"` and `stop_state` is empty. Anything else raises `FileExistsError` as today. `stopped_at` alone decides nothing: status writes merge keys, so it can outlive a rerun.
- Immediately before `spec_dir.mkdir(...)` (line 882), after the spec has parsed and the contract checks have passed, a replaceable attempt is moved aside with one `os.rename` to `<workspace root>/workspaces/<project_id>/.replaced/<spec_id>-<uuid>`, and that directory is then deleted (`shutil.rmtree(..., ignore_errors=True)`). The rename is atomic: of two concurrent re-ingests one wins; the other's rename fails and it raises `FileExistsError` (409). A re-ingest with an unusable spec fails with 400 and leaves the stopped workspace as it was.
- `.replaced` sits beside `specs`, not inside it: every listing and the liveness sweep walk `workspaces/<project>/specs/*`, so a directory that is being deleted never shows up as a task.
- The checkout relies on `_add_spec_worktree`: it runs `git worktree prune` (which drops the registry entry of the moved worktree), clears a stale worktree at the path and force-fetches the per-spec ref on every ingest. TFactory#1788 and #1792 rewrite that function; both keep the prune.
- The new attempt writes a fresh `status.json`, so it is an ordinary workspace from then on.
- This is the only function changed in `task_control.py`. TFactory#1788 and #1789 edit other functions in that file.

### D4. A rerun clears the stop marks (`apps/backend/agents/handback/rerun.py`, `rerun_pipeline`)

- `rerun_pipeline` pops `stopped_at` and `stop_state` next to `dismissed` and `dismissed_at`, so a rerun attempt carries no trace of an earlier stop.
- When the attempt it replaces is stopped (`phase == "stopped"`), `rerun_pipeline` first renames `test_plan.json` to `test_plan.stopped.json`.

## Alternatives rejected

- **A typed "not yet stoppable" answer instead of a real stop.** The issue allows it, but the relay would have to retry until the planner ends, and the planner's work is thrown away either way.
- **A new `stopped` workspace status.** It would have to be added to the terminal set, the GC set, lane progress, the cockpit and CFactory's status mapping. `planner_failed` plus `phase: stopped` needs none of that.
- **`stopped_at` as the replace condition** (the first draft). It is never cleared by later status writes, so a re-ingest after a rerun would delete a live or finished workspace (review F1).
- **Waiting for the cancelled planner without a limit** (the first draft). The SDK client's exit can hang, and the stop request with it (review F2).
- **Deleting the old workspace in place.** Two concurrent re-ingests could both pass the check and one would delete the other's new workspace (review F3).
- **Moving the old workspace to a sibling inside `specs/`.** Listings would show it as a task while it is being deleted.
- **Marking the stop with `failure_kind`.** That field carries test-failure classes that the confidence and verdict code reads.
- **Allowing re-ingest over any terminal workspace.** It would replace finished verdicts and reports.
- **Stopping the later stages too** (generating, evaluating). Each has its own task set or cluster job. A follow-up if wanted.

## Risks

- **A planner that ignores the cancel.** After the time limit the stop answers 202 and the status says `stop_state: cancel_pending`; a re-ingest is refused (409) until the planner has ended. If it never ends, the spec stays unreplaceable until the web-server restarts. A second stop cancels again.
- **A stop that races the planner's end.** Covered by D1 step 3: no status is written unless the task was cancelled or is still running.
- **Deleting a workspace.** Only an attempt whose current status is the stopped one is moved aside, only after the new spec has validated, and by one atomic rename.
- **A 202 answer.** CFactory's relay has not been checked against 202; any 2xx is expected to count as accepted. If not, the card stays `stopping` and a retry gets 200 or 404.
- **One replica.** With more than one web-server replica a stop can reach a process that does not own the planner and answer 404. `replicaCount` is pinned to 1 today.

## Verification

- O1: route-level test with the real `run_planner` and only `_run_session_with_retry` replaced by a sleep: schedule the planner, call `stop_task`, assert the 200 body and that the task is cancelled. This is the red test: on `origin/dev` it fails with `HTTPException` 404.
- O2: same test: `status.json` has `status == "planner_failed"`, `phase == "stopped"` and `stopped_at`, and `schedule_gen_functional` was not called.
- O2 (accepted stop): a session stand-in that outlives the limit and then returns a valid plan: the status stays the stopped one, neither later stage is scheduled, a re-ingest is accepted, and a rerun leaves no `test_plan.json` for the new planner to pass on.
- O1 (time limit): a session stand-in that ignores the first cancel, with the limit set low: the route answers 202 with `status: stopping`, the status carries `stop_state: cancel_pending`, and after a second cancel ends the task `stop_state` is cleared.
- O3: unit test on `create_spec_ingest_workspace`: a workspace in the stopped status is replaced, its marker file is gone, `.replaced` is empty and nothing but the spec is under `specs/`. A git-backed case with a `source_branch`: after the replace `git worktree list` holds exactly one entry for the spec's worktree path.
- O4: the existing `test_existing_spec_dir_raises` stays green and asserts the first workspace survives; a stopped workspace whose status moved on to `planning` (keeping `stopped_at`) is refused; one with `stop_state: cancel_pending` is refused; an unusable re-ingest of a stopped workspace raises `ValueError` and leaves it in place; a failed rename raises `FileExistsError`; `rerun_pipeline` removes `stopped_at` and `stop_state`.
- O5: `stop_task` for a spec with no planner task raises `HTTPException` 404; `stop_planner` returns `None` and writes nothing when the planner finished first, and when it catches the cancel and returns.
