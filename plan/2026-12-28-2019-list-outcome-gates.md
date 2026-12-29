---
status: approved
issue: 2019
tiers:
  1: "standard — one rule moved into a shared function, with a regression test"
reviewers:
  - codex (diff)   # a provider other than the implementer
files:
  - plan/2026-12-28-2019-list-outcome-gates.md
  - apps/backend/agents/triager.py
  - apps/web-server/server/routes/tfactory_tasks.py
  - tests/test_tfactory_routes_tasks.py
dependencies: []
---

# Plan: the task list and the completion event give one outcome (#2019)

## Why

A finished run whose added dependency failed its review is `human_review` on the
completion event and `success` in the task list. CFactory settles a card from the list
when the event is lost, so a run that needs a person could read as passed.

## Proposed outcome

- **O1.** For a finished run, the event, the list and the detail answer give the same
  outcome and reason when a dependency review failed or the criteria contradict each other.

## Design

The rule that lowers a success moves out of `_apply_gate_annotations` into
`gated_outcome`, and `_derived_outcome` calls it too. Rejected: writing the outcome into
`status.json`, which would leave every finished run of today wrong. Not covered: the
event's `identity_mismatch` check, which needs a git read for every row of the list.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 event, list and detail agree | `test_list_detail_and_event_agree_on_a_gated_run` | pre-merge |

## Steps

1. `triager.py` `gated_outcome`; `tfactory_tasks.py` `_derived_outcome` → verify by the new test
   Deps: none
   Traps: the list must not raise on an unreadable finding; both readers return None
   Skills: none

## Tests

`pytest tests/test_tfactory_routes_tasks.py tests/test_criterion_conflict.py` and the triager and dependency tests.

## Rollback

Revert the pull request; nothing is stored.

## Deviations

- A verify Job that failed after its verdict is still not seen by the list: #2020 (review r1 F3).

## Evidence

- 1: `pytest tests/test_tfactory_routes_tasks.py tests/test_criterion_conflict.py tests/test_gate_honesty.py` and the triager and dependency tests → 278 passed
- O1: tests/test_tfactory_routes_tasks.py

## Review triage

- codex-diff r1: 3 findings
- codex-diff r1 F1 [blocker] a deeply nested finding could stop the event and the list => fixed (tests/test_tfactory_routes_tasks.py)
- codex-diff r1 F2 a finding was read twice and could differ => fixed (apps/backend/agents/triager.py)
- codex-diff r1 F3 the list does not know of a verify Job that failed late => deferred: #2020
- codex-diff r2: 1 finding
- codex-diff r2 F1 the list read the findings of runs that had already failed => fixed (apps/web-server/server/routes/tfactory_tasks.py)
