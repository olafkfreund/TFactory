---
status: approved
issue: 1785
intent: intent/2026-12-12-1785-stop-during-ingest.md
---

# Spec: a test stage can be stopped during ingest planning and started again

## Design

### D1. Find and cancel the planner of one spec (`apps/backend/agents/planner.py`)

- `schedule_planner` names the task it creates: `planner:<spec_dir>`, where `<spec_dir>` is `str(spec_dir)`. The task already sits in `_BG_PLANNER_TASKS`; the name is the only new state.
- New `async def stop_planner(spec_dir: Path) -> bool`:
  1. Find the task in `_BG_PLANNER_TASKS` with that name that is not done. None: return `False`.
  2. `task.cancel()`, then wait for it to finish (`await asyncio.gather(task, return_exceptions=True)`), so the planner has unwound before anything else is written.
  3. If `task.cancelled()` is false (the planner finished before the cancel landed), return `False` and write nothing: the pipeline has moved on and the status is the planner's own.
  4. Otherwise write one status patch through `_write_status_patch`: `status="planner_failed"`, `phase="stopped"`, `planner_error="stopped by request"`, `stopped_at=<now_iso()>`. Return `True`.
- `planner_failed` is an existing terminal status, so `write_status_patch` sends the CFactory completion event as for any failed planner, and no later stage starts: the cancelled `run_planner` never reaches `_advance_to_gen_functional`. `stopped_at` is the marker that tells a stopped attempt from a failed one.
- `run_planner` has no `except BaseException`, no `except CancelledError` and no `finally` that writes a status, so the cancellation unwinds without a competing status write (checked on `origin/dev` at `9e115658`).

### D2. The stop route (`apps/web-server/server/routes/execution.py`, `stop_task`)

- A task that runs as a child process (`agent_service.is_running`) is stopped as today. Nothing in that path changes.
- Otherwise the route resolves the task to `(project_id, spec_id)` the way `TaskAccessChecker` does: `project_id:spec_id` is split; a bare spec id goes through `resolve_task_project(task_id, await visible_project_ids(principal, db))`. The route gains `request: Request` and `db: AsyncSession = Depends(get_db)` for that. `resolve_task_project` already answers 404 for an unknown task and 409 for a spec id that exists in several visible projects.
- The spec directory is `<workspace root>/workspaces/<project_id>/specs/<spec_id>`, with both ids through `safe_component` and the workspace root read as `resolve_task_project` reads it (`TFACTORY_WORKSPACE_ROOT`, else `~/.tfactory`).
- `await stop_planner(spec_dir)`:
  - `True`: answer 200 `{"success": true, "task_id": <task_id>, "message": "Planner stopped"}`. No `emit_task_status`: the status patch already emits the stage event.
  - `False`: today's `404 Task is not running`.
- The access check is unchanged (`require_task_access("member")`).

### D3. Re-ingest of a stopped spec (`apps/backend/agents/tools_pkg/tools/task_control.py`, `create_spec_ingest_workspace`)

- At the existing check (line 811): when `spec_dir` exists, read its `status.json`. Without a `stopped_at` value, raise `FileExistsError` as today. With one, remember that the old attempt is to be replaced and go on.
- The old directory is removed (`shutil.rmtree(spec_dir)`) immediately before `spec_dir.mkdir(...)` (line 882), after the spec has parsed and the contract checks have passed. A re-ingest with an unusable spec therefore fails with 400 and leaves the stopped workspace as it was.
- Nothing else is needed for the checkout: `_add_spec_worktree` already runs `git worktree prune`, clears a stale worktree at the path and force-fetches the per-spec ref (`refs/tfactory/specs/<spec_id>`) on every ingest.
- The new attempt writes a fresh `status.json` without `stopped_at`, so it is an ordinary workspace from then on.
- This is the only change in `task_control.py`. TFactory#1788 and #1789 edit other functions in that file; a merge conflict is possible only in the import block if `shutil` or `read_status` is not imported there yet.

## Alternatives rejected

- **A typed "not yet stoppable" answer instead of a real stop.** The issue allows it, but the relay would have to retry until the planner ends, and the planner's work is thrown away either way. Cancelling is a few lines.
- **A new `stopped` workspace status.** It would have to be added to the terminal set, the GC set, lane progress, the cockpit and CFactory's status mapping. `planner_failed` plus `stopped_at` needs none of that.
- **Marking the stop with `failure_kind`.** That field already carries test-failure classes (`environment`, `import`, `assertion`) that the confidence and verdict code reads.
- **Keeping the stopped attempt under another name** (`<spec_id>.stopped-<time>`). Every listing that walks `workspaces/<project>/specs/*` would show it as a task. A stopped planner run holds a spec copy and at most a partial plan.
- **Allowing re-ingest over any terminal workspace.** It would replace finished verdicts and reports. Only a stopped attempt is replaced.
- **Stopping the later stages too** (generating, evaluating). Each has its own task set or cluster job and its own half-written outputs. Not what the issue reports; a follow-up if wanted.
- **A typed 409 for a stop during those later stages.** It changes an answer CFactory already handles (404 from TFactory keeps the card `stopping`), for stages this task does not stop.

## Risks

- **Cancelling inside the agent session.** The cancellation is delivered at the planner's current `await`, usually inside the Claude Agent SDK session. The route waits for the task to finish, so a session that is slow to close makes the stop answer slow. CFactory's relay treats a timeout as "unconfirmed" and keeps the card `stopping`; a retry then finds no planner and gets 404.
- **A stop that races the planner's end.** Covered by D1 step 3: no status is written unless the task really was cancelled. The answer is then 404, as for any stage this task does not stop.
- **Deleting a workspace.** `rmtree` runs only when the existing `status.json` carries `stopped_at`, which only `stop_planner` writes, and only after the new spec has validated. O4's test pins that an unstopped workspace survives.
- **One replica.** With more than one web-server replica a stop can reach a process that does not own the planner and answer 404. `replicaCount` is pinned to 1 today.
- **A second stop.** The first one removes the task; the second answers 404. CFactory already refuses a retry within 15 s and reads 404 from TFactory as "not running".

## Verification

- O1: route-level test: schedule a planner that never returns for a spec in a temp workspace, call `stop_task` for it, and assert the 200 body and that the planner task is cancelled. This is the red test: on `origin/dev` it fails with `HTTPException` 404.
- O2: same test: `status.json` has `status == "planner_failed"`, `phase == "stopped"` and a `stopped_at` value, and `schedule_gen_functional` was not called.
- O3: unit test on `create_spec_ingest_workspace`: ingest, write `stopped_at` into the workspace's `status.json`, ingest the same spec id again; the call returns, the new `status.json` has no `stopped_at`, and a marker file dropped in the old workspace is gone.
- O4: the existing `test_existing_spec_dir_raises` stays green, extended to assert that a marker file in the first workspace is still there after the refused second ingest; plus a case where the second spec text is unusable for a stopped workspace: `ValueError`, and the stopped workspace is still there.
- O5: route-level test: `stop_task` for a spec with a workspace and no planner task raises `HTTPException` 404; and a unit test that `stop_planner` returns `False` and writes nothing when the planner task finishes before the cancel.
