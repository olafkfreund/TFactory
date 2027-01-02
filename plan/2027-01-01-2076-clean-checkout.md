---
status: approved
issue: 2076
tiers:
  1: "standard — removes files, limited to the run's own record, with tests that found files stay"
reviewers:
  - "codex (diff)"
files:
  - plan/2027-01-01-2076-clean-checkout.md
  - apps/backend/agents/evaluator.py
  - tests/test_repair_uncompilable.py
  - CHANGELOG.md
dependencies: []
---

# Plan: the evaluator removes the test files it staged

## Why

After the evaluator the checkout still holds the staged test files and `.tf_gotest/`.

- Production (`TFACTORY_VERIFY_EXEC=kubejob`): the Job works on a packed copy, and the restore leaves the project
  worktree out (`verify_workspace.restore_spec_from_workspace`). Nothing reaches the control plane's checkout.
- In-pod mode (the default when that variable is unset): the checkout is used again by a rerun
  (`rerun._rerun_sut_dir`: `<spec>/.worktree`, or the project clone when there is none). Measured: with
  `x_test.go` left over, the next staging writes `x_tfgen1_test.go` beside it and renames the new test's functions;
  the old test stays in the package that `go test ./...` runs.
- Both modes: `git checkout` refuses to overwrite an untracked file, also one with the same text. The triager checks
  out the branch in this checkout before it commits (`git_writer._resolve_branch`), so a branch that already has the
  path would refuse the commit. Seen with git alone, not with a whole run.

Who reads the files after the evaluator: nobody needs the staged tests. The triager commits from the spec dir, harvest
reads the spec dir first, the equivalence lane runs the implementation, not these tests. `.tf_gotest/junit.xml` is
read: `verify_artifacts` uploads it as the Go test report.

## Proposed outcome

- **O1.** After `run_evaluator` the files it wrote into the checkout and that were not there before are gone.
- **O2.** A file that was there before the run stays as it was left.

## Design

`_RUN_CREATED` already holds exactly the files this run made (`_record_if_new` records before each write; a path that
existed goes to `_RUN_FOUND`). In `run_evaluator`, a `finally` unlinks each path in `_RUN_CREATED` that is a regular
file, not a symlink. No git call, no folder removal, no guessing from names.

Rejected:

- Removing `.tf_gotest/`: the artifact upload reads it, it is not in `_RUN_CREATED`, the Go lane empties it before
  each run and the checkout snapshot ignores its reports.
- A new `.worktree` for each rerun: does not cover the project clone or the triager's checkout.
- Closing the issue: right for production alone, not for the two cases above.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 removed | test: after `run_evaluator` with a Go test, the staged file is gone | pre-merge |
| O2 kept | test: a tracked file and an untracked file that existed stay, byte for byte | pre-merge |

## Steps

1. `agents/evaluator.py`: the `finally` in `run_evaluator`, with no await between `_advance_to_triager` and it, so
   the in-pod triager starts on a clean checkout. Test first, seen red: removed after a normal run and after a lane
   that raises; found files stay.
   → verify by `pytest tests/test_evaluator*.py tests/test_repair_uncompilable.py tests/test_format_tests.py`
   Deps: none
   Traps: tests that read a staged file after `run_evaluator`; `_unstage` followed by a re-stage under the same name
   Skills: none

Then ratchet, ruff, format; a line under Unreleased in `CHANGELOG.md`.

## Tests

The files of step 1.

## Rollback

Revert the commit.

## Deviations

- A file is removed only while its bytes equal the spec-dir file it was staged from, so an edit made during the run
  stays. A copy whose spec-dir file changed without a new staging stays too.

## Evidence

- 1 red: `pytest tests/test_repair_uncompilable.py -k removes_only` → 2 failed (`a_tfgen1_test.go`, `c_test.go` left)
- 1: `pytest tests/test_evaluator*.py tests/test_repair_uncompilable.py tests/test_format_tests.py tests/test_source_suite.py tests/test_nix_env.py` → 614 passed
- O1: tests/test_repair_uncompilable.py
- O2: tests/test_repair_uncompilable.py
- F1 red: `pytest tests/test_repair_uncompilable.py -k removes_only` → 2 failed (`e_test.go`, edited, was removed)
- F1: the same set of test files → 614 passed
- ratchet against origin/dev: no new violations; `ruff check apps/backend tests scripts`: passed
- Read, not run: the Job's artifact upload (`verify_artifacts.emit_verify_artifacts`) takes `findings/verdicts.json`,
  `*.xml` under the spec dir and `findings/evidence/`; no staged test file is among them.

## Review triage

- codex-diff r1: 1 findings
- codex-diff r1 F1 [blocker] a file changed during the run was removed => fixed (apps/backend/agents/evaluator.py)
