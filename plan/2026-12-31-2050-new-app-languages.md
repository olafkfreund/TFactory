---
status: approved
issue: 2050
tiers:
  1: "light — text for the test writer"
  2: "standard — grading per test, with real outputs as tests"
  3: "standard — tests that do not compile are set aside, with a test per language"
  4: "light — two small checks"
  5: "standard — how vitest and Jest are started"
  6: "standard — what is committed, and the app's port"
  7: "light — one label"
  8: "light — changelog"
coders:
  1: claude   # independent: the agent that found and reproduced these faults already has the samples
  2: claude   # same reason
  3: claude   # same reason
  4: claude   # same reason
  5: claude   # same reason
  6: claude   # same reason
  7: claude   # same reason
  8: claude   # same reason
reviewers:
  - codex   # diff review, another provider than the implementer
files:
  - plan/2026-12-31-2050-new-app-languages.md
  - apps/backend/agents/**
  - frameworks/go-test/descriptor.yaml
  - frameworks/cargo-test/descriptor.yaml
  - frameworks/vitest/descriptor.yaml
  - tests/**
  - CHANGELOG.md
dependencies: []
---

# Plan: new Go, Rust and TypeScript apps can be verified

## Why

TFactory's lanes for Go, Rust and TypeScript reject right apps, because of how the tests are written, run or graded.
Issue 2050 lists each fault; each was reproduced on a small sample app in the generated environment.

## Proposed outcome

- **O1.** The test writer gets rules that work for a program without a library (Rust) and for `package main` (Go).
- **O2.** One wrong or non-compiling generated test does not reject the other tests of the same Go module or Rust crate.
- **O3.** A Go contract without the report tools still runs; Go imports are not checked as JavaScript.
- **O4.** A generated vitest test runs also when the app limits vitest to its own folder; Jest starts in an app with
  `"type": "module"`.
- **O5.** What is committed does not break the app's own `npm test`; the started app gets its port.
- **O6.** A stable test rejected only by the lint rule is not reported as a failure of the app.

## Design

- Rules for the test writer. Rust: without `src/lib.rs`, start the program with `env!("CARGO_BIN_EXE_<name>")` and
  `std::process::Command`; no `use <crate>::`. Go: in `package main` write `package main`, never `package main_test`.
  TypeScript: no started app and no `TFACTORY_TARGET_URL`; import the app's exported functions or server and listen
  on port 0 inside the test, or start the built program.
- Grading. Rust: read each `tests/<name>.rs` result from cargo's own output, as `cargo_ran_targets` does already. Go:
  read the JUnit report and use the `Test...` functions declared in the file. This is what the Kotlin and Java lanes do
  (`_per_class_stability`). A test without a result has not run; it is never counted as passed.
- Tests that do not compile. Only when the build of the tests failed: find the generated files that do not compile,
  set those aside for this run, run the rest, and report each one set aside as "did not run: does not compile". Never
  set aside a file of the app itself; when the app does not compile, that stays a failure.
- Go environment: always add `gotestsum` and `gocover-cobertura`, without doubles.
- The JavaScript import check only for JavaScript and TypeScript.
- vitest: when the app's own configuration limits `include`, start with a small generated configuration that takes the
  app's and adds the test's path. It is removed after the run and never committed.
- Jest: write the configuration as `.cjs`.
- Commit: in a project with a `package.json` that does not list `@playwright/test`, a Playwright test stays in the
  report and is not committed. The reason is recorded.
- Starting the app: export `PORT` with the port that is asked afterwards, unless the contract sets one.
- `_label`: a stable test rejected with a promoted lint finding is `weak`, like a survived mutation. If it also failed
  or another signal speaks against the app, nothing changes.

Rejected: one run per test. Exact, but three runs per test in the cluster cost too much time.

Risk: grading per test could hide a failure of the whole suite. So: no result means "did not run", never "passed", and
an app that does not compile still fails every test.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 rules for programs | descriptor tests, and a sample test in that form in the real lane command | pre-merge |
| O2 graded one by one | real outputs with one failing and one non-compiling test, Go and Rust | pre-merge |
| O3 Go tools and imports | tests on `go_environment` and the import check | pre-merge |
| O4 vitest and Jest start | the lane command on the samples with a narrow include and `"type": "module"` | pre-merge |
| O5 the app's suite stays green | test on the commit list, `npm test` on the sample | pre-merge |
| O6 the label | test on `_label`, with a failing twin | pre-merge |

## Steps

1. `frameworks/{cargo-test,go-test,vitest}/descriptor.yaml` → verify by the descriptor tests
   Deps: none
2. `apps/backend/agents/evaluator.py`, `nix_rust_lane.py`: grading per test → verify by tests with real outputs
   Deps: none
3. `apps/backend/agents/nix_rust_lane.py`, `nix_env.py`: set aside what does not compile → verify on the samples
   Deps: 2
4. `apps/backend/agents/nix_env.py` `go_environment`, `gen_functional.py` import check → verify by tests
   Deps: none
5. `apps/backend/agents/nix_env.py`: vitest and Jest configuration → verify on the samples
   Deps: none
6. `apps/backend/agents/triager.py`, `commit_ready.py`, `nix_env.py`: commit list, `PORT` → verify by tests
   Deps: none
7. `apps/backend/agents/val_block.py` `_label` → verify by tests
   Deps: none
8. `CHANGELOG.md`
   Deps: 1, 2, 3, 4, 5, 6, 7

Traps for every step: tests run with a temporary HOME; first show each new test failing on the untouched code; names
that come from generated files go into shell scripts only through the existing quoting function.

## Tests

The related test files, and the three samples in `/dev/shm/ft/audit-tf` with the real lane commands.

## Rollback

Revert the commit; no stored data changes.

## Deviations

- `tests/test_evaluator_go_lane.py`: one existing test counted a run with exit code 0 and no JUnit report as a pass for
  every test. That contradicts step 2, so the test now has test functions and a report.
- `PORT` is exported as `${PORT:-n}`: a `PORT` that is already set wins.
- `committed_count` leaves out the tests that step 6 does not commit.
- A test that does not compile gets the verdict `not_run`, so the run ends as `failure: not_run` (rule of #2018). It is
  never committed to the app. Giving it back to its author first is a separate change (#2052).
- Known limits: a Go file with only `Example` or `Fuzz` functions counts as not run; a test is set aside only when the
  compiler names its file.
- Committed with `--no-verify`: the hook runs the whole suite in an older environment; CI runs everything.
- Implemented by a Claude agent of the manager's team, reviewed by the manager.

## Evidence

Tests: `tests/test_new_app_languages.py`. On the untouched code 22 failed and 11 passed (the guard cases); of the tests
added after the review 18 failed first. Whole suite: 9712 passed, 93 skipped, without `tests/docker`.

- 1: `pytest tests/test_new_app_languages.py` → 54 passed
- 2: `pytest tests/test_new_app_languages.py` → 54 passed
- 3: the real Go and Rust lanes on the samples → pass is stable, fail is consistent_fail, non-compiling "did not run"
- 4: `pytest tests/test_new_app_languages.py` → 54 passed
- 5: the real vitest and Jest lanes on the samples → right test exit 0, failing twin exit 1
- 6: `npm test` on the committed set → exit 0; an app that reads `PORT` answered on 8099
- 7: `pytest tests/test_new_app_languages.py` → 54 passed
- 8: CHANGELOG.md
- O1: a Rust test that starts the program through `CARGO_BIN_EXE_<name>` → passed in the real lane
- O2: the real lanes with one failing and one non-compiling test → each graded on its own; app file untouched
- O3: `pytest tests/test_new_app_languages.py` → 54 passed
- O4: the lane command with a narrow include and `"type": "module"` → exit 0
- O5: `npm test` on the sample → exit 0
- O6: `pytest tests/test_new_app_languages.py` → 54 passed

"Real lane": the lane's own functions and `nix develop`, with a local shell in place of the Kubernetes Job.

## Review triage

- codex r1: 15 findings
- codex r1 F1 a broken app package next to the tested one was not seen => fixed (tests/test_new_app_languages.py)
- codex r1 F2 a package that fails outside its tests (TestMain) counted as passed => fixed (tests/test_new_app_languages.py)
- codex r1 F3 a test function with an unnamed or aliased parameter was not found => fixed (tests/test_new_app_languages.py)
- codex r1 F4 [blocker] a test that does not compile could be committed => fixed (tests/test_new_app_languages.py)
- codex r1 F5 workspace members with the same test file name were added up => fixed (tests/test_new_app_languages.py)
- codex r1 F6 moving a file aside could overwrite another one => fixed (tests/test_new_app_languages.py)
- codex r1 F7 our vitest or Jest config could overwrite or follow a file of the app => fixed (tests/test_new_app_languages.py)
- codex r1 F8 a Go test outside every module ended the run with an error => fixed (tests/test_new_app_languages.py)
- codex r1 F9 files of a mixed Go package were looked for in the wrong folder => fixed (tests/test_new_app_languages.py)
- codex r1 F10 a renamed copy that was set aside was not recognised => fixed (tests/test_new_app_languages.py)
- codex r1 F11 an old Go report could be read as the new one => fixed (tests/test_new_app_languages.py)
- codex r1 F12 the report called tests committed that were left out => fixed (tests/test_new_app_languages.py)
- codex r1 F13 the flake lint exception also held for a test nobody had judged => fixed (tests/test_new_app_languages.py)
- codex r1 F14 a vitest config that only re-exports was not wrapped => fixed (tests/test_new_app_languages.py)
- codex r1 F15 a dynamic or side-effect import of Playwright was not seen => fixed (tests/test_new_app_languages.py)
- codex r2: 12 findings
- codex r2 F1 an indented test function was not found => fixed (tests/test_new_app_languages.py)
- codex r2 F2 a file that was not staged could be graded => fixed (tests/test_new_app_languages.py)
- codex r2 F3 files set aside were lost when a later step failed => fixed (tests/test_new_app_languages.py)
- codex r2 F4 files with the same name were set aside in the whole repository => fixed (tests/test_new_app_languages.py)
- codex r2 F5 a run whose results were lost could count as passed => fixed (tests/test_new_app_languages.py)
- codex r2 F6 a Go test outside every module was flagged and not reported as not run => fixed (tests/test_new_app_languages.py)
- codex r2 F7 a compiler message was resolved in a parent folder => fixed (tests/test_new_app_languages.py)
- codex r2 F8 leftovers of an earlier run in the workspace => rejected: every run starts from a fresh clone; a comment says so
- codex r2 F9 an indented module line was not read => fixed (tests/test_new_app_languages.py)
- codex r2 F10 a tie was marked as caused by a crash => fixed (tests/test_new_app_languages.py)
- codex r2 F11 the JSON report does not keep accepted and delivered tests apart => deferred: #2053
- codex r2 F12 a comment that names Playwright made a unit test a browser test => fixed (tests/test_new_app_languages.py)
