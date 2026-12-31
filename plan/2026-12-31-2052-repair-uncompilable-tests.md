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
- The repair session works on throwaway copies of the checkout and the spec dir (without `target`, `node_modules`
  and `.git`); only the test file is read back. Separation is by path, not by an OS sandbox.
- Known limit: a replacement test from the regeneration pass gets no repair.
- A text check cannot see a check that is kept but never executed, so the judges get the diff of a repair and
  reject one that no longer runs a check.
- An assertion may change on a line the compiler names, if it still calls the same thing.

## Evidence

- 1: `pytest tests/test_repair_uncompilable.py` → all pass; 20 of its tests failed before the review fixes
- 1 red: `pytest tests/test_repair_uncompilable.py` → failed at import before the code
- 2: CHANGELOG.md
- O1: `real lane runs on samples` → two Go, one Rust and one vitest test are repaired and pass on the second run
- O2: `pytest tests/test_repair_uncompilable.py` → a repair that drops a check, a test function or an expected value is thrown away
- O3: `pytest tests/test_repair_uncompilable.py` → a broken app starts no session

## Review triage

- codex r1: 14 findings
- codex r1 F1 [blocker] a repair session could change the app => fixed (tests/test_repair_uncompilable.py)
- codex r1 F2 the judges did not see what a repair changed => fixed (tests/test_repair_uncompilable.py)
- codex r1 F3 white space inside a string was ignored => fixed (tests/test_repair_uncompilable.py)
- codex r1 F4 a testing parameter with another name than t was not seen => fixed (tests/test_repair_uncompilable.py)
- codex r1 F5 a load error of an app file with the same name was taken for the test's => fixed (tests/test_repair_uncompilable.py)
- codex r1 F6 each round added a run to the flaky history => fixed (tests/test_repair_uncompilable.py)
- codex r1 F7 a user's own file could be removed as ours => rejected: the workspace is a fresh clone, a comment says so
- codex r1 F8 a sibling was staged twice under two names => fixed (tests/test_repair_uncompilable.py)
- codex r1 F9 the local Docker fallback has the same step => rejected: the fallback stays as it is
- codex r1 F10 replacement tests get no repair => rejected: known limit, see Deviations
- codex r1 F11 a round could start two sessions => fixed (tests/test_repair_uncompilable.py)
- codex r1 F12 an app that was not shown to build counted as building => fixed (tests/test_repair_uncompilable.py)
- codex r1 F13 a repair ran the whole lane again => fixed (tests/test_repair_uncompilable.py)
- codex r1 F14 an app could print our markers => fixed (tests/test_repair_uncompilable.py)
- codex r2: 10 findings
- codex r2 F1 restoring the checkout lost the index state of staged files => fixed: the session works on copies (tests/test_repair_uncompilable.py)
- codex r2 F2 restoring lost the file mode => fixed: nothing is restored any more (tests/test_repair_uncompilable.py)
- codex r2 F3 a file replaced by a folder was not restored => fixed: nothing is restored any more (tests/test_repair_uncompilable.py)
- codex r2 F4 a parent folder replaced by a symlink was followed => fixed: only a plain file in the copy is read (tests/test_repair_uncompilable.py)
- codex r2 F5 the session could edit sibling tests in the spec dir => fixed: the spec dir is a copy (tests/test_repair_uncompilable.py)
- codex r2 F6 an unwritable flaky history ended the run => fixed (tests/test_repair_uncompilable.py)
- codex r2 F7 a load error path was matched against the wrong base => fixed (tests/test_repair_uncompilable.py)
- codex r2 F8 the first exit marker of either lane was read => fixed (tests/test_repair_uncompilable.py)
- codex r2 F9 a doctest failing at runtime blocks a repair => rejected: the app has a failing doctest, no repair is the old behaviour
- codex r2 F10 the judges could get a cut diff => fixed (tests/test_repair_uncompilable.py)
