---
status: approved
issue: 1798
author: olafkfreund
---

# Intent: a handback or rerun without a known base clone is refused, not run in the server's directory

## Problem

`_project_root` in `apps/backend/agents/handback/rerun.py` looks up a project's checkout path in `projects.json`. When the registry is unreadable it returns `Path()`, and when the project is not listed it returns `Path(".")`: both are the server's current directory. A missing `projects.json` counts as an empty registry, so it lands in the second case.

Two paths use that result:

- `advance_to_fix` uses it as the base clone for moving a spec's worktree onto the fix commit. If the server's current directory is a git repository, the fetch and worktree commands run against the wrong repository. Usually that ends in a 409 "commit not found", which hides the real cause.
- `_rerun_sut_dir` uses it as the directory to verify when a spec has no worktree of its own. `rerun_pipeline` then resets the task to `pending` and starts the Planner in the server's directory.

#1795 rebuilds missing worktrees, so more specs will reach `advance_to_fix` this way.

## Proposed outcome

- **O1.** With an unreadable `projects.json`, a handback that carries a fix commit is answered 409 with a reason that says the project's base clone could not be resolved; no git command runs against a base clone and the spec's `source.json` and `status.json` are unchanged.
- **O2.** With a project that `projects.json` does not list, or lists without a path, the same handback gets the same 409 and leaves the same files unchanged.
- **O3.** A rerun of a spec that has no worktree and no resolvable base clone is refused with that reason before anything is written: 409 from the handback route and from the task rerun route, an error result from the `task_rerun` MCP tool; `status.json` is unchanged and the Planner is not started.
- **O4.** A spec with its own worktree reruns as today without the registry being read, and a registered project with a `root_path` resolves as today.

## Affected users and systems

- TFactory backend: `agents/handback/rerun.py` (`_project_root`, `_rerun_sut_dir`, `advance_to_fix`, `rerun_pipeline`).
- Callers: the handback webhook route (`apps/web-server/server/routes/handback.py`), the task rerun route (`apps/web-server/server/routes/tfactory_tasks.py`) and the `task_rerun` MCP tool (`apps/backend/agents/tools_pkg/tools/task_control.py`).
- Nine existing tests in three files rely on the fallback today (their fixtures never register the project) and need a registered project.

## Constraints

- Open pull requests #1792 and #1799 also edit `rerun.py` (`advance_to_fix`) and `tests/test_handback_rerun.py`. This change stays local to `_project_root` and its callers, and its new tests go in a new file.
- No deploy, chart or secret change.
- A listed project whose `root_path` is empty resolved to `.` too. It is the same defect in a narrower form and is refused the same way. The plan review checked the deployment modes (container, local, MCP server, e2e): the server's directory is always inside the TFactory tree, so no mode relies on the fallback.
- Not in this task: the other `.` fallbacks for a missing `root_path` in `task_control.py` (handover and target-mode paths).

## Open questions

None.
