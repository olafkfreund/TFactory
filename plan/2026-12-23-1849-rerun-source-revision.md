---
status: approved
issue: 1849
tiers:
  1: "standard — one new refusal on the rerun paths, with regression tests"
reviewers:
  - codex  # plan review, before approval
  - codex  # diff review; Claude implements
files:
  - plan/2026-12-23-1849-rerun-source-revision.md
  - apps/backend/agents/handback/rerun.py
  - apps/backend/agents/tools_pkg/tools/task_control.py
  - apps/web-server/server/routes/handback.py
  - apps/web-server/server/routes/tfactory_tasks.py
  - tests/test_handback_rerun.py
  - tests/test_handback_project_root.py
  - tests/test_handback_webhook.py
  - tests/test_mcp_task_control.py
dependencies: []
---

# Plan: refuse a rerun that cannot succeed before paying for it (#1849)

## Why

Tasks from before 0.14.15 have no identity record (#1825, no backfill by
design). When their acceptance criteria name a test file, every plan is refused
with `source suite requires an ingested source revision`, but only after the
planner has run, with a retry on a larger model. On 2026-12-23 that cost about
$0.74 for a run that could not succeed.

## Proposed outcome

- **O1.** A rerun that needs a source revision and has none is refused before any model call and before the checkout or status changes, and the caller gets the reason.
- **O2.** Reruns that can succeed work as before.

## Design

- `_rerun_sut_dir` in `agents/handback/rerun.py` runs before anything is reset,
  in `rerun_pipeline` and in the handback webhook. It also checks: when
  `source_suite.required_suites(spec_dir)` is not empty, `pinned_revision(spec_dir)`
  must succeed.
- The refusal is a new `NoSourceRevisionError`. It and `NoBaseCloneError` share a
  base, `RerunRefusedError`, which carries the caller-safe `reason`. The four
  places that catch `NoBaseCloneError` catch the base instead.
- The reason says what to do: create a new task from the same spec.
- The webhook checks out the fix before `_rerun_sut_dir` runs. So
  `advance_to_fix` first makes a narrower check: a named test file and no record
  at all (`identity_missing`) returns the same reason, before any git command or
  write. A record without a revision still goes on, because the fix supplies one.
- Limit: this covers a missing or malformed revision. A task that lost its
  worktree and whose shared clone is on another commit is still refused only
  after the planner has run.

Rejected:

- Filling in the record for old tasks: #1825 refused that, because the workspace
  value may already have been changed.
- Checking in the planner: the portal would answer that the rerun started, and
  the finished status would already be overwritten.

Risk: a wrong refusal would block a rerun that could work. The check therefore
uses the same two functions as the planner's own validation.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 A rerun that needs a source revision and has none is refused before any model call and before the checkout or status changes, and the caller gets the reason. | new tests in tests/test_handback_rerun.py, tests/test_handback_webhook.py and tests/test_mcp_task_control.py | pre-merge |
| O2 Reruns that can succeed work as before. | new and existing tests in tests/test_handback_rerun.py | pre-merge |

## Steps

1. `apps/backend/agents/handback/rerun.py:49,95`, `task_control.py:2383`,
   `routes/handback.py:338,344,394,432`, `routes/tfactory_tasks.py:1302,1358`:
   add the check and the shared base error → verify by tests: no record and a
   named test file is refused, `status.json` is unchanged byte for byte and the
   planner is not scheduled; the same task with a record is rerun; no record and
   no named test file is rerun; the portal, the webhook and the MCP tool each
   return the reason; a webhook fix for a task without a record leaves the
   checkout and `status.json` unchanged; a record without a revision accepts one
   from the fix
   Deps: none
   Traps: import `source_suite` inside the function, rerun.py must stay cheap to import and free of cycles; the reason must hold no server path
   Skills: none

## Tests

- `pytest tests/test_handback_rerun.py tests/test_handback_project_root.py tests/test_handback_webhook.py tests/test_mcp_task_control.py`
- The full suites with a temporary HOME; ruff and mypy through the ratchet.

## Rollback

Revert the commit. There is no stored data and no migration.

## Deviations

- Step 1: the MCP and portal tests are in `tests/test_tfactory_mcp_tools.py` and
  `apps/web-server/tests/test_tfactory_tasks_scope.py`, next to the existing rerun
  tests, instead of `tests/test_mcp_task_control.py`. Both files are not in `files:`.
- Step 1: criteria that cannot be read are refused too, with their own reason
  (codex-diff r1 F1).

## Evidence

- 1: `pytest` on the five backend test files and the portal test file → all passed
- 1 red: the new refusal tests on the old code → 7 failed
- O1: tests/test_handback_rerun.py
- O2: tests/test_handback_rerun.py

## Review triage

- codex r1: 3 findings
- codex r1 F1 the webhook moves the checkout and writes the status before the refusal => fixed (plan/2026-12-23-1849-rerun-source-revision.md)
- codex r1 F2 a well-formed revision on the wrong checkout still pays for the planner => fixed (plan/2026-12-23-1849-rerun-source-revision.md)
- codex r1 F3 only the portal's error answer was tested => fixed (plan/2026-12-23-1849-rerun-source-revision.md)
- codex-diff r1: 3 findings
- codex-diff r1 F1 unreadable criteria gave a 500 after a fix had moved the checkout => fixed (apps/backend/agents/handback/rerun.py)
- codex-diff r1 F2 a git command ran before the refusal => fixed (apps/backend/agents/handback/rerun.py)
- codex-diff r1 F3 no test proved that the planner is not scheduled => fixed (tests/test_handback_rerun.py)
