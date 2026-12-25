---
status: draft
issue: 1914
tiers:
  1: "standard - refetch logic in one component, with regression tests"
  2: "standard - refresh and label logic in the log viewer, with a regression test"
  3: "light - changelog"
reviewers:
  - agy (plan)  # independent check of the refetch and stop rules
  - agy (diff)  # a provider other than the implementer
files:
  - plan/2026-12-25-1914-task-detail-stale.md
  - apps/frontend-web/src/components/tfactory/TFactoryTaskDetail.tsx
  - apps/frontend-web/src/components/tfactory/TFactoryLogViewer.tsx
  - apps/frontend-web/src/components/tfactory/__tests__/TFactoryTaskDetail.test.tsx
  - apps/frontend-web/src/components/tfactory/__tests__/TFactoryTaskDetail.refresh.test.tsx
  - guides/e2e-smoke.md
  - CHANGELOG.md
dependencies: []
---

# Plan: the task page follows the run (#1914)

## Why

Checked on dev at c683f04d. All three faults are still there.

- Verdicts are fetched only by the Verdicts click (`onSelectTab`), so a direct
  Evidence click has no per-test rows.
- The log WebSocket (`websocket_logs`) sends one snapshot and then only waits.
  The viewer reconnects only on close and says `Live` for any open socket.
- `verdictsRequested`, `reportRequested` and `acRequested` are never reset. A
  failed first fetch also latches.

The root cause: only the task detail is followed. The page learns about changes
by one way, `useVisibilityAwarePolling` of the detail every 5 s. No event stream
exists for TFactory tasks. Nothing else hangs off that poll.

## Proposed outcome

- **O1.** Evidence shows per-test rows without a visit to Verdicts.
- **O2.** Verdicts, badge and merge count follow a changed run. Report and ledger
  follow it when their tab is open. A failed refetch keeps what was shown and is
  retried. A late answer for an earlier state is dropped.
- **O3.** The Logs tab gets new lines and says `Live` only when lines arrived.
- **O4.** Nothing is polled while the page is hidden or after the run ended.

Known limit, for the approver: an ended run has no timer. A hand-back note or a
rerun that starts after the run ended does not show on a visible, untouched page.
It shows on a tab click, or when the hidden page comes back. The poll can also
stop between `triaged` and the write of `handback_delivery`, because the send
happens after the status write. A slow poll would close this, but the task says
to stop fetching once ended.

## Design

Decided by the manager on the owner's pre-approval of 2026-12-23:

- The detail poll stays the only thing that fetches. No server change and no new
  endpoint. The one new timer only clears the `Live` label.
- Run key: `status_json.status` plus `status_json.updated_at`. Every
  `write_status_patch` sets `updated_at`.
- One hook, `useRunDoc`, holds verdicts, report and ledger. It fetches when the
  artefact is wanted and the key differs. Only verdicts also refetch with their
  tab closed, for the badge and merge count. Only the answer to the latest
  request is applied. A failure keeps the old data (a 404 clears it) and is
  retried on the next tab click or key change.
- Verdicts are wanted on the Verdicts and Evidence tabs. Evidence rows are
  derived from them. The Evidence gallery stays mounted while they load; a
  loading line shows above it and only the empty message is held back.
- `MergeActionBar` is keyed by `completion_id`, so a new result drops an old
  preview, merge message and dismissed flag.
- Ended: a final status (`triaged`, `triaged_empty`, `triager_failed`, `failed`,
  `planner_failed`, `gen_functional_failed`, `generated_empty`, `stuck`,
  `reviewed`, `review_failed`, `source_checkout_failed`), with no
  `verify_pending` and no `handback_delivery.state == "retrying"`.
  `evaluator_failed` is not ended, the Triager can still run. `stalled` is not
  ended. `planned_empty` is not ended, gen_functional follows it.
  `workspace_restore_failed` is only a job-state row value and is never written to
  `status.json`, which is what the page reads. `evaluated_empty` is not ended:
  the Job pipeline (`run_verify_pipeline`) runs the Triager after it. The
  in-pod path does not, so such a run there stays polled, as today.
- A finished run has no timer. A tab click, or the hidden page coming back
  (`usePageVisibility`), refetches the detail once, which restarts polling if the
  run runs again.
- Logs: the server sends one snapshot per connection, so each new detail answer
  makes the viewer reconnect quietly (no "Connecting" flash, payload kept). Each
  connection is authenticated again, so no access rule changes. Opening the tab
  connects once. A refresh that arrives before the socket has its snapshot is
  done after that snapshot, so a slow server is not cut off and the last lines
  of a run are not missed.
- A dropped log socket is not reconnected while the page is hidden, or after the
  run ended once it has its snapshot. The next refresh reconnects it.
  Cost: each open Logs tab on an active run reads the log files and adds the
  server's WebSocket accept, open and close log lines every 5 s.
- Status line when open: `Live` only if this snapshot differs from the one
  before, else `Connected — no new lines`, or `Run finished`. `Live` also expires
  after 15 s (three default poll periods) without a new snapshot, so failing
  detail polls do not leave it on screen.

Rejected: a server push loop or a refresh message on the open socket. Both need
a server change and a new permission check on a long-lived socket.

Task switching: the Portal unmounts the detail to go back to the list, so an
answer for a closed task cannot reach another task. The viewer detaches the
handlers of a replaced socket, and `useRunDoc` also compares the loader, which
changes with `specId` and `projectId`. No Portal change.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 Evidence without Verdicts | test "shows per-test evidence without opening Verdicts first" | pre-merge |
| O2 Documents follow the run | the "refetches", "failed fetch", "keeps what is shown", "merge preview" and "late answer" tests | pre-merge |
| O3 Logs refresh, honest Live | tests "refreshes the log with the poll ...", "one more snapshot ...", "no snapshot yet ..." and "drops Live ..." | pre-merge |
| O4 No needless polling | the "finished run", "page comes back", "keeps polling" and "hidden" and "dropped log" tests | pre-merge |

## Steps

The tried diff is `/tmp/claude-1000/s/816111508701/scratchpad/wave4/tf1914.patch`, and the new
test file is in `/tmp/claude-1000/s/816111508701/scratchpad/wave4/tf1914-tests/`. If gone, the Design above is
enough.

1. `TFactoryTaskDetail.tsx`: add `runEnded` and `useRunDoc` above the main
   component. Add the look-again effect on page visibility. Replace the verdicts, report, ledger and evidence state and the
   fetch branches of `onSelectTab`. Pass `ended ? 0 : pollMs` to the poll. Pass
   `refreshOn={detail}` and `ended` to the log viewer. Show loading and error on
   the Evidence tab. In `TFactoryTaskDetail.test.tsx`, the two tests that count
   fetches ("fetches verdicts lazily on tab open", "does not refetch report on
   subsequent tab opens") use a running status. Add the refresh test file.
   Verify with `npx vitest run src/components/tfactory`.
2. `TFactoryLogViewer.tsx`: props `refreshOn` and `ended`; `refreshRef` inside
   the connect effect (detach handlers, close, `connect(true)`); `live` from a
   comparison of `JSON.stringify(payload.files)`; the three open labels; the 15 s `Live` expiry; wait for the snapshot before
   a refresh; no reconnect while hidden or ended (Design). Keep
   `data-testid="ws-status-open"`. Same verify command.
3. `CHANGELOG.md`, Unreleased, Fixed: one entry for #1914.
   `guides/e2e-smoke.md`, "Live log streaming": say the portal now takes a new
   snapshot with each detail poll. No API description changes.

## Tests

From the repo root, with a temporary HOME:

- `npm ci --ignore-scripts --no-audit --no-fund`
- `npm run typecheck`, `npm run lint`, `npm run build`, `npm test` in
  `apps/frontend-web`: all pass (tried: 580 tests,
  lint 0 errors).
- The repo has no `format:check` script and no prettier config.
- Red on old code: the refresh test file gives 16 failed, 4 passed. The four
  that pass guard behaviour the old code already had by polling always: the
  hidden page, the two "keeps polling" cases and "page comes back".
- Mutation check on the trial copy: 18 single-line breaks of the new rules, each
  caught by `npx vitest run src/components/tfactory`.

## Rollback

Revert the commit. Frontend only, no stored data.

## Deviations

## Evidence

## Review triage
