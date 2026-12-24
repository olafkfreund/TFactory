---
status: approved
issue: 1889
tiers:
  1: "standard — local logic in the status write and the completion builder, with regression tests"
  2: "light — changelog line and one guide paragraph"
reviewers:
  - agy (plan)  # read-only review of the draft; step 1 is not light
  - agy (diff)  # another provider than the implementer
files:
  - apps/backend/agents/workspace_status.py
  - apps/backend/agents/run_guard.py
  - apps/backend/usage.py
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

**Write.** `write_status_patch` already mints `completion_id` for a new final
result. In the same locked, atomic write it now asks `ceiling_exceeded`. If the
run is over, it stores
`completion_ceiling = {"id": <completion_id>, "reason": ...}`.

**Same usage as the first report.** The check judges the status that is about to
be written, not the file on disk. A caller may pass `usage` with the final
status. The first report reads the file after the write, so it sees that usage.
The stored reason must see it too. `ceiling_exceeded` and
`usage_block_from_status` therefore take an optional `status`. No caller passes
`usage` today. A test does.

**Read.** `recorded_ceiling(status)` returns the reason only when all of these
hold. Anything else is ignored, with no exception:

- the status is final;
- `completion_id` is a non-empty string;
- the record is a dict and its `id` equals `completion_id`;
- the reason is the exact `run_guard` sentence.

The builder (non-archived path) uses the stored reason first, then the live
check. A rerun needs no clearing code. An older image that mints a new id cannot
inherit the reason. `status.json` comes back from the sandbox in a packed run,
so the field can only turn a result into a failure.

**Restore.** The archived `status.json` normally carries the field. Two cases
lack it: a Job on an older image, and a run that goes over only after its final
status write. Both have the reason in the push-back marker, which is not
restored. So a restore without a receipt copies the marker reason into the
archived `status.json`, under its `completion_id`. It does not replace a valid
stored reason. A restore with a receipt removes `completion_id` and
`completion_ceiling` together.

The event format does not change. CFactory and AIFactory need nothing. An old
status file has no field and behaves as before. No migration.

Decided by the manager on the owner's pre-approval of 2026-12-23:

1. The reason goes in `status.json`, tied to the event id. #1718 rejected a
   plain status field because a rerun would inherit it. The id removes that.
2. `recorded_ceiling` accepts only a dict record whose `id` is a non-empty
   string equal to a non-empty `completion_id`, and an exact sentence. Anything
   else is ignored without an exception. Wherever a restore removes
   `completion_id`, it removes `completion_ceiling` too.
3. The stored reason is computed from the status about to be written. Writing
   first and checking after would need a second write, and another process could
   send between the two.

Rejected:

- Persisting the baseline: more state, and a replay would compute again from
  later usage. A replay must repeat the first report.
- Restoring the push-back marker: it vouches for one archive only, and it does
  nothing for the in-process case.
- Storing the whole first envelope: a larger change for one field.
- Refusing `usage` in `write_status_patch`: a new rule to enforce, and more
  code than passing the status.

Known limits, accepted:

- A result already unsent when this ships has no stored reason.
- In one process, tokens may be recorded after the final status write and before
  the first send. The first report then names the ceiling and a replay may not.
  A restore covers this from the marker.
- The control-plane reaper's own write (`verify_dispatch`, `status="failed"`)
  is not changed. That process has no run baseline, and the result is already a
  failure.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 a replay repeats the first report | `pytest tests/test_replay_ceiling.py -k new_process` | pre-merge |
| O2 the no-webhook restore is covered | `pytest tests/test_verify_workspace.py -k without_a_webhook` | pre-merge |
| O3 a stored reason never applies to a later result | `pytest tests/test_replay_ceiling.py -k "own_result or bad_stored or final_status or later_status"` | pre-merge |

## Steps

The tried diff applies with `git apply` (manager's scratch file `tf1889.patch`).
The steps below are complete without it.

1. Store and read the reason, tests first.
   - New `tests/test_replay_ceiling.py`. Ceiling 100. `sent` fakes
     `triager._deliver_completion`: it records payloads and fails the first one.
     `_run(tmp_path, tokens, **fields)` makes a spec at
     `root/workspaces/p/specs/s` with a `correlation_key`, sets the baseline,
     spends, and writes `status="triaged"` through `write_status_patch`.
     - `test_a_replay_in_a_new_process_repeats_the_first_report[500, 5]`: clear
       `run_guard._BASE`, replay. Same id, outcome and `halt_reason`.
     - `test_a_bad_stored_reason_is_ignored` (8 cases): a newer id, another
       sentence, `id` null, `""` or `7`, and a record that is a string, a list
       or null. `recorded_ceiling` returns None.
     - `test_a_stored_reason_needs_a_final_status` (3 cases): `evaluating`,
       null, and a list.
     - `test_a_stored_reason_only_speaks_for_its_own_result`: the envelope of
       the unchanged status names the ceiling. With a newer id it does not.
     - `test_usage_written_with_the_final_status_is_counted`: run under the
       ceiling, pass `usage` of 500 tokens in the same write as the status. The
       first report and the replay both name the ceiling.
     - `test_a_published_restore_drops_the_id_and_the_reason` (id `r1` and
       null): `_leave_one_announcer` with a receipt leaves neither field.
     - `test_a_published_restore_with_nothing_to_drop_leaves_the_file`: the
       file keeps its bytes.
     - `test_a_restore_keeps_the_stored_reason_over_the_marker`.
     - `test_a_restore_without_a_marker_reason_adds_nothing`.
     - `test_a_later_status_write_does_not_add_a_reason`: first reported under
       the ceiling, then over it. A `phase` write stores no reason.
   - `tests/test_verify_workspace.py` (end): add
     `test_a_ceiling_stop_restored_without_a_webhook_is_named_on_replay[late]`.
     Run the real pipeline `main` through `_run_pipeline_main`. Write the final
     status with `write_status_patch(..., notify=False)`. When `late`, spend
     past the ceiling only after that write. Clear the baseline, `_sweep`
     without `publish`, then `ws.replay_completions(data_root)`.
   - `apps/backend/usage.py`, `usage_block_from_status`: add
     `status: dict | None = None`. Read the file only when it is None.
   - `apps/backend/agents/run_guard.py`, `ceiling_exceeded`: add the same
     optional `status` and pass it on.
   - `apps/backend/agents/workspace_status.py`, `write_status_patch`: read
     `owed = status.get("completion_id")` before `owe_completion`. If the id
     changed, call a new `_record_ceiling(spec_dir, status)` before
     `write_json_atomic`. The helper imports `ceiling_exceeded` lazily, calls
     `ceiling_exceeded(spec_dir, status)` and sets
     `status["completion_ceiling"]` when it returns a reason.
   - `apps/backend/agents/verify_workspace.py`: move the `_CEILING_REASON` check
     of `pushed_back_ceiling` into `_ceiling_sentence(reason)`. Add
     `recorded_ceiling(status)` with the four rules under Design. Test the
     status as `str(status.get("status")) not in FINAL_STATUSES`, so a planted
     list cannot raise. Import `FINAL_STATUSES` from `agents.workspace_status`.
   - Same file, `_leave_one_announcer`. With a receipt: pop `completion_id` and
     `completion_ceiling`, and write only if either had a value. Without one:
     if `pushed_back_ceiling(src)` gives a reason and `recorded_ceiling(doc)`
     gives none, set `completion_ceiling` with `doc.get("completion_id")` and
     write `src/status.json` before the copy. A missing id makes a record that
     the reader ignores.
   - `apps/backend/agents/triager.py`, `_build_completion_envelope`: the
     non-archived branch becomes
     `recorded_ceiling(status) or ceiling_exceeded(spec_dir)`.
   red: `pytest tests/test_replay_ceiling.py tests/test_verify_workspace.py`
   on the old code: 18 failed, 77 passed
   → verify by the same command: 95 passed
   Deps: none
   Traps: keep the `agents.verify_workspace` import inside the function
   (`triager` is imported at top level by others). Run tests with a temporary
   `HOME`.
   Skills: none
2. Documentation.
   - `CHANGELOG.md`, `## Unreleased` / `### Fixed`: "A completion sent again
     from another process, for example after a web-server restart, still names a
     token-ceiling stop instead of reporting `success` (#1889)".
   - `docs/completion-event-envelope.md`, `### Token ceiling (#1510)`: add that
     the reason is also stored in `status.json` (`completion_ceiling`) under the
     result's event id, so a send repeated from another process names it (#1889).
   → verify by reading the diff
   Deps: 1
   Traps: none
   Skills: none

## Tests

`pytest tests/test_replay_ceiling.py tests/test_verify_workspace.py
tests/test_completion_owed.py tests/test_web_completion_relay.py
tests/test_completion_outbox.py tests/test_completion_envelope.py` → 187 passed.

Trial on a copy:

- On the old code, 18 of the 23 new tests fail. The other 5 describe behaviour
  that must not change.
- With one guard removed at a time, at least one test fails each time: final
  status, `str()`, id type, empty id, dict check, id match, exact sentence,
  popping the reason, no write when nothing is popped, no marker reason, keeping
  the stored reason, the marker copy, the status passed to the check (three
  places), the new-id gate, and the builder using the stored reason.
- A wider run of the 32 `tests/test_*.py` files that name the touched modules or
  functions: 902 passed.

## Rollback

Revert the commit. A stored `completion_ceiling` field is then ignored.

## Deviations

## Evidence

- 1 red: `pytest tests/test_replay_ceiling.py tests/test_verify_workspace.py` with the code of dev → 18 failed, 77 passed
- 1: 9bc1dedb61
- 1: `pytest tests/test_replay_ceiling.py tests/test_verify_workspace.py` → 95 passed
- 1: `pytest` on the 56 test files that name the changed modules → 1594 passed
- 2: docs/completion-event-envelope.md
- O1: `pytest tests/test_replay_ceiling.py -k new_process` → 2 passed
- O2: `pytest tests/test_verify_workspace.py -k without_a_webhook` → 2 passed
- O3: `pytest tests/test_replay_ceiling.py -k "own_result or bad_stored or final_status or later_status"` → 14 passed

## Review triage

- agy-plan r1: 3 findings
- agy-plan r1 F1 [blocker] high [plan/2026-12-24-1889-replay-names-ceiling.md:133-138]: `recorded_ceiling(status)` is specified to match `record["id"] == status.get("completion_id")` and index `sta => fixed (6e52afbd03)
- agy-plan r1 F2 medium [plan/2026-12-24-1889-replay-names-ceiling.md:128-132]: `_record_ceiling(spec_dir, status)` calls `run_guard.ceiling_exceeded(spec_dir)` inside `write_status_patch => fixed (6e52afbd03)
- agy-plan r1 F3 low [plan/2026-12-24-1889-replay-names-ceiling.md:97,111-114]: As described in Step 1, `test_a_stored_reason_only_speaks_for_its_own_result` (proving O3) only asserts neg => fixed (6e52afbd03)
- agy-plan r2: 3 findings
- agy-plan r2 F1 First-round findings: All three answers match the code. => fixed (10563be6e1)
- agy-plan r2 F2 Can a replay still report a better result than the first report? Only in the narrow in-process window explicitly accepted in the plan (tokens recorded after the final `wr => fixed (10563be6e1)
- agy-plan r2 F3 Can a replay report a wrong failure for a good run? No path introduced by the plan does so: a rerun or older image minting a new `completion_id` invalidates any prior `co => fixed (10563be6e1)
- agy-diff r1: 0 findings
