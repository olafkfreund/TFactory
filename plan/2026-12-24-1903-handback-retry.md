---
status: approved
issue: 1903
spec: spec/2026-12-24-1903-handback-retry.md
tiers:
  1: "heavy - concurrency and delivery: a retry must be applied once and must end"
  2: "standard - one warning box with a regression test"
  3: "light - documentation"
reviewers:
  - agy (plan)  # independent check of the delivery rules
  - agy (diff)  # a provider other than the implementer
files:
  - intent/2026-12-24-1903-handback-retry.md
  - spec/2026-12-24-1903-handback-retry.md
  - plan/2026-12-24-1903-handback-retry.md
  - apps/backend/agents/handback/retry.py
  - apps/backend/agents/handback/send.py
  - apps/backend/agents/handback/rerun.py
  - apps/backend/agents/completion_outbox.py
  - apps/backend/agents/workspace_status.py
  - apps/web-server/server/background/completion_relay.py
  - apps/web-server/server/main.py
  - tests/test_handback_retry.py
  - apps/frontend-web/src/components/tfactory/TFactoryTaskDetail.tsx
  - apps/frontend-web/src/components/tfactory/__tests__/TFactoryTaskDetail.test.tsx
  - guides/aifactory-handback.md
  - docs/environment-reference.md
  - CHANGELOG.md
dependencies: []
---

# Plan: a hand-back AIFactory refuses for now is sent again (#1903)

TFactory posts a correction once. AIFactory's queued 409 (AIFactory#2472) and its
503 lose it. The refused payload is now kept and sent again.

Rules, all decided by the manager on the owner's pre-approval of 2026-12-23:

- Retry only 503, and 409 whose detail holds "waits in the build queue". Everything
  else is final, including timeouts: AIFactory may have accepted the request.
- The retry posts the stored payload, so AIFactory's receipt
  (`[tfactory_task_id, tested_sha, manifest_hash]`) applies it at most once.
- One entry per task in `<workspace root>/outbox/handback/`, driven by
  `completion_outbox.enqueue` and `relay_once` (backoff, attempt bound, `dead/`).
  No second retry mechanism and no new setting.
- Give up after the outbox's attempt bound or 24 hours.
- Drop the entry when the task's `[status, completion_id]` changed, its folder is
  gone, or a new send starts. Check the identity record before every send (#1825).
- Read the owner before the POST. Write a note only while the task still has that
  owner and, from the relay, the entry is still the same one.
- Store the spec path absolute. An unusable outbox never stops a send.
- A refusal that cannot be stored is noted `failed`, never `retrying`. The reason
  reads `HTTP <code>: <detail>; no retry: <error>`.
- `status.json` gets `handback_delivery: {state, reason}` (`retrying`, `failed`,
  `sent`). A status change removes it, and so does a rerun. `rerun_pipeline`
  writes `status.json` itself, so it pops the note next to `verify_pending`.
  The task detail shows the first two states.
- The web server's relay loop always starts; `APP_COMPLETION_RELAY_ENABLED` still
  decides completion events only. The log line "Completion relay enabled" is
  written only when that setting is on.
- A relay pass creates no folder while nothing was ever queued.
- The entry's envelope is `{id, spec_dir, payload, aifactory, owner, queued_at}`.
  It has no top-level `status`. `relay_once` retries an envelope whose `status`
  is final for ever, past the attempt bound. The task's status is inside `owner`.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 A queued 409 or a 503 is sent again, unchanged, until accepted or duplicate | the 409-then-503 and duplicate tests | pre-merge |
| O2 The retries end, by number and within 24 hours | the two "bounded" tests and the "no top-level status" test | pre-merge |
| O3 A newer run, verdict or send stops the older retry | the two "newer" tests, the "new send" test, the three "during" tests (four cases), the "rerun" test and the "removed task" test | pre-merge |
| O4 A waiting retry survives a web server restart | `test_the_retry_is_on_disk_and_outside_the_completion_queue` the two "completion events off" tests and the "nothing queued" test | pre-merge |
| O5 A waiting or undelivered correction is shown on the task | the "final refusal" test, the "unusable outbox" tests and the three vitest cases | pre-merge |

## Steps

1. The retry and its driver, one commit, test first.
   - `tests/test_handback_retry.py` (new): fake sender, temporary workspace root,
     zero backoff, driven through `run_one_relay`.
   - `handback/retry.py` (new): `failure(exc) -> (reason, temporary)`, `record`,
     `owner`, `queue`, `discard`, `relay`.
     - `owner` is `[status, completion_id]`, or `None` on an `OSError`.
     - `queue` raises `OSError` when `owner` was `None`. It queues nothing when
       the owner changed during the POST.
     - `discard` unlinks under the outbox state lock and suppresses `OSError`.
     - `relay` returns at once when `outbox/handback` does not exist.
   - `handback/send.py`: new `post(spec, payload, request, sender_fn)` holds the
     baseline SHA capture, the POST and the record of it, and reports a
     `success: false` answer. `send_correction` reads `retry.owner`, calls
     `retry.discard`, then `post`, then `retry.queue` or `retry.record`. An
     `OSError` from `queue` is caught and noted `failed`. `SendResult` is
     unchanged, except that an HTTP error now reads `HTTP <code>: <detail>`.
   - `handback/rerun.py`, `rerun_pipeline`: pop `handback_delivery`.
   - `completion_outbox.py`: `relay_once(..., on_dead=None)`, called after
     `_dead_letter`; `outbox_root(..., create=True)`, so `relay` can look
     without creating.
   - `workspace_status.py`, `write_status_patch`: pop `handback_delivery` when the
     status changes.
   - `background/completion_relay.py`: `run_one_relay(completions=True)` always
     runs `retry.relay()`; `completion_relay_loop` passes the flag on. Update the
     module docstring.
   - `main.py`: always start the loop, passing
     `settings.COMPLETION_RELAY_ENABLED`; keep the "enabled" log under the setting.

   red: `pytest tests/test_handback_retry.py`, with the new test file on the
   current code. 21 of 28 cases fail.
   → verify by `pytest tests/test_handback_*.py tests/test_completion_*.py tests/test_web_completion_relay.py tests/test_triager_integration.py`
   plus the test files that import `server.main`
   (`grep -rlE 'server\.main|server import main' tests apps/web-server/tests --include='test_*.py'`),
   plus the other files that name what changed
   (`grep -rlE 'workspace_status|rerun_pipeline|task_rerun|outbox_root' tests apps/web-server/tests --include='test_*.py'`),
   and `ruff check` and `ruff format --check` on the changed Python files
   Deps: none
   Traps: no network and a temporary HOME in tests; use `trust_identity_file`; read
   an HTTP error body only once; `read_status(strict_io=True)` so that an unreadable
   status reschedules instead of dropping the retry; never put `status` at the top
   level of the envelope; `rerun_pipeline` does not go through `write_status_patch`.
   Skills: none
2. `TFactoryTaskDetail.tsx`, `StatusPanel`: a warning box (`role="alert"`) for
   `handback_delivery.state` `retrying` or `failed`, with the reason. Three test
   cases: `failed` and `retrying` warn, `sent` does not.
   → verify by `vitest run src/components/tfactory/__tests__/TFactoryTaskDetail.test.tsx` and
   `tsc --noEmit` in `apps/frontend-web`
   Deps: 1
   Traps: none
   Skills: none
3. `guides/aifactory-handback.md`: section "When AIFactory cannot take it yet".
   `docs/environment-reference.md`: the `TFACTORY_HANDBACK_SEND` and
   `APP_COMPLETION_RELAY_ENABLED` rows.
   `CHANGELOG.md`, `## Unreleased`, `### Fixed`: one entry.
   → verify by `git diff --stat`
   Deps: 1, 2
   Traps: none
   Skills: none

## Tests

New: `tests/test_handback_retry.py` (28 cases) and three vitest cases. In a trial
of this design all pass. On the current code 21 of the 28, and 2 of the 3 vitest
cases, fail; the `sent` case passes there, as no box exists.

The 31 files of Step 1's first two commands give 632 passed and 26 skipped on the
trial. The 17 further files of the third command give 636 passed. The task detail
vitest file gives 47 passed and `tsc --noEmit` is clean.

Each guard was removed alone on a copy and a test failed. One exception: the
state lock in `retry.discard` closes a race between two threads, and no test
reaches it.

## Rollback

Revert the commits. Waiting entries in `outbox/handback/` are then ignored;
`handback_delivery` in `status.json` is not read by older code.

## Deviations

## Evidence

- 1 red: `pytest tests/test_handback_retry.py` with the code of dev → 25 failed, 3 passed
- 1: da169426
- 1: `pytest -n 4` over the files that use the hand-back, the completion outbox and relay, the workspace status and server.main → 1694 passed, 26 skipped
- 1: `python scripts/ratchet_lint.py --base origin/dev` → PASSED
- 2 red: `npx vitest run src/components/tfactory/__tests__/TFactoryTaskDetail.test.tsx` with the code of dev → 2 failed, 45 passed
- 2: `npx vitest run` → 560 passed
- 2: `npx tsc --noEmit -p .` → no errors
- 3: guides/aifactory-handback.md
- 3: docs/environment-reference.md
- 3: CHANGELOG.md
- O1: `pytest tests/test_handback_retry.py` → 28 passed
- O2: `pytest tests/test_handback_retry.py` → 28 passed
- O3: `pytest tests/test_handback_retry.py` → 28 passed
- O4: `pytest tests/test_handback_retry.py` → 28 passed
- O5: `npx vitest run src/components/tfactory/__tests__/TFactoryTaskDetail.test.tsx` → 47 passed

## Review triage

- agy-plan r1: 5 findings
- agy-plan r1 F1 [blocker] rerun_pipeline leaves the old delivery note => fixed (323a0dbf)
- agy-plan r1 F2 an unusable outbox at the first 409 or 503 is not described => fixed (323a0dbf)
- agy-plan r1 F3 a top-level status would switch off the attempt bound; the tried code has none, now written down and tested => fixed (323a0dbf)
- agy-plan r1 F4 a relay pass creates the folder with nothing queued, and the startup log changed => fixed (323a0dbf)
- agy-plan r1 F5 numbers and names differ between plan and spec => fixed (323a0dbf)
- agy-plan r2: 1 finding
- agy-plan r2 F1 on_dead must not need the pending file, and lock order must not invert => rejected: the tried code already takes the outbox lock before the status lock everywhere, and accepts a missing pending file
- agy-diff r1: 2 findings
- agy-diff r1 F1 some tests pass without the change; the four drop tests do not assert that a retry was waiting => fixed (3f5690e2)
- agy-diff r1 F2 with completion events off the relay task exists and logs its start => rejected: intended, the retries need the loop
