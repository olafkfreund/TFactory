---
status: approved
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
- `planned` must come from this run. Before the start the runner drops a
  `status: planned` left in the main `status.json` by an earlier run; other keys
  and other statuses stay. So a run that exits 0 without writing, or whose
  status is not copied back in time, is refused.
- A second delegation while a run for the task is in `running_tasks` (Auto-Fix
  clicked twice) starts nothing: it waits for that run, judges it, and leaves
  `status.json` alone before. `start_task_execution` raises "already running"
  for such a task, so starting would record a false failure, and dropping
  `planned` would refuse a good run.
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
  - Older fault, needs its own issue: a planner-only run never frees its
    admission slot. The monitor records `status.json` in the job-state store, and
    `planned`, `planned_empty`, `generated_empty` and `planning` (a killed run)
    all map to `running`. `dev` does the same today (`generating`). Retrying the
    same task is still admitted; after `TFACTORY_MAX_CONCURRENT_VERIFIES` such
    tasks, other new tasks wait.
  - Older fault, needs its own issue: a run enters `running_tasks` only after
    the admission wait and the spawn. Two delegations inside that gap both start
    a planner; the second replaces the first, and the first may then be judged
    before its files are copied and be refused. On `dev` both post and assign.
    A later single retry works. From reading the code, not tested.
  - A monitor that is still busy after 60 s keeps the task in `running_tasks`
    until it ends, so Start answers 409 until then.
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
| O1 a `planned` from an earlier run does not count | `test_an_old_planned_status_does_not_count` | pre-merge |
| O1 a second click neither fails nor refuses the running planner | `test_a_second_click_waits_for_the_running_planner` | pre-merge |
| O1 the timeout kill starts no paid retry | `test_a_killed_planner_is_not_retried` | pre-merge |
| O3 no build run follows a plan with pending subtasks | `test_plan_written_in_the_worktree_is_posted` | pre-merge |
| O3 a successful planner's plan is in the comment | `test_plan_written_in_the_worktree_is_posted` | pre-merge |

## Steps

1. `services/delegation_runner.py`: add `PlannerFailedError`,
   `MONITOR_TIMEOUT_SECONDS`, `_forget_planned`, `_run_planner` (join a run in
   `running_tasks`, else drop the old `planned` and start; wait, follow the monitor's retry; on timeout stop the
   monitor's retry; this replaces the "already running" branch),
   `_wait_for_monitor`, `_planner_failure`, `_record_failure`; judge
   the run before the render; correct the docstring, the timeout comment and log
   line.
   `services/agent_service.py`: for `stop_after_planning` set
   `TFACTORY_AUTO_GENERATE=0`; do not auto-continue a run whose command has
   `--stop-after-planning`.
   `routes/execution.py::start_task`: 502 for `PlannerFailedError`.
   `services/auto_fix_service.py::start_auto_fix`: queue item `failed` and
   re-raise. Add `tests/test_delegation_planner_failure.py`. In
   `tests/test_delegation_v1_gaps.py` give the stubs `running_tasks = {}`, an exit
   code and a
   `planned` status written by the started run, not before it, and remove the
   old "timeout still posts" test (the new
   file covers the timeout).
   Verify: the new tests fail before and pass after.
   Deps: none
   Traps: run tests with a temporary HOME; #1948 edits `auto_fix_service.py`,
   rebase if it merges first. It also adds a CHANGELOG entry at the top of
   Unreleased, Fixed
   Skills: none
2. `CHANGELOG.md`: entry under Unreleased, Fixed, above the #1910 entry (not at
   the top, so it applies with #1948).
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
  already has five UP findings in the changed services; add none.

## Rollback

Revert the merge commit. No data or schema change.

## Deviations

- A retry that the monitor starts is judged also when the stopped run answered 0, and an old
  `planned` is dropped in the task's worktree too (diff review).

## Evidence

- 1 red: `pytest tests/test_delegation_planner_failure.py` with dev's code → 15 failed, 1 passed
- 1: `pytest` over the delegation, Auto-Fix and agent service tests → 498 passed
- 1: `python scripts/ratchet_lint.py --base origin/dev` → passed
- 2: 199e4d14
- O1: `pytest tests/test_delegation_planner_failure.py` → 18 passed
- O2: `pytest tests/test_delegation_planner_failure.py` → 18 passed
- O3: `pytest tests/test_delegation_planner_failure.py` → 18 passed

## Review triage

- agy-plan r1: 6 findings
- agy-plan r1 F1 [blocker] good run refused when a monitor retry ends before the runner sees it => rejected: the runner checks running_tasks every 0.1 s, so the retry would have to start run.py, run a model session and be removed by its own monitor inside one check. A retry that fails that fast is refused correctly. This is from reading the code (no race test); test_the_monitors_retry_is_the_run_that_counts passes.
- agy-plan r1 F2 [blocker] planner-only runs never free their admission slot => deferred: #1956 (a planner-only run records planned, planned_empty, generated_empty or planning (killed run) in the job-state store, and all map to running (probed with to_lifecycle_state). dev does the same with generating. Retrying the same task is still admitted, but after TFACTORY_MAX_CONCURRENT_VERIFIES such tasks other new tasks wait. The follow-up must make the end of a --stop-after-planning run record a terminal state, and look at rows already held.)
- agy-plan r1 F3 stale planned in status.json accepted after an exit 0 with no write, a copy error or a monitor timeout => fixed (apps/web-server/server/services/delegation_runner.py `_forget_planned`; tests/test_delegation_planner_failure.py `test_an_old_planned_status_does_not_count`)
- agy-plan r1 F4 the already running branch is unspecified => fixed (apps/web-server/server/services/delegation_runner.py `_run_planner`: a run already in running_tasks is joined and status.json is not touched first; tests/test_delegation_planner_failure.py `test_a_second_click_waits_for_the_running_planner`; plan/ and spec/ 2026-12-25-1951-delegation-planner-failure.md say so)
- agy-plan r1 F5 no named tests for no paid retry after a timeout and no auto-continue; MagicMock running_tasks breaks the v1 tests => fixed (plan/2026-12-25-1951-delegation-planner-failure.md Done when names the tests; tests/test_delegation_v1_gaps.py stubs now set running_tasks = {}, which the join in F4 needs)
- agy-plan r1 F6 a 60 s monitor timeout leaves the task in running_tasks and blocks retry => rejected: the monitor removes the entry when it finishes, so the 409 is temporary and the task is not stuck for good. The change does not alter running_tasks; the plan states the 409.
- agy-diff r1: 3 findings
- agy-diff r1 F1 the retry test also passes on dev => fixed (tests/test_delegation_planner_failure.py)
- agy-diff r1 F2 a retry is not judged when the stopped run answered 0 => fixed (apps/web-server/server/services/delegation_runner.py)
- agy-diff r1 F3 an old planned status in the worktree can be copied back => fixed (apps/web-server/server/services/delegation_runner.py)
