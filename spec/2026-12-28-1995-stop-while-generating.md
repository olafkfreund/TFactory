---
status: approved
issue: 1995
intent: intent/2026-12-28-1995-stop-while-generating.md
---

# Spec: Stop also ends a run that is writing its tests

Decided by the manager on the owner's pre-approval of 2026-12-23.

## Design

- The task of `schedule_gen_functional` gets the name `generator:<spec_dir>`.
- `stop_planner` cancels every live planner and generator of the spec, with the same bounded wait and answers.
- A generator's stop stands from the moment of the cancel, because its session can swallow the cancel:
  its status writes are dropped and it raises `CancelledError` before and after each agent session.
  The set of stopped tasks moves to `workspace_status.py`, which both stages import.
- The final status is the planner's: `planner_failed`, phase `stopped`. Rerun, re-ingest and the
  portal already read it.
- `live_planner` also reports a generator whose stop is accepted, so rerun and re-ingest wait for it.
- A planner that outruns the stop and has started a generator: that generator is stopped.
- A generator that has already written its outcome (any status other than pending,
  planning, planned or generating) only hands over to the next stage. The stop leaves
  it and its status alone.

## Alternatives rejected

- `gen_functional_failed` with phase `stopped`: rerun and re-ingest would each have to learn it.
- `task.cancelling()` instead of the set: a library that does not uncancel its own cancel would look like a stop.

## Risks

The answer for a stopped generator still says "Planner stopped". The evaluator and triager cannot be
stopped in-pod, as before. A stop only finds tasks of this server process.

## Verification

- O1 to O3: `tests/test_stop_during_generation.py`, with the real planner and generator and stand-ins for the agent session
