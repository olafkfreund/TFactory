---
status: approved
issue: 1866
tiers:
  1: "standard — new refusal path in the handback route and one unlink in the Evaluator, with regression tests"
  2: "light — guide, skill text and one changelog line"
reviewers:
  - agy  # plan review
  - agy  # diff review
files:
  - plan/2026-12-23-1866-handback-no-verdict.md
  - apps/backend/agents/handback/loop.py
  - apps/backend/agents/evaluator.py
  - apps/web-server/server/routes/handback.py
  - tests/test_handback_no_verdict.py
  - guides/aifactory-handback.md
  - .claude/skills/tfactory-fixloop/SKILL.md
  - CHANGELOG.md
dependencies: []
---

# Plan: a handback with no verdict is not answered "passed" (#1866)

## Why

`POST /api/handback/aifactory-complete` reads `findings/verdicts.json` as
`_read_json(...) or {}` (`routes/handback.py`, about line 377). No failures
means `passed` (`handback/loop.py`, `decide_loop`). So a missing, unreadable or
empty file answers `{"action": "passed"}` although nothing was judged.
Reproduced: the new tests fail on `origin/dev` at 33f28ef9.

Two related cases, also reproduced:

- A file whose JSON root is not an object is not handled. The route calls
  `.get` on it.
- A rerun that fails before the Evaluator leaves the earlier run's
  `verdicts.json` in place (#1852 keeps it on purpose). When that file has no
  rejects, the handback answers `passed` for the failed run.

## Proposed outcome

- **O1.** With no readable verdict, the handback answers 409 `no_verdict` with
  a reason. Nothing is changed and no cycle is counted.
- **O2.** A run that did not judge its own tests is never answered `passed`.

## Design

Decided by the manager on the owner's pre-approval of 2026-12-23.

**The answer** is HTTP 409 with
`detail = {"action": "no_verdict", "reason": ..., "task_id": ...}`, the same
shape as `checkout_failed`.

The only caller is AIFactory's `send_fix_completed`
(`apps/backend/pfactory/tfactory_client.py`, read on its `origin/dev`). It reads
the HTTP status, not `action`. Any 2xx is "sent" and is not sent again. A 4xx
other than 408, 425 and 429 is recorded in `handback_refused.json`, and the task
shows "TFactory refused" with `detail.reason`. So a 200 with a new action would
be read as accepted. No AIFactory change is needed.

**When.**

1. `verdicts.json` has no verdict: missing, unreadable, root not an object,
   `verdicts` not a list, or no row with a `test_id` and a `verdict` of `accept`, `reject`
   or `flag`. Refuse, whatever the
   run status. An empty list (`evaluated_empty`) judged nothing either.
2. The decision is `passed` and the run did not reach the Triager: the status is
   not `triaged`, `triaged_empty` or `triager_failed`, or the phase is
   `identity_mismatch` or `triager_no_candidates` (the Triager found no usable
   row; `triaged_empty` after judging candidates stays allowed). This is an allow-list. `generated_empty`,
   `planned_empty`, `stalled`, `stuck`, `*_failed` and the between-stage states
   can all sit on an earlier run's `verdicts.json`.
3. `run_evaluator` removes `findings/verdicts.json` right after its identity
   gate. A task the gate refuses is left untouched; rule 2 covers it. The
   Triager runs even after a failed Evaluator, so a leftover file would
   otherwise end as `triaged` or `triager_failed`. A rerun has already copied
   the file to `previous_run/` (#1852). The Triager then reports
   `triager_no_verdicts` and rule 1 refuses.

`findings/previous_run/` is never read (#1852). The check sits after the
`already_running` answer, so a run in flight is unchanged.

Two helpers, `has_verdicts` and `judged_this_run`, go in `handback/loop.py` next to
`failure_signature`. `decide_loop` keeps its signature.

Rejected:

- 200 with `action: no_verdict`. AIFactory records it as delivered.
- Refuse every unjudged run, rejects or not. With rejects the answer stays
  `retest` or `stuck` as today, and the #1853 tests rely on `retest` from a
  `failed` status.
- A list of failed statuses. It missed `generated_empty`, `stalled` and others.
- Add `planned`, `generated`, `evaluated` to `_ACTIVE_STATUSES`. It changes the
  answer for runs with rejects, and a dead run would answer `already_running`
  (a 2xx, "sent") for ever.
- Mark the task `stuck`. It would write state for a run that was not judged.

Not covered:

- A run that did not judge, whose leftover file has rejects, is still judged by
  it for `retest` or `stuck`, as today.
- A handback that arrives between two stages of a run with no rejects gets the
  409, and AIFactory does not send it again.
- A run that stops before the Evaluator keeps the old file on disk. Only the
  handback's status check covers it; other readers are unchanged.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 no verdict is refused and writes nothing | `test_no_readable_verdict_is_not_passed` (11 cases) | pre-merge |
| O2 an unjudged run is not `passed` | `test_unjudged_run_is_not_passed_by_a_leftover_file` (8 statuses), `test_a_triager_that_judged_nothing_is_not_passed` (2 phases), `test_evaluator_removes_an_earlier_runs_verdicts`, `test_triager_failed_keeps_this_runs_verdict`, `test_failed_run_with_rejects_still_retests` | pre-merge |

## Steps

Start after #1853 (PR #1868) has merged, from the then current `origin/dev`.
It adds a block after `decide_loop` in the same route. This change does not
overlap it. In the guide and the changelog the lines are adjacent: keep both.

1. Add the tests in `tests/test_handback_no_verdict.py` (they reuse `_seed`,
   `_call` and the autouse `_env` from `tests/test_handback_webhook.py`) and see
   them fail. Then:
   - `apps/backend/agents/handback/loop.py`: add `has_verdicts(verdicts)` and
     `judged_this_run(status)` before `decide_loop`, and list both in
     `__all__`.
   - `apps/web-server/server/routes/handback.py`, `_complete_task_locked`:
     import both. Add a local `_no_verdict(reason)` that returns the 409. Read
     `verdicts.json` without `or {}` and raise it when `has_verdicts` is false.
     In the `passed` branch raise it when `judged_this_run(status)` is false.
   - `apps/backend/agents/evaluator.py`, `run_evaluator`: unlink
     `findings/verdicts.json` after the identity gate and before the services gate.

   Verify: the test command below.
   Deps: none
   Traps: keep the check before `_advance_worktree_for_fix` and `record_cycle`.
   Skills: none
2. Documentation.
   - `guides/aifactory-handback.md`, under the `action` list: describe the 409
     `no_verdict` answer, when it happens, and that nothing changes.
   - `.claude/skills/tfactory-fixloop/SKILL.md`, "Failure modes": a missing,
     unreadable or empty file is `stuck`; report passed only for a run that
     reached the Triager.
   - `CHANGELOG.md`, `## Unreleased` / `### Fixed`: one line with (#1866).

   The endpoint is not in `apis/`, so there is no OpenAPI file to change.
   Deps: 1
   Traps: none
   Skills: none

## Tests

Run with a temporary `HOME`.

```
pytest tests/test_handback_no_verdict.py tests/test_handback_webhook.py \
  tests/test_handback_283.py tests/test_handback_loop.py \
  tests/test_handback_rerun.py tests/test_handback_send.py \
  tests/test_handback_request.py tests/test_handback_test_change_guard.py \
  tests/test_completion_owed.py tests/test_correlation_sync.py \
  tests/test_dispatch_off_loop.py tests/test_task_lock.py \
  tests/test_evaluator*.py tests/test_services_gate.py \
  tests/test_source_identity.py tests/test_source_suite.py \
  tests/test_triager_integration.py tests/test_verify_pipeline.py \
  tests/test_terminal_completion_wiring.py tests/test_ci_native_lane.py \
  tests/test_verdict_vote.py -q
```

All pass. After #1853 also run `tests/test_rerun_old_verify_job.py`.

## Rollback

Revert the commit. No data or state is migrated.

## Deviations

None yet.

## Evidence

- 1 red: `pytest tests/test_handback_no_verdict.py` on the old code → 22 failed, 2 passed
- 1: `pytest tests/test_handback_no_verdict.py` → 24 passed
- 1: `pytest` on the handback, rerun, evaluator, triager, verify and pipeline test files → 946 passed
- 2: guides/aifactory-handback.md
- O1: `pytest tests/test_handback_no_verdict.py -k no_readable_verdict` → 11 passed
- O2: `pytest tests/test_handback_no_verdict.py -k "not no_readable"` → 13 passed

## Review triage

- agy-plan r1: 3 findings
- agy-plan r1 F1 the old verdict file is removed before the identity gate => fixed (2512496926)
- agy-plan r1 F2 unknown verdict values and a run without candidates can still answer passed => fixed (2512496926)
- agy-plan r1 F3 a handback between two stages is refused and never sent again => rejected: named under Not covered; answering already_running would keep a dead run running for ever
- agy-diff r1: 2 findings
- agy-diff r1 F1 a test id of 0 would be refused => fixed (6453791577)
- agy-diff r1 F2 the tests do not assert that no cycle is counted => fixed (6453791577)
