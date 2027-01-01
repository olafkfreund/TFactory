---
status: approved
issue: 2053
tiers:
  1: "standard — report shape and two readers, with regression tests"
reviewers:
  - "codex (diff)"
files:
  - plan/2027-01-01-2053-accepted-delivered.md
  - apps/backend/agents/triage_report.py
  - apps/backend/emit/docs/render_test_results.py
  - apps/backend/agents/handback/request.py
  - tests/test_triager_delivery_honesty.py
  - tests/test_docs_emit_341.py
  - tests/test_handback_request.py
  - CHANGELOG.md
dependencies: []
---

# Plan: the JSON report keeps accepted and delivered tests apart

## Why

`render_json` (`agents/triage_report.py`) writes every accepted candidate into `committed`, also one named in
`not_committed`, and all of them when delivery failed. `committed_count` leaves them out.
`emit/docs/render_test_results.py` prints the count as "Accepted", so its page can show an accepted row next to
"Accepted: 0".

## Proposed outcome

- **O1.** In `triage_report.json`, `committed` names only tests that reached the branch, and `accepted` names every
  accepted test.
- **O2.** The test results page shows accepted and delivered as two numbers, and says why a test was not delivered.

## Design

- `TriageReport` gets a `delivered` property (accepted, not in `not_committed`, empty on `delivery_error`);
  `committed_count` is its length. `render_json` writes `accepted` (all) and `committed` (delivered).
- The page: "Accepted" is `accepted_count` and feeds the accept rate, "Delivered to the branch" is
  `committed_count`; rows come from `accepted`; held-back paths are listed with their reason. The registry entry gets
  `delivered` beside `accepted`. A report without `accepted` (older) is read from `committed` as today.
- `handback/request.py` `_file_map` also reads `accepted`, so a held-back test keeps its file name.
- The Markdown report is unchanged: it already has a "Not committed" section.

Rejected: keep `committed` and add `delivered`, because a list called `committed` would still name tests that were
not committed.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 lists | test: one held-back test and a failed delivery | pre-merge |
| O2 page | test of the rendered page and registry entry, also for an old report | pre-merge |

## Steps

1. Tests first (red), then the three source files and a line under Unreleased. Deps: none

## Tests

`pytest tests/test_triager*.py tests/test_docs_emit_341.py tests/test_handback_request.py
tests/test_triage_not_run.py tests/test_source_suite.py tests/test_verdict_from_evidence.py`, then ratchet and ruff.

## Rollback

Revert the commit. Reports already written stay readable.

## Deviations

- `apps/backend/agents/triager.py`, not in `files:`, changed: it passes the writer's paths to the report (review F1).
- Existing dry-run tests in `tests/test_triager.py`, `test_triager_integration.py`, `test_triager_go_paths.py` and
  `test_verdict_from_evidence.py` read `accepted` now.

## Evidence

- 1 red: `pytest tests/test_triager_delivery_honesty.py tests/test_docs_emit_341.py` → 5 failed, 10 passed before the fixes
- 1: nix, source suite, evaluator, triage, handback, verdict, docs emit, language, gate, commit, identity and envelope tests → 1363 passed
- O1: `ruff check apps/backend tests scripts` → All checks passed
- 1 red: `pytest tests/test_triager_delivery_honesty.py tests/test_docs_emit_341.py` → 6 failed, 13 passed before the round 2 fixes
- 1: the same set after round 2 → 1367 passed

## Review triage

- codex-diff r1: 4 findings
- codex-diff r1 F1 [blocker] a dry run or skipped write reported the tests delivered => fixed (apps/backend/agents/triager.py)
- codex-diff r1 F2 [blocker] an old report showed its accepted count as delivered => fixed (apps/backend/emit/docs/render_test_results.py)
- codex-diff r1 F3 a failed push was reported as "Nothing was written" => fixed (apps/backend/emit/docs/render_test_results.py)
- codex-diff r1 F4 the annotation named a type that does not exist => fixed (apps/backend/agents/triage_report.py)
- codex-diff r2: 3 findings
- codex-diff r2 F1 [blocker] a report of the last release showed dry-run tests as delivered => fixed (apps/backend/emit/docs/render_test_results.py)
- codex-diff r2 F2 only one side of the path comparison was normalised => fixed (apps/backend/agents/triage_report.py)
- codex-diff r2 F3 the page did not say why nothing was delivered => fixed (apps/backend/emit/docs/render_test_results.py)
