---
status: approved
issue: 2041
tiers:
  1: "standard - the planner gives each Python test file its own name, with tests"
  2: "standard - the committed copy is made ready for the project's own run, with tests"
reviewers:
  - codex (diff)   # the implementer's blind spots
files:
  - plan/2026-12-30-2041-suite-stays-green.md
  - CHANGELOG.md
  - apps/backend/agents/planner.py
  - apps/backend/agents/commit_ready.py
  - apps/backend/agents/triager.py
  - apps/backend/requirements.txt
  - tests/test_planner_test_names.py
  - tests/test_commit_ready.py
dependencies:
  - apps/backend/requirements.txt   # ruff, to apply the project's own lint rules
---

# Plan: TFactory's tests do not break the project's own test suite

## Why

In the third proof run the app's own suite passed. After TFactory committed its tests,
`pytest` stopped at two files with the same name, the API tests failed because nobody
starts the app for them outside TFactory, and one file broke a lint rule of the project.

## Proposed outcome

- **O1.** No Python test file that TFactory plans has the name of another test file of the project.
- **O2.** A committed test that needs the running app is skipped, with the reason, when `TFACTORY_TARGET_URL` is not set.
- **O3.** In a project that uses ruff, the committed tests have ruff's safe fixes under the project's own rules.

## Design

- The planner already corrects paths before anything is generated. It also renames a second
  `test_summary.py` to `test_api_summary.py` there, so every later step sees one name.
- The commit step changes only the committed copy: a skip after the imports, then
  `ruff check --fix`, and `ruff format` when a workflow of the project uses it. What a safe
  fix cannot repair is named in the log. TFactory judged the test before these changes; they do
  not touch assertions.

Rejected: `__init__.py` in the test folders (a folder `tests/api` would then hide a package
`api` of the project); a `conftest.py` that leaves the folder out (it would hide the project's
own tests there); a rule in the prompt (the prompt already says to read the address in the test).

Risk: the project's own version of ruff can be newer and know more rules.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 unique names | tests/test_planner_test_names.py | pre-merge |
| O2 skipped without the app | tests/test_commit_ready.py, and the tests of the Pulseboard run | pre-merge |
| O3 lint fixes under the project's rules | tests/test_commit_ready.py, and the tests of the Pulseboard run | pre-merge |

## Steps

1. `apps/backend/agents/planner.py`: `_normalise_same_test_names` next to `_normalise_js_test_paths` → verify by `pytest tests/test_planner_test_names.py`
   Deps: none
   Traps: a test that is planned again at its own path keeps its name
   Skills: none
2. New `apps/backend/agents/commit_ready.py`, used by `_run_git_side_effect` in `triager.py` → verify by `pytest tests/test_commit_ready.py`
   Deps: none
   Traps: a failure here must not lose the tests; children get `child_env`
   Skills: none

## Tests

Both new files, all tests of the planner and the triager, and the 19 files of the Pulseboard run.

## Rollback

Revert the commits.

## Deviations

- After the review a renamed file ends in `_tf` (`test_api_summary_tf.py`), so it cannot be a test the project wrote.
- The skip stands before the other imports, not after them: the project may lack the test's HTTP client.

## Evidence

- 1: `pytest` of all tests that use the planner or the triager, with both new files → 1721 passed
- 2: `pytest tests/test_commit_ready.py` → passed, part of the 1721
- O1: the 19 files of the Pulseboard run → one renamed, no name twice, the project's suite is collected
- O2: the project's own `pytest -q` with these files → 144 passed, 11 skipped (the API files); before, it stopped at collection
- O3: the project's own `ruff check .` with ruff 0.17.8 on both sides → all checks passed; with 0.15.17 here, 4 findings of newer default rules stay

## Review triage

- codex-diff r1: 7 findings
- codex-diff r1 F1 [blocker] a ruff.py in the project runs in TFactory => fixed (this change)
- codex-diff r1 F2 [blocker] two tests can get one new name, or the name of a project's file => fixed (this change)
- codex-diff r1 F3 [blocker] unsafe fixes of the project's config apply => fixed (this change)
- codex-diff r1 F4 [blocker] the skip comes after an import the project may lack => fixed (this change)
- codex-diff r1 F5 [blocker] another module skip hides the missing guard => fixed (this change)
- codex-diff r1 F6 [blocker] a failed lint step loses the skip => fixed (this change)
- codex-diff r1 F7 [blocker] ruff with its default rules is not seen => fixed (this change)
