---
status: approved
issue: 1716
intent: intent/2026-11-29-1716-generated-test-spec.md
---

# Spec: keep generated tests faithful to the acceptance criteria

## Design

The latest P1 false reject came from a generated file shadowing an existing suite explicitly
named in an acceptance criterion. The earlier `--top 0` false reject exposed a separate gap
when only one judge recognized the contradiction.

1. Use the checked-in pytest suite when an approved criterion explicitly requires that suite
   and names its repository-relative file. Make it a read-only input from the pinned subject
   revision in the test plan. The planner must verify the reference against the approved
   criterion and require a tracked, regular Python test file within the checkout. Reject
   absolute paths, traversal, paths escaping through links, and missing files. Keep the
   generator and test writeback away from that path. Use the existing pytest lane and its
   isolation with fixed pytest arguments. Read the original tracked suite and preserve the
   normal import and fixture layout. Its execution contributes evidence for the named
   criterion. A failed or unavailable suite holds verification. Other criteria still get
   their own coverage. See `apps/backend/agents/planner.py`, `gen_functional.py`, and
   `evaluator.py`.
2. Give a stable generated assertion failure one bounded opportunity to regenerate if a
   dissenting judge identifies a contradiction and quotes an unambiguous, matching acceptance
   criterion. Reuse the existing regeneration budget, independent replacement evaluation and
   audit in `apps/backend/agents/regeneration.py` and `evaluator.py`. Require real execution
   and a fresh accept on the same criterion before replacing the original reject on this
   split-vote path. Conflicting evidence, unavailable results, and rejected replacements keep
   the original reject. The existing two-pass unanimous discard gate continues to require
   unanimous evidence in both passes. Record the quoted criterion and the outcome. Never
   regenerate a checked-in suite.

## Alternatives rejected

- Rewrite the P1 fixture again. Its wording already specifies the JSON object shape and names
  the suite, and the same failure can recur in other repos.
- Accept a judge's dissent as a pass or discard a failing test on split evidence. Dissent
  can justify trying a correction. Verified coverage must still decide the outcome.

## Risks

A correction could stop testing the original behavior. Verify the same criterion with
independent replacement evaluation, including a regression against a genuinely invalid
candidate. Explicit suite reuse must preserve fixture discovery, the source revision and
sandbox boundaries. Limit suite reuse to explicit pytest file references supported by the
existing runner.

## Verification

- Replay the pinned P1 source and the conflicting generated JSON-pairs assertion. The
  named suite must run from the subject revision, remain unchanged and pass. A subject
  returning pairs must fail the checked-in test and hold the merge.
- Cover attempts to generate over the named file, missing or unsafe references, wrong source
  revision and a checked-in suite that fails or collects no tests.
- Reproduce a split vote on `--top 0`. An independently accepted correction can replace
  the reject. Fabricated or conflicting quotes, a failed correction and a genuine forbidden
  negative value accepted by a broken subject must leave a reject. Recheck the previous
  unanimous path and writeback.
- Run the guarded P1 after release and require the normal service merge, the hidden check
  on the exact merge SHA and all five post-merge signals.
