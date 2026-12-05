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
   - the status or a count is malformed (non-string status, a count `int()` cannot convert): one bad status.json must not break the list;
   - the status is not in triager's `_TERMINAL_STATUSES` (`_status_verdict` maps every non-terminal status to `failure`, which would paint a running task as failed);
   - status.json has no `verdicts_count` key (a run from before the counts existed keeps today's behaviour instead of becoming `no_evidence`).
   `_summary_row` (list) and `get_task` (detail) both spread it into their response as a top-level `outcome`. The field is additive and absent rather than null when unknown.
3. **Frontend type.** `outcome?: string | null` on `TFactoryTaskSummary` and `TFactoryTaskDetail` in `apps/frontend-web/src/lib/tfactory-api.ts`.
4. **Frontend colour.** One condition, `status === 'triaged' && outcome === 'failure'`, applied through an optional trailing `outcome` argument so every existing caller keeps working:
   - `statusColor(status, outcome?)` in `TFactoryTaskList.tsx` returns `red`; `StatusBadge` and the row accent pass `task.outcome`.
   - `statusSeverity(status, outcome?)` in `TFactoryTaskDetail.tsx` returns `destructive`; `StatusPill` takes an optional `outcome`, passed by the header and by `StatusPanel`. The lane chips keep calling it with one argument.
   - `laneCardState(laneId, status, outcome?)` in `LaneStatusGrid.tsx` forwards to `statusColor`; `LaneStatusGrid` takes an optional `outcome` prop, which the detail passes only on the fallback path where the unit lane is fed the task status (no `lane_progress`).
   - `TFactoryPipelineBoard.tsx`: `isFailed` is true and `isDone` is false for that condition. The task then leaves the stage columns, shows in the failed list with the `danger` tone and the Dismiss action, and `phaseStrip` marks the report stage failed. The Rerun action is not offered for it: the rerun route (`tfactory_tasks.py:1270-1286`) answers 409 for an undismissed `triaged` task, and widening that route is a separate decision. Once dismissed, the route accepts a rerun, as today. No change is needed at the tone expression (lines 330-334), which only sees non-failed tasks.
   The status text stays `triaged`.
5. **Scripts.** Both read the counts from status.json with the same arithmetic as `_status_verdict` (`accepted_count`, falling back to `committed_count`, minus `source_suites_passed`; `flagged_count`; `rejected_count`) and fail when `rejected > 0` and `accepted + flagged == 0`, the envelope's exact predicate:
   - `scripts/e2e-smoke.sh`: a helper `assert_not_all_rejected <status.json>` called in scenario 3 after `assert_status_eq ... triaged`.
   - `scripts/demo/full-pipeline.py`: the final `reached` also requires that condition to be false.
   The scripts do not import `agents.triager`: the smoke script runs standalone bash + python, and three lines of arithmetic do not justify a new import path there.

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
- An all-reject run in the failed list can be dismissed but not rerun directly (the route would answer 409, so the button is hidden). A user who wants a rerun dismisses first, as for any `triaged` run today.
- `outcome` on the list row is new to CFactory; it reads known keys only.
- Other teams edit `triager.py` and `tfactory_tasks.py` in this wave: merge conflicts are possible, kept small by moving lines rather than rewriting them.

## Verification

- pytest: `_summary_row` on an all-reject triaged status.json gives `outcome == "failure"`, on a normal triaged one `success`, on a non-terminal status and on a triaged status without `verdicts_count` no `outcome` key; `get_task` carries the same `outcome`. Existing envelope tests pass unchanged.
- vitest, next to the existing cases: `statusColor`, `statusSeverity`, `laneCardState`, `isDone`/`isFailed` for triaged+failure (red/failed) and triaged+success or no outcome (green/done); plus one rendered case per view (list badge, detail pill, board failed list without Rerun) so dropped wiring fails a test.
- pytest for the smoke helper through `tests/test_e2e_smoke_script.py` (dry run still passes) and `bash -n scripts/e2e-smoke.sh`; a direct check of the count arithmetic for both scripts, and a check that scenario 3 and the demo's result line call it.
- Frontend `npm run typecheck` and `npm run lint` in `apps/frontend-web`.
