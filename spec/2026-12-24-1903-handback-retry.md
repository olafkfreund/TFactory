---
status: approved
issue: 1903
intent: intent/2026-12-24-1903-handback-retry.md
---

# Spec: retry a refused hand-back through the outbox

## Design

**What AIFactory answers** (`apply_task_correction` and `qa/correction.py` at
`origin/dev`; the queued 409 from the branch of AIFactory#2472, not merged yet):

| Answer | Meaning | TFactory |
|---|---|---|
| 409 "... waits in the build queue ..." | nothing was changed | retry |
| 503 | queue unreadable, or the fixer could not be dispatched (its receipt is removed) | retry |
| 200, `duplicate` | already accepted | done |
| 200, `success: false` (triage refused, stale tested SHA) | refused | final, shown |
| other 409 (approval pending, no in-pod agent), other 4xx | refused | final, shown |
| no answer (connection, timeout), other 5xx | unknown whether accepted | final, shown |

**Why a second send is harmless.** AIFactory reserves a receipt keyed by
`[tfactory_task_id, tested_sha or build head, manifest_hash]` with an exclusive
create, and answers `duplicate` when it exists. A retry posts the stored payload
of the first send, so the three values are the same.

**Where the retry lives.** New `apps/backend/agents/handback/retry.py`. One entry
per task, id = hash of the spec path, in `<workspace root>/outbox/handback/`. It
is queued with `completion_outbox.enqueue` and driven by
`completion_outbox.relay_once`, which gives atomic writes, the backoff, the
attempt bound and `dead/`. `relay_once` gets one optional `on_dead` callback so
that a dead-lettered hand-back can be shown. The completion relay does not see the
subfolder.

**When a retry is dropped.** The entry records the task's
`[status, completion_id]`. A new run changes the status; a new final result gets a
new `completion_id` (#1846). Either one, or a removed task folder, drops the entry.
A rerun changes the status without
`write_status_patch`, so the relay drops the entry by the same rule. A new send removes the waiting entry first, under the outbox state lock, so a
failing relay pass cannot write it back. The owner is read before the POST: a
result that lands during it does not inherit the older correction. An entry older
than 24 hours gives up. The entry holds the absolute spec path, because the CLI
may be given a relative one. An outbox that cannot be used never stops a send. A refusal that
cannot be stored is noted `failed` with `no retry`, never `retrying`.
The identity record is checked again before each send (#1825).

**Entry shape.** The envelope is
`{id, spec_dir, payload, aifactory, owner, queued_at}`. It has no top-level
`status`: `relay_once` retries a final `status` for ever, past the attempt bound.

**Visibility.** `status.json` gets `handback_delivery: {state, reason}` with state
`retrying`, `failed` or `sent`. `write_status_patch` removes it when the status
changes, and `rerun_pipeline` removes it itself, like `verify_pending`. Every note is written only if, under the status
lock, the task still has that `[status, completion_id]` and, from the relay, the
entry is still the one being delivered. The task detail view shows a warning box for
`retrying` and `failed`.

**Driver.** The web server's completion relay loop now always starts.
`APP_COMPLETION_RELAY_ENABLED` still decides whether it delivers completion
events, and whether "Completion relay enabled" is logged. A pass creates no
folder while nothing was ever queued.

Decided by the manager on the owner's pre-approval of 2026-12-23: the rerun
removes the note; an unstorable refusal is `failed`; the envelope carries no
top-level `status`; an idle relay writes nothing.

## Alternatives rejected

- Sleep and retry inside `send_correction`: blocks the Triager and dies with the
  process.
- Entries in the completion outbox itself: its relay is off by default, delivers
  to CFactory and drops entries by completion rules.
- A marker in `status.json` scanned like `replay_completions`: needs its own
  backoff and attempt count, a second retry mechanism.
- Rebuild the payload on each try: a changed payload can change the identity.
- Retry every 409: would repeat requests that wait for a person.

## Risks

- The queued 409 is matched on its text, because AIFactory sends no code for it.
  If AIFactory rewords it, the refusal becomes final and is shown: the same
  delivery as today, plus a visible note.
- A hand-back with no `tested_sha` is keyed by AIFactory on its build head. A 503
  from a proxy after AIFactory accepted the request could then apply it twice once
  the head moved. The Triager's runs record `tested_sha`.
- The relay loop now runs on every web server. Before the first queued entry it
  only checks whether `outbox/handback/` exists.
- Two web replicas may post the same entry at once: AIFactory's exclusive receipt
  answers `duplicate` to one.
- Turning `TFACTORY_HANDBACK_SEND` off does not cancel a waiting entry; it ends
  within 24 hours.

## Verification

- O1: `test_a_queued_409_then_503_is_sent_until_accepted`,
  `test_a_duplicate_answer_ends_the_retries`
- O2: `test_the_number_of_tries_is_bounded`, `test_the_time_to_retry_is_bounded`,
  `test_the_entry_has_no_top_level_status`
- O3: `test_a_newer_run_stops_the_retry`, `test_a_newer_verdict_stops_the_retry`,
  `test_a_new_send_replaces_the_waiting_one`, `test_a_rerun_removes_the_note`,
  `test_a_removed_task_drops_the_retry`, and the three "during" tests (four
  cases): `test_a_send_during_a_retry_keeps_its_own_note`,
  `test_a_run_started_during_a_post_gets_no_note`,
  `test_an_older_send_does_not_replace_a_newer_results_retry`
- Delivery: `test_a_relative_spec_path_is_retried_from_another_folder`,
  `test_an_unusable_outbox_does_not_stop_the_first_send`,
  `test_an_unreadable_status_keeps_the_retry`,
  `test_an_unreadable_status_at_send_time_queues_nothing`,
  `test_the_identity_record_is_checked_before_a_retry`
- O4: `test_the_retry_is_on_disk_and_outside_the_completion_queue`; the relay reads
  only the disk; `test_the_retry_runs_with_completion_events_off`,
  `test_the_server_starts_the_relay_with_completion_events_off`,
  `test_a_pass_with_nothing_queued_creates_no_folder`
- O5: `test_a_final_refusal_is_shown_on_the_task_and_not_retried`,
  `test_an_unusable_outbox_shows_a_refusal_as_failed` and the three
  `TFactoryTaskDetail` vitest cases
