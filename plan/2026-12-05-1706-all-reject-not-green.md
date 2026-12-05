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
- `outcome` is omitted (key absent) when `agents.triager` cannot be imported, when the status is not in triager's `_TERMINAL_STATUSES` (`triaged`, `triaged_empty`, `triager_failed`), when status.json has no `verdicts_count` key, or when the status or a count is malformed. `halt_reason` is not shipped. The token ceiling (#1510) is out of scope.
- The portal treats exactly `status === 'triaged' && outcome === 'failure'` as failed: red in the list, destructive in the detail, failure in the lane grid fallback, and failed (not done) on the pipeline board, where it gets Dismiss but no Rerun (the rerun route answers 409 for an undismissed `triaged` task; that route does not change). Everything else is unchanged: no `outcome` means today's behaviour, all-flagged stays non-failure, `triaged_empty` stays yellow/warning, the status text stays `triaged`.
- Because the rule is reused, a `triaged` run with `no_evidence`, `source_suite_failed`, `zero_tests` or `delivery_failed` also turns red. Intended.
- `scripts/e2e-smoke.sh` scenario 3 and `scripts/demo/full-pipeline.py` fail on a `triaged` run with `rejected > 0` and `accepted + flagged == 0` (the envelope's exact predicate), read from status.json.

Work in the worktree on branch `fix/1706-all-reject-not-green` (base `dev`). Workers never stage, commit or push; the manager commits. Python tests: `apps/backend/.venv/bin/pytest` from the repo root (symlink `apps/backend/.venv` from the main clone if missing). Frontend: `cd apps/frontend-web` then `npx vitest run <file>`.

## Steps

1. `apps/backend/agents/triager.py:865-877`: move the `_verdicts = ...` line and the `evidence: CompletionEvidence = {...}` literal, with their inline `#1260` comment, into a new module-level function placed directly above `_build_completion_envelope` (line 840):
   `def _completion_evidence(status: dict[str, Any]) -> CompletionEvidence:` with a one-line docstring ("The verdict counts `_status_verdict` judges, read from status.json."). In `_build_completion_envelope` replace the moved lines with `evidence = _completion_evidence(status)`. Leave the RFC-0001a comment block (858-864), the `_status_verdict` call (878), the ceiling lines and `envelope["evidence"] = evidence` (926) as they are. → verify by `apps/backend/.venv/bin/pytest tests/test_completion_envelope.py tests/test_empty_verdict_is_not_done.py tests/test_triager.py tests/test_triager_delivery_honesty.py tests/test_gate_honesty.py -q` passing with no test edited.
   Deps: none
   Traps: do not touch `_status_verdict` (642-691) or any `halt_reason` string: the #1247 gate-honesty registry reads rule names from those literals by AST. Keep the `int(... or 0)` expressions byte-identical. Another team may edit this file: move lines, do not reformat around them.

2. `apps/web-server/server/routes/tfactory_tasks.py`: add `_derived_outcome(status_doc: dict) -> dict[str, str]` directly above `_summary_row` (line 172):
   - return `{}` if `"verdicts_count" not in status_doc`;
   - lazy import inside `try` (same style and `# noqa: PLC0415` as line 202): `from agents.triager import _TERMINAL_STATUSES, _completion_evidence, _status_verdict`; `except ImportError: return {}`;
   - `status_value = status_doc.get("status")`; return `{}` unless `isinstance(status_value, str) and status_value in _TERMINAL_STATUSES` (a list or dict there would raise on the set lookup);
   - `outcome, _ = _status_verdict(status_value, _completion_evidence(status_doc), status_doc)` inside `try/except (TypeError, ValueError, OverflowError): return {}` (a malformed count, e.g. a string or `1e309`, must not break the list: `list_tasks` line 329 has no per-row guard); return `{"outcome": outcome}`.
   One-line comment for the why: the portal must colour by the envelope's rule, not by raw status (#1706); non-terminal statuses are skipped because `_status_verdict` maps them to `failure`.
   Then spread it into both responses: in `_summary_row`'s returned dict add `**_derived_outcome(status_doc),` next to `**extra,` (line 227); in `get_task`'s returned dict (lines 387-396) add `**_derived_outcome(status_doc),` after `"status_json": status_doc,`.
   Tests in `tests/test_tfactory_routes_tasks.py`, after `test_summary_row_declares_correlation_key_and_created_at` (line 994), using `_make_task(..., status=..., extra_status={...})`:
   - all-reject: `status="triaged"`, `{"verdicts_count": 3, "accepted_count": 0, "flagged_count": 0, "rejected_count": 3}` → `_summary_row(...)["outcome"] == "failure"`, and `row["status"] == "triaged"`;
   - normal: `{"verdicts_count": 3, "accepted_count": 2, "flagged_count": 0, "rejected_count": 1}` → `"success"`;
   - all-flagged: `{"verdicts_count": 2, "accepted_count": 0, "flagged_count": 2, "rejected_count": 0}` → `"success"`;
   - no counts: `status="triaged"` with no extra → `"outcome" not in row`;
   - non-terminal: `status="evaluating"` with `{"verdicts_count": 0}` → `"outcome" not in row`;
   - malformed: write status.json by hand with `"status": ["triaged"], "verdicts_count": 1`, and another with `"status": "triaged", "verdicts_count": 1e309` (use `json.dumps` of `float("inf")`-free text: write the literal `1e309` into the file) → `_summary_row` returns a row without `outcome` and does not raise;
   - detail: with the `workspace_root` fixture, the all-reject task → `get_task(spec_id)["outcome"] == "failure"`.
   → verify by `apps/backend/.venv/bin/pytest tests/test_tfactory_routes_tasks.py -q`.
   Deps: 1
   Traps: keep the existing `_correlation_key` try/except unchanged. Do not add `outcome: None`; the key is absent when unknown. `ruff check` on this file already reports one `I001` on the import block (lines 58-72) at `dev`; leave it, the ratchet only blocks new findings. `get_task` mutates `status_doc["lane_progress"]` before returning; call `_derived_outcome` in the return dict, after that. The ratchet workflow runs ruff and mypy on changed files, tests included: type the new test functions (`-> None`, `tmp_path: Path`).

3. `apps/frontend-web/src/lib/tfactory-api.ts:26-34` and `:65-71`: add `outcome?: string | null;` to `TFactoryTaskSummary` and to `TFactoryTaskDetail`, each with a one-line comment ("Envelope outcome derived by the server (#1706); absent on older servers and non-terminal tasks.").
   `apps/frontend-web/src/components/tfactory/TFactoryTaskList.tsx:59-61`: change the signature to `statusColor(status: string | null, outcome?: string | null): string` and add, after the `!status` line and before the green line: `if (status === 'triaged' && outcome === 'failure') return 'red';` with the comment "all-reject and other failed triages: the envelope says failure (#1706)". Update the doc comment's bucket list. `StatusBadge` (line 95) takes `outcome?: string | null` and calls `statusColor(status, outcome)`; the row passes it at line 203 (`statusColor(task.status, task.outcome)`) and line 233 (`<StatusBadge status={task.status} outcome={task.outcome} />`).
   Tests in `__tests__/TFactoryTaskList.test.tsx`, inside `describe('statusColor')` (line 60): `statusColor('triaged', 'failure') === 'red'`; `statusColor('triaged', 'success') === 'green'`; `statusColor('triaged') === 'green'`; `statusColor('triaged_empty', 'empty') === 'yellow'`; `statusColor('evaluating', 'failure') === 'blue'`. One rendered case with the file's `makeFetch` helper: a list with one task `{status:'triaged', outcome:'failure'}` and one `{status:'triaged', outcome:'success'}` → the first row's `status-badge` has `data-status-color="red"`, the second `"green"`. → verify by `cd apps/frontend-web && npx vitest run src/components/tfactory/__tests__/TFactoryTaskList.test.tsx`.
   Deps: none
   Traps: `statusColor` is imported by `LaneStatusGrid.tsx:38`; the new argument must stay optional and last. Compare exactly `status === 'triaged'`, never `includes`.

4. `apps/frontend-web/src/components/tfactory/TFactoryTaskDetail.tsx`:
   - `statusSeverity` (line 72): signature `(status: string | null, outcome?: string | null)`; after the `!status` line add `if (status === 'triaged' && outcome === 'failure') return 'destructive';`.
   - `StatusPill` (line 95): props `{ value, outcome }` with `outcome?: string | null`; `statusSeverity(value, outcome)`.
   - `StatusPanel` (line 106): add an `outcome?: string | null` prop and pass it to its `StatusPill` (line 122). Leave the lane chips at line 150 on the one-argument call.
   - Main component: header pill at line 803 `<StatusPill value={status} outcome={detail.outcome} />`; line 819 `<StatusPanel statusJson={...} outcome={detail.outcome} />`; line 821 `<LaneStatusGrid laneStatuses={laneStatuses} outcome={laneProgress ? undefined : detail.outcome} />`.
   `apps/frontend-web/src/components/tfactory/LaneStatusGrid.tsx`: `laneCardState` (lines 111-125) takes an optional third `outcome?: string | null` and calls `statusColor(status, outcome)`; `Props` gains `outcome?: string | null` ("task outcome; only meaningful when a lane is fed the task status"); `LaneStatusGrid` (line 267) destructures it and line 280 becomes `laneCardState(lane.id, status, outcome)`.
   Tests: `__tests__/TFactoryTaskDetail.test.tsx` in `describe('statusSeverity')` (line 23): `('triaged','failure') → 'destructive'`, `('triaged','success') → 'success'`, `('triaged') → 'success'`, `('triaged_empty','empty') → 'muted'`. `__tests__/LaneStatusGrid.test.tsx` in `describe('laneCardState')` (line 26): `laneCardState('unit','triaged','failure') → 'failure'`, `('unit','triaged','success') → 'success'`, `('unit','executed','failure') → 'success'`. One rendered case in `TFactoryTaskDetail.test.tsx`, built like the existing render tests (line 113 on): a detail with `outcome: 'failure'`, `status_json: { status: 'triaged' }` and no `lane_progress` → the header status pill carries the `text-destructive` class, and on the Lanes tab the unit lane card shows the failure state (assert through whatever attribute or class `LaneCard` already exposes for `state`; read `LaneStatusGrid.tsx` LaneCard first and do not add a new attribute unless none exists). → verify by `cd apps/frontend-web && npx vitest run src/components/tfactory/__tests__/TFactoryTaskDetail.test.tsx src/components/tfactory/__tests__/LaneStatusGrid.test.tsx`.
   Deps: 3
   Traps: `statusSeverity` lower-cases and uses `includes('triaged')`; put the new line before that and compare the raw `status` exactly. `unitLaneState` (line 132) keeps its two-argument call. `lane_progress` values are `pending`/`running`/`executed`/`error`, never `triaged`, so the outcome cannot recolour a real lane.

5. `apps/frontend-web/src/components/pipeline/TFactoryPipelineBoard.tsx:42-52`: add a module-level helper above `isDone`:
   `const failedTriage = (t: TFactoryTaskSummary): boolean => t.status === 'triaged' && t.outcome === 'failure';` (raw status, exact match, as in steps 3 and 4) with the comment "a triaged run the envelope calls a failure, e.g. all tests rejected (#1706)". `isDone` returns `!failedTriage(t) && [...]includes(...)`; `isFailed` returns `failedTriage(t) || <existing expression>`. In the failed list's `actions` array (lines 402-419) drop the `rerun` entry for a failed triage, e.g. spread `...(failedTriage(task) ? [] : [{ id: 'rerun', ... }])`, with the comment "the rerun route answers 409 for an undismissed triaged run (#1706)"; Dismiss stays. No other line changes: `byStage` (214) already skips failed tasks, the failed list renders them with `tone="danger"`, `phaseStrip` (83-98) marks the report stage failed, and the tone expression at 330-334 only sees non-failed tasks.
   Tests in `__tests__/TFactoryPipelineBoard.test.tsx`: import `isDone`, `isFailed`, `phaseStrip` from `../TFactoryPipelineBoard`; with a minimal summary `{ task_id:'t', project_id:'p', spec_id:'s', status:'triaged', phase:null, updated_at:'2026-12-05T00:00:00Z' }`: with `outcome:'failure'` → `isFailed` true, `isDone` false, `phaseStrip(...)` report state `'failed'`; with `outcome:'success'` and with no `outcome` → `isDone` true, `isFailed` false; `{status:'pending', outcome:'failure'}` → `isFailed` false. One rendered case following the existing failed-run tests (lines 37-48, which open the failed list first): a board with `{...task('triaged', 'triager_complete'), outcome: 'failure'}` → the card is inside `failed-runs`, has a Dismiss button and no Rerun button; the same task with `outcome: 'success'` → `failed-runs` is absent or does not contain it. → verify by `cd apps/frontend-web && npx vitest run src/components/pipeline/__tests__/TFactoryPipelineBoard.test.tsx`.
   Deps: 3
   Traps: do not change the rerun route or its 409 guard (`tfactory_tasks.py:1270-1286`). After a dismiss the card stays in the failed list (dismissed, collapsed) like any failed run. Do not change `stageOf`: a failed triage still belongs to the report stage.

6. `scripts/e2e-smoke.sh`: after `assert_status_eq` (lines 221-233) add
   `assert_not_all_rejected() { # assert_not_all_rejected <status.json path>` — runs `"$PYTHON_BIN" -c` with the path passed as `sys.argv[1]` (not interpolated into the code): load the JSON, `r = int(d.get("rejected_count") or 0)`, `a = int(d.get("accepted_count") or d.get("committed_count") or 0) - int(d.get("source_suites_passed") or 0)`, `f = int(d.get("flagged_count") or 0)`, exit 1 when `r > 0 and a + f == 0`. On exit 0 `log_dim "  ✓ not all tests rejected"`; otherwise `log_fail "  triaged, but every generated test was rejected (product_failed)"` and `return 1`. In scenario 3 add `assert_not_all_rejected "$spec_dir/status.json" || return 1` right after line 321. Comment: same arithmetic as `agents.triager._status_verdict` (#1706).
   `scripts/demo/full-pipeline.py:129` and `:157`: keep the final document (`final_doc = json.loads(status_path.read_text())`, `final = final_doc.get("status")`); add a pure module-level function next to `TERMINAL` (line 40): `def _all_rejected(st: dict) -> bool:` returning `st.get("status") == "triaged" and r > 0 and a + f == 0` with the same three numbers; then `all_rejected = _all_rejected(final_doc)`, `reached = final in {"triaged", "triaged_empty"} and not all_rejected`; when `all_rejected`, `log("all generated tests were rejected (product_failed)")`.
   Test in `tests/test_e2e_smoke_script.py`: one test that extracts the function from `SCRIPT` (text between the line `assert_not_all_rejected() {` and the next line that is exactly `}`), runs it under `bash -c` with `PYTHON_BIN=python3` (use `sys.executable`), `log_dim` and `log_fail` defined as `:`-style stubs, against two `tmp_path` status.json files: `{"status":"triaged","rejected_count":2,"accepted_count":0,"flagged_count":0}` → non-zero exit; `{"status":"triaged","rejected_count":1,"accepted_count":1,"flagged_count":0}` and `{"status":"triaged","rejected_count":2,"accepted_count":0,"flagged_count":1}` → exit 0. In the same test file: assert the text of `scenario_3_handover_progression` (from its `() {` line to the next line that is exactly `}`) contains `assert_not_all_rejected "$spec_dir/status.json" || return 1` after the `assert_status_eq` line. For the demo: parse `scripts/demo/full-pipeline.py` with `ast`, take the `_all_rejected` `FunctionDef`, `exec` only that node (`ast.Module(body=[node], type_ignores=[])`) and call it with the same three documents (True, False, False) plus `{"status":"triaged_empty","rejected_count":2}` → False; and assert the source contains `and not all_rejected` on the `reached =` line, so the exit code depends on it. → verify by `bash -n scripts/e2e-smoke.sh && apps/backend/.venv/bin/pytest tests/test_e2e_smoke_script.py -q && apps/backend/.venv/bin/python -m py_compile scripts/demo/full-pipeline.py && apps/backend/.venv/bin/ruff check scripts/demo/full-pipeline.py tests/test_e2e_smoke_script.py`.
   Deps: none
   Traps: the script cannot be sourced (its main section runs at load), hence the extraction in the test. The dry-run branch of scenario 3 returns before line 321, so `--dry-run --all` must still pass (existing `test_dry_run_all_passes`). `full-pipeline.py` sets env and imports the agents at import time, so it cannot be imported in a test: hence the `ast` extraction. Keep `_all_rejected` free of module globals so it runs alone.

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
- `apps/backend/.venv/bin/ruff check apps/backend/agents/triager.py apps/web-server/server/routes/tfactory_tasks.py scripts/demo/full-pipeline.py tests/test_tfactory_routes_tasks.py tests/test_e2e_smoke_script.py` → no finding other than the `I001` on `tfactory_tasks.py`'s import block that `dev` already has; `ruff format --check` on the same files → clean.

## Rollback

Revert the PR. The change is additive: one optional API field, optional function arguments and two script conditions. No data, schema or config migration.

## Draft review

Codex plan review, `codex exec --sandbox read-only`, 2026-12-05, round 1 on commit 69823f6d: NOT READY, 4 findings and 2 refuted claims. All confirmed against the code and fixed in this plan (finding 1 also in the spec, re-approved).

- F1 [blocker] CONFIRMED: the rerun route answers 409 for an undismissed `triaged` task (`tfactory_tasks.py:1270-1286`), so the failed list would offer a Rerun that cannot work. Fixed: step 5 drops Rerun for a failed triage and tests it; the route is unchanged; spec revised.
- F2 CONFIRMED: a non-string `status` raises `TypeError` on the set lookup and a count of `1e309` raises `OverflowError`; `list_tasks` has no per-row guard. Fixed: step 2 checks `isinstance(..., str)`, catches `OverflowError` too, and tests both.
- F3 CONFIRMED: helper-only tests miss dropped wiring; the smoke test would pass if scenario 3 never called the helper; the demo had no check. Fixed: one rendered case per view in steps 3-5, a call-site assertion for scenario 3 and an `ast`-extracted test of the demo predicate in step 6.
- F4 CONFIRMED: `ruff check` already reports `I001` on `tfactory_tasks.py`'s import block at `dev`. Fixed: the plan names it as existing and leaves it (the ratchet blocks new findings only).
- Claim REFUTED by the reviewer, accepted: scripts used `<= 0` where the envelope uses `== 0`. Fixed: `== 0` everywhere.
- Claim REFUTED by the reviewer, accepted: the board helper used `_norm`, wider than the exact match elsewhere. Fixed: raw `t.status === 'triaged'`.
- UNVERIFIED by the reviewer and by this plan: that CFactory ignores the new `outcome` key on the list row (its consumer is in another repository).

## Deviations

None yet.

## Evidence

None yet.

## Review triage

None yet.
