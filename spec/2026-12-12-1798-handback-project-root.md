---
status: approved
issue: 1798
intent: intent/2026-12-12-1798-handback-project-root.md
---

# Spec: a handback or rerun without a known base clone is refused, not run in the server's directory

## Design

### `apps/backend/agents/handback/rerun.py`

- `_project_root(project_id, root) -> Path | None`. It returns `None` when `_load_projects` raises `ProjectsFileError`, `None` when no entry has the project's id, and `None` when the entry's `root_path` is empty. A listed project with a path is unchanged: `Path(root_path).expanduser()`.
- A new exception `NoBaseCloneError(RuntimeError)` and one helper, `_no_base_clone(project_id) -> str`, that builds the reason: `no base clone for project '<id>': projects.json is unreadable, does not list it, or lists it without a path`. One reason covers the three cases because `_project_root` returns `None` for all of them.
- `advance_to_fix`: directly after `base_clone = _project_root(project_id, root)`, `if base_clone is None: return _no_base_clone(project_id)`. It already returns a reason string on failure, so no caller changes: the handback route turns any reason into 409 `checkout_failed`. Nothing has been written at that point and no git command has run against a base clone. The check stays below `old = _git_head(worktree)`, a read-only `git rev-parse HEAD` in the spec's own worktree, to keep the change clear of the lines #1799 rewrites.
- `_rerun_sut_dir` keeps its return type `Path`. When the spec has no `.worktree` and `_project_root` returns `None`, it raises `NoBaseCloneError(_no_base_clone(project_id))`.
- `rerun_pipeline`: resolve `project_dir = _rerun_sut_dir(spec_dir, project_id, root)` once, directly after the `status.json` existence check and before `status.json` is rewritten, and pass that value to `schedule_planner`. A refused rerun therefore writes nothing and starts nothing.

### Callers of `rerun_pipeline` and `_rerun_sut_dir`

- `apps/web-server/server/routes/handback.py` (`_run_handback`, about lines 304-336): resolve the SUT directory once before the correction guard and catch `NoBaseCloneError` there; catch it around `rerun_pipeline` too. Both raise `HTTPException(409, detail={"action": "checkout_failed", "reason": str(exc), "task_id": task_id})`, the shape `_advance_worktree_for_fix` already uses.
- `apps/web-server/server/routes/tfactory_tasks.py` (the rerun route, about line 1331): catch `NoBaseCloneError` around `rerun_pipeline` and raise `HTTPException(409, str(exc))`, like the "Task is already active" refusal just above it.
- `apps/backend/agents/tools_pkg/tools/task_control.py` (`task_rerun`, about line 1853): extend the existing `try` with `except NoBaseCloneError as exc: return _format_error(str(exc))`. An MCP tool has no status code; an error result is its refusal.

### Existing tests

Nine tests rely on the fallback today: their fixtures create a task but never register its project, and no `.worktree` exists (found by running every handback and rerun test with a probe on `_project_root`; 648 passed, 9 hit "unknown project", none hit an empty `root_path`). Each fixture gets a registered project in the temp workspace's `projects.json`:

- `tests/test_handback_rerun.py`: `test_rerun_resets_status_and_bumps_count` and `test_rerun_creates_lane_progress_when_absent` (project `proj`);
- `tests/test_handback_webhook.py`: the autouse `_env` fixture (project `demo`), which covers its five tests;
- `apps/web-server/tests/test_tfactory_tasks_scope.py`: the `scoped_tasks` fixture, which covers its two tests.

The assertions in those tests are not changed.

## Alternatives rejected

- **Raise from `_project_root`.** The issue and the review ask for `None`; `advance_to_fix` already has a reason-string contract that fits it.
- **Return `Path | None` from `_rerun_sut_dir` and check at every use.** Three call paths would each need a `None` check before use; an exception lets `rerun_pipeline` stay the single place that resolves the directory.
- **Reset the task and skip the Planner with a reason.** The task would sit in `pending` with nothing scheduled, which looks like a running task and is not one.
- **Two reasons, one per case.** Needs a second return channel from `_project_root` for a difference the operator fixes the same way: repair or complete `projects.json`.
- **Leave a listed project with an empty `root_path` on the `.` fallback.** It is the same defect: `_normalize_projects` turns a map entry without a path into `""`. `project_create` requires `root_path`, no test reaches the case, and no deployment mode relies on the server's directory, so it is refused too.
- **Move the check above `_git_head` in `advance_to_fix`.** It would make "no git command at all" true, but it edits the lines #1799 rewrites.

## Risks

- **Reruns that worked by accident now fail.** A task whose project was removed from `projects.json`, or a workspace with no `projects.json` at all, could be rerun before if the spec had no worktree; it now gets 409. That is the intended change, and specs with their own worktree are not affected.
- **Merge conflicts with #1792 and #1799.** #1799 changes the lines just above `base_clone = _project_root(...)` in `advance_to_fix`; this change adds two lines just below it. Both pull requests add tests to `tests/test_handback_rerun.py`; this change edits two existing tests near the top of that file and puts new tests in a new file. Whoever merges second may need a small manual merge in `advance_to_fix`, and re-checks that the `None` check still sits before `_add_spec_worktree`: with #1799 a missing worktree is rebuilt from the base clone, so the check then guards that rebuild.
- **A registry that becomes unreadable between the guard and the rerun** in the handback route is caught by the second `except`, after `record_cycle` has run. The cycle count is then one ahead for a rerun that did not start. Accepted: it needs the file to break within one request.
- **Hosts.** No host-specific risk: no deploy or configuration change.

## Verification

- O1: new test in `tests/test_handback_project_root.py`: `projects.json` holds invalid JSON; `advance_to_fix` returns the no-base-clone reason, `task_control._add_spec_worktree` (the only code that runs git against the base clone) is not called, and `source.json` and `status.json` are byte-identical. A route-level test posts a completion with `head_sha` and `source_branch` and gets 409 with `action: checkout_failed` and that reason.
- O2: the same two tests with a valid `projects.json` that lists another project only, and with one that lists the project without a path (parametrised with O1).
- Every new test changes into its temp directory first, so a red run before the fix cannot run git against the real checkout.
- O3: new tests: `rerun_pipeline` raises `NoBaseCloneError` and leaves `status.json` byte-identical, for both cases; the handback route without `head_sha` answers 409; the task rerun route answers 409; the `task_rerun` tool returns an error result with the reason.
- O4: existing `test_rerun_sut_dir_prefers_worktree` and `test_rerun_sut_dir_falls_back_to_shared_clone` pass unchanged, plus a new test that a spec with a `.worktree` reruns with an unreadable `projects.json`. The nine fixture-adjusted tests pass with their assertions unchanged; `scripts/ratchet_lint.py` says PASSED.
