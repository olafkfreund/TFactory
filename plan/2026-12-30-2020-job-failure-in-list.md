---
status: approved
issue: 2020
tiers:
  1: "standard - new status key written by the restore, with regression tests"
  2: "standard - one outcome rule used in three places, with regression tests"
reviewers:
  - codex (plan)   # second view on when the key may speak
  - codex (diff)   # the implementer's blind spots
files:
  - plan/2026-12-30-2020-job-failure-in-list.md
  - apps/backend/agents/verify_workspace.py
  - apps/backend/agents/verify_dispatch.py
  - apps/backend/agents/triager.py
  - apps/web-server/server/routes/tfactory_tasks.py
  - tests/test_verify_workspace.py
  - CHANGELOG.md
dependencies: []
---

# Plan: the task list says when a verify Job failed after a good verdict

## Why

A packed verify Job can write a good verdict and then end badly (for example at a
limit). The restore passes `job_succeeded=False` only to the completion event, so
`build_archived_completion` sends `failure` / `verify_job_failed`. Nothing on the
control plane records it. The task list and detail answer (`_derived_outcome`) read
`status.json` and the findings, and say `success` or `human_review` for the same run.
Checked on `dev` at `abb09c72`: for a `triaged` status with one accepted verdict the
event says `failure` and `_derived_outcome` says `success`.

## Proposed outcome

- **O1.** The task list and detail answer give the same `outcome` and `halt_reason`
  as the event for a run whose verify Job failed, when the list can judge the run
  (`triaged`, `triaged_empty` or `triager_failed`, with a `verdicts_count`). Other
  runs show no outcome, as today.
- **O2.** A result owed by the control plane (no webhook at restore time) says the
  same when it is sent later.
- **O3.** A later run of the same task does not inherit the failure.

## Design

The restore writes one key into the restored `status.json`:
`restored_job_failed`, whose value is the `completion_id` the result still carries
(`null` when the restore announced it and dropped the id). The key speaks only while
`status.get("completion_id")` equals that value. A later final result owes a new id
(`owe_completion`), so it is silent for it. This one key covers the announced and the
owed case. Every restore first removes an older key, so a packed status from an
earlier run, or one the Job wrote itself, cannot speak.

The archived event never reads the key. It is built from the status dict read before
the restore cleaned the file, so that dict can still hold a stale or Job-written key.
`build_archived_completion` has `job_succeeded` itself.

The rule "a failed Job turns any other outcome into `failure`" moves into one triager
helper, used by the archived event, the later (owed) event and the routes.

Rejected:

- A separate file in `findings/`: the Job can write there, and a rerun would need
  its own cleanup.
- A second key like `completion_ceiling` plus `restored_ceiling`: one key is enough.

Risk: the key comes back from the sandbox. A forged key can only be removed by the
restore, or make a result `failure`. It can never turn one into a success.

Not changed: a reaped row still counts as a succeeded Job (`verify_dispatch.py`,
the `reaped` rule), and a co-mounted Job (no `workspace_uri`) is not restored, so
its event and the list already read the same status.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 list and event agree | `test_the_task_list_names_a_failed_job_as_the_event_does` | pre-merge |
| O2 the owed send agrees | `test_a_restore_without_a_webhook_records_the_failed_job` | pre-merge |
| O3 no inherited failure | `test_a_restore_drops_an_earlier_failed_job`, and the rerun part of the O2 test | pre-merge |

## Steps

1. Record the failure at restore.
   - `apps/backend/agents/verify_workspace.py`: next to `restored_ceiling` (line 407)
     add `restored_job_failed(status) -> bool`:
     `"restored_job_failed" in status and status["restored_job_failed"] == status.get("completion_id")`.
   - Same file, `_leave_one_announcer` (lines 574-594): add keyword
     `job_succeeded: bool = True`. Keep a copy of the document as read. Always pop
     `restored_job_failed`. Keep the ceiling logic. After it, when
     `not job_succeeded and str(doc.get("status")) in FINAL_STATUSES`, set
     `doc["restored_job_failed"] = doc.get("completion_id")`. Write only when the
     document differs from the copy (this replaces the early returns).
   - Same file, `restore_spec_from_workspace`: add `job_succeeded: bool = True` to the
     signature (line 637) and pass it at the call (line 711).
   - `apps/backend/agents/verify_dispatch.py`, `_restore_current_packed_spec`
     (line 2131): pass `job_succeeded=job_succeeded` to `restore_spec_from_workspace`,
     with and without `publish`.
   - `tests/test_verify_workspace.py` (helpers `_pack`, `_job_runs`, `_TERMINAL`,
     `_packed_rows`, `_sweep`):
     - `test_a_restore_without_a_webhook_records_the_failed_job`: delete
       `TFACTORY_COMPLETION_WEBHOOK`, Job status `_TERMINAL` plus
       `completion_id: "owed-1"`, row `stuck`, `publish=False`. The restored status
       has `restored_job_failed == "owed-1"`.
     - `test_a_restore_drops_an_earlier_failed_job`: Job status carries
       `"restored_job_failed": null`, row `done`, `publish=True`. The restored status
       has no such key, and the one queued event says `success`.
   -> verify: both tests fail before the change and pass after it;
   `tests/test_replay_ceiling.py` still passes.
   Deps: none
   Traps: a status that is not final (`keep_unfinished`) or missing must not be
   written; the ceiling tests expect an untouched file when nothing changes
   Skills: none

2. Read it where the outcome is derived.
   - `apps/backend/agents/triager.py`: above `build_archived_completion` (line 1035)
     add `failed_job_outcome(outcome, halt_reason)`: return them unchanged when
     `outcome == "failure"`, else `"failure"` and the present sentence, assigned as
     `halt_reason = "verify_job_failed: Job ended without a valid verdict"`.
     Use it in `build_archived_completion` when `not job_succeeded`, and set
     `halt_reason` in the payload only when it is not `None`.
   - Same file, `_build_completion_envelope` (the `not archived` guard is required,
     see Design): after the ceiling rule (line 918), when
     `not archived and restored_job_failed(status)`, apply `failed_job_outcome`
     (import `restored_job_failed` with `recorded_ceiling`, line 910).
   - `apps/web-server/server/routes/tfactory_tasks.py`, `_derived_outcome`: import
     both names with the other backend imports (lines 206-215) and apply the same
     after the ceiling rule (line 227), before the gates.
   - `tests/test_verify_workspace.py`:
     - `test_the_task_list_names_a_failed_job_as_the_event_does`, with
       `packed_completion`, row `stuck`, `publish=True`, parametrized with and without
       a gating `findings/criterion_conflict.json` written in the spec before `_pack`.
       Assert the queued event (built by `build_archived_completion`) says `failure` /
       `verify_job_failed: ...`, and `_derived_outcome(spec, restored_status)` returns
       the same two values. Import it from `server.routes.tfactory_tasks` after
       `monkeypatch.syspath_prepend` of `apps/web-server`, as near line 128.
     - Extend the step 1 webhook test (add `correlation_key: 42` to its Job status).
       Send the owed result for real, as
       `test_a_ceiling_stop_restored_without_a_webhook_is_named_on_replay` does:
       monkeypatch `triager._deliver_completion` to collect events and call
       `ws.replay_completions(data_root)`. Exactly one event, `id == "owed-1"`,
       `failure` / `verify_job_failed: ...`, and `_derived_outcome` says the same.
       Then `ws.write_status_patch` to `pending` and back to `triaged`
       (`notify=False`), and `_derived_outcome` says `success`.
   - `CHANGELOG.md`, under `## Unreleased`, `### Fixed`: "The task list and task
     detail say `failure` with `verify_job_failed` when a verify Job failed after it
     wrote a good verdict, as the completion event does (#2020)."
   -> verify: the two extended tests fail before the change and pass after it.
   Deps: 1
   Traps: `tests/test_gate_honesty.py` finds verdict rules by scanning `triager.py`
   for a `halt_reason = "<rule>: ..."` literal, so the sentence stays in that file
   Skills: none

## Tests

Run from the worktree, only through `t2.sh`:

`tests/test_verify_workspace.py tests/test_replay_ceiling.py tests/test_gate_honesty.py tests/test_verify_dispatch.py tests/test_tfactory_routes_tasks.py`

All pass.

## Rollback

Revert the commit. A leftover `restored_job_failed` key in a `status.json` is then
ignored.

## Deviations

- Step 2: `_derived_outcome` also names `identity_mismatch` for a `triager_failed` result with that
  phase, as the event does. The design missed this reason; without it O1 is false for a failed Job
  whose archive was refused. A refused archive of a Job that succeeded gets the reason too.
- Step 2: the check in `_build_completion_envelope` is a conditional expression, not an `if`: the lint ratchet allows no
  further branch there. Same behaviour.

## Evidence

- 1 red: `t2.sh venv-tf <out> tests/test_verify_workspace.py` (old code) → 2 failed, 169 passed: `KeyError: 'restored_job_failed'`; `'restored_job_failed' not in status` false
- 1: `t2.sh venv-tf <out> tests/test_verify_workspace.py tests/test_replay_ceiling.py` → 192 passed
- 2 red: `t2.sh venv-tf <out> tests/test_verify_workspace.py` (after step 1) → 3 failed, 170 passed: owed test `'success' == 'failure'`; list test says `success` / `human_review` where the event says `failure`
- 2: `MINE= t2.sh venv-tf <out> tests/test_verify_workspace.py tests/test_replay_ceiling.py tests/test_gate_honesty.py` → 207 passed
- O1: `test_the_task_list_names_a_failed_job_as_the_event_does` (both cases) → passed in the 207 run
- O2: `test_a_restore_without_a_webhook_records_the_failed_job` → passed in the 207 run
- O3: `test_a_restore_drops_an_earlier_failed_job` and the rerun part of the O2 test → passed in the 207 run
- tests: `t2.sh venv-tf <out> tests/test_verify_dispatch.py tests/test_tfactory_routes_tasks.py` → 264 passed
- review round red: `t2.sh venv-tf <out> tests/test_verify_workspace.py` with the new `identity` case → 1 failed, 173 passed: the list has no `halt_reason`, the event says `identity_mismatch`
- after the review fix: `t2.sh venv-tf <out> tests/test_verify_workspace.py tests/test_replay_ceiling.py tests/test_gate_honesty.py` → 208 passed; `tests/test_verify_dispatch.py tests/test_tfactory_routes_tasks.py` → 264 passed
- lint: `ruff check` and `ruff format --check` on the changed Python files → clean, except I001 in `tfactory_tasks.py` line 61, which `HEAD` has too

## Review triage

- codex-plan r1: 6 findings
- codex-plan r1 F1 the archived event can read a stale or Job-written `restored_job_failed` from the old status dict => fixed (Design; step 2 `not archived` guard; step 1 test asserts `success`)
- codex-plan r1 F2 the O2 test does not use the real owed send => fixed (step 2, `replay_completions`)
- codex-plan r1 F3 O1 promises more than the list can judge => fixed (O1)
- codex-plan r1 F4 `keep_unfinished` with a bad timestamp would get the key => rejected: the Job did fail and the status is final, so `failure` is right
- codex-plan r1 F5 store `true` and pop it in `owe_completion` instead => rejected: same result and size, but it changes a shared writer with four callers
- codex-plan r1 F6 the fail-before and pass-after claims are not yet proven => rejected: nothing is built yet; each step's verify line proves them
- codex-diff r1: 1 findings
- codex-diff r1 F1 the list and detail omit `identity_mismatch` for a failed Job whose archive was refused, the event names it => fixed (60b827a5)
