---
status: draft
issue: 1706
spec: spec/2026-12-05-1706-all-reject-not-green.md
coders:
  1: claude # independent: no Deps, passes the existing envelope tests alone
  2: claude # independent once step 1 is done; own pytest check
  3: claude # independent of the backend steps; own vitest check
  4: claude # independent once step 3 is done; own vitest check
  5: claude # independent once step 3 is done; own vitest check
  6: claude # independent: scripts only; own pytest check
tiers:
  1: "light — mechanical move of 12 lines in one file, covered by the existing envelope tests"
  2: "standard — local new helper on two API responses, with a regression test"
  3: "standard — one new colour branch plus the shared type, with a regression test"
  4: "standard — same branch plumbed through three components, with regression tests"
  5: "standard — failed/done classification on the board, with a regression test"
  6: "standard — new pass/fail condition in two scripts, with a regression test"
  7: "light — manager runs the full checks, no code"
reviewers:
  - codex (plan) # wave default plan reviewer; a provider other than the Claude implementers
  - codex (diff) # wave default diff reviewer; did not implement any step
files:
  - apps/backend/agents/triager.py
  - apps/web-server/server/routes/tfactory_tasks.py
  - apps/frontend-web/src/lib/tfactory-api.ts
  - apps/frontend-web/src/components/tfactory/TFactoryTaskList.tsx
  - apps/frontend-web/src/components/tfactory/TFactoryTaskDetail.tsx
  - apps/frontend-web/src/components/tfactory/LaneStatusGrid.tsx
  - apps/frontend-web/src/components/pipeline/TFactoryPipelineBoard.tsx
  - apps/frontend-web/src/components/tfactory/__tests__/TFactoryTaskList.test.tsx
  - apps/frontend-web/src/components/tfactory/__tests__/TFactoryTaskDetail.test.tsx
  - apps/frontend-web/src/components/tfactory/__tests__/LaneStatusGrid.test.tsx
  - apps/frontend-web/src/components/pipeline/__tests__/TFactoryPipelineBoard.test.tsx
  - scripts/e2e-smoke.sh
  - scripts/demo/full-pipeline.py
  - tests/test_tfactory_routes_tasks.py
  - tests/test_e2e_smoke_script.py
  - plan/2026-12-05-1706-all-reject-not-green.md
dependencies: []
---

# Plan: An all-reject triaged run must not look green

Since #1701 an all-reject run ends as status `triaged` while its completion envelope says `outcome: failure` (`product_failed`). The portal colours by status and shows it green; two scripts report PASS. Approved decisions, complete here:

- The server ships a derived top-level `outcome` on the task list row and on the task detail, computed by the envelope's own rule `agents.triager._status_verdict`. The rule is not copied. The internal `status` and the envelope do not change.
- `outcome` is omitted (key absent) when `agents.triager` cannot be imported, when the status is not in triager's `_TERMINAL_STATUSES` (`triaged`, `triaged_empty`, `triager_failed`), or when status.json has no `verdicts_count` key. `halt_reason` is not shipped. The token ceiling (#1510) is out of scope.
- The portal treats exactly `status === 'triaged' && outcome === 'failure'` as failed: red in the list, destructive in the detail, failure in the lane grid fallback, and failed (not done) on the pipeline board. Everything else is unchanged: no `outcome` means today's behaviour, all-flagged stays non-failure, `triaged_empty` stays yellow/warning, the status text stays `triaged`.
- Because the rule is reused, a `triaged` run with `no_evidence`, `source_suite_failed`, `zero_tests` or `delivery_failed` also turns red. Intended.
- `scripts/e2e-smoke.sh` scenario 3 and `scripts/demo/full-pipeline.py` fail on a `triaged` run with `rejected > 0` and `accepted + flagged <= 0`, read from status.json.

Work in the worktree on branch `fix/1706-all-reject-not-green` (base `dev`). Workers never stage, commit or push; the manager commits. Python tests: `apps/backend/.venv/bin/pytest` from the repo root (symlink `apps/backend/.venv` from the main clone if missing). Frontend: `cd apps/frontend-web` then `npx vitest run <file>`.

## Steps

1. `apps/backend/agents/triager.py:865-877`: move the `_verdicts = ...` line and the `evidence: CompletionEvidence = {...}` literal, with their inline `#1260` comment, into a new module-level function placed directly above `_build_completion_envelope` (line 840):
   `def _completion_evidence(status: dict[str, Any]) -> CompletionEvidence:` with a one-line docstring ("The verdict counts `_status_verdict` judges, read from status.json."). In `_build_completion_envelope` replace the moved lines with `evidence = _completion_evidence(status)`. Leave the RFC-0001a comment block (858-864), the `_status_verdict` call (878), the ceiling lines and `envelope["evidence"] = evidence` (926) as they are. → verify by `apps/backend/.venv/bin/pytest tests/test_completion_envelope.py tests/test_empty_verdict_is_not_done.py tests/test_triager.py tests/test_triager_delivery_honesty.py tests/test_gate_honesty.py -q` passing with no test edited.
   Deps: none
   Traps: do not touch `_status_verdict` (642-691) or any `halt_reason` string: the #1247 gate-honesty registry reads rule names from those literals by AST. Keep the `int(... or 0)` expressions byte-identical. Another team may edit this file: move lines, do not reformat around them.

2. `apps/web-server/server/routes/tfactory_tasks.py`: add `_derived_outcome(status_doc: dict) -> dict[str, str]` directly above `_summary_row` (line 172):
   - return `{}` if `"verdicts_count" not in status_doc`;
   - lazy import inside `try` (same style and `# noqa: PLC0415` as line 202): `from agents.triager import _TERMINAL_STATUSES, _completion_evidence, _status_verdict`; `except ImportError: return {}`;
   - return `{}` if `status_doc.get("status") not in _TERMINAL_STATUSES`;
   - `outcome, _ = _status_verdict(status_value, _completion_evidence(status_doc), status_doc)` inside `try/except (TypeError, ValueError): return {}` (a malformed count must not break the list); return `{"outcome": outcome}`.
   One-line comment for the why: the portal must colour by the envelope's rule, not by raw status (#1706); non-terminal statuses are skipped because `_status_verdict` maps them to `failure`.
   Then spread it into both responses: in `_summary_row`'s returned dict add `**_derived_outcome(status_doc),` next to `**extra,` (line 227); in `get_task`'s returned dict (lines 387-396) add `**_derived_outcome(status_doc),` after `"status_json": status_doc,`.
   Tests in `tests/test_tfactory_routes_tasks.py`, after `test_summary_row_declares_correlation_key_and_created_at` (line 994), using `_make_task(..., status=..., extra_status={...})`:
   - all-reject: `status="triaged"`, `{"verdicts_count": 3, "accepted_count": 0, "flagged_count": 0, "rejected_count": 3}` → `_summary_row(...)["outcome"] == "failure"`, and `row["status"] == "triaged"`;
   - normal: `{"verdicts_count": 3, "accepted_count": 2, "flagged_count": 0, "rejected_count": 1}` → `"success"`;
   - all-flagged: `{"verdicts_count": 2, "accepted_count": 0, "flagged_count": 2, "rejected_count": 0}` → `"success"`;
   - no counts: `status="triaged"` with no extra → `"outcome" not in row`;
   - non-terminal: `status="evaluating"` with `{"verdicts_count": 0}` → `"outcome" not in row`;
   - detail: with the `workspace_root` fixture, the all-reject task → `get_task(spec_id)["outcome"] == "failure"`.
   → verify by `apps/backend/.venv/bin/pytest tests/test_tfactory_routes_tasks.py -q`.
   Deps: 1
   Traps: keep the existing `_correlation_key` try/except unchanged. Do not add `outcome: None`; the key is absent when unknown. `get_task` mutates `status_doc["lane_progress"]` before returning; call `_derived_outcome` in the return dict, after that. The ratchet workflow runs ruff and mypy on changed files, tests included: type the new test functions (`-> None`, `tmp_path: Path`).

3. `apps/frontend-web/src/lib/tfactory-api.ts:26-34` and `:65-71`: add `outcome?: string | null;` to `TFactoryTaskSummary` and to `TFactoryTaskDetail`, each with a one-line comment ("Envelope outcome derived by the server (#1706); absent on older servers and non-terminal tasks.").
   `apps/frontend-web/src/components/tfactory/TFactoryTaskList.tsx:59-61`: change the signature to `statusColor(status: string | null, outcome?: string | null): string` and add, after the `!status` line and before the green line: `if (status === 'triaged' && outcome === 'failure') return 'red';` with the comment "all-reject and other failed triages: the envelope says failure (#1706)". Update the doc comment's bucket list. `StatusBadge` (line 95) takes `outcome?: string | null` and calls `statusColor(status, outcome)`; the row passes it at line 203 (`statusColor(task.status, task.outcome)`) and line 233 (`<StatusBadge status={task.status} outcome={task.outcome} />`).
   Tests in `__tests__/TFactoryTaskList.test.tsx`, inside `describe('statusColor')` (line 60): `statusColor('triaged', 'failure') === 'red'`; `statusColor('triaged', 'success') === 'green'`; `statusColor('triaged') === 'green'`; `statusColor('triaged_empty', 'empty') === 'yellow'`; `statusColor('evaluating', 'failure') === 'blue'`. → verify by `cd apps/frontend-web && npx vitest run src/components/tfactory/__tests__/TFactoryTaskList.test.tsx`.
   Deps: none
   Traps: `statusColor` is imported by `LaneStatusGrid.tsx:38`; the new argument must stay optional and last. Compare exactly `status === 'triaged'`, never `includes`.

4. `apps/frontend-web/src/components/tfactory/TFactoryTaskDetail.tsx`:
   - `statusSeverity` (line 72): signature `(status: string | null, outcome?: string | null)`; after the `!status` line add `if (status === 'triaged' && outcome === 'failure') return 'destructive';`.
   - `StatusPill` (line 95): props `{ value, outcome }` with `outcome?: string | null`; `statusSeverity(value, outcome)`.
   - `StatusPanel` (line 106): add an `outcome?: string | null` prop and pass it to its `StatusPill` (line 122). Leave the lane chips at line 150 on the one-argument call.
   - Main component: header pill at line 803 `<StatusPill value={status} outcome={detail.outcome} />`; line 819 `<StatusPanel statusJson={...} outcome={detail.outcome} />`; line 821 `<LaneStatusGrid laneStatuses={laneStatuses} outcome={laneProgress ? undefined : detail.outcome} />`.
   `apps/frontend-web/src/components/tfactory/LaneStatusGrid.tsx`: `laneCardState` (lines 111-125) takes an optional third `outcome?: string | null` and calls `statusColor(status, outcome)`; `Props` gains `outcome?: string | null` ("task outcome; only meaningful when a lane is fed the task status"); `LaneStatusGrid` (line 267) destructures it and line 280 becomes `laneCardState(lane.id, status, outcome)`.
   Tests: `__tests__/TFactoryTaskDetail.test.tsx` in `describe('statusSeverity')` (line 23): `('triaged','failure') → 'destructive'`, `('triaged','success') → 'success'`, `('triaged') → 'success'`, `('triaged_empty','empty') → 'muted'`. `__tests__/LaneStatusGrid.test.tsx` in `describe('laneCardState')` (line 26): `laneCardState('unit','triaged','failure') → 'failure'`, `('unit','triaged','success') → 'success'`, `('unit','executed','failure') → 'success'`. → verify by `cd apps/frontend-web && npx vitest run src/components/tfactory/__tests__/TFactoryTaskDetail.test.tsx src/components/tfactory/__tests__/LaneStatusGrid.test.tsx`.
   Deps: 3
   Traps: `statusSeverity` lower-cases and uses `includes('triaged')`; put the new line before that and compare the raw `status` exactly. `unitLaneState` (line 132) keeps its two-argument call. `lane_progress` values are `pending`/`running`/`executed`/`error`, never `triaged`, so the outcome cannot recolour a real lane.

5. `apps/frontend-web/src/components/pipeline/TFactoryPipelineBoard.tsx:42-52`: add a module-level helper above `isDone`:
   `const failedTriage = (t: TFactoryTaskSummary): boolean => _norm(t.status) === 'triaged' && t.outcome === 'failure';` with the comment "a triaged run the envelope calls a failure, e.g. all tests rejected (#1706)". `isDone` returns `!failedTriage(t) && [...]includes(...)`; `isFailed` returns `failedTriage(t) || <existing expression>`. No other line changes: `byStage` (214) already skips failed tasks, the failed list (line 385 on) renders them with `tone="danger"` and the rerun/dismiss actions, `phaseStrip` (83-98) marks the report stage failed, and the tone expression at 330-334 only sees non-failed tasks.
   Tests in `__tests__/TFactoryPipelineBoard.test.tsx`: import `isDone`, `isFailed`, `phaseStrip` from `../TFactoryPipelineBoard`; with a minimal summary `{ task_id:'t', project_id:'p', spec_id:'s', status:'triaged', phase:null, updated_at:'2026-12-05T00:00:00Z' }`: with `outcome:'failure'` → `isFailed` true, `isDone` false, `phaseStrip(...)` report state `'failed'`; with `outcome:'success'` and with no `outcome` → `isDone` true, `isFailed` false; `{status:'pending', outcome:'failure'}` → `isFailed` false (the rerun override). → verify by `cd apps/frontend-web && npx vitest run src/components/pipeline/__tests__/TFactoryPipelineBoard.test.tsx`.
   Deps: 3
   Traps: the rerun override patches `status: 'pending'` and leaves `outcome`; the helper is gated on `triaged`, so do not add `outcome` to the patch. Do not change `stageOf`: a failed triage still belongs to the report stage.

6. `scripts/e2e-smoke.sh`: after `assert_status_eq` (lines 221-233) add
   `assert_not_all_rejected() { # assert_not_all_rejected <status.json path>` — runs `"$PYTHON_BIN" -c` with the path passed as `sys.argv[1]` (not interpolated into the code): load the JSON, `r = int(d.get("rejected_count") or 0)`, `a = int(d.get("accepted_count") or d.get("committed_count") or 0) - int(d.get("source_suites_passed") or 0)`, `f = int(d.get("flagged_count") or 0)`, exit 1 when `r > 0 and a + f <= 0`. On exit 0 `log_dim "  ✓ not all tests rejected"`; otherwise `log_fail "  triaged, but every generated test was rejected (product_failed)"` and `return 1`. In scenario 3 add `assert_not_all_rejected "$spec_dir/status.json" || return 1` right after line 321. Comment: same arithmetic as `agents.triager._status_verdict` (#1706).
   `scripts/demo/full-pipeline.py:129` and `:157`: keep the final document (`final_doc = json.loads(status_path.read_text())`, `final = final_doc.get("status")`); before `reached` compute the same three numbers from `final_doc` and `all_rejected = final == "triaged" and r > 0 and a + f <= 0`; `reached = final in {"triaged", "triaged_empty"} and not all_rejected`; when `all_rejected`, `log("all generated tests were rejected (product_failed)")`.
   Test in `tests/test_e2e_smoke_script.py`: one test that extracts the function from `SCRIPT` (text between the line `assert_not_all_rejected() {` and the next line that is exactly `}`), runs it under `bash -c` with `PYTHON_BIN=python3` (use `sys.executable`), `log_dim` and `log_fail` defined as `:`-style stubs, against two `tmp_path` status.json files: `{"status":"triaged","rejected_count":2,"accepted_count":0,"flagged_count":0}` → non-zero exit; `{"status":"triaged","rejected_count":1,"accepted_count":1,"flagged_count":0}` and `{"status":"triaged","rejected_count":2,"accepted_count":0,"flagged_count":1}` → exit 0. → verify by `bash -n scripts/e2e-smoke.sh && apps/backend/.venv/bin/pytest tests/test_e2e_smoke_script.py -q && apps/backend/.venv/bin/python -m py_compile scripts/demo/full-pipeline.py && apps/backend/.venv/bin/ruff check scripts/demo/full-pipeline.py tests/test_e2e_smoke_script.py`.
   Deps: none
   Traps: the script cannot be sourced (its main section runs at load), hence the extraction in the test. The dry-run branch of scenario 3 returns before line 321, so `--dry-run --all` must still pass (existing `test_dry_run_all_passes`). `full-pipeline.py` imports the agents and starts a pipeline at import; it has no unit test and gets none here: its check is compile, ruff and reading the three lines against the smoke helper.

7. Manager: run every command under `## Tests`, fix what fails, fill `## Evidence`, then request the codex diff review (plan path, `git diff origin/dev...`, reviewer contract) and record it under `## Review triage`.
   Deps: 1, 2, 3, 4, 5, 6
   Traps: never merge the PR; no cluster, secret or gitops action. `eslint` runs with `--max-warnings 2817`: add no new warnings.

## Post-merge

1. None by this plan. The portal shows the change after the next normal release; an owner deploy is not part of this issue.

## Tests

- `apps/backend/.venv/bin/pytest tests/test_completion_envelope.py tests/test_empty_verdict_is_not_done.py tests/test_triager.py tests/test_triager_delivery_honesty.py tests/test_gate_honesty.py tests/test_tfactory_routes_tasks.py tests/test_e2e_smoke_script.py -q` → all pass.
- `cd apps/frontend-web && npx vitest run src/components/tfactory src/components/pipeline` → all pass.
- `cd apps/frontend-web && npm run typecheck && npm run lint` → exit 0.
- `bash -n scripts/e2e-smoke.sh && NO_COLOR=1 bash scripts/e2e-smoke.sh --dry-run --all` → exit 0.
- `apps/backend/.venv/bin/ruff check apps/backend/agents/triager.py apps/web-server/server/routes/tfactory_tasks.py scripts/demo/full-pipeline.py tests/test_tfactory_routes_tasks.py tests/test_e2e_smoke_script.py` → clean.

## Rollback

Revert the PR. The change is additive: one optional API field, optional function arguments and two script conditions. No data, schema or config migration.

## Draft review

Pending.

## Deviations

None yet.

## Evidence

None yet.

## Review triage

None yet.
