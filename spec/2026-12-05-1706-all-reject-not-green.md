---
status: approved
issue: 1706
intent: intent/2026-12-05-1706-all-reject-not-green.md
---

# Spec: An all-reject triaged run must not look green

## Design

The server derives the envelope's `outcome` for each task and ships it next to `status`; the portal colours a `triaged` task red when that outcome is `failure`. The rule itself is not copied anywhere.

1. **One rule, one evidence builder (backend).** `apps/backend/agents/triager.py` builds the `CompletionEvidence` dict inline in `_build_completion_envelope` (lines 865-877) and passes it to `_status_verdict` (line 878). Move those lines, unchanged, into a module-level `_completion_evidence(status) -> CompletionEvidence`; the envelope calls it. The envelope output does not change.
2. **Derived `outcome` on the task API.** `apps/web-server/server/routes/tfactory_tasks.py` gets a small `_derived_outcome(status_doc) -> dict` that returns `{"outcome": <str>}` from `_status_verdict(status, _completion_evidence(status_doc), status_doc)`, or `{}` when any of these holds:
   - `agents.triager` cannot be imported (same fallback `_summary_row` already has for `_correlation_key`);
   - the status or a count is malformed (non-string status; a count key that is present and is neither an `int` nor null): one bad status.json must neither break the list nor publish an outcome computed from garbage;
   - the status is not in triager's `_TERMINAL_STATUSES` (`_status_verdict` maps every non-terminal status to `failure`, which would paint a running task as failed);
   - status.json has no `verdicts_count` key (a run from before the counts existed keeps today's behaviour instead of becoming `no_evidence`).
   `_summary_row` (list) and `get_task` (detail) both spread it into their response as a top-level `outcome`. The field is additive and absent rather than null when unknown.
3. **Frontend type.** `outcome?: string | null` on `TFactoryTaskSummary` and `TFactoryTaskDetail` in `apps/frontend-web/src/lib/tfactory-api.ts`.
4. **Frontend colour.** One condition, `status === 'triaged' && outcome === 'failure'`, applied through an optional trailing `outcome` argument so every existing caller keeps working:
   - `statusColor(status, outcome?)` in `TFactoryTaskList.tsx` returns `red`; `StatusBadge` and the row accent pass `task.outcome`.
   - `statusSeverity(status, outcome?)` in `TFactoryTaskDetail.tsx` returns `destructive`; `StatusPill` takes an optional `outcome`, passed by the header and by `StatusPanel`. The lane chips keep calling it with one argument.
   - `laneCardState(laneId, status, outcome?)` in `LaneStatusGrid.tsx` forwards to `statusColor`; `LaneStatusGrid` takes an optional `outcome` prop, which the detail passes only on the fallback path where the unit lane is fed the task status (no `lane_progress`).
   - `TFactoryPipelineBoard.tsx`: `isFailed` is true and `isDone` is false for that condition. The task then leaves the stage columns, shows in the failed list with the `danger` tone and the Dismiss action, and `phaseStrip` marks the report stage failed. The Rerun action is not offered for it in the portal, dismissed or not: the rerun route (`tfactory_tasks.py:1270-1286`) answers 409 for an undismissed `triaged` task, and widening that route or the dismissed card is a separate decision. This loses nothing: a `triaged` run has no portal Rerun today either. The API still accepts a rerun of a dismissed run. No change is needed at the tone expression (lines 330-334), which only sees non-failed tasks.
   The status text stays `triaged`.
5. **Scripts.**
   - `scripts/demo/full-pipeline.py` already imports the backend agents, so it calls the rule itself: `_status_verdict(final, _completion_evidence(final_doc), final_doc)`, and the final `reached` also requires `outcome != "failure"`. It therefore fails on every failed triage the envelope reports, not only all-reject.
   - `scripts/e2e-smoke.sh` runs standalone bash + python and must not need the backend on its path: a helper `assert_not_all_rejected <status.json>`, called in scenario 3 after `assert_status_eq ... triaged`, reads the counts with the same arithmetic as `_status_verdict` (`accepted_count`, falling back to `committed_count`, minus `source_suites_passed`; `flagged_count`; `rejected_count`) and fails when `rejected > 0` and `accepted + flagged == 0`, the envelope's exact predicate. This is the one place the arithmetic is repeated, marked with a comment naming its source.

Because `_status_verdict` is reused, a `triaged` run with `no_evidence`, `source_suite_failed`, `zero_tests` or `delivery_failed` also turns red. That matches what the envelope already tells CFactory.

## Alternatives rejected

- **Compute the rule in the frontend from the counts in `status_json`.** A second copy of the rule in TypeScript, and the list rows carry no counts.
- **Change the internal status to `triager_failed` or a new value for all-reject.** The state machine and the handback loop read `status`; #1701 kept it on purpose.
- **Ship the whole completion envelope on the list row.** Much larger payload and it builds correlation and usage blocks per row; only `outcome` is needed.
- **Emit `outcome` for every status.** `_status_verdict` returns `failure` for any non-terminal status, so running tasks would carry a false failure for API consumers.
- **Ship `halt_reason` and show it in the portal.** Useful, not asked for; left out to keep the diff small.
- **Include the token-ceiling outcome (#1510).** It is applied in `_build_completion_envelope`, outside `_status_verdict`, and needs the spec directory and the archived flag; out of scope.

## Risks

- Moving the evidence lines could change the envelope: covered by the existing envelope tests, which must pass unchanged.
- A `triaged` run that failed delivery or its source suite now shows red and moves to the failed list. Intended, but visible to users.
- An all-reject run in the failed list can be dismissed but not rerun from the portal (the route would answer 409, so the button is not shown). Rerun stays API-only after a dismiss, as for any `triaged` run today.
- The demo script now also fails on `no_evidence`, `zero_tests`, `delivery_failed` and `source_suite_failed` triages. Intended: it reports what the envelope reports.
- `outcome` on the list row is new to CFactory; it reads known keys only.
- Other teams edit `triager.py` and `tfactory_tasks.py` in this wave: merge conflicts are possible, kept small by moving lines rather than rewriting them.

## Verification

- pytest: `_summary_row` on an all-reject triaged status.json gives `outcome == "failure"`, on a normal triaged one `success`, on a non-terminal status and on a triaged status without `verdicts_count` no `outcome` key; `get_task` carries the same `outcome`. Existing envelope tests pass unchanged.
- vitest, next to the existing cases: `statusColor`, `statusSeverity`, `laneCardState`, `isDone`/`isFailed` for triaged+failure (red/failed) and triaged+success or no outcome (green/done); plus one rendered case per view (list badge, detail pill, board failed list without Rerun) so dropped wiring fails a test.
- pytest for the smoke helper through `tests/test_e2e_smoke_script.py` (dry run still passes) and `bash -n scripts/e2e-smoke.sh`; a direct check of the smoke helper's count arithmetic, a check that scenario 3 calls it, and a static (AST, no `exec`) check that the demo passes its final status document to `_status_verdict` and uses the outcome in its result. The demo's exit code itself is not exercised: that needs a live pipeline with model calls.
- Frontend `npm run typecheck` and `npm run lint` in `apps/frontend-web`.
