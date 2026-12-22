---
status: approved
issue: 1798
spec: spec/2026-12-12-1798-handback-project-root.md
tiers:
  1: "standard — local logic in one module and three call sites, with regression tests; not security, secrets, concurrency or deploy"
reviewers:
  - claude (plan) # the step is not light; a fresh Opus agent reviews the plan
  - claude (diff) # a fresh Opus agent reviews the diff against this plan
files:
  - intent/2026-12-12-1798-handback-project-root.md
  - spec/2026-12-12-1798-handback-project-root.md
  - plan/2026-12-12-1798-handback-project-root.md
  - apps/backend/agents/handback/rerun.py
  - apps/backend/agents/tools_pkg/tools/task_control.py
  - apps/web-server/server/routes/handback.py
  - apps/web-server/server/routes/tfactory_tasks.py
  - tests/test_handback_project_root.py # new tests
  - tests/test_handback_rerun.py # two existing tests register their project
  - tests/test_handback_webhook.py # the _env fixture registers its project
  - tests/test_tfactory_mcp_tools.py # one new task_rerun test next to the existing ones
  - apps/web-server/tests/test_tfactory_tasks_scope.py # the scoped_tasks fixture registers its projects
dependencies: []
---

# Plan: a handback or rerun without a known base clone is refused, not run in the server's directory

TFactory, branch `fix/1798-handback-project-root` off `dev` (`9e115658`, rebased onto `42c8a106`). The PR says `Closes #1798`. The team lead implements the step itself, so there is no `coders:` entry.

## Decisions carried from the spec

- **D1** `apps/backend/agents/handback/rerun.py`, `_project_root` (about lines 45-63): return type `Path | None`. `except ProjectsFileError: return None`; the final `return Path(".")` becomes `return None`. For a listed project: `root_path = p.get("root_path")`; `return Path(root_path).expanduser() if root_path else None`. The docstring says `None` when the registry is unreadable, does not list the project, or lists it without a path (#1798).
- **D2** Same file, above `_project_root`: `class NoBaseCloneError(RuntimeError)` with a one-line docstring, and `def _no_base_clone(project_id: str) -> str` returning `f"no base clone for project {project_id!r}: projects.json is unreadable, does not list it, or lists it without a path"`.
- **D3** `advance_to_fix` (about line 133): directly after `base_clone = _project_root(project_id, root)`, add `if base_clone is None:` / `return _no_base_clone(project_id)`. Nothing else in the function changes. The check stays below `old = _git_head(worktree)`: that line runs a read-only `git rev-parse HEAD` in the spec's own worktree, and moving the check above it would edit the lines #1799 rewrites.
- **D4** `_rerun_sut_dir` (about lines 66-79): keeps return type `Path`. Its last line becomes: `base = _project_root(project_id, root)`; `if base is None: raise NoBaseCloneError(_no_base_clone(project_id))`; `return base`.
- **D5** `rerun_pipeline` (about lines 178-206): add `project_dir = _rerun_sut_dir(spec_dir, project_id, root)` directly after the `status.json` existence check (before `status = json.loads(...)`), and pass `project_dir=project_dir` to `schedule_planner`. The docstring gains: raises `NoBaseCloneError` before anything is written when the spec has no worktree and no base clone.
- **D6** `apps/web-server/server/routes/handback.py`, `_complete_task_locked` (about lines 276-336): import `NoBaseCloneError` with `_rerun_sut_dir` and `rerun_pipeline`. A local helper `_refuse(exc)` returns the `HTTPException(409, detail={"action": "checkout_failed", "reason": str(exc), "task_id": task_id})`. Resolve `sut_dir = _rerun_sut_dir(...)` in a `try` before the `check_correction` call and pass `sut_dir` to it; wrap the `rerun_pipeline(...)` call in a `try` too; both `except NoBaseCloneError as exc: raise _refuse(exc) from exc`. The second `try` can fire only if the worktree disappears or `projects.json` changes between the two calls, after `record_cycle` has written the loop state; the cycle count is then one ahead for a rerun that did not start. That is accepted, and the `try` is kept so the answer is still 409 and not 500.
- **D7** `apps/web-server/server/routes/tfactory_tasks.py` (about line 1331): wrap `return rerun_pipeline(...)` in `try` / `except NoBaseCloneError as exc: raise HTTPException(409, str(exc)) from exc`. Import `NoBaseCloneError` where that function imports `rerun_pipeline`.
- **D8** `apps/backend/agents/tools_pkg/tools/task_control.py`, `task_rerun` (about lines 1849-1855): import `NoBaseCloneError` with `rerun_pipeline` and add `except NoBaseCloneError as exc: return _format_error(str(exc))` after the existing `except FileNotFoundError`.
- **D9** Existing fixtures register their project by writing `projects.json` in the temp workspace root, in the id-keyed map shape the web server writes (`{"<id>": {"name": "<id>", "path": "<tmp dir>"}}`). The nine tests' assertions are not changed:
  - `tests/test_handback_rerun.py`: `test_rerun_resets_status_and_bumps_count` and `test_rerun_creates_lane_progress_when_absent` (project `proj`);
  - `tests/test_handback_webhook.py`: the autouse `_env` fixture (project `demo`);
  - `apps/web-server/tests/test_tfactory_tasks_scope.py`: the `scoped_tasks` fixture, for the project ids its task directories sit under (`spec_dir.parent.parent.name`).
- **Why refusing is safe:** the plan review checked the container, local, MCP-server and e2e start paths. The server's directory is always inside the TFactory tree, so no deployment mode relies on the fallback; it only ever verified the wrong code.
- **Not done:** the other `.` fallbacks for a missing `root_path` in `task_control.py` (about lines 1119 and 1509); no change to `_load_projects`; no change to `advance_to_fix` beyond D3.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 With an unreadable projects.json a handback that carries a fix commit is answered 409 with the no-base-clone reason; no git command runs against a base clone and source.json and status.json are unchanged | tests/test_handback_project_root.py: advance_to_fix case "unreadable" and the route case with head_sha | pre-merge |
| O2 With a project that projects.json does not list, or lists without a path, the same handback gets the same 409 and leaves the same files unchanged | the same two tests, cases "unlisted" and "no-path" | pre-merge |
| O3 A rerun of a spec with no worktree and no resolvable base clone is refused before anything is written: 409 from both routes, an error result from the task_rerun tool; status.json unchanged and the Planner not started | tests/test_handback_project_root.py: rerun_pipeline, handback route without head_sha, task rerun route and task_rerun tool cases | pre-merge |
| O4 A spec with its own worktree reruns without the registry being read, and a registered project with a root_path resolves as today | new worktree case, the two existing _rerun_sut_dir tests unchanged, and the nine fixture-adjusted tests with unchanged assertions | pre-merge |

## Steps

1. Tests first, then D1-D9.
   - Create `tests/test_handback_project_root.py`. Every test is typed (`-> None`, typed arguments) and uses `tmp_path` as the workspace root. Every new test, in every file, starts with `monkeypatch.chdir(tmp_path)`: before the fix `_project_root` returns `.`, and a red run must not run git against the real checkout. A helper writes `projects.json` for a case: `"unreadable"` writes `{not json`; `"unlisted"` writes a valid map that lists only `other`; `"no-path"` writes a map entry for the project with a name and no `path`. A helper seeds a task like `_seed` in `tests/test_handback_rerun.py` (project `proj`, spec `001-x`), with a `context/source.json`.
     - (a) Parametrised over the three cases: `_project_root("proj", tmp_path) is None`.
     - (b) Parametrised: the spec has a `.worktree` directory; `agents.tools_pkg.tools.task_control._add_spec_worktree` is patched to fail the test if called (it is the only code that runs git against the base clone; the read-only `_git_head` call before the check is allowed); `advance_to_fix(sd, "proj", "a" * 40, "feature/x", root=tmp_path)` returns a string containing `no base clone for project 'proj'`; `source.json` and `status.json` are byte-identical afterwards.
     - (c) Parametrised: no `.worktree`; `rerun_pipeline("proj", "001-x", root=tmp_path)` raises `NoBaseCloneError`; `status.json` is byte-identical; `agents.planner.schedule_planner` is patched to fail the test if called.
     - (d) With `projects.json` unreadable and a `.worktree` directory present, `_rerun_sut_dir` returns the worktree and `rerun_pipeline` returns `status == "pending"` (`TFACTORY_AUTO_PLAN=0`).
     - (e) Handback route, with the setup of `tests/test_handback_webhook.py` (import its `_seed`, `_call`, `_payload` and `_env`; `_env` is autouse there, so request it by name here). Parametrised over both cases, overwriting the `projects.json` that `_env` wrote: a completion with `head_sha` and `source_branch` on a seeded task that has a `.worktree` directory gets `HTTPException` 409 with `detail["action"] == "checkout_failed"` and the reason; a completion without `head_sha` on a task without a worktree gets the same 409, and `status.json` is byte-identical in both.
   - In `tests/test_tfactory_mcp_tools.py`, after `test_task_rerun_happy_bumps_count` (the `task_rerun` tests are at about lines 796-860; the fixtures `tools`, `workspace`, `aifactory_root` and `make_git_repo` are local to that module):
     - (f) create the project and the task as `test_task_rerun_happy_bumps_count` does, then delete the `.worktree` that `task_create_and_run` made and remove the project from the workspace's `projects.json`; `task_rerun` returns an error result whose text holds the reason, and `status.json` is byte-identical. If the tool's own task lookup needs the project registered and answers "unknown task_id" first, break the registry only for the rerun (patch `agents.handback.rerun._project_root` to return `None`) and record that under Deviations.
   - In `apps/web-server/tests/test_tfactory_tasks_scope.py`, next to `test_tfactory_tasks_rerun_auth_active_and_dismiss` (about line 251): a new test that removes the temp `projects.json` entry for the task's project and expects 409 with the reason from the rerun route.
   - Run the new tests before the code change and record the red result: (a), (b), (c), (e), (f) and the route test fail; (d) passes already.
   - Apply D1-D8, then D9. Run the tests again.

   → verify by:
   ```bash
   cd /tmp/claude-1000/s/923992629301/scratchpad/wt/tf1798 || exit 1
   V=/mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin
   env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server $V/python -m pytest -q -p no:cacheprovider tests/test_handback_project_root.py tests/test_handback_rerun.py tests/test_handback_webhook.py tests/test_tfactory_mcp_tools.py apps/web-server/tests/test_tfactory_tasks_scope.py
   env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server $V/python -m pytest -q -p no:cacheprovider $(git grep -l -E 'rerun_pipeline|advance_to_fix|_rerun_sut_dir|handback|task_rerun|/rerun' -- tests apps/web-server/tests)
   PATH=$V:$PATH env -u PYTHONPATH $V/python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts
   ```
   Expected: all pass (the second command ran 648 tests on `dev`, plus the new ones), ratchet PASSED.
   Red run: the first command's new tests before D1-D8, as listed above.
   Deps: none
   Traps:
   - Open pull requests #1792 and #1799 edit `advance_to_fix` and add tests to `tests/test_handback_rerun.py`. Touch nothing in `advance_to_fix` except the two D3 lines, and in that test file only the two tests D9 names.
   - If #1799 merges first, rebase and re-check that the D3 check still sits before the `_add_spec_worktree` call: with #1799 a missing worktree is rebuilt from the base clone, so the check then guards that rebuild. Expect a small textual conflict next to `old = ...`.
   - `git fetch origin` and compare `origin/dev` with `9e115658` before starting; if `rerun.py` or the routes changed, rebase the unpushed branch first and re-check the line hints.
   - `_load_projects` treats a missing `projects.json` as an empty registry, so "unlisted" also covers a workspace with no file. Do not change that.
   - If a tenth existing test fails after D1-D8 for want of a registered project, register it the same way and record the test under Deviations. If a test fails for another reason, stop and report.
   - The test module is not named like a production module and lives in `tests/` (a collected path).
   - `git commit --no-verify` (the local pre-commit hook fails on the stale `mcp` package); CI gates.

## Post-merge

1. Released with the next TFactory image. Nothing else.

## Tests

The step 1 commands: all pass, ratchet PASSED. Red run before the fix: the new tests (a), (b), (c), (e), (f) and the rerun-route test fail.

## Rollback

Revert the merge commit.

## Deviations

- Step 1, test (f): the `task_rerun` test lists the project without a path instead of removing it. The tool's own task lookup answers "unknown task_id" for an unlisted project before it reaches the rerun. No patch of `_project_root` was needed.
- Step 1, red run: `NoBaseCloneError` and `_no_base_clone` (D2) were added before the red run, because the new test module imports the error class and would otherwise fail at collection, not per test. D2 alone changes no behaviour.
- Step 1, test (e): the handback route tests are two test functions (with and without `head_sha`), each over the three cases.
- Rebased onto `origin/dev` `42c8a106` after #1792 merged (it changes `_add_spec_worktree` and adds tests to `tests/test_handback_rerun.py`); no conflict. Both verify commands and the ratchet were run again on the rebased branch.
- CI: Gate 5 flags `str(exc)` in an error response, so `NoBaseCloneError` now takes the project id and exposes the server-authored text as `.reason`; both routes return that. Response bodies are unchanged. The aliased test import is its own statement, as ruff requires.
- Merged `origin/dev` `f0a82f32` (base image pin); no conflict.
- Committed with `--no-verify`: the pre-commit hook fails only at collecting `tests/test_mcp_remote_session_key.py` (stale `mcp` package in the local venv). The rest of the critical lane, run without that file: 860 passed, 1 skipped.
- Review round 1: `_load_projects` now catches `ValueError` instead of `JSONDecodeError`, so a `projects.json` with invalid UTF-8 is refused like other unreadable ones (409, not 500); `not-utf8` added to the refusal cases. The `task_rerun` test uses a UUID project id, as `project_create` requires since #1831.

## Evidence

- 1 red: `env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_handback_project_root.py apps/web-server/tests/test_tfactory_tasks_scope.py tests/test_tfactory_mcp_tools.py -k "base_clone or project_root or registry or refused"` → 17 failed, 1 passed (the passing one is the worktree case (d)), with only D2 applied.
- 1: `env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_handback_project_root.py tests/test_handback_rerun.py tests/test_handback_webhook.py tests/test_tfactory_mcp_tools.py apps/web-server/tests/test_tfactory_tasks_scope.py` → 123 passed.
- 1: `env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/python -m pytest -q -p no:cacheprovider $(git grep -l -E 'rerun_pipeline|advance_to_fix|_rerun_sut_dir|handback|task_rerun|/rerun' -- tests apps/web-server/tests)` → 672 passed.
- 1: `scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts` → ratchet PASSED: no changed file regressed (ruff + mypy); new violations: none.
- O1: tests/test_handback_project_root.py
- O2: tests/test_handback_project_root.py
- O3: tests/test_handback_project_root.py, apps/web-server/tests/test_tfactory_tasks_scope.py, tests/test_tfactory_mcp_tools.py
- O4: tests/test_handback_project_root.py, tests/test_handback_rerun.py

## Review triage

- claude-plan r1: 7 findings
- claude-plan r1 F1 [blocker] test (b) stays red after the fix because _git_head runs subprocess.run before the None check => fixed (plan): the check stays below _git_head and (b) fails on _add_spec_worktree and the file writes; intent O1 and the spec now say no git command runs against a base clone
- claude-plan r1 F2 [blocker] the task_rerun tests are in tests/test_tfactory_mcp_tools.py with module-local fixtures, not in tests/test_mcp_task_control.py => fixed (plan): test (f) moved there, the file added to files and to the first verify command
- claude-plan r1 F3 a red run of the route case would run git against the real checkout => fixed (plan): every new test changes into tmp_path first
- claude-plan r1 F4 after #1799 the None check guards the worktree rebuild and the two changes sit next to each other => fixed (plan): trap added; spec Risks updated
- claude-plan r1 F5 the second try around rerun_pipeline fires only after record_cycle has written loop state => fixed (plan): noted under D6; the try is kept so the answer is 409, not 500
- claude-plan r1 F6 a listed project with an empty root_path is the same defect in a narrower form => fixed (plan): D1 returns None for it too; intent O2 and the spec cover it; case "no-path" added to the tests
- claude-plan r1 F7 the refusal without head_sha reuses action checkout_failed although no checkout was attempted => rejected: it is the route's existing 409 contract
- claude-diff r1: 3 findings
- claude-diff r1 F1 rerun route 409 detail is a plain string while the handback route uses a dict => rejected: as planned in D7
- claude-diff r1 F2 route test covers only the empty-registry case => rejected: unreadable and no-path are covered at the rerun_pipeline level
- claude-diff r1 F3 AIFactory never marks a refused handback failed, logs or alerts => deferred: olafkfreund/AIFactory#2341
