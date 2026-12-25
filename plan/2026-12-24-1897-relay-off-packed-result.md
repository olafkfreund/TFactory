---
status: approved
issue: 1897
spec: spec/2026-12-24-1897-relay-off-packed-result.md
tiers:
  1: "heavy - concurrency: delivery of one result from several senders"
reviewers:
  - agy (plan)  # independent check of the once-only argument
  - agy (diff)  # a provider other than the implementer
files:
  - intent/2026-12-24-1897-relay-off-packed-result.md
  - spec/2026-12-24-1897-relay-off-packed-result.md
  - plan/2026-12-24-1897-relay-off-packed-result.md
  - apps/backend/agents/verify_dispatch.py
  - apps/backend/agents/verify_workspace.py
  - tests/test_verify_workspace.py
  - tests/test_verify_dispatch.py
  - docs/completion-event-envelope.md
  - CHANGELOG.md
dependencies: []
---

# Plan: with the relay off, a packed verify Job that ends normally sends its result (#1897)

A packed verify Job has no webhook; the web-server restores its result. With
`APP_COMPLETION_RELAY_ENABLED` off and `TFACTORY_COMPLETION_WEBHOOK` set, it sends the
result only for a reaped row (#1894). A row the Job wrote itself sends nothing.

Decided by the manager on the owner's pre-approval of 2026-12-23:

- Every restore publishes when a webhook is set. No direct send.
- `evaluator_failed` counts as a final archive status, relay on and off. `stuck`
  does not: the web pod writes and sends it.
- The serial drain in the tick is a known limit, marked with a `shortcut:` comment.
- With the relay off, each sweep drains the outbox.
- With the relay off, a job-written row with an unfinished archive is still restored
  and announces nothing. Relay-on and reaped rows keep refusing it.
- The reaper never overwrites or re-sends a result that was restored. When the
  restore succeeded and the status is final, `_finish_orphan_retry` skips
  `_mark_spec_reaped`. `_SPEC_TERMINAL_STATUSES` is not widened: a Job on a shared
  volume that died after writing `evaluator_failed` has sent nothing, so it must
  still be marked. The status check is needed too: with no webhook the restore
  returns True for an unfinished archive, and that spec must be marked `failed`.
- An `evaluator_failed` archive refused before the upgrade stays refused. A refused
  archive is decided on the first tick. Only errors, such as storage that cannot be
  reached, are retried. Only undecided restores take the new path.
- No backfill of results restored before this change.
- No new setting, column, file or dependency. No webhook or token in the Job.
- Delivery is at least once; CFactory deduplicates on `id`.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 A restored result is sent, relay and outbox on or off | `test_a_row_the_job_wrote_sends_its_result_exactly_once` | pre-merge |
| O2 It is sent once, and a refused send is retried | the same test and `test_a_refused_result_is_sent_on_a_later_tick_with_the_relay_off` | pre-merge |
| O2 A reap after the restore changes nothing and sends nothing | `test_a_reaped_job_keeps_a_restored_evaluator_failed_result` | pre-merge |
| The reaper still marks what was not restored | `test_a_reaped_job_with_nothing_restored_does_not_keep_evaluator_failed` and `test_with_no_webhook_a_reaped_unfinished_result_is_still_marked_failed` | pre-merge |
| O3 A result restored before the change is not sent by the sweep | `test_a_result_restored_before_the_upgrade_is_not_sent_by_the_sweep` | pre-merge |
| O4 No webhook, nothing queued; no webhook or token in the Job | `test_with_no_webhook_and_the_relay_off_nothing_is_queued` and the manifest test in `tests/test_verify_dispatch.py` | pre-merge |

## Steps

1. One commit. The tried diff does exactly this.
   - `apps/backend/agents/verify_dispatch.py`:
     - `restore_packed_workspaces_once` (about line 1957): drop `publish` and
       `queued`. Pass `publish=webhook` and
       `keep_unfinished=not (publish_completion or reaped)`. At the end call
       `completion_outbox.relay_once` in a thread whenever
       `webhook and not publish_completion`. Update the comments. Add the
       `shortcut:` comment at that call.
     - `_restore_current_packed_spec`: add `keep_unfinished: bool = False` and pass
       it to `restore_spec_from_workspace`.
     - New `_holds_restored_result(ref) -> bool`, above `_valid_workspace_ref`. True
       when `vw.restore_outcome(spec_dir, job_id) is True` and
       `read_status(spec_dir).get("status")` is in `FINAL_STATUSES`.
     - `_finish_orphan_retry`: call `_mark_spec_reaped` only when
       `_holds_restored_result` is False. The receipt is removed either way.
   - `apps/backend/agents/verify_workspace.py`:
     - `_archived_terminal_status`: accept
       `TERMINAL_STATUSES | {"evaluator_failed"}`.
     - Above `_check_archive`: constant `_UNFINISHED` holding the present text
       `missing or invalid terminal archive status`. `_check_archive` returns it.
     - `restore_spec_from_workspace`: add `keep_unfinished: bool = False`. After
       `_check_archive`, when it is set and the reason is `_UNFINISHED`, set
       `reason, stage_completion = None, None`. The docstring says so.
   - `tests/test_verify_workspace.py`:
     - Replace `test_with_the_relay_off_a_row_the_job_wrote_still_sends_nothing` with
       the first three new tests below and
       `test_with_the_relay_off_an_unfinished_archive_is_still_restored`.
     - `test_a_row_the_job_wrote_sends_its_result_exactly_once` runs the full matrix:
       archived `triaged` and `evaluator_failed`; row `done`, `failed`, `stuck`;
       relay on and off; `TFACTORY_COMPLETION_OUTBOX` unset and `1`. Each case runs
       three ticks, then `relay_once` and `replay_completions` twice (a restart).
       Exactly one event, and `replay_completions` sends nothing.
     - `test_a_refused_result_is_sent_on_a_later_tick_with_the_relay_off`: delivery
       returns False, the entry stays; then True, the entry is sent once.
     - `test_a_result_restored_before_the_upgrade_is_not_sent_by_the_sweep` and
       `test_with_no_webhook_and_the_relay_off_nothing_is_queued`.
     - `test_a_reaped_job_keeps_a_restored_evaluator_failed_result`: relay on and
       off, two and three ticks. No reaper send, one event id, no receipt left.
     - `test_a_reaped_job_with_nothing_restored_does_not_keep_evaluator_failed` and
       `test_with_no_webhook_a_reaped_unfinished_result_is_still_marked_failed`:
       both relay values; the spec ends `failed`.
     - `packed_completion` fixture: make `urllib.request.urlopen` raise, so no test
       uses the network.
     - Drop the `(False, True, False)` case of
       `test_sweep_finishes_without_publication_when_gated_or_keyless`.
     - `test_a_disagreeing_archive_is_restored_as_failed`: one event for both values.
   - `tests/test_verify_dispatch.py`, `test_packed_restore_leaves_one_announcer`:
     stub `ob._default_deliver` to return False, so the entry stays in the outbox
     (True deletes it). Both values expect no `completion_id` and one entry.
   - `docs/completion-event-envelope.md` (the reaped-Job paragraph) and
     `CHANGELOG.md` (Unreleased, Fixed): describe the new behaviour.
   - Traps: `worker_ref_lock` and the sentinel carry the once-only rule; do not move
     them. Do not run `tests/docker`, `tests/helm` or `tests/rmux`. Tests need a
     temporary HOME. Do not run `ratchet_lint.py`.
   - red: `pytest tests/test_verify_workspace.py tests/test_verify_dispatch.py -q -n 4`
     with the new tests and the old code. Tried: 26 failed, 284 passed. The two
     "still marks" tests and O3, O4 pass on old code; they guard against regressions.
   - red: the same new code without the skip in `_finish_orphan_retry`:
     `pytest tests/test_verify_workspace.py -q -k keeps_a_restored_evaluator_failed`.
     Tried: all 4 cases fail.
   - Check, expected all pass (tried: 427 passed):
     `pytest tests/test_verify_workspace.py tests/test_verify_dispatch.py tests/test_completion_outbox.py tests/test_completion_owed.py tests/test_replay_ceiling.py tests/test_web_completion_relay.py tests/test_stuck_generated.py tests/test_probe_job_active.py tests/test_completion_schema_version.py tests/test_agent_service_phase_to_status.py -q -n 4`,
     then `ruff check` and `ruff format --check` on the changed Python files.
   - Guard proof (tried on copies, each guard removed alone, a test fails): the skip;
     the final-status check; the restore-succeeded check; `evaluator_failed` accept;
     the `keep_unfinished` override; `publish=webhook`; the drain; `or reaped`;
     `publish_completion or`; `webhook and` on the drain.

## Rollback

Revert the commit. No data or schema change. Events already queued stay in the outbox.

## Deviations

## Evidence

- 1 red: `pytest tests/test_verify_workspace.py tests/test_verify_dispatch.py` with the code of dev → 26 failed, 285 passed
- 1: ba17f1c8
- 1: `pytest` on the related test files → 1498 passed
- O1: `pytest tests/test_verify_workspace.py tests/test_verify_dispatch.py` → 311 passed
- O2: `pytest tests/test_verify_workspace.py tests/test_verify_dispatch.py` → 311 passed
- O3: `pytest tests/test_verify_workspace.py tests/test_verify_dispatch.py` → 311 passed
- O4: `pytest tests/test_verify_workspace.py tests/test_verify_dispatch.py` → 311 passed

## Review triage

- agy-plan r1: 3 findings
- agy-plan r1 F1 [blocker] HIGH [apps/backend/agents/verify_dispatch.py:1651], [apps/backend/agents/verify_dispatch.py:1759-1780], [apps/backend/agents/verify_dispatch.py:1833-1841]: Accepting `eva => fixed (6608022d62)
- agy-plan r1 F2 MEDIUM [plan/2026-12-24-1897-relay-off-packed-result.md:67-68], [plan/2026-12-24-1897-relay-off-packed-result.md:74-75]: Two test-plan ambiguities. First, Step 1 only sta => fixed (6608022d62)
- agy-plan r1 F3 LOW [spec/2026-12-24-1897-relay-off-packed-result.md:42-45]: The Upgrade section says "An `evaluator_failed` archive that the relay-on sweep was still retrying is restore => fixed (6608022d62)
- agy-plan r2: 1 finding
- agy-plan r2 F1 LOW a missing status file must give False, not KeyError => fixed (plan/2026-12-24-1897-relay-off-packed-result.md)
- agy-diff r1: 1 finding
- agy-diff r1 F1 LOW tests/test_verify_workspace.py:1999-2004: `test_a_row_the_job_wrote_sends_its_result_exactly_once` calls `ob.relay_once(...)` before inspecting `job.direct + job.queu => rejected: two other tests already fail when the drain is missing, as the review says
