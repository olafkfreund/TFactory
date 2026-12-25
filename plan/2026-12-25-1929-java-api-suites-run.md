---
status: draft
issue: 1929
tiers:
  1: "standard - new routing in the evaluator with regression tests"
  2: "standard - hand-back route does not pass a failed test that did not run"
  3: "light - changelog and one docs table"
reviewers:
  - agy (plan)  # independent check of the routing and the not-run rule
  - agy (diff)  # a provider other than the implementer
files:
  - plan/2026-12-25-1929-java-api-suites-run.md
  - apps/backend/agents/evaluator.py
  - apps/backend/agents/handback/loop.py
  - apps/web-server/server/routes/handback.py
  - tests/test_evaluator_java_api.py
  - tests/test_handback_webhook.py
  - CHANGELOG.md
  - docs/capabilities-and-usage.md
dependencies: []
---

# Plan: run the Java suites of api subtasks, or say they were not run (#1929)

Refs #1929. Karate is only reported, not run, so the owner decides whether this
closes the issue or a follow-up issue takes Karate. #1580 is a different gap (completed subtasks that no lane admits).
Its guard does not fire here, because a lane does admit these subtasks.

## Why

The claim holds, and the effect is worse than "no verdict".

- `_completed_api_subtasks` takes every `lane == "api"` subtask, of any language.
- `_completed_java_subtasks` takes only `unit` and `functional`.
- So `_build_all_bundles` sends a generated `.java` or `.feature` file to the
  pytest api runner (`_resolve_runner_fn`). Pytest cannot collect it. Three
  non-zero exits are graded `consistent_fail`, as if the test ran and failed.
- `_class_outcome` also counts a `<skipped/>` test case as a pass. So a class
  whose cases are all skipped reads as passed.

## Proposed outcome

- **O1.** A JUnit suite of a Java api subtask runs with `mvn test` or
  `gradle test` in the Java Nix Job and is graded from its own class.
- **O2.** A suite that cannot run has stability `error`, verdict `flag` and a
  `not run:` reason. It is never `accept`, and a test that failed before is not
  answered `passed` by a hand-back when it did not run.
- **O3.** A class whose test cases were all skipped is not a pass.

## Design

The routing is in `apps/backend/agents/evaluator.py`.
Decided by the manager on the owner's pre-approval of 2026-12-23.

- `_build_all_bundles` takes `language == "java"` subtasks out of the api list.
  The rerun path calls the same function, so it is covered too.
- JUnit api suites use the unit Java code (stage, per-module 3x run, per-class
  grade), in a second pass after the unit one. On a first run in a clean
  checkout, a suite that does not compile then cannot break the unit results.
  Staged files stay in the checkout, so a second evaluator run over the same
  checkout compiles them in the unit pass too.
- Not run, with the reason: Karate (TFactory does not run Karate features yet:
  it generates no runner class and cannot grade one per file); a missing test
  file; no sandbox (`TFACTORY_NIX_RUNNER_IMAGE` unset); no test case in any
  report (compile, sandbox or Job failure, or a flake that cannot be built); no
  results for the class. The "no test case at all" and "stability check raised"
  rules apply to the api pass only (`require_report`); the unit lane is unchanged.
- A not-run suite gets no flaky-history entry. The judge's verdict for it is
  replaced by `flag`, so it is not handed back as a product fault.
- Hand-back: when there is no blocking reject but a test that failed before is
  now `not run:`, the route answers 409 `no_verdict`, as it does for a missing
  verdict (#1866), not `passed`. "Failed before" means its id is in the last
  failure signature, or the round 1 failing set holds its id or file name (as in
  `blocker_category`), because the re-run may rename an unchanged test. A test
  that never failed, such as a Karate file, blocks nothing.

Alternatives rejected:

- Generate a Karate runner class and add the dependency to the target's
  `pom.xml`. That edits the project under test. It is a feature of its own.
- Pass `TFACTORY_TARGET_URL` to the Java run. No Java generator prompt or
  descriptor tells a test to read it, and a Job cannot reach a host-local
  service. Add it together with that guidance.

Risks:

- The signature holds ids only. A test that first failed after round 1, is then
  renamed and does not run, is not matched, and the hand-back can pass it.
  Read from the code, not run.
- Round 1 files match by file name, so a same-named suite in another module that
  did not run also answers `no_verdict`.
- A JUnit api test that needs a running service fails in the Job and is graded
  `consistent_fail`. Before this change it failed too, inside pytest.
- A skipped-only class in the Java or Kotlin unit lane changes from pass to
  `error`. This is intended.
- A `flag` is not a failure for the quality gate defaults (`min_accepted=1`,
  `max_flag_rate=1.0`): one other accepted test gives a success status while an
  api suite never ran. On a first run the hand-back also answers `passed`. The
  owner accepts this, or asks for a stricter gate as separate work. The PR says it.
- A `flag` test is still a keeper in the Triager (existing flag behaviour), so
  a Karate file is still proposed, marked as flagged with its reason.
- A compile error in one api suite leaves every api suite of that module not
  run. The unit lane fails them all the same way.
- Time: a module with api suites gets 3 more Nix Jobs, each running the whole
  module's `mvn test` with a 900 s limit. With unit and api suites the worst
  case is 6 x 900 = 5400 s, above the verify Job's 3600 s deadline, and a Job
  killed there leaves no verdict. Not measured. One combined group would save
  the time but let a broken api suite fail the unit results, so it is not used.
- Not yet proven on a cluster: all proof is with fake runners.

Follow-up, not in this change: a TypeScript api subtask (jest or supertest) is
still in the api list and, outside Nix verify mode, is run with pytest. Read
from the code, not run. It needs its own issue.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 JUnit api suites run | `test_junit_api_suite_runs_with_maven` | pre-merge |
| O2 not run is said, never passed | `test_unrunnable_suite_is_flagged_with_the_reason`, `test_build_with_no_test_results_did_not_run`, `test_missing_first_file_does_not_hide_a_skipped_second_suite` | pre-merge |
| O2 hand-back does not pass it | `test_failed_test_that_did_not_run_is_not_passed` | pre-merge |
| Unit pass first, staged files recorded | `test_api_suite_is_staged_after_the_unit_run` | pre-merge |
| A real Java api suite runs in a Nix Job; record the verify Job's duration | one Java api task on a deployment with `TFACTORY_NIX_RUNNER_IMAGE` set, after the owner agrees | post-merge |
| O3 skipped is not passed | `test_skipped_suite_did_not_run`, `test_one_skipped_case_does_not_hide_a_passing_one` | pre-merge |

## Steps

1. `apps/backend/agents/evaluator.py`, with `tests/test_evaluator_java_api.py`:
   - import `replace` from `dataclasses` and `NOT_RUN` from
     `agents.handback.loop`, adding the constant there;
   - `_class_outcome`: `continue` past a test case that contains `<skipped`;
   - `_jvm_bundles`: `require_report=False`; when set, a `None` shared result,
     or one with no report holding a test case, becomes `ERROR` "the build
     produced no test results" plus the output tail;
   - move the `if java:` block of `_build_all_bundles` into
     `_java_bundles(spec_dir, project_dir, subtasks, staged_tests, require_report)`;
   - add `_java_api_bundles(...)`: Karate, a missing test file, or
     `nix_env.nix_runner_from_env() is None`, gives an `EvaluatorSignals` with
     a `StabilityResult(ERROR, runs=())` and `flaky_history=None`; the rest go
     through `_java_bundles` with `require_report=True`, and an `error` result
     gets the `NOT_RUN` prefix; every bundle gets
     `coverage_na_reason="api lane — no line coverage"`;
   - `_build_all_bundles`: split `api` by language; call `_java_api_bundles`
     after the unit Java pass;
   - `_stamp_measured_signals`: a stability error that starts with `NOT_RUN`
     sets `verdict = "flag"` and adds it with `add_system_reason`.

   Verify: `pytest tests/test_evaluator_java_api.py tests/test_evaluator_java_lane.py tests/test_evaluator.py -q`.
   Deps: none. #1910 and #1911 merge first; rebase before starting.
   Traps: fake runners only; `_resolve_java_runner_fn` imports `nix_env`
   lazily so tests can patch it.
   Skills: none.
2. `apps/backend/agents/handback/loop.py`: add
   `unrun_failures(verdicts, ledger, previous)` (system reasons only, so model
   text cannot block; round 1 matched with `blocker_category`).
   `apps/web-server/server/routes/handback.py`: before answering `passed`,
   raise `no_verdict` when it returns any id. Test in
   `tests/test_handback_webhook.py`, with the same id and with a renamed id in
   the same file.
   Verify: `pytest tests/test_handback_webhook.py -q`.
   Deps: 1. Traps: none. Skills: none.
3. `CHANGELOG.md` (Unreleased, Fixed): add the #1929 entry, with the extra Job
   time and "not yet proven on a cluster", and drop "the evaluator does not yet
   run those two frameworks" from the #1632 entry.
   `docs/capabilities-and-usage.md` (Frameworks table): junit unit and api run
   in a Nix Job, mutation is not
   measured there, no service is booted and no target URL is passed, not yet
   proven on a cluster; add a karate row "generated, not run".
   Verify: `git diff --stat` shows both files.
   Deps: 1. Traps: #1910 and #1911 also add changelog lines. Skills: none.

## Tests

`pytest tests/test_evaluator_java_api.py` and every test file that names
`_build_all_bundles`, `_stamp_measured_signals`, `_class_outcome`,
`_jvm_bundles`, `run_evaluator` or `handback`. `ruff check` and
`ruff format --check` on the touched Python files (`handback.py` already has one
import-order finding on `dev`; leave it). In the trial: fixed code 1515 passed
in 49 related files; old code 10 failed, 54 passed in the two changed test files.

## Rollback

Revert the commit.

## Deviations

## Evidence

## Review triage
