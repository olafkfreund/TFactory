---
status: draft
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
- `status.json` gets `handback_delivery: {state, reason}` (`retrying`, `failed`,
  `sent`); a status change removes it. The task detail shows the first two.
- The web server's relay loop always starts; `APP_COMPLETION_RELAY_ENABLED` still
  decides completion events only.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 A queued 409 or a 503 is sent again, unchanged, until accepted or duplicate | the 409-then-503 and duplicate tests | pre-merge |
| O2 The retries end, by number and within 24 hours | the two "bounded" tests | pre-merge |
| O3 A newer run, verdict or send stops the older retry | the two "newer" tests, the "new send" test and the four "during" cases | pre-merge |
| O4 A waiting retry survives a web server restart | `test_the_retry_is_on_disk_and_outside_the_completion_queue` and the two "completion events off" tests | pre-merge |
| O5 A waiting or undelivered correction is shown on the task | the "final refusal" test and the vitest case | pre-merge |

## Steps

1. The retry and its driver, one commit, test first.
   - `tests/test_handback_retry.py` (new): fake sender, temporary workspace root,
     zero backoff, driven through `run_one_relay`.
   - `handback/retry.py` (new): `failure(exc) -> (reason, temporary)`, `record`,
     `owner`, `queue`, `discard`, `relay`. `discard` unlinks under the outbox state
     lock and suppresses `OSError`.
   - `handback/send.py`: new `post(spec, payload, request, sender_fn)` holds the
     baseline SHA capture, the POST and the record of it, and reports a
     `success: false` answer. `send_correction` calls `retry.discard`, then `post`,
     then `retry.queue` or `retry.record`, with `retry.owner` read before the POST. `SendResult` is unchanged, except that
     an HTTP error now reads `HTTP <code>: <detail>`.
   - `completion_outbox.py`: `relay_once(..., on_dead=None)`, called after
     `_dead_letter`.
   - `workspace_status.py`, `write_status_patch`: pop `handback_delivery` when the
     status changes.
   - `background/completion_relay.py`: `run_one_relay(completions=True)` always
     runs `retry.relay()`; `completion_relay_loop` passes the flag on. Update the
     module docstring.
   - `main.py`: always start the loop, passing
     `settings.COMPLETION_RELAY_ENABLED`.

   → verify by `pytest tests/test_handback_*.py tests/test_completion_*.py tests/test_web_completion_relay.py tests/test_triager_integration.py`
   plus the test files that import `server.main`
   (`grep -rlE 'server\.main|server import main' tests apps/web-server/tests --include='test_*.py'`),
   and `ruff check` and `ruff format --check` on the changed Python files
   Deps: none
   Traps: no network and a temporary HOME in tests; use `trust_identity_file`; read
   an HTTP error body only once; `read_status(strict_io=True)` so that an unreadable
   status reschedules instead of dropping the retry.
   Skills: none
2. `TFactoryTaskDetail.tsx`, `StatusPanel`: a warning box (`role="alert"`) for
   `handback_delivery.state` `retrying` or `failed`, with the reason; one test.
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

New: `tests/test_handback_retry.py` (20 cases) and one vitest case. In a trial of
this design they pass; on the current code 15 of the 20 and the vitest case fail.
The related Python files, `server.main` importers included, give 746 passed and
26 skipped on the trial.

## Rollback

Revert the commits. Waiting entries in `outbox/handback/` are then ignored;
`handback_delivery` in `status.json` is not read by older code.

## Deviations

## Evidence

## Review triage
