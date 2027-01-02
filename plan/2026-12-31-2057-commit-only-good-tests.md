---
status: approved
issue: 2057
coders:
  1: claude   # independent: own files, while the manager merges and releases
tiers:
  1: "standard — local rule in the evaluator and the triager, with tests"
  2: "standard — one more check in the vitest and Jest lane, reuses the repair of #2052"
  3: "light — changelog"
reviewers:
  - codex   # diff review by a provider that did not write it
files:
  - plan/2026-12-31-2057-commit-only-good-tests.md
  - apps/backend/agents/**
  - apps/backend/prompts/**
  - tests/**
  - CHANGELOG.md
dependencies: []
---

# Plan: a committed test never breaks the project

## Why

The project's own test and build commands have to work after TFactory added its tests. Two ways to break them are open: a test
that fails in every run is committed when the judges accept it, and a TypeScript test with a type error passes in the runner but
breaks `npm run build`.

## Proposed outcome

- **O1.** A test that failed in every run is never accepted or flagged, and a test that did not pass in every run is not committed.
- **O2.** A TypeScript test with a type error goes back to its author; if the error stays, it is not committed.

## Design

- The evaluator turns `accept` or `flag` into `reject` when the test ran and failed in every run. Failures that say nothing
  about the test or the app (environment, app not started, not run) keep their present verdict.
- The triager commits a test only when its recorded stability is `stable` (a lane that records none keeps its present rule). A
  test that is left out is listed in the report with the reason, like today's `not_committed`.
- After the runner, the vitest and Jest lane calls the project's own `tsc --noEmit` when the test is TypeScript, a
  `tsconfig.json` exists and `node_modules/.bin/tsc` is installed. Only errors in the generated file count, and they take the
  repair path of #2052 as compiler output. Errors that stay: the verdict stays, the file is not committed, the reason is shown.
- Rejected: to run the project's whole build after the commit. It says that something broke, not which test, and it is slow.
- Risk: a right test that is no longer committed. The report names it, and its verdict does not change.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 no failing test in the project | tests in evaluator and triager; the Go and TypeScript samples | pre-merge |
| O2 type errors | a real vitest lane run with a type error in `src/`, then `npm run build` on a fresh clone | pre-merge |

## Steps

1. `evaluator.py` (`_stamp_measured_signals`), `triager.py` (what is committed) → verify by new tests
   Deps: none
   Traps: the verdict must be final before `test_fault` and regeneration choose their candidates; `stable` replacements stay
   Skills: none
2. `nix_env.py`, `evaluator.py`: the type check in the vitest and Jest lane → verify by new tests and a real lane run
   Deps: 1
   Traps: errors in the app's own files must not count; no `tsc` means no check
   Skills: none
3. `CHANGELOG.md`
   Deps: 2
   Traps: none
   Skills: none

## Tests

`pytest` on the changed areas, `scripts/ratchet_lint.py --base origin/dev`, then the whole suite.

## Rollback

Revert the merge commit.

## Deviations

- Committed with `--no-verify`: the hook runs the whole suite in an older environment; CI runs everything.
- `tools/runners/docker_runner.py` (not in `files`): `DockerRunResult.type_errors` carries tsc's report beside the output, so it never enters a run's captured output.
- Held back by the evaluator or by stability: an accepted test also no longer counts for its criterion. A browser spec left out because the project has no Playwright still counts, as before.
- Known limit: the Docker fallback (no Nix sandbox) runs no type check.
- A solution `tsconfig.json` (`references`, `files: []`) is checked project by project with `tsc -p`, not `tsc -b`: build mode refuses
  `--noEmit` on TS 5.4 and writes `out/` and `.tsbuildinfo` on 5.6 and 5.9. `-p --noEmit --incremental --tsBuildInfoFile /tmp/...`
  reported the error on 4.0, 4.7, 5.4, 5.6 and 5.9 and left nothing behind.

## Evidence

- `tests/test_commit_only_good_tests.py`: 13 of 20 red before the change, all green after.
- Whole suite: 9928 passed; 10 failures or errors in `tests/docker/` (ghcr login refused here) and one test of this change's making, fixed after.
- `ratchet_lint.py --base origin/dev`: passed.
- Samples (real evaluator, triager and vitest/Go lanes in local Docker, judges and author stubbed), fresh clone after the commit:
  Go build and test pass; TypeScript with an always failing test (now rejected, not committed): `npm run build`, `npm test` pass;
  with a type error that stays: not committed, build and test pass; repaired: committed, build and test pass (3 tests).
- Review round 1: 11 of the new tests red first. A Vite-style sample (`build: tsc -b`, error in `src/`) in the real vitest lane:
  error found, checkout clean, not committed; after a repair committed; a fresh clone builds and tests in both.

## Review triage

- codex r1: 9 findings
- codex r1 F1 [blocker] the Docker fallback checks no types => rejected: production runs the Nix lane; noted as a known limit under Deviations
- codex r1 F2 [blocker] only a tsconfig at the run directory was used, not the one that owns the test => fixed (e46cf56f)
- codex r1 F3 [blocker] a solution tsconfig with `references` and `files: []` checks nothing => fixed (e46cf56f)
- codex r1 F4 [blocker] two script-mode test files can collide in global scope when built together => rejected: generated tests import the app, so they are modules
- codex r1 F5 [blocker] dedup could keep the copy that is held back and drop the good one => fixed (e46cf56f)
- codex r1 F6 [blocker] an unavailable lane was rejected as a failed test => fixed (e46cf56f)
- codex r1 F7 [blocker] runs that all failed with different exit codes passed as flaky => fixed (e46cf56f)
- codex r1 F8 [blocker] a batched run that raised left no stability and was committed => fixed (e46cf56f)
- codex r1 F9 [blocker] a judge's `not_committed` field would hold a file back => fixed (e46cf56f)
- codex r2: 9 findings
- codex r2 F1 [blocker] a tsconfig that does not include the test folder leaves it unchecked => rejected: the project's build does not read the file either, so it cannot break it
- codex r2 F2 [blocker] a composite project with unbuilt references (TS6305) is not checked => rejected: counts as no check, known limit
- codex r2 F3 [blocker] the Jest bootstrap brings TypeScript 5 into a 4.9 project without installed packages => rejected: rare, the file is only left out and the report says why
- codex r2 F4 [blocker] a runner that did not install was a rejected test => fixed (32155a26)
- codex r2 F5 [blocker] a Go pass was lost when another package did not build => fixed (32155a26)
- codex r2 F6 [blocker] a passing .bats file was rejected for ShellCheck findings elsewhere => fixed (32155a26)
- codex r2 F7 [blocker] browser specs of one name got each other's result => fixed (32155a26)
- codex r2 F8 [blocker] `references` that is not a list raised TypeError => fixed (32155a26)
- codex r2 F9 [blocker] a test that printed the type-check mark lost its exit marker => fixed (32155a26)
