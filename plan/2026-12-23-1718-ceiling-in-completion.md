---
status: approved
issue: 1718
tiers:
  1: "standard — local logic in the push-back marker and completion, with a regression test"
  2: "light — changelog and one guide section"
reviewers:
  - agy (plan)  # read-only review of the draft; step 1 is not light
  - agy (diff)  # another provider than the implementer
files:
  - apps/backend/agents/verify_workspace.py
  - apps/backend/agents/verify_pipeline.py
  - apps/backend/agents/triager.py
  - tests/test_verify_workspace.py
  - CHANGELOG.md
  - docs/completion-event-envelope.md
  - plan/2026-12-23-1718-ceiling-in-completion.md
dependencies: []
---

# Plan: a token-ceiling stop is named in the verify completion (#1718, epic outcome O4)

This is one slice of the epic. Its approved intent is
`intent/2026-12-22-1718-verify-attempt-identity.md`. This plan covers O4 only
and keeps that id. The PR says `Refs #1718`, not `Closes`.

## Why

A packed verify Job that runs over `TFACTORY_RUN_TOKEN_CEILING` ends its job row
`stuck`. The control plane then restores the archive and sends the completion.
It cannot recompute the ceiling, because the usage baseline lived in the Job's
process (`triager.py`, `ceiling = None if archived else ...`). The event says
`verify_job_failed: Job ended without a valid verdict`.

`docs/environment-reference.md` already promises
`halt_reason: token_ceiling: ...`. Dispatch always packs, so every Job-mode
verify takes this path.

O1 and O2 are done on `dev` (#1823, PR #1829). O3 and O5 come later.

## Proposed outcome

- **O4.** An attempt stopped by the token ceiling says so in its completion.

## Design

The Job writes the ceiling reason into its push-back marker
(`.pushed_back.json`). The restore reads it when it builds the completion.

- The marker is written once per push-back, is checked against this job and
  dispatch, and is never restored. So a rerun cannot inherit an old reason.
- The archive comes from the sandbox. The reader accepts only the exact
  sentence `run_guard` writes, with two numbers of at most 12 digits. Anything
  else is no reason. So the sandbox cannot send its own text, or a large one,
  to the webhook, and the field can only turn a result into a failure.
- An old Job image writes no field, so the event is as before. An old control
  plane ignores the field. No migration.

Decided by the manager on the owner's pre-approval of 2026-12-23: the reason
goes in the marker, not in `status.json`. A status field would need clearing on
every rerun path.

Scope: this covers the packed Job path only. An in-process run whose event is
rebuilt by another process (`workspace_status.replay_completions`, for example
after a restart) still recomputes the ceiling against an empty baseline, so it
can report success. That predates this change and needs an unsent first result
to show. A restore that does not publish (no webhook set) leaves the same gap:
the marker is not restored, so a later replay does not know the ceiling. Both are
a follow-up, not part of this slice.

Rejected:

- `ceiling_reason` in `status.json`: it survives into the next attempt unless
  every rerun path clears it.
- Reading the job row's `error`: it also holds push-back and reap reasons, and
  the sweep would have to pass it through the retry receipt.
- Recomputing in the control plane: the baseline is not there.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O4 an attempt stopped by the token ceiling says so in its completion | `pytest tests/test_verify_workspace.py -k token_ceiling_stop` | pre-merge |

## Steps

1. Carry the reason from the Job to the completion, test first.
   - `tests/test_verify_workspace.py` (end of file): add
     `test_a_token_ceiling_stop_is_named_in_the_restored_completion`, with a
     run over and a run under the ceiling. It runs the real pipeline `main`,
     the restore sweep and the outbox. Add
     `test_a_marker_reason_that_is_not_a_token_ceiling_is_ignored`: another
     string, the right start with extra text, a second line, a 13-digit number,
     a number and a null all read as no reason.
   - `apps/backend/agents/verify_workspace.py`, `mark_pushed_back` (about line
     340): take `ceiling_reason: str | None = None` and add it to the marker
     when set. Add `pushed_back_ceiling(src)` above `restore_outcome`; it
     returns the string only when the whole of it matches
     `token_ceiling: run used <1-12 digits> tokens, ceiling <1-12 digits>`.
   - `apps/backend/agents/verify_pipeline.py`, `main` (about line 334): pass
     `ceiling_error`, already computed above, to `mark_pushed_back`.
   - `apps/backend/agents/triager.py`, `_build_completion_envelope` (about line
     890): when `archived`, take the ceiling from
     `pushed_back_ceiling(spec_dir)` (here `spec_dir` is the unpacked archive);
     otherwise call `ceiling_exceeded` as now.

   Verify: the new test fails before the code change on the over-ceiling case
   and passes after it.
   Deps: none
   Traps: import `verify_workspace` inside the function, as the module does for
   other packed-path code. The test must reset `run_guard._BASE`.
   Skills: none

2. `CHANGELOG.md`, `## Unreleased` / `### Fixed`: one entry naming #1718.
   `docs/completion-event-envelope.md`: add `### Token ceiling (#1510)` before
   `## Channels`.
   Verify: `git diff --stat` shows both files.
   Deps: 1
   Traps: none
   Skills: none

## Post-merge

1. Nothing to run. The next deploy updates the Job image and the control plane
   together; either order is safe.

## Tests

`pytest tests/test_verify_workspace.py tests/test_verify_pipeline.py
tests/test_verify_dispatch.py tests/test_triager_completion_webhook.py
tests/test_completion_envelope.py tests/test_completion_owed.py
tests/test_run_guard.py tests/test_rerun_old_verify_job.py`: all pass.
Run with a temporary `HOME`.

## Rollback

Revert the commit. Nothing stored needs cleaning: the extra marker field is
ignored by the old code.

## Deviations

None yet.

## Evidence

- 1 red: `pytest tests/test_verify_workspace.py -k token_ceiling` with the code of origin/dev → 8 failed, 1 passed
- 1: `pytest -n 4` on the eight files of `## Tests` → 368 passed
- 2: CHANGELOG.md
- O4: `pytest tests/test_verify_workspace.py -k token_ceiling` → 9 passed

## Review triage

- agy-plan r1: 2 findings
- agy-plan r1 F1 [blocker] high plan/2026-12-23-1718-ceiling-in-completion.md:45-47,76-80: `pushed_back_ceiling(src)` accepts any string starting with `token_ceiling:` with no format or length vali => fixed (c77e0a619e)
- agy-plan r1 F2 low plan/2026-12-23-1718-ceiling-in-completion.md:54-58: The Scope note describes `workspace_status.replay_completions` missing the ceiling only for an in-process run, bu => fixed (c77e0a619e)
- agy-diff r1: 0 findings
