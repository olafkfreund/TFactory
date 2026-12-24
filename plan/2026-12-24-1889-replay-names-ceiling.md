---
status: draft
issue: 1889
tiers:
  1: "standard — local logic in the status write and the completion builder, with regression tests"
  2: "light — changelog line and one guide paragraph"
reviewers:
  - agy (plan)  # read-only review of the draft; step 1 is not light
  - agy (diff)  # another provider than the implementer
files:
  - apps/backend/agents/workspace_status.py
  - apps/backend/agents/verify_workspace.py
  - apps/backend/agents/triager.py
  - tests/test_replay_ceiling.py
  - tests/test_verify_workspace.py
  - CHANGELOG.md
  - docs/completion-event-envelope.md
  - plan/2026-12-24-1889-replay-names-ceiling.md
dependencies: []
---

# Plan: a replayed completion keeps the token-ceiling stop (#1889)

Follow-up to `plan/2026-12-23-1718-ceiling-in-completion.md` (#1718 O4), which
named this gap and left it out.

## Why

`run_guard.ceiling_exceeded` measures against a baseline kept in the memory of
the process that ran the task (`run_guard._BASE`). The reason is not stored
with the result. `workspace_status.replay_completions` builds the event again
in another process. There the first check sets a new baseline, so the ceiling
is never exceeded.

Reproduced on `origin/dev` (8890cedd): the replayed event says `success` where
the run was stopped by the ceiling. Two ways, both tested:

- an in-process run whose direct post failed, without the outbox;
- a packed run restored while no webhook was set. `completion_id` stays in
  `status.json`. The push-back marker with the reason is not restored.

## Proposed outcome

- **O1.** An event sent again from another process has the same `outcome` and
  `halt_reason` as the first report of a ceiling stop.
- **O2.** The same holds for a packed run restored with no webhook set.
- **O3.** A stored reason never applies to a later result of the same task.

## Design

Store the reason with the result, in the process that has the baseline.

- `write_status_patch` already mints `completion_id` for a new final result.
  In the same locked, atomic write it now asks `ceiling_exceeded`. If the run
  is over, it stores `completion_ceiling = {"id": <completion_id>, "reason": ...}`.
- The builder (non-archived path) uses the stored reason first, then the live
  check as before. The stored reason counts only when the status is final and
  its `id` equals `completion_id`. So a rerun needs no clearing code, and an
  older image that mints a new id cannot inherit it.
- `status.json` comes back from the sandbox in a packed run. The reader accepts
  only the exact `run_guard` sentence, with the same rule as the push-back
  marker. The field can only turn a result into a failure.
- `status.json` travels in the restored archive, so the no-webhook restore
  normally has the field. Two cases lack it: a Job on an older image (rolling
  deploy), and a run that goes over only after its final status write. Both have
  the reason in the push-back marker, which is not restored. So a restore
  without a receipt copies the marker reason into the archived `status.json`,
  under its `completion_id`, when no valid reason is stored there. This is the
  reason the published path would report.
- The event format does not change: same `halt_reason` text. CFactory and
  AIFactory need nothing. An old status file has no field and behaves as before.
  No migration.

Decided by the manager on the owner's pre-approval of 2026-12-23: the reason
goes in `status.json`, tied to the event id. #1718 rejected a plain status field
because a rerun would inherit it. The id removes that problem.

Rejected:

- Persisting the baseline: more state, and a replay would compute again from
  later usage. A replay must repeat the first report, not compute a new one.
- Restoring the push-back marker: it vouches for one archive only, and it does
  nothing for the in-process case.
- Storing the whole first envelope: a larger change for one field.

Known limits, accepted:

- A result already unsent when this ships has no stored reason.
- The control-plane reaper's own write (`verify_dispatch`, `status="failed"`)
  is not changed. That process has no run baseline, and the result is already a
  failure.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 a replay repeats the first report | `pytest tests/test_replay_ceiling.py -k new_process` | pre-merge |
| O2 the no-webhook restore is covered | `pytest tests/test_verify_workspace.py -k without_a_webhook` | pre-merge |
| O3 a stored reason never applies to a later result | `pytest tests/test_replay_ceiling.py -k own_result` | pre-merge |

## Steps

The tried diff applies with `git apply` (manager's scratch file `tf1889.patch`).
The steps below are complete without it.

1. Store and read the reason, tests first.
   - New `tests/test_replay_ceiling.py`:
     - `test_a_replay_in_a_new_process_repeats_the_first_report[500, 5]`:
       ceiling 100; `triager._deliver_completion` records payloads and fails the
       first send; baseline with `run_guard.ceiling_exceeded`, spend, then
       `ws.write_status_patch(spec, "triager", status="triaged",
       verdicts_count=1, accepted_count=1)`; clear `run_guard._BASE`; call
       `ws.replay_completions(root)`. Both events have the same id, outcome and
       `halt_reason`. The spec is at `root/workspaces/p/specs/s` and has a
       `correlation_key`.
     - `test_a_stored_reason_only_speaks_for_its_own_result`: a newer
       `completion_id`, a non-final status (`evaluating`) and a reason that is
       not the ceiling sentence are all ignored by
       `triager._build_completion_envelope`.
     - `test_a_later_status_write_does_not_add_a_reason`: first reported under
       the ceiling, then over it; a `phase`-only write stores no reason.
   - `tests/test_verify_workspace.py` (end): add
     `test_a_ceiling_stop_restored_without_a_webhook_is_named_on_replay[late]`.
     Run the real pipeline `main` through `_run_pipeline_main`, writing the
     final status with `write_status_patch(..., notify=False)`; when `late`,
     spend past the ceiling only after that write; clear the baseline; `_sweep`
     without `publish`; `ws.replay_completions(data_root)`.
   - `apps/backend/agents/workspace_status.py`, `write_status_patch`
     (lines 128-165): read `owed = status.get("completion_id")` before
     `owe_completion`; if the id changed, call a new `_record_ceiling(spec_dir,
     status)`. That helper imports `agents.run_guard.ceiling_exceeded` lazily
     and sets `status["completion_ceiling"]` when it returns a reason.
   - `apps/backend/agents/verify_workspace.py`, `pushed_back_ceiling`
     (lines 376-383): move the `_CEILING_REASON` check into
     `_ceiling_sentence(reason)`. Add `recorded_ceiling(status)`: return the
     sentence only when `status["status"]` is in `FINAL_STATUSES` (add it to the
     existing `agents.workspace_status` import) and the record's `id` equals
     `status.get("completion_id")`.
   - Same file, `_leave_one_announcer`: when `stage_completion` is `None`, the
     archived status has a `completion_id`, `pushed_back_ceiling(src)` gives a
     reason and `recorded_ceiling(doc)` gives none, write
     `completion_ceiling = {id, reason}` into `src/status.json` before the copy.
   - `apps/backend/agents/triager.py`, `_build_completion_envelope`
     (lines 890-897): the non-archived branch becomes
     `recorded_ceiling(status) or ceiling_exceeded(spec_dir)`.
   → verify by `pytest tests/test_replay_ceiling.py tests/test_verify_workspace.py`
   Deps: none
   Traps: keep the `agents.verify_workspace` import inside the function
   (`triager` is imported at top level by others). Run tests with a temporary
   `HOME`.
   Skills: none
2. Documentation.
   - `CHANGELOG.md`, `## Unreleased` / `### Fixed`: "A completion sent again
     from another process, for example after a web-server restart, still names a
     token-ceiling stop instead of reporting `success` (#1889)".
   - `docs/completion-event-envelope.md`, `### Token ceiling (#1510)` (lines
     173-178): add that the reason is also stored in `status.json`
     (`completion_ceiling`) under the result's event id, so a send repeated from
     another process names it (#1889).
   → verify by reading the diff
   Deps: 1
   Traps: none
   Skills: none

## Tests

`pytest tests/test_replay_ceiling.py tests/test_verify_workspace.py
tests/test_completion_owed.py tests/test_web_completion_relay.py
tests/test_completion_outbox.py tests/test_completion_envelope.py` → all pass.

Trial on a copy: on old code the new tests give 5 failures (the replay says
`success`; the record does not exist). The later-write test passes there and
fails when the new-id gate is removed. With the fix the list above gives 172
passed. A wider related run, every `tests/test_*.py` that names the touched
modules or the completion outbox and replay, gave 793 passed.

## Rollback

Revert the commit. A stored `completion_ceiling` field is then ignored.

## Deviations

## Evidence

## Review triage
