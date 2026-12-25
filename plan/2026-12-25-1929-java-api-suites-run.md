---
status: approved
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

- `_build_all_bundles` takes Java subtasks out of the api list: `language` is
  `java` in any case, or is empty and `framework` is `junit` or `karate`. The
  rerun path calls the same function, so it is covered too.
- Karate is identified by `framework == "karate"` (any case). Any other Java api
  suite takes the JUnit path; if Maven or Gradle reports no case for it, it is
  not run.
- `_stability_for_subtask` never batches a `junit` subtask into the pytest Nix
  Job. Without this, a JUnit subtask with no language is still run by pytest in
  Nix verify mode.
- JUnit api suites use the unit Java code (stage, per-module 3x run, per-class
  grade), in a second pass after the unit one. On a first run in a clean
  checkout, a suite that does not compile then cannot break the unit results.
  Staged files stay in the checkout, so a second evaluator run over the same
  checkout compiles them in the unit pass too.
- Not run, with the reason: Karate (TFactory does not run Karate features yet:
  it generates no runner class and cannot grade one per file); a missing test
  file; no sandbox (`TFACTORY_NIX_RUNNER_IMAGE` unset); any of the 3 runs with
  no test case in its report (compile, sandbox or Job failure, or a flake that
  cannot be built); no results for the class. A run without a report is never
  counted as a test failure or a flake. The "run without a test case" and
  "stability check raised" rules apply to the api pass only (`require_report`);
  the unit lane is unchanged.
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

- One lost Job out of 3 makes an api suite `not run`, even when the other two
  runs failed. It is flagged, not rejected. A JVM that crashes in one run reads
  the same way. A hand-back still does not pass a test that failed before.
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
| O1 JUnit api suites run | `test_junit_api_suite_runs_with_the_build_tool` (Maven, Gradle, no language; all in Nix verify mode) | pre-merge |
| O2 not run is said, never passed | `test_unrunnable_suite_is_flagged_with_the_reason`, `test_build_with_no_test_results_did_not_run`, `test_one_run_without_a_report_did_not_run`, `test_missing_first_file_does_not_hide_a_skipped_second_suite` | pre-merge |
| O2 hand-back does not pass it | `test_failed_test_that_did_not_run_is_not_passed`; guard: `test_not_run_that_blocks_nothing_still_passes` | pre-merge |
| Unit pass first, staged files recorded | `test_api_suite_is_staged_after_the_unit_run` | pre-merge |
| A real Java api suite runs in a Nix Job; record the verify Job's duration | one Java api task on a deployment with `TFACTORY_NIX_RUNNER_IMAGE` set, after the owner agrees | post-merge |
| O3 skipped is not passed | `test_skipped_suite_did_not_run`, `test_one_skipped_case_does_not_hide_a_passing_one` | pre-merge |

## Steps

1. `apps/backend/agents/evaluator.py`, with `tests/test_evaluator_java_api.py`:
   - import `replace` from `dataclasses` and `NOT_RUN` from
     `agents.handback.loop`, adding the constant there;
   - `_stability_for_subtask` (shared by all lanes): `batchable` is false for
     `framework == "junit"` even when `language` is empty;
   - `_class_outcome`: `continue` past a test case where `<skipped\b` matches;
   - `_jvm_bundles`: `require_report=False`; when set, a `None` shared result,
     or one where any run has no report holding a test case, becomes `ERROR`
     "the build produced no test results" plus that run's output tail;
   - move the `if java:` block of `_build_all_bundles` into
     `_java_bundles(spec_dir, project_dir, subtasks, staged_tests, require_report)`;
   - add `_java_api_bundles(...)`: Karate, a missing test file, or
     `nix_env.nix_runner_from_env() is None`, gives an `EvaluatorSignals` with
     a `StabilityResult(ERROR, runs=())` and `flaky_history=None`; the rest go
     through `_java_bundles` with `require_report=True`, and an `error` result
     gets the `NOT_RUN` prefix; every bundle gets
     `coverage_na_reason="api lane — no line coverage"`;
   - add `_is_java_api(subtask)` (the rule in Design) and split `api` with it
     in `_build_all_bundles`; call `_java_api_bundles` after the unit Java pass;
   - `_stamp_measured_signals`: a stability error that starts with `NOT_RUN`
     sets `verdict = "flag"` over any judge verdict, `accept` or `reject`, and
     adds it with `add_system_reason`.

   Verify: `pytest tests/test_evaluator_java_api.py tests/test_evaluator_java_lane.py tests/test_evaluator.py -q`.
   Deps: none. #1910 and #1911 merge first; rebase before starting.
   Traps: fake runners only; `_resolve_java_runner_fn` imports `nix_env`
   lazily so tests can patch it.
   Skills: none.
2. `apps/backend/agents/handback/loop.py`: add
   `unrun_failures(verdicts, ledger, previous)` (system reasons only, so model
   text cannot block; round 1 counts only when
   `blocker_category(entry, ledger) == "a"`, so an acceptance criterion or the
   security lane alone blocks nothing).
   `apps/web-server/server/routes/handback.py`: before answering `passed`,
   raise `no_verdict` when it returns any id. Test in
   `tests/test_handback_webhook.py`, with the same id and with a renamed id in
   the same file, and that a never-failed suite or a model-written `not run:`
   still passes.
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
import-order finding on `dev`; leave it). In the trial: fixed code 1625 passed in 51 related
files; old code 13 failed, 56 passed in the two changed test files.

## Rollback

Revert the commit.

## Deviations

## Evidence

- 1 red: `pytest tests/test_evaluator_java_api.py tests/test_handback_webhook.py` on dev → 13 failed, 56 passed
- 1: `pytest tests/test_evaluator_java_api.py tests/test_handback_webhook.py` → 69 passed
- 1: `pytest -n 4` on the related tests → 4951 passed, 8 skipped
- 2: `pytest tests/test_handback_webhook.py` → passed within the 69
- 3: CHANGELOG.md
- O1: `pytest tests/test_evaluator_java_api.py` → passed within the 69
- O2: `pytest tests/test_evaluator_java_api.py tests/test_handback_webhook.py` → passed within the 69
- O3: `pytest tests/test_evaluator_java_api.py` → passed within the 69

## Review triage

- agy-plan r1: 4 findings
- agy-plan r1 F1 [blocker] a run with no report in a partial 3x pass is graded as pass, flake or fail => fixed (apps/backend/agents/evaluator.py, `_jvm_bundles` now uses `not all(reports)`; tests/test_evaluator_java_api.py::test_one_run_without_a_report_did_not_run). The pass case is not reachable with the real Maven or Gradle lanes, because a zero exit without a report is turned into exit 1; the flake case was real.
- agy-plan r1 F2 hand-back must count only blocker category a => fixed (plan/2026-12-25-1929-java-api-suites-run.md step 2; tests/test_handback_webhook.py::test_not_run_that_blocks_nothing_still_passes). apps/backend/agents/handback/loop.py already compared with "a"; only the plan was ambiguous.
- agy-plan r1 F3 language matching is exact and Karate identification is not stated => fixed (apps/backend/agents/evaluator.py `_is_java_api`: any case, framework junit/karate when language is empty; `_stability_for_subtask` no longer batches a junit subtask with no language into the pytest Nix Job; plan Design and step 1; tests/test_evaluator_java_api.py::test_junit_api_suite_runs_with_the_build_tool[mvn-None] in Nix verify mode). Karate is `framework == "karate"`. No `.feature` suffix rule: a Java suite that reaches the JUnit path with no report case is reported as not run.
- agy-plan r1 F4 Gradle api run and judge reject are not named in the plan; skipped regex => fixed (tests/test_evaluator_java_api.py::test_junit_api_suite_runs_with_the_build_tool has a gradle case; plan steps and Done-when). The reject case was already tested, and the code already used the `<skipped\b` regex.
- agy-diff r1: 2 findings
- agy-diff r1 F1 an empty report list would count as reported => fixed (apps/backend/agents/evaluator.py)
- agy-diff r1 F2 two names are missing in __all__ => fixed (apps/backend/agents/handback/loop.py)
