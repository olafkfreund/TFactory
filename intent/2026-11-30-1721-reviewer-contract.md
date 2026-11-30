---
status: approved
issue: 1721
author: olafkfreund
---

# Intent: TFactory's LLM reviewer follows the Factory reviewer contract

## Problem

Factory#3952 adopted a reviewer contract
(`Factory/standards/reviewer-contract.md`): claims are testimony, the
verdict starts at NOT READY, findings carry evidence and a cause. TFactory's
LLM code reviewer does not use it. Its review-lane prompt asks for findings
with evidence but has no default verdict and no claims check, so a build
whose spec or report says "tests pass" can be reviewed as clean without
anyone checking that claim.

The issue lists three targets, but only one of them is a live LLM review
prompt today:

- `apps/backend/review/reviewer.py` is the human spec-approval menu; it
  builds no LLM prompt.
- `apps/backend/qa_loop.py` builds its prompt through
  `prompts_pkg.get_qa_reviewer_prompt`, which loads `prompts/qa_reviewer.md`;
  that file does not exist in this repo, so the path cannot run.
- `apps/backend/prompts/github/pr_followup.md` has no loader: its runner
  (`runners/github/runner.py`) was deleted in #43.

The live LLM reviewer is the review lane: `agents/review_lane.py` builds a
prompt from `prompts/review_lane.md` and the reviewer writes
`findings/review.json`.

## Outcome

TFactory's live LLM review prompt, the build-code review lane (the issue's
three listed files are not live, so the scope is re-set to this lane,
owner-approved 2026-11-30), starts with the contract text,
copied verbatim from one vendored file, and its output records a verdict
(default NOT READY) and the claims it checked, without changing how
existing consumers read `findings/review.json`.

## Affected

The review lane (opt-in verify signal) and anything reading
`findings/review.json` (only `review_lane._findings_count` today).

## Constraints

- One copy of the contract in the repo, prepended by code, not pasted into
  each prompt.
- Do not change how the output is parsed; new fields are additive.
- Dead paths are not revived here.

## Open questions

None.
