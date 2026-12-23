---
status: draft
issue: 1846
spec: spec/2026-12-23-1846-lost-completion-event.md
tiers:
  1: "heavy — concurrency: what is sent, in what order, and what survives a kill"
  2: "heavy — every other writer of a final result, one of which decides task failure on restart"
  3: "heavy — concurrency between the packed receipt and the replay; a mistake sends twice or never"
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
  - tests/test_handback_webhook.py  # waits for the background send
  - tests/test_verify_dispatch.py  # one expectation changes, one case added
  - plan/2026-12-23-1846-lost-completion-event.md
dependencies: []
---

# Plan: a saved final result is always announced (#1846)

A result is saved in `status.json` first and announced afterwards. A kill in
between, or a failed send, loses the event. Each repeat gets a new id.

Approved decisions:

- `status.json` is the queue. The write that saves a final result sets
  `completion_id` (random uuid). `completion_sent` gets the same value once the
  receiver accepts. While they differ the event is owed. No new setting, table,
  service or dependency.
- Final: `TERMINAL_STATUSES`, `evaluator_failed`, `stuck`. A new id only when
  the status changes into a final one.
- The id is the event `id`. CFactory drops a repeat only by that `id`.
- A replaced attempt that was never sent is not sent. Old results without
  `completion_id` are never replayed.
- A 400 or 422 answer stops the resend, with a log warning. Other failures stay
  owed.
- Replay runs in the relay loop (`APP_COMPLETION_RELAY_ENABLED`, on in
  production). `TFACTORY_COMPLETION_OUTBOX` stays unset; no gitops change.
- AIFactory is not affected; CFactory is not changed.

Known limits (accepted with the spec): with the relay off nothing is replayed; a
send that timed out but was applied late, or a queued event already being
delivered, can still arrive after a newer one; 401, 403 and 404 retry each pass.

Found while planning, not in the approved spec, needs the owner's answer: packed
verify events already go through the outbox in production. They are given up
after 20 attempts (about 10 hours without CFactory), and a 400 or 422 on them is
retried until then. The replay does not cover them, so O2 does not hold for them
in a longer outage. Also rare: a packed receipt whose enqueue failed can be
published after a newer direct result.

Lines are at a2a1d275. PR #1860 (#1844), still open, changes `task_control.py`
only at lines 259-366 (net +9, so 1436 and 1455 below become 1445 and 1464) and
adds 15 lines before `writer_lock` in `task_lock.py`, which this plan only
calls. No hunk overlaps. Re-check after it merges.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 CFactory receives a saved result after a kill, once TFactory runs again | `test_kill_before_the_send_is_replayed`, and one case per other writer (step 2) | pre-merge |
| O2 The same when CFactory is unreachable at the time of the send | `test_refused_send_stays_owed`, `test_relay_off_saves_the_result_and_keeps_it_owed` | pre-merge |
| O3 Every send of one result of one attempt has the same id | `test_same_result_keeps_one_id`, `test_concurrent_passes_send_once` | pre-merge |
| O4 A new attempt with the same status gets a new id and is recorded | `test_new_attempt_gets_a_new_id` | pre-merge |
| O5 A late send of an older attempt never replaces a newer result | `test_queued_older_event_is_dropped`, `test_replaced_attempt_is_not_sent` | pre-merge |
| O6 Upgrading does not re-announce finished results | `test_old_result_stays_quiet_and_a_new_one_is_replayed` | pre-merge |

On today's code all of these fail except `test_replaced_attempt_is_not_sent`
and `test_needs_human_handback_is_owed` (guards). The O3, O4 and concurrency
tests fail there only because the mark is missing; O6 fails on its second half.

## Steps

1. Record, send and replay → verify by
   `pytest tests/test_completion_owed.py -k "not writer and not ingest and not orphan and not handback" tests/test_web_completion_relay.py tests/test_terminal_completion_wiring.py`.
   - `workspace_status.py`: add `FINAL_STATUSES` and
     `owe_completion(status, previous)`; `write_status_patch` (128) calls it
     around `status.update` (148), inside `worker_ref_lock`.
   - Same file, `_send_completion` (183): `flock` on
     `<spec_dir>/../../.completion-locks/<spec_id>`; re-read; no
     `completion_id`: send as today. Skip if not final or already sent. Send the
     current document. If accepted, under `task_lock.writer_lock` and
     `worker_ref_lock`, set `completion_sent` if `completion_id` is unchanged.
   - New `replay_completions(root)`: `workspaces/*/specs/*/status.json` with
     `completion_id != completion_sent` go to `_send_completion`.
   - `triager.py`: `_notify_completion` (1147) sets `payload["id"]` from
     `completion_id`, calls `discard_superseded` and returns acceptance (1164).
     `_deliver_completion` (1167) returns a bool: true for enqueue (1189), 2xx
     (1212), no correlation key, or HTTP 400/422 (log a warning with the id);
     false for no webhook and any other failure. `emit_usage_snapshot` (1237)
     ignores it. `_build_completion_envelope` (909): `phase` is `needs_human`
     when `status.needs_human`.
   - `completion_outbox.py`, before `pending` (266): `discard_superseded(envelope)`
     unlinks entries with another `id` and the same `correlation_key`,
     `project_id` and `spec_id`.
   - `completion_relay.py` `run_one_relay` (57): call
     `replay_completions(outbox_root().parent)` after `relay_once`.
   - New `tests/test_completion_owed.py`: a local HTTP receiver, no CFactory
     import. Set `TFACTORY_COMPLETION_OUTBOX_BACKOFF_BASE=0`. Covers
     503/401/404 (stays owed), 400/422 (one send, marked, warning) and relay
     off (result saved, nothing resent, a later pass sends).

   Deps: none. Traps: ruff. `workspace_status.py` already imports `uuid` (line
   26): add no second import, and keep its import block sorted; keep
   `completion_relay.py` imports sorted. The send lock stays outside the task
   folder, so a re-ingest keeps it. Skills: none.
2. The other writers of a final result → verify by
   `pytest tests/test_completion_owed.py tests/test_handback_webhook.py tests/test_liveness.py tests/test_liveness_sweep.py`.
   Call `owe_completion` before the write:
   - `liveness.py` `mark_stalled` (228).
   - `liveness_sweep.py` (228 and 426); add it to the import list at 38.
   - `verify_dispatch.py` `_mark_spec_reaped` (1810), with the old status.
   - `task_control.py` ingest (1436).
   - `routes/handback.py` `_mark_stuck` (140-166): owe, then `notify_terminal`
     instead of the direct `_notify_completion` (164).
   - `tests/test_handback_webhook.py`
     `test_failing_verdict_drives_bounded_loop_to_needs_human`: it fails because
     the send now runs off the event loop (#1366). Wait up to 5 s for
     `findings/COMPLETED.json`.
   - Add to the new tests one case each for stall, reaper, ingest, orphan sweep
     and handback.

   Deps: 1. Traps: keep the `liveness_sweep.py` import block sorted (ruff).
   Skills: none.
3. One announcer for packed verify → verify by
   `pytest tests/test_verify_dispatch.py tests/test_verify_workspace.py`.
   - `verify_workspace.py` `restore_spec_from_workspace`, before the copy (554):
     if `stage_completion` is set, remove `completion_id` from the archived
     `status.json`.
   - `verify_dispatch.py` `_deliver_packed_completion`, after the enqueue
     (2060): `discard_superseded(pending["event"])`.
   - `tests/test_verify_dispatch.py`
     `test_a_rerun_restores_the_newest_attempt_and_sends_its_own_completion`: it
     fails because the unsent older entry is now dropped (approved: a replaced
     attempt is not sent). Its last outbox assert (2439) becomes the second
     event only.
   - Add `test_packed_restore_leaves_one_announcer[True, False]`: published, the
     restored status has no `completion_id`; relay off, it keeps it.

   Deps: 1. Traps: discard after the enqueue, so a failed enqueue loses nothing.
   Skills: none.

## Post-merge

1. Owner deploys the image; no settings change. On one task finished afterwards,
   `completion_sent` equals `completion_id` and CFactory shows the result.

## Tests

The step commands, then `ruff check` and `ruff format --check` on the changed
files, and `python scripts/ratchet_lint.py --base origin/dev --package
apps/backend --package apps/web-server` after committing. All pass.

## Rollback

Revert the merge commit and redeploy. The two extra keys in `status.json` and
the `.completion-locks` folders are ignored by the old code.

## Deviations

None yet.

## Evidence

None yet.

## Review triage

None yet.
