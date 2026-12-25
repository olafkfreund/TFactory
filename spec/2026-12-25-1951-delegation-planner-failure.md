---
status: approved
issue: 1951
intent: intent/2026-12-25-1951-delegation-planner-failure.md
---

# Spec: Delegation stops when the planner fails (#1951)

Decided by the manager on the owner's pre-approval of 2026-12-23.

## Design

The judgement is in `services/delegation_runner.py`, the one path both callers
use. `services/agent_service.py` gets two small changes for a planner-only run.

0. A planner-only run sets `TFACTORY_AUTO_GENERATE=0` and is not
   auto-continued. Without the first, `run_planner` starts Gen-Functional, which
   writes `status: generating` over `planned` before `asyncio.run` cancels it,
   so every good plan would be refused. Without the second, the monitor restarts
   `run.py` without `--stop-after-planning` for the pending subtasks; that run
   cannot build (#1114) and can overwrite `delegated`.
   A delegation for a task that already has a run in `running_tasks` starts
   nothing: it waits for that run and judges it, without touching `status.json`
   first.
1. After the planner process ends, wait (at most 60 s) until the process monitor
   has let go of it (`running_tasks[task_id] is not proc`). The monitor copies
   the worktree files into the spec folder first and writes its own end state
   before it lets go, so the runner reads this run's files and writes after it.
   If the run failed and the monitor put a retry in its place (profile failover,
   model fallback), wait for and judge the retry. On timeout, set the run's
   `attempt` to 2 before the kill, so the monitor starts no retry for it.
2. The run succeeded only if it did not time out, the exit code is 0 and
   `status.json` says `planned`. The exit code alone is not enough:
   `cli/build_commands.py` ignores the result of `run_planner`, so a failed
   session (`planner_failed`) and an empty plan (`planned_empty`) exit 0. Any
   other status fails closed, including a source halt or a services halt. The status
   must be this run's: before the start the runner drops a `planned` left in the
   main `status.json` by an earlier run.
3. On failure: no comment, no assignment. Write an error entry to the task log,
   set the planning phase to `failed` (this carries the state: the task list
   shows it as needing review with errors), set the plan status too (only
   possible when a plan with phases exists), emit `human_review` / `errors`, and
   raise `PlannerFailedError(reason)`. An exception while starting or waiting
   for the planner is a failure too.
4. `routes/execution.py` answers 502 with the reason. `start_auto_fix` marks the
   queue item `failed` with the reason; the issue's Auto-Fix button already
   shows it and offers a retry.

The reason is fixed text. The planner's own error text goes to the task log
only, never into an HTTP answer.

## Alternatives rejected

- Check only the exit code: misses the two most likely failures.
- Make `run.py` exit non-zero: changes the CLI and the monitor's retry paths,
  and still needs the empty-plan check.
- Check only that `test_plan.json` has subtasks: a plan left by an earlier run
  would pass.
- Call `_sync_worktree_files` from the runner: the monitor would still write
  "completed" over the failure afterwards.
- Return a `failed` dict instead of raising: every caller reads `delegatedAt`.

## Risks

- A planner that succeeds but leaves another status now blocks delegation. It
  fails closed and can be retried.
- If the monitor takes more than 60 s, the run is judged on what was copied by
  then. Without this run's `planned` it is refused and can be retried.
- Not covered: see "Not covered" in the plan.

## Verification

- O1: `tests/test_delegation_planner_failure.py`, one case per end, plus the
  monitor's retry and a second delegation during a run.
- O2: the same file: task log, queue item, 502 answer, second run.
- O3: the same file, with the real agent service, monitor and `run_planner`;
  only the model calls are faked.
