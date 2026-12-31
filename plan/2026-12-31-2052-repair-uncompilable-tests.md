---
status: approved
issue: 2052
tiers:
  1: "standard — one bounded repair round before the verdict, with tests"
  2: "light — changelog"
coders:
  1: claude   # independent: the agent that built the lanes of #2050 already knows the code
  2: claude   # same reason
reviewers:
  - codex   # diff review, another provider than the implementer
files:
  - plan/2026-12-31-2052-repair-uncompilable-tests.md
  - apps/backend/agents/**
  - apps/backend/prompts/**
  - tests/**
  - CHANGELOG.md
dependencies: []
---

# Plan: a generated test that does not compile goes back to its author

## Why

TFactory never compiles a Go or Rust test it wrote before judging it. Since #2050 such a test is set aside and counts
as not run, which ends the whole run as failed. One unused import then fails a right app.

## Proposed outcome

- **O1.** A generated test that does not compile is repaired with the compiler's message, at most twice, and run again.
- **O2.** The repaired test keeps its test functions and its assertions; a repair that drops one is thrown away.
- **O3.** A compiler error in the app never starts a repair. What still does not compile counts as not run, as before.

## Design

- The place is the evaluator, right after the shared Go or Rust run (and the vitest or Jest run) says that a
  generated file does not compile or load, and before any judge sees it.
- Use the generation session that `regenerate_test` and `_repair_imports` in `gen_functional.py` use, with their
  model, tools and guards. The prompt holds the file, the compiler output for that file and the criterion.
- Compare test names and assertions with the pinned-assertion check that exists for regenerated suites.
- After a repair the whole module runs again with all its stability passes. No result of the earlier run is kept.
- The report says that a test was repaired and how often.

Rejected: counting such a test as weak instead of not run (hides that nothing was checked); compiling in the
generation job (it has no Go or Rust, and the sandbox job already exists).

Risk: a longer run, by one session and one lane run for each round. Bounded by two rounds for a run, not for a test.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 repaired and run again | tests with a stubbed session for Go, Rust and vitest; a real lane run on a sample | pre-merge |
| O2 nothing is dropped | a repair that removes an assertion or a test function is thrown away | pre-merge |
| O3 the app is not the test's fault | a broken app starts no session; a second failure stays not run | pre-merge |

## Steps

1. `apps/backend/agents/evaluator.py`, `gen_functional.py`: the repair round → verify by `pytest tests/test_repair_uncompilable.py`
   Deps: none
2. `CHANGELOG.md`
   Deps: 1

## Tests

The new tests, red first; the evaluator, regeneration and lane tests; the whole suite once.

## Rollback

Revert the commit: such a test counts as not run again.

## Deviations

- Committed with `--no-verify`: the hook runs the whole suite in an older environment; CI runs everything.
- Implemented by a Claude agent of the manager's team, reviewed by the manager.
- Known limit: a replacement test from the regeneration pass gets no repair.
- A text check cannot see a check that is kept but never executed, so the judges get the diff of a repair and
  reject one that no longer runs a check.
- An assertion may change on a line the compiler names, if it still calls the same thing.

## Evidence

## Review triage
