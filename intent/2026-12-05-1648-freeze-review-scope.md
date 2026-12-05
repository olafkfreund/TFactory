---
status: approved
issue: 1648
author: olafkfreund
---

# Intent: Freeze the review scope after round 1 of the handback loop

## Problem

TFactory hands failing tests back to AIFactory and re-tests after each
correction. The loop is capped (`TFACTORY_HANDBACK_MAX_CYCLES`, default 2), but
every round treats every `reject` verdict as a blocker. A later round can
therefore raise a blocker that already existed in round 1 and that nobody
reported then. The review ping-pongs until the cap and the run ends "stuck" for
problems that were never raised early.

Failures in a hand-back also carry no identifier of their own, so the two sides
cannot refer to "the same finding" across rounds.

## Proposed outcome

- Every failure in a hand-back has a stable finding id, a category and a harm
  line. The id is the same in every round for the same test.
- From round 2, a reject is a blocker only when it is (a) a round-1 failure
  that is still failing, (b) a test that passed in round 1 and fails now,
  (c) tied to an acceptance criterion, or (d) a safety finding. Any other
  reject is listed as a non-blocking note.
- A run whose only remaining rejects are notes is not handed back again and is
  not counted as failing by the loop.

## Affected users and systems

- TFactory `apps/backend/agents/handback/` (request builder, renderer, loop
  state), the inbound handback webhook in `apps/web-server`, and the
  `tfactory-fixloop` skill.
- AIFactory's QA Fixer, which reads the hand-back payload. Its validator
  (`qa/handback_contract.py`) reads `source`, `failing_tests[].test_id`,
  `failing_tests[].reason`, `has_visual_plan`, `manifest_hash` and
  `correlation_key`, and ignores other keys.
- Operators who read `findings/handback_request.md`.

## Constraints

- Additive payload only: existing keys and the `reason` text keep their
  current values. No AIFactory change is required for this to ship.
- No new LLM call. The classification is pure and deterministic.
- A workspace whose `context/source.json` was written before this change must
  behave exactly as today.
- Re-implement the idea; copy no code from the reviewed external projects.
- TFactory only. #1647 edits the same package at the same time: keep the diff
  to the request, renderer, loop and their callers.

## Open questions

None. Left out on purpose, each needs its own issue:

- Refusing a malformed finding with the exact fix (today a missing reason is
  rendered as "(no reason recorded)").
- One fresh attempt with a precise brief after the last round (changes the cap
  semantics).
- AIFactory echoing a disposition per finding id, and TFactory verifying it.
