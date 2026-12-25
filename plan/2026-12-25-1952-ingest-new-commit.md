---
status: draft
issue: 1952
spec: spec/2026-12-25-1952-ingest-new-commit.md
tiers:
  1: "standard - new regression tests for the three cases"
  2: "heavy - replaces and deletes a workspace under the task lock (concurrency, data loss)"
  3: "heavy - decides when an ingest may replace a run, against a live verify Job"
  4: "light - changelog and two guide paragraphs"
reviewers:
  - agy (plan)  # independent check of the replacement rules
  - agy (diff)  # a provider other than the implementer
files:
  - intent/2026-12-25-1952-ingest-new-commit.md
  - spec/2026-12-25-1952-ingest-new-commit.md
  - plan/2026-12-25-1952-ingest-new-commit.md
  - apps/backend/agents/tools_pkg/tools/task_control.py
  - apps/web-server/server/routes/specs.py
  - tests/test_ingest_new_commit.py
  - guides/spec-sources.md
  - docs/capabilities-and-usage.md
  - CHANGELOG.md
dependencies: []
---

# Plan: a new commit of a handed-over task is tested (#1952)

`POST /api/specs/ingest` answers `409` for every known task id except a
stopped attempt, so a fixed build is never tested. An ended attempt is now
replaced when the sender names another commit.

Decisions, by the manager on the owner's pre-approval of 2026-12-23:

- `source_sha` in the request counts only as full 40 or 64 hex, lower-cased.
  Absent or anything else: today's behaviour. It never chooses the checkout.
- Replace when stopped (as today), or: status in `TERMINAL_STATUSES`,
  `evaluator_failed` or `evaluated_empty`, the SHA is neither the recorded
  `source_sha` nor `requested_sha`, the identity record exists, no live planner,
  no unfinished verify Job, and the new checkout succeeds, contains the SHA and
  is not the tree already tested (`source_sha`). Otherwise `409`. Nothing is
  queued. `stalled` can still recover, so it is not replaced.
- `requested_sha` is recorded only when the checkout contains it.
- A new commit that was not taken (run not ended, live planner, failed
  checkout, missing commit, unfinished Job) answers with a text that does not
  start with `spec already exists`, which AIFactory reads as delivered.
- Kept from the old attempt: verdicts and reports as `findings/previous_run`,
  and `correction_cycle`, `last_failure_signature`, `round1_ledger`, and
  `pr_number` when the request has none. All else is removed. `rerun_count` goes up for an ended, not stopped, attempt.
- No new folder, endpoint, setting or dependency.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 A new commit handed over after the earlier run has ended is tested | test_a_new_commit_is_tested_after_the_end, test_a_new_commit_the_branch_has_passed_is_tested, test_a_run_the_evaluator_ended_is_replaced, test_the_attached_pr_still_gets_the_verdict | pre-merge |
| O2 The same commit stays a 409 and changes nothing | test_the_same_commit_stays_refused, test_a_repeat_of_a_commit_the_branch_has_passed_is_refused, test_an_older_commit_of_the_tested_tree_is_refused | pre-merge |
| O3 While a run goes on, a new commit is refused and nothing the run uses is replaced | test_a_new_commit_waits_for_the_running_attempt, test_a_live_verify_job_blocks_the_new_commit | pre-merge |
| O4 The earlier run's verdicts and reports stay readable | test_a_new_commit_is_tested_after_the_end, test_a_run_with_no_verdict_keeps_the_older_one, test_a_failed_write_gives_the_ended_run_back, test_a_stopped_attempt_keeps_its_verdicts | pre-merge |
| O5 An ended run is not given up for a commit that cannot be tested | test_a_commit_not_pushed_yet_keeps_the_run_until_it_is, test_a_failed_checkout_keeps_the_run_and_a_retry_works, test_a_first_commit_not_pushed_yet_is_tested_later | pre-merge |

## Steps

Line numbers are from `dev` before #1942 and #1947. Those merge first; rebase,
then start. Only `CHANGELOG.md` is expected to overlap.

1. `tests/test_ingest_new_commit.py` (new): call `specs.ingest_spec` against a
   real temporary git origin with `TFACTORY_AUTO_PLAN=0`. Cases: same commit
   (running and ended, and no SHA) is 409 and unchanged; new commit with status
   pending, planning, triaging, evaluated, stalled is 409 with its own text and
   unchanged; `evaluator_failed` and `evaluated_empty` are replaced; a stopped
   attempt keeps its verdicts; an attached `pr_number` survives; an older commit
   of the tested tree is refused; new commit after
   `triaged` is replaced, previous run readable, loop keys carried,
   `rerun_count` 1, `.replaced` empty; a second replacement after a run with no
   verdicts keeps the older ones; a repeat of a named SHA the branch has passed
   is 409; a live verify Job keeps a repeat at `spec already exists` and gives a
   new commit its own text; an unpushed commit and an unreachable origin keep
   the run and work on a later send; a short SHA, a branch name, an upper-case
   repeat, no identity record, a live planner and a status that turns
   non-terminal before the move are all 409 (the last two with their own text); a failing `status.json` write gives
   the ended run back
   → verify by running it before steps 2 and 3: 20 of the 25 tests fail.
   Deps: none
   Traps: run with a temporary HOME. Never a real portal.
   Skills: none
2. `apps/backend/agents/tools_pkg/tools/task_control.py`,
   `create_spec_ingest_workspace` (about lines 1211-1640):
   - new keyword `requested_sha: str | None = None`; blank it unless it fully
     matches `[0-9a-f]{40}|[0-9a-f]{64}` after `.lower()`; say so in the
     docstring;
   - new exception `HandoverNotTestedError`, helper `_contains(clone, sha,
     head)` (`git merge-base --is-ancestor`), and keyword
     `unfinished_job: str | None = None`;
   - rename `replace_stopped` to `replace_old`;
   - add `_is_replaceable(attempt)` beside `_is_stopped`: stopped, or
     status in `TERMINAL_STATUSES | {"evaluator_failed", "evaluated_empty"}` and
     `_is_new_commit(attempt)`: `requested_sha` is set, not in the `source_sha` /
     `requested_sha` of `source_identity.load(attempt, spec_dir)`, and that does
     not say `identity_missing`. Do not change the shared status set. Use it for
     the first check and for the re-check of the moved copy;
   - both refusals raise `_refusal(attempt)`: `HandoverNotTestedError` for a new
     commit, else the `spec already exists` `FileExistsError`;
   - run the `live_planner` check when `stop_state` is set or the attempt is not
     stopped;
   - then, when `unfinished_job` is set and the attempt to be replaced is not
     stopped, raise `HandoverNotTestedError(unfinished_job)`, before any move;
   - after the checkout, set `contained` (checkout succeeded and `_contains`);
     when replacing a not stopped attempt without it, raise
     `HandoverNotTestedError`, and when `source_sha` equals the old attempt's,
     raise the `FileExistsError`; both inside the `try` that gives the old one
     back;
   - before the identity record is renamed: put `requested_sha` into `source`
     when `contained`, and when replacing copy `correction_cycle`,
     `last_failure_signature`, `round1_ledger`, `pr_number` from
     `source_identity.load(aside, spec_dir)` where `source` has no value;
   - before `status.json` is written, when replacing, call a new
     `_carry_previous_run(aside, spec_dir, status)`: copy
     `findings/previous_run` (`symlinks=True`), `verdicts.json` and
     `_RUN_REPORTS` (`follow_symlinks=False`) into the new `findings`, call
     `handback.rerun._keep_previous_run(spec_dir, old_status)`, unlink the new
     `findings/verdicts.json`, take over `previous_run`, and set
     `rerun_count` = old + 1 unless the old phase is `stopped`. Only the new
     folder is written, so a give-back finds the old one untouched
   → verify by the new tests plus `tests/test_spec_ingest_workspace.py` and
   `tests/test_task_lock.py`.
   Deps: 1
   Traps: the whole function runs under the task lock and is synchronous; add no
   await. `test_rerun_during_a_replacement_is_refused` expects no
   `rerun_count` after a stopped attempt is replaced.
   Skills: none
3. `apps/web-server/server/routes/specs.py`: add
   `source_sha: str | None` to `SpecIngestRequest` with a description (it is the
   OpenAPI text; no OpenAPI file is committed). In `ingest_spec`, after
   `safe_spec_id`, when `req.source_sha` is set, await
   `rerun.refuse_while_verify_job_runs(rerun.spec_dir_for(...))` and keep
   the text of `VerifyJobUnfinishedError` as `unfinished_job` instead of
   raising. Pass it and
   `requested_sha=req.source_sha` to the create call, and turn
   `HandoverNotTestedError` into a 409 with its own text. No `await` between the
   probe and the create
   → verify by the new tests and `apps/web-server/tests/test_specs_route.py`.
   Deps: 2
   Traps: none
   Skills: none
4. `guides/spec-sources.md` (before the curl example): when a known `spec_id`
   is replaced, what stays readable and where, and when the sender has to send
   again. `docs/capabilities-and-usage.md`
   (after "The AIFactory build handoff uses..."): the same in two sentences.
   `CHANGELOG.md` `## Unreleased` / `### Fixed`: one entry
   → verify by reading the diff.
   Deps: 3
   Traps: none
   Skills: none

## Tests

```
pytest tests/test_ingest_new_commit.py tests/test_spec_ingest_workspace.py \
  tests/test_task_lock.py tests/test_handover_worktree.py \
  tests/test_stop_during_ingest.py tests/test_verify_branch_ingest.py \
  apps/web-server/tests/test_specs_route.py
ruff check <changed files> && ruff format --check <changed files>
```

All pass.

## Rollback

Revert the commit. Workspaces written meanwhile stay readable: `requested_sha`
is an extra key that old code ignores.

## Deviations

None yet.

## Evidence

Trial run (scratch copy, not the branch): 217 passed and 2 failed for the files
above. The 2 (`test_spec_ingest_workspace.py`) come from running inside a copy
with no `origin` remote; that file passes from another working folder. On old
code the new file has 20 failed, 5 passed.

## Review triage

Review findings, all checked in the code and fixed:

- A failed checkout or an unpushed commit replaced the ended run and then
  refused the retry. Now kept, and `requested_sha` is recorded only when the
  checkout contains it.
- A repeat during a verify Job lost the `spec already exists` text. Fixed.
- An attempt with no identity record was replaced by its own commit. Fixed.
- No test for the full-SHA rule, the re-check of the moved copy or the live
  planner. Added.
- The guide did not say that the sender has to send again. Added.
- `evaluator_failed` and `evaluated_empty` could never be replaced. Fixed.
- The attached PR number was lost with the old run. Carried over.
- A new commit during a run read as delivered. It now has its own text.
- An older commit of the tested tree started a second run. Refused.
- No test for the verdicts of a replaced stopped attempt. Added.
- Not changed: the new test functions have no type annotations, as in the
  neighbouring test files.
