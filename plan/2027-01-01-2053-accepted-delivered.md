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

None.

## Evidence

## Review triage
