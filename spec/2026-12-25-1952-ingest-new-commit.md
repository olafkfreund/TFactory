---
status: approved
issue: 1952
intent: intent/2026-12-25-1952-ingest-new-commit.md
---

# Spec: replace an ended run when another commit is handed over (#1952)

## Design

Decided by the manager on the owner's pre-approval of 2026-12-23.

1. `SpecIngestRequest` gets an optional `source_sha`. It is used only when it
   is a full 40 or 64 character hex SHA, compared in lower case. It does not
   choose what is checked out: that stays the tip of `source_branch` or `ref`.
   It is recorded as `requested_sha` only when that checkout succeeded and
   contains it (it is the tip or an ancestor, `git merge-base --is-ancestor`).
   It is an identity key (`source_identity._KEYS`), read from the record
   outside the workspace, so a rewritten `context/source.json` cannot drop it.
2. An existing attempt is replaced when it is stopped (as today), or when all of
   these hold:
   - the request names a `source_sha`;
   - the attempt's status is in `TERMINAL_STATUSES`, or is `evaluator_failed`,
     `evaluated_empty` or `stuck` (the correction loop gave up);
   - the attempt has an ingest identity record, so its commit is known;
   - the new checkout succeeds, contains that SHA and is not the tree already
     tested (the attempt's `source_sha`);
   - that SHA is neither the attempt's recorded `source_sha` nor its
     `requested_sha` (new key in `context/source.json`, what the sender named);
   - no planner of it is alive in this process;
   - nothing may still work on it, whatever its status says. This is the delete
     route's check (#1942, `_refuse_delete_of_live_task`), not a second list:
     verify Job and its result not yet restored, a running or queued task,
     a busy status, a recent review, a planner. What cannot be checked counts
     as working.
   Anything else answers `409`. A repeat, a commit of the tree already tested
   and an attempt with no record answer `spec already exists`, as today. A new
   commit that is not taken (the run has not ended, a live planner, the checkout
   failed, the commit is not in it, or the run may still be working) answers
   with its own text (`HandoverNotTestedError`). That text must not start with
   `spec already exists`: AIFactory reads that as delivered.
3. The replacement is the existing one for stopped attempts: move aside under
   the task lock, check the moved copy again, build, then delete the old one. An
   interrupted or failed build gives the old one back.
4. Before the old one is deleted, its verdicts and reports become the new
   workspace's `findings/previous_run`, with `status.json` `previous_run`. This
   reuses `_keep_previous_run`, so the existing
   `previous-run/verdicts.json` and `previous-run/triage-report.md` endpoints
   serve them. As there, a run with no verdict does not replace an older kept
   one: its reports are set aside as `findings/<name>.superseded`, which no
   endpoint serves.
5. `correction_cycle`, `last_failure_signature` and `round1_ledger` are carried
   into the new `source.json`, and `pr_number` when the request has none, so the
   attached PR still gets the verdict.
6. `rerun_count` goes up by one when an ended (not stopped) attempt is
   replaced, so a late reaper of its verify Job leaves the new run alone. A
   replaced stopped attempt keeps its count.

When the request has a `source_sha`, the route takes the task lock, recovers an
interrupted replacement, runs the live-work check, and holds the lock to the
end of the create, so no dispatch or rerun starts in between. The create raises
on the check's result only if it would replace an ended attempt. A stopped
attempt is replaced as today, whatever the checkout or the check say.

`requested_sha` is needed because the branch may already be ahead of what the
sender named. Without it, a repeat of that send would pay for another run each
time.

## Alternatives rejected

- Queue a new commit that arrives during a run: new state and a new worker. The
  sender can send again.
- Keep the whole old workspace: a new folder layout that no endpoint reads.
- A new task id per commit: AIFactory and CFactory join on the task id.
- Rerun in place (`rerun_pipeline`): it keeps the old spec text and contract,
  and the new hand-over carries new ones.
- Compare with the fetched branch tip instead of a sent SHA: a repeat from a
  sender that names no commit would start a paid run whenever the branch moved.

## Risks

- Older tests, screenshots and logs of the replaced run are removed. Only
  verdicts and reports are kept, one run back.
- The check is that the checkout contains the commit, not that it is newer. A
  delayed send of an older commit that the old run was not named for replaces
  it and tests the branch tip again; the old result is the previous run.
- A commit that was rebased away or force-pushed over is refused. The sender
  sends the commit the branch has.
- An ended attempt from before the identity record (#1825), or with an
  unreadable one, is never replaced by this path. Delete or stop it.
- A new commit sent during a run now shows in AIFactory as not sent, not as
  delivered. AIFactory does not send it again by itself.
- The check is the delete route's, with its limits: this server process only,
  and a review with no write for longer than the stall deadline, or a restore
  missing for a week, counts as over.
- The Evaluator's equivalence lane runs after `evaluator_failed` is written.
  It is synchronous on the server's event loop, so no ingest runs meanwhile.
  Making it async would need its own live-work mark.
- A `stalled` run can still recover, so it still answers `409`. A rerun or a
  delete clears it, as today.
- A completion event of the old run that no receiver has accepted yet is lost
  with the old `status.json`.
- A replaced stopped attempt now also keeps its previous verdicts, which were
  deleted before.

## Verification

All in `tests/test_ingest_new_commit.py`:

- O1: `test_a_new_commit_is_tested_after_the_end`,
  `test_a_new_commit_the_branch_has_passed_is_tested`,
  `test_a_run_the_evaluator_ended_is_replaced`,
  `test_the_attached_pr_still_gets_the_verdict`
- O5: `test_a_commit_not_pushed_yet_keeps_the_run_until_it_is`,
  `test_a_failed_checkout_keeps_the_run_and_a_retry_works`,
  `test_a_first_commit_not_pushed_yet_is_tested_later`
- Guards: `test_only_a_full_sha_replaces_a_run`,
  `test_a_run_with_no_identity_record_is_kept`,
  `test_a_live_planner_blocks_the_new_commit`,
  `test_a_run_restarted_before_the_move_is_given_back`
- O2: `test_the_same_commit_stays_refused`,
  `test_a_repeat_of_a_commit_the_branch_has_passed_is_refused`,
  `test_an_older_commit_of_the_tested_tree_is_refused`
- O3: `test_a_new_commit_waits_for_the_running_attempt`,
  `test_a_live_verify_job_blocks_the_new_commit`,
  `test_a_run_still_at_work_is_kept_whatever_its_status_says`,
  `test_the_live_work_check_runs_under_the_task_lock`
- O4: `test_a_new_commit_is_tested_after_the_end`,
  `test_a_run_with_no_verdict_keeps_the_older_one`,
  `test_a_failed_write_gives_the_ended_run_back`,
  `test_a_stopped_attempt_keeps_its_verdicts`,
  `test_the_reports_of_a_run_with_no_verdict_are_set_aside`
- Also: `test_a_rewritten_source_file_does_not_forget_the_named_commit` (O2),
  `test_a_stopped_attempt_keeps_its_rerun_count`
