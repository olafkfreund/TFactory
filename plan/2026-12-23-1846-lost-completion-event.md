---
status: approved
issue: 1846
spec: spec/2026-12-23-1846-lost-completion-event.md
tiers:
  1: "heavy — concurrency: what is sent, in what order, and what survives a kill"
  2: "heavy — decides when a completion event is given up"
  3: "heavy — every other writer of a final result, two of which decide task failure"
  4: "heavy — concurrency between the packed receipt and the replay; a mistake sends twice or never"
reviewers:
  - codex (plan)  # one read-only review of the draft; all steps are heavy
  - codex (diff)  # another provider than the implementer
files:
  - apps/backend/agents/workspace_status.py
  - apps/backend/agents/triager.py
  - apps/backend/agents/completion_outbox.py
  - apps/web-server/server/background/completion_relay.py
  - apps/backend/agents/liveness.py
  - apps/backend/agents/liveness_sweep.py
  - apps/backend/agents/tools_pkg/tools/task_control.py
  - apps/web-server/server/routes/handback.py
  - apps/backend/agents/verify_dispatch.py
  - apps/backend/agents/verify_workspace.py
  - tests/test_completion_owed.py  # new
  - tests/test_completion_outbox.py
  - tests/test_handback_webhook.py
  - tests/test_verify_dispatch.py
  - plan/2026-12-23-1846-lost-completion-event.md
dependencies: []
---

# Plan: a saved final result is always announced (#1846)

A result is saved in `status.json` and announced afterwards. A kill in between,
or a failed send, loses the event. Each repeat gets a new id. CFactory drops a
repeat only by the event `id`.

Rules:

- `status.json` is the queue: the write that saves a final result sets
  `completion_id` (uuid4); `completion_sent` gets it once a receiver accepts.
- Final: `TERMINAL_STATUSES`, `evaluator_failed`, `stuck`. A new id only when
  the status changes into one of them.
- A replaced attempt never sent is not sent. Unmarked old results are never
  replayed.
- 400 and 422 end the resend with a warning. Other failures never end it for a
  final result.
- `TFACTORY_COMPLETION_OUTBOX` stays unset; no setting, table or dependency.

**Merge TF#1856 first** (it gives `review_lane` a locked write; without it a
stale review write can erase a result). Do not touch `review_lane.py`. Branch
from `dev` with #1860 (c1b73efd); find code by function name, not line.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 CFactory receives a saved result after a kill | the three `test_kill_*` cases and one case per other writer | pre-merge |
| O2 The same when CFactory is unreachable | `test_refused_send_stays_owed`, `test_relay_off_*`, `test_final_event_outlasts_the_outbox_attempt_limit` | pre-merge |
| O3 Every send of one result has the same id | `test_same_result_keeps_one_id`, `test_kill_after_acceptance_*`, `test_concurrent_passes_send_once` | pre-merge |
| O4 A new attempt gets a new id | `test_new_attempt_gets_a_new_id`, `test_replacement_ingest_gets_a_new_id` | pre-merge |
| O5 No older result that is still waiting is sent after a newer one; a send already in progress or applied late can still arrive after | `test_queued_older_event_is_dropped`, `test_replaced_attempt_is_not_sent`, `test_stale_packed_receipt_does_not_follow_a_newer_result`, `test_dropped_entry_is_not_recreated_by_a_failing_delivery` | pre-merge |
| O6 Upgrading does not re-announce finished results | `test_old_result_stays_quiet_and_a_new_one_is_replayed` | pre-merge |

## Steps

`T` is `tests/test_completion_owed.py`: a local HTTP receiver that records what
it got, a temporary workspace root, `TFACTORY_COMPLETION_OUTBOX_BACKOFF_BASE=0`,
kills by `os.fork` and `os._exit` or SIGKILL. Assert receiver traffic and ids,
not only files. No CFactory import. Every case named below fails on today's
code unless marked "guard".

1. Mark, send, replay → verify by `pytest tests/test_completion_owed.py -k "not
   (outbox_attempt or rejected_outbox or backoff or dropped_entry or
   final_writer or ingest or orphan or handback_is_owed or identity or shutdown
   or two_sweeps or failed_write)" tests/test_web_completion_relay.py
   tests/test_terminal_completion_wiring.py`.
   - `workspace_status.py`: `FINAL_STATUSES`; `owe_completion(status,
     previous)`; `write_status_patch` calls it around `status.update`, in the lock.
   - `_send_completion(spec_dir, status | None)`: `flock` on
     `<spec_dir>/../../.completion-locks/<spec_id>`; re-read. Return if
     `task_lock.read_marker` exists and is not `done`. No `completion_id`: send
     `status` as today, or nothing when it is `None`. Skip if not final or
     sent. Send the current document; if accepted, under
     `task_lock.writer_lock` then `worker_ref_lock`, set `completion_sent` if
     the id is unchanged. A busy lock only means a later resend.
   - `replay_completions(root)`: every `workspaces/*/specs/*/status.json` with
     id != sent goes to `_send_completion(folder, None)`; warn
     `N completion events are still waiting to be sent` for those still final
     and unsent.
   - `triager.py`: `_notify_completion` sets `payload["id"]`, calls
     `discard_superseded`, returns acceptance. `_deliver_completion` returns
     true for enqueue, 2xx, no correlation key, or HTTP 400/422 (warn
     `rejected with HTTP <code>` and the id); else false. In
     `_build_completion_envelope`, `phase` is `needs_human` only when
     `needs_human` and the status is `stuck`.
   - `completion_outbox.py`: `discard_superseded(envelope)` unlinks pending
     entries with another `id` and the same `correlation_key`, `project_id`,
     `spec_id`.
   - `completion_relay.py` `run_one_relay`: `replay_completions(
     outbox_root().parent)` after `relay_once`.
   - Cases: `test_kill_before_the_send_is_replayed`, `..._during_the_send_...`,
     `test_kill_after_acceptance_resends_the_same_id`,
     `test_refused_send_stays_owed[401,404,503]` (and the waiting warning),
     `test_rejected_body_is_not_resent[400,422]`,
     `test_relay_off_saves_the_result_and_keeps_it_owed`,
     `test_same_result_keeps_one_id`, `test_new_attempt_gets_a_new_id`,
     `test_replaced_attempt_is_not_sent` (guard),
     `test_queued_older_event_is_dropped[outbox 0,1]`,
     `test_old_result_stays_quiet_and_a_new_one_is_replayed`,
     `test_concurrent_passes_send_once`, `test_uncommitted_creation_is_not_replayed`,
     `test_replay_never_sends_a_document_without_a_mark` (guard; owed at the
     scan, unmarked under the lock), `test_needs_human_stays_with_the_stuck_result`.

   Deps: none. Traps: `workspace_status.py` already imports `uuid`; keep import
   blocks sorted (ruff). Network and send-lock waits stay outside the task and
   worker-ref locks. Skills: none.
2. Outbox retry rules → verify by `pytest tests/test_completion_owed.py -k
   "outbox_attempt or rejected_outbox or backoff or dropped_entry"
   tests/test_completion_outbox.py`.
   - `completion_outbox.py` `relay_once`: dead-letter when the error code is
     400 or 422, or when attempts reach the limit and the envelope `status` is
     not in `FINAL_STATUSES`. `backoff_seconds`: exponent `min(attempts - 1, 30)`.
     Leave `dead/` alone.
   - `test_completion_outbox.py`,
     `test_enqueue_if_absent_preserves_concurrent_retry_and_dead_letter` and
     `test_entry_dead_lettered_after_max_attempts`: they use `status: triaged`,
     which now never dies of attempts. Use `running`; they test the mechanism.
   - Cases: `test_final_event_outlasts_the_outbox_attempt_limit`,
     `test_rejected_outbox_entry_stops_with_a_warning[400,422]`,
     `test_backoff_does_not_overflow`,
     `test_dropped_entry_is_not_recreated_by_a_failing_delivery`.

   Deps: 1. Traps: none. Skills: none.
3. The other writers of a final result → verify by `pytest
   tests/test_completion_owed.py tests/test_handback_webhook.py
   tests/test_liveness.py tests/test_liveness_sweep.py
   tests/test_liveness_job_corroboration.py tests/test_web_liveness_sweep.py
   tests/test_spec_ingest_workspace.py`.
   - `liveness.py` `mark_stalled`, `liveness_sweep.py`
     `drain_own_inline_stages` and `reconcile_inline_orphans`: replace the
     `write_text`, stage-event and notify code with one `write_status_patch`
     call whose `condition` re-checks the prior status (and owner) and records
     that it applied; return or append only then; catch `OSError`.
   - `routes/handback.py` `_mark_stuck`: `write_status_patch(spec_dir,
     "handback", status="stuck", stuck_reason=..., needs_human=True)`, then
     `notify_terminal`.
   - `verify_dispatch.py` `_mark_spec_reaped`: `owe_completion(data, previous)`.
   - `verify_workspace.py` `_refuse_archived_identity`: owe on the failed doc.
   - `task_control.py`: `owe_completion(status, None)` before the ingest status
     write. Move its `notify_terminal` into a decorator `_announces_failure`
     placed above `holds_task_lock` on `create_spec_ingest_workspace`.
   - `test_handback_webhook.py`
     `test_failing_verdict_drives_bounded_loop_to_needs_human`: it read the
     sentinel at once, but the send now runs off the event loop (#1366). Wait
     up to 5 s for `findings/COMPLETED.json`.
   - Cases: `test_every_final_writer_owes_its_event[stall,reap]`,
     `test_failed_ingest_owes_its_event`,
     `test_replacement_ingest_gets_a_new_id` (the sender marks its own),
     `test_orphan_sweep_owes_its_event`, `test_shutdown_drain_owes_its_event`,
     `test_needs_human_handback_is_owed` (guard),
     `test_identity_refusal_owes_its_own_event`,
     `test_two_sweeps_make_one_event` (guard),
     `test_a_failed_write_leaves_the_status_readable[stall,orphan,handback]`
     (`Path.write_text` truncates then raises).

   Deps: 1. Traps: bind loop variables into the `condition` closures as
   defaults (ruff B023). Skills: none.
4. Packed verify → verify by `pytest tests/test_verify_dispatch.py
   tests/test_verify_workspace.py`.
   - `verify_workspace.py` `restore_spec_from_workspace`, before the copy: if
     `stage_completion` is set, remove `completion_id` from the archived
     `status.json`.
   - `verify_dispatch.py` `_deliver_packed_completion`: move the enqueue inside
     `worker_ref_lock`, after the receipt check. Only if the task's
     `status.json` has no `completion_id`: when the worker ref equals the
     receipt's, `discard_superseded`; then enqueue. Otherwise just remove the
     receipt. A missing spec folder still enqueues, as today.
   - `test_verify_dispatch.py`
     `test_a_rerun_restores_the_newest_attempt_and_sends_its_own_completion`:
     it expected both attempts queued; a replaced attempt is no longer sent.
     After the sweep with `enqueue` refused the outbox is empty; at the end it
     holds only the second event.
   - Add `test_packed_restore_leaves_one_announcer[True, False]` (published: no
     id in the restored status; relay off: kept) and
     `test_stale_packed_receipt_does_not_follow_a_newer_result`.

   Deps: 1. Traps: discard before the enqueue, never after. Skills: none.

## Post-merge

1. Owner deploys the image; no settings change. A task finished afterwards has
   `completion_sent` equal to `completion_id`, and CFactory shows the result.

## Tests

The step commands, then `ruff check` and `ruff format --check` on the changed
files, and after committing `python scripts/ratchet_lint.py --base origin/dev
--package apps/backend --package apps/web-server`. All pass.

## Rollback

Revert the merge commit and redeploy. The old code ignores the two keys and the
`.completion-locks` folders, and dead-letters what is still pending after 20
attempts.

## Deviations

- Step 3: the three "change it only if it is still ours" writers share
  `patch_status_if` in `workspace_status.py`. `mark_stalled` loses its `now`
  argument, because the shared writer stamps the time.
- Step 4: the packed-verify rule is a small function, `_leave_one_announcer`.
- Test files not in `files:`: `tests/test_liveness.py` and
  `tests/test_terminal_completion_wiring.py` (the dropped argument), and the two
  named below.
- After the Codex diff review: a queued event is dropped as soon as its task has
  moved on to another attempt, not only when the next result is announced
  (`replaced` in `completion_outbox.py`). A packed receipt is also dropped when
  the task has another worker ref. `_mark_stuck` is async, so its lock wait and
  stage event run in a thread.
- Two older tests expected the event of a replaced attempt and now follow the
  decision above: `tests/test_verify_workspace.py`
  (`test_sweep_retries_a_copied_receipt_after_workspace_changes[redispatch]`)
  and `test_reaper_notifies_failed`, which no longer overwrites the result.
  `tests/test_handback_283.py` awaits `_mark_stuck`.

## Evidence

Temporary HOME. On `dev` with #1856 merged in.

- 1: `pytest tests/test_completion_owed.py` → 42 passed
- 1: `pytest tests/test_web_completion_relay.py tests/test_terminal_completion_wiring.py tests/test_completion_outbox.py` → 51 passed
- 1 red: `pytest tests/test_completion_owed.py` on `origin/dev` → 32 failed, 4 passed (the 4 guard cases)
- 2: `pytest tests/test_completion_owed.py` → 42 passed
- 2 red: the same run
- 3: `pytest tests/test_handback_webhook.py tests/test_liveness.py tests/test_liveness_sweep.py tests/test_liveness_job_corroboration.py tests/test_web_liveness_sweep.py` → 125 passed
- 3 red: the same run
- 3: `pytest tests/test_spec_ingest_workspace.py` → 62 passed
- 4: `pytest tests/test_verify_dispatch.py tests/test_verify_workspace.py` → 227 passed
- `pytest tests/test_dispatch_off_loop.py tests/test_planner.py` (#1856) → 95 passed
- 4 red: the packed cases of the same red run
- after the diff review, the new cases on the reviewed commit → 8 failed
- `ratchet_lint.py --base origin/dev` (ruff and mypy) → passed

Not run: a real pod kill, a real CFactory, the full suite (CI).

## Review triage

- codex-plan r1: 8 findings
- codex-plan r1 F1 [blocker] packed events die after 20 attempts => fixed (plan/2026-12-23-1846-lost-completion-event.md)
- codex-plan r1 F2 [blocker] an older packed receipt can delete the newer event => fixed (plan/2026-12-23-1846-lost-completion-event.md)
- codex-plan r1 F3 [blocker] a delivery in progress cannot be recalled => rejected: a re-check before the POST closes nothing; the limit is stated in the spec and in row O5
- codex-plan r1 F4 [blocker] plain writes can lose the result or its id => fixed (plan/2026-12-23-1846-lost-completion-event.md); review_lane is left to TF#1856
- codex-plan r1 F5 the send lock does not show that ingest committed => fixed (plan/2026-12-23-1846-lost-completion-event.md)
- codex-plan r1 F6 two writers are missed => fixed (plan/2026-12-23-1846-lost-completion-event.md) for the archive refusal; the inspection adapter and packed evaluator_failed/stuck are named limits
- codex-plan r1 F7 replay needs other no-id behaviour => fixed (plan/2026-12-23-1846-lost-completion-event.md)
- codex-plan r1 F8 needs_human leaks into a later result => fixed (plan/2026-12-23-1846-lost-completion-event.md)
- codex-diff r1: 9 findings
- codex-diff r1 F1 [blocker] a dropped event can be written back by a failing delivery => fixed (apps/backend/agents/completion_outbox.py)
- codex-diff r1 F2 [blocker] a late send of a replaced attempt still goes out => fixed (apps/backend/agents/workspace_status.py)
- codex-diff r1 F3 [blocker] the packed receipt of a replaced worker is published => fixed (apps/backend/agents/verify_dispatch.py)
- codex-diff r1 F4 [blocker] a queued event goes out after its attempt was replaced => fixed (apps/backend/agents/completion_outbox.py)
- codex-diff r1 F5 [blocker] the handback write blocks the event loop => fixed (apps/web-server/server/routes/handback.py)
- codex-diff r1 F6 one malformed status stops the whole replay => fixed (apps/backend/agents/workspace_status.py)
- codex-diff r1 F7 an identity refusal of a failed archive owes nothing => fixed (apps/backend/agents/verify_workspace.py)
- codex-diff r1 F8 the kill test does not prove the send was interrupted => fixed (tests/test_completion_owed.py)
- codex-diff r1 F9 the failed-ingest test does not check the receiver => fixed (tests/test_completion_owed.py)
