---
status: approved
issue: 2035
tiers:
  1: "light - one path lookup and two prompt lines, with a test"
reviewers:
  - codex (diff)   # the implementer's blind spots
files:
  - plan/2026-12-30-2035-review-lane-requirements.md
  - apps/backend/agents/review_lane.py
  - apps/backend/prompts/review_lane.md
  - tests/test_review_lane.py
  - tests/test_review_lane_contract.py   # expected spec.md without the file being there
  - CHANGELOG.md
dependencies: []
---

# Plan: the review lane reads the requirements the task really has

## Why

The review lane tells the reviewer that the requirements are in `spec.md`. A task
handed over by AIFactory has them in `context/aifactory_spec.md` and
`context/task_contract.json`. The reviewer then cannot check any requirement and
says "NOT READY" on the pull request. Seen in the second proof run (2026-12-30).

## Proposed outcome

- **O1.** The reviewer gets the path of each requirements file the task has.
- **O2.** When the task has none, the reviewer is told so and lists the requirements
  under `not_checked`.

## Design

`_build_prompt` names the files that exist, out of `context/aifactory_spec.md`,
`context/task_contract.json` and `spec.md`. The persona prompt refers to "the
requirements named in the review context" and no longer to `spec.md`. The verdict rule
does not change: a requirement without evidence keeps it `NOT READY`.

Rejected: writing a copy named `spec.md` (a second source that can differ).

Risk: only the text of the prompt changes; the lane never decides the task's outcome.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 the paths that exist are named, others are not | tests/test_review_lane.py | pre-merge |
| O2 no requirements file: the reviewer is told | tests/test_review_lane.py | pre-merge |

## Steps

1. `apps/backend/agents/review_lane.py` `_build_prompt` and `apps/backend/prompts/review_lane.md`: name the files that exist; add the tests and the changelog line → verify by `pytest tests/test_review_lane.py tests/test_review_lane_contract.py`
   Deps: none
   Traps: the reviewer contract stays first and byte-exact
   Skills: none

## Tests

`pytest tests/test_review_lane.py tests/test_review_lane_contract.py` passes.

## Rollback

Revert the commit.

## Deviations

None yet.

## Evidence

- 1: `pytest tests/test_review_lane.py tests/test_review_lane_contract.py` → 12 passed
- 1 red: `pytest tests/test_review_lane.py` with the new tests and the old code → 2 failed, 7 passed
- O1: tests/test_review_lane.py
- O2: tests/test_review_lane.py

## Review triage

- codex-diff r1: 0 findings

The run itself ended as `head_moved`: the manager committed the staged files while it ran.
The commit holds exactly the reviewed files. Codex could not run pytest in its read-only sandbox.
