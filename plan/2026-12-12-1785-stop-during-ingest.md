---
status: draft
issue: 1785
spec: spec/2026-12-12-1785-stop-during-ingest.md
tiers:
  1: "heavy — concurrency: cancels a running asyncio task and writes its terminal status; the stop route's answer changes"
  2: "standard — local new logic in one function that deletes a stopped workspace, with regression tests"
reviewers:
  - claude (plan) # step 1 is heavy, so the plan gets one review (the manager's)
  - claude (diff) # a fresh Opus agent reviews the diff against this plan, not the manager's own session
files:
  - apps/backend/agents/planner.py
  - apps/web-server/server/routes/execution.py
  - apps/backend/agents/tools_pkg/tools/task_control.py # create_spec_ingest_workspace only; TFactory#1788 and #1789 edit other functions in this file
  - tests/test_stop_during_ingest.py
  - tests/test_spec_ingest_workspace.py
  - plan/2026-12-12-1785-stop-during-ingest.md
dependencies: []
---

# Plan: a test stage can be stopped during ingest planning and started again

TFactory, branch `fix/1785-stop-during-ingest` off `dev`. The PR says `Closes #1785`. No step is handed off: the two steps stay with the team lead.

**Shared file.** Step 2 changes `apps/backend/agents/tools_pkg/tools/task_control.py`, which TFactory#1788 and #1789 are editing in other functions. This plan touches `create_spec_ingest_workspace` only (the check at line 811 and one statement before line 882) and adds no top-level import there.

## Decisions carried from the spec

- **D1 Cancel one spec's planner** (`apps/backend/agents/planner.py`).
  - `schedule_planner` names the task it creates `planner:<spec_dir>` (`task.set_name(f"planner:{spec_dir}")`). The task set `_BG_PLANNER_TASKS` is unchanged.
  - New `async def stop_planner(spec_dir: Path) -> bool`:
    1. Find the task in `_BG_PLANNER_TASKS` whose name is `planner:<spec_dir>` and that is not done. None: return `False`.
    2. `task.cancel()`, then `await asyncio.gather(task, return_exceptions=True)`.
    3. If `task.cancelled()` is false, return `False` and write nothing.
    4. Otherwise `_write_status_patch(spec_dir, status="planner_failed", phase="stopped", planner_error="stopped by request", stopped_at=now_iso())` and return `True`.
  - `planner_failed` is an existing terminal status: the completion event goes to CFactory as for any failed planner, and no later stage starts. `stopped_at` marks a stopped attempt. No new status value.
- **D2 The stop route** (`apps/web-server/server/routes/execution.py`, `stop_task`, line 697).
  - A task running as a child process (`agent_service.is_running`) is stopped exactly as today.
  - Otherwise resolve `(project_id, spec_id)`: `project_id:spec_id` is split on the first `:`; a bare id goes through `resolve_task_project(task_id, await visible_project_ids(getattr(request.state, "user", None), db))`. The route gains `request: Request` and `db: AsyncSession = Depends(get_db)`.
  - `spec_dir = <workspace root> / "workspaces" / safe_component(project_id) / "specs" / safe_component(spec_id)`, with the workspace root as `resolve_task_project` reads it: `Path(os.environ.get("TFACTORY_WORKSPACE_ROOT") or Path.home() / ".tfactory").expanduser()`.
  - `await stop_planner(spec_dir)` true: answer 200 `{"success": True, "task_id": task_id, "message": "Planner stopped"}`, with no `emit_task_status`. False: today's `404 Task is not running`.
  - The access dependency (`require_task_access("member")`) is unchanged.
- **D3 Re-ingest of a stopped spec** (`create_spec_ingest_workspace`).
  - At line 811: when `spec_dir` exists, read its status with `read_status(spec_dir)` (imported inside the function from `agents.workspace_status`). No `stopped_at` value: `raise FileExistsError` as today. With one: set a local `replace_stopped = True` and go on.
  - Immediately before `spec_dir.mkdir(parents=True, exist_ok=True)` (line 882): `if replace_stopped: shutil.rmtree(spec_dir)`. The spec has parsed and the contract checks have passed by then, so an unusable re-ingest leaves the stopped workspace in place.
  - `_add_spec_worktree` already prunes the worktree registry, clears a stale worktree at the path and force-fetches the per-spec ref, so the checkout needs nothing else.
- **Not in this task:** stopping the generating, evaluating or triaging stages (they still answer 404); a new status value; a typed 409; more than one web-server replica; any CFactory change.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 A stop sent while an ingested spec's planner is running cancels the planner and answers 200 | tests/test_stop_during_ingest.py: stop_task on a spec with a never-ending planner returns the 200 body and the planner task is cancelled (red on origin/dev: 404) | pre-merge |
| O2 After that stop the spec's status is terminal and says it was stopped, and no later stage starts | same test: status.json has planner_failed, phase stopped and stopped_at, and schedule_gen_functional was not called | pre-merge |
| O3 Ingesting a spec whose earlier attempt was stopped starts a new attempt, not 409 | tests/test_spec_ingest_workspace.py: second ingest over a workspace with stopped_at returns, the new status has no stopped_at, and the old workspace's marker file is gone | pre-merge |
| O4 Ingesting a spec whose workspace exists and was not stopped still answers 409 and leaves it untouched | extended test_existing_spec_dir_raises (marker file survives) and a test that an unusable re-ingest of a stopped workspace raises ValueError and leaves it in place | pre-merge |
| O5 A stop for a task with no running planner and no running child process still answers 404 | route test without a planner task raises HTTPException 404; unit test that stop_planner returns False and writes nothing when the planner finishes before the cancel | pre-merge |

## Steps

Shared setup for every command below:

```bash
cd /tmp/claude-1000/s/923992629301/scratchpad/wt/tf1785 || exit 1
V=/mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin
```

1. **Stop a running planner (D1, D2).** Write `tests/test_stop_during_ingest.py` first, with the header of `tests/test_agent_env_sites.py` (insert `apps/backend` and `apps/web-server` into `sys.path`), then `from agents import planner` and `from server.routes import execution`. Tests are `async` bodies run with `asyncio.run` inside plain typed test functions (`-> None`, `tmp_path: Path`, `monkeypatch: pytest.MonkeyPatch`). Common setup: `monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))`, `monkeypatch.setenv("TFACTORY_AUTO_PLAN", "1")`, a spec dir `tmp_path / "workspaces" / "proj" / "specs" / "spec1"` holding `status.json` with `{"status": "planning"}`, `monkeypatch.setattr(planner, "run_planner", <coroutine that awaits asyncio.sleep(3600)>)`, and a `request` stand-in `SimpleNamespace(state=SimpleNamespace(user=None))`. Cases:
   - **stop during planning** (the red test): `planner.schedule_planner(spec_dir, spec_dir)`, `await asyncio.sleep(0)`, then `await execution.stop_task("proj:spec1", request, None)` returns `{"success": True, "task_id": "proj:spec1", "message": "Planner stopped"}`; the task is `cancelled()`; `status.json` has `status == "planner_failed"`, `phase == "stopped"`, `planner_error == "stopped by request"` and a non-empty `stopped_at`; a `schedule_gen_functional` replaced by a recorder (`monkeypatch.setattr("agents.gen_functional.schedule_gen_functional", ...)`) was not called.
   - **bare task id**: with `monkeypatch.setattr(execution, "visible_project_ids", <async returning {"proj"}>)` and `monkeypatch.setattr(execution, "resolve_task_project", lambda task_id, allowed: ("proj", "spec1"))`, `stop_task("spec1", request, None)` stops the same planner.
   - **no planner**: no task scheduled → `stop_task("proj:spec1", request, None)` raises `HTTPException` with `status_code == 404`, and `status.json` is unchanged.
   - **planner finishes first**: `run_planner` replaced by a coroutine that returns `True` at once; schedule, let it finish (`await asyncio.sleep(0)` twice), then `await planner.stop_planner(spec_dir)` is `False` and `status.json` is unchanged.
   - **another spec's planner is left alone**: planners scheduled for `spec1` and `spec2`; stopping `spec1` leaves the `spec2` task running (cancel it in the test's cleanup).

   Run the file and keep the failing output for the red line. Then implement D1 in `apps/backend/agents/planner.py` (`task.set_name` in `schedule_planner` after `asyncio.create_task`; `stop_planner` directly below `schedule_planner`) and D2 in `apps/web-server/server/routes/execution.py` (import `stop_planner` lazily inside `stop_task` with `# noqa: PLC0415`, as `server/main.py` imports `agents.*`; import `resolve_task_project` beside `visible_project_ids` at line 23). Run again.
   → verify by:
   ```bash
   env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server $V/python -m pytest -q -p no:cacheprovider tests/test_stop_during_ingest.py tests/test_planner.py
   PATH=$V:$PATH env -u PYTHONPATH $V/python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts
   $V/ruff format --check apps/backend/agents/planner.py apps/web-server/server/routes/execution.py tests/test_stop_during_ingest.py
   ```
   Tests pass; the ratchet says PASSED (run it after the step's commit: it reads `origin/dev...HEAD`); format is clean.
   Red run: the first pytest command, on `tests/test_stop_during_ingest.py` before the code change, fails the stop-during-planning case with `HTTPException: 404: Task is not running` (and the `stop_planner` cases with `AttributeError`).
   Deps: none
   Traps: the child-process path of `stop_task` (`is_running`, `agent_service.stop_task`, `emit_task_status(task_id, "backlog")`) must not change; write the status only when `task.cancelled()` is true; match the task by its exact name, never by spec id alone (the same spec id can exist in several projects, #1583); both ids go through `safe_component` before they become path segments; do not catch `CancelledError` inside `run_planner`; the new test file lives in `tests/` and is not a production module; new test functions need `-> None` and typed arguments; a planner task left running by a test must be cancelled in that test.

2. **Re-ingest of a stopped spec (D3).** In `tests/test_spec_ingest_workspace.py`, next to `test_existing_spec_dir_raises` (line 324), write first:
   - extend `test_existing_spec_dir_raises`: drop a file `marker.txt` into `_spec_dir(tmp_path)` after the first ingest and assert it still exists after the refused second ingest;
   - `test_reingest_replaces_a_stopped_spec`: ingest, add `marker.txt`, merge `"stopped_at": "2026-12-12T10:00:00Z"` into the workspace's `status.json`, ingest the same spec id again → the call returns a result, `marker.txt` is gone, and the new `status.json` has no `stopped_at`;
   - `test_unusable_reingest_keeps_the_stopped_spec`: same setup, second ingest with spec text that has no acceptance criteria → `pytest.raises(ValueError)`, and `marker.txt` and `stopped_at` are still there.

   Run and keep the failing output (the replace test fails with `FileExistsError`). Then change `create_spec_ingest_workspace` as D3 says.
   → verify by:
   ```bash
   env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server $V/python -m pytest -q -p no:cacheprovider tests/test_spec_ingest_workspace.py tests/test_specs_ingest_clone.py tests/test_specs_ingest_ensure_clone.py tests/test_verify_branch_ingest.py
   PATH=$V:$PATH env -u PYTHONPATH $V/python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts
   $V/ruff format --check apps/backend/agents/tools_pkg/tools/task_control.py tests/test_spec_ingest_workspace.py
   ```
   Tests pass; the ratchet says PASSED (after the step's commit); format is clean.
   Red run: `pytest tests/test_spec_ingest_workspace.py -k reingest_replaces` before the code change fails with `FileExistsError`.
   Deps: 1
   Traps: `rmtree` runs only when the existing `status.json` carries `stopped_at`, and only at the point named in D3, never at the top of the function; add no top-level import to `task_control.py` (`shutil` is already imported; `read_status` is imported inside the function with `# noqa: PLC0415`); before committing, `git fetch -q origin` and `git diff origin/dev -- apps/backend/agents/tools_pkg/tools/task_control.py` must show changes inside `create_spec_ingest_workspace` only; if `dev` has moved in that function, merge `origin/dev` first and re-run the step's tests; the 409 text and the route's `except FileExistsError` in `routes/specs.py` do not change.

## Post-merge

1. No deploy step of its own: the change ships with the next TFactory release.
2. Tell CFactory#584 that TFactory now answers 200 to a stop during planning and accepts a re-ingest of a stopped spec, so its Post-merge 3 can be ticked.
3. If stops of the generating and verify stages are wanted, file a TFactory issue; this plan leaves them at 404.

## Tests

The commands under steps 1 and 2, all green.

## Rollback

Revert the merge commit. No data migration: a workspace stopped before the revert keeps `status: planner_failed` and an extra `stopped_at` key that the old code ignores (its re-ingest answers 409 again).

## Deviations

None yet.

## Evidence

## Review triage
