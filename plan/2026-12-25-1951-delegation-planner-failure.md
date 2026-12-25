---
status: draft
issue: 1951
spec: spec/2026-12-25-1951-delegation-planner-failure.md
tiers:
  1: "heavy - money: decides whether a paid coding agent is assigned"
  2: "light - one changelog entry"
reviewers:
  - agy (plan)  # the success condition and the wait on the monitor
  - agy (diff)  # provider other than the implementer
files:
  - intent/2026-12-25-1951-delegation-planner-failure.md
  - spec/2026-12-25-1951-delegation-planner-failure.md
  - plan/2026-12-25-1951-delegation-planner-failure.md
  - apps/web-server/server/services/delegation_runner.py
  - apps/web-server/server/services/agent_service.py
  - apps/web-server/server/services/auto_fix_service.py
  - apps/web-server/server/routes/execution.py
  - tests/test_delegation_planner_failure.py
  - tests/test_delegation_v1_gaps.py
  - CHANGELOG.md
dependencies: []
---

# Plan: Delegation stops when the planner fails (#1951)

Decided by the manager on the owner's pre-approval of 2026-12-23.

The claim holds on current `dev`. `run_delegation` never reads the exit code,
renders the comment after a timeout, and assigns the agent in every case.
`run.py` also exits 0 when the planner session fails or the plan is empty
(`cli/build_commands.py` ignores the result of `run_planner`). A good plan is
usually missing from the comment too: it is written in a worktree and copied
back by the process monitor after the runner has already read the spec folder.

Decisions:

- A planner-only run sets `TFACTORY_AUTO_GENERATE=0` (else Gen-Functional
  writes `generating` over `planned` and every good plan is refused) and is not
  auto-continued (`run.py` cannot build, #1114).
- A failed run that the monitor replaced with a retry is not judged; the retry
  is. Each attempt gets the full 300 s.
- On timeout the runner also sets the run's `attempt` to 2 before the kill. Both
  monitor retries (profile failover, model fallback) run on attempt 1 only; our
  own SIGKILL would otherwise start a paid Sonnet run for a non-Claude model,
  with no rate limit, that nothing judges.
- Success means: no timeout, exit code 0, and `status.json` says `planned`.
  Everything else posts and assigns nothing.
- Before judging, wait at most 60 s until the monitor has finished with the
  planner process.
- On failure: task log entry, planning phase `failed`, `human_review` /
  `errors`, `PlannerFailedError(reason)`. Start answers 502 with the reason.
  The Auto-Fix queue item becomes `failed` with `error`.
- The planner's error text goes to the task log only. With no `planner_error`
  (a project that declares services ends before the model runs), the log gets
  `verify_skip_reason`. The reason shown to the caller stays the same.
- An exception while starting or waiting for the planner is a failure with the
  reason "the planner could not be run"; its text goes to the task log only.
- AIFactory has the same fault (read at `origin/dev` 1457258e,
  `apps/web-server/server/services/delegation_runner.py`): `_plan_first` never
  reads the exit code and falls through after a timeout, `continue_delegation`
  (Kubernetes Job) does not check the Job's result, and `_delegate` posts and
  assigns without requiring subtasks. It needs its own issue; not changed here.
- Not covered, follow-ups:
  - A `planned` left in `status.json` by an earlier run is accepted if this run
    exits 0 without writing a status, or if its status is not copied back within
    60 s. No ordinary `run.py` path found that does the first: `run_planner`
    writes a status before the model runs, also when it stops early.
  - A project that declares services is refused every time; the retry advice in
    the 502 answer does not help there. The task log says why.
  - Auto-Fix button (UI): after a failure it shows "Processing..." until a
    reload, and a click on "Retry Auto Fix" changes nothing on screen, so a user
    may click again during a paid run. The Auto-Fix start route answers a
    generic 500; only Start answers 502 with the reason.
  - Start reads the delegation flags from `task_metadata.json` only and runs
    spec creation first when there is no plan, so an Auto-Fix task is retried
    with the Auto-Fix button, not with Start.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 a failed, timed-out or empty planner posts and assigns nothing | `tests/test_delegation_planner_failure.py` | pre-merge |
| O2 the task says why and can be retried | `tests/test_delegation_planner_failure.py` | pre-merge |
| O3 a successful planner's plan is in the comment | `test_plan_written_in_the_worktree_is_posted` | pre-merge |

## Steps

1. `services/delegation_runner.py`: add `PlannerFailedError`,
   `MONITOR_TIMEOUT_SECONDS`, `_run_planner` (start, wait, follow the monitor's
   retry; on timeout stop the monitor's retry),
   `_wait_for_monitor`, `_planner_failure`, `_record_failure`; judge
   the run before the render; correct the docstring, the timeout comment and log
   line.
   `services/agent_service.py`: for `stop_after_planning` set
   `TFACTORY_AUTO_GENERATE=0`; do not auto-continue a run whose command has
   `--stop-after-planning`.
   `routes/execution.py::start_task`: 502 for `PlannerFailedError`.
   `services/auto_fix_service.py::start_auto_fix`: queue item `failed` and
   re-raise. Add `tests/test_delegation_planner_failure.py`. In
   `tests/test_delegation_v1_gaps.py` give the stubs an exit code and a
   `planned` status, and remove the old "timeout still posts" test (the new
   file covers the timeout).
   Verify: the new tests fail before and pass after.
   Deps: none
   Traps: run tests with a temporary HOME; #1948 edits `auto_fix_service.py`,
   rebase if it merges first
   Skills: none
2. `CHANGELOG.md`: entry under Unreleased, Fixed.
   Verify: `git diff` shows it.
   Deps: 1
   Traps: none
   Skills: none

## Tests

- `pytest tests/test_delegation_planner_failure.py
  tests/test_delegation_v1_gaps.py tests/test_auto_fix_pull_on_poll.py
  tests/test_execution_sandbox_seam.py tests/test_string_identifier.py
  tests/test_project_clone_pod_token.py
  tests/test_git_provider_base_url_guard.py`
- `ruff check` and `ruff format --check` on the changed Python files. `dev`
  already has four UP findings in the two changed services; add none.

## Rollback

Revert the merge commit. No data or schema change.

## Deviations

## Evidence

## Review triage
