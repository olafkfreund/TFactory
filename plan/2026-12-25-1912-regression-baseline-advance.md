---
status: approved
issue: 1912
tiers:
  1: "standard: local new logic in the regression orchestrator, with new regression tests"
reviewers:
  - agy (plan)  # step 1 is standard
  - agy (diff)  # the rule decides when the CI gate fails
files:
  - plan/2026-12-25-1912-regression-baseline-advance.md
  - apps/backend/agents/regression/orchestrator.py
  - apps/backend/agents/regression/store.py
  - tests/test_regression_baseline_advance.py
  - docs/regression-suite.md
  - CHANGELOG.md
dependencies: []
---

# Plan: the regression baseline follows accepted runs (#1912)

## Why

`store.save_run` sets `baseline.json` only when none exists, and nothing calls
`set_baseline`. So the baseline is the first run for ever.

Confirmed on `origin/dev` with a fake runner:

- A test added after the first run is `new` for ever. Passing, then failing,
  gives `has_regressions=False`.
- Tests that errored in the first run are later `still_failing`, never
  `regression`.
- A `baseline.json` that points at a missing run is never repaired. Every later
  run is all `new`.
- A removed test is `dropped` in every later run.

RFC-0018 4.3 says a run is diffed against the prior `latest`. Taking the prior
`latest` as it stands would baseline failing runs, so this plan takes the last
accepted one.

## Proposed outcome

- **O1.** A test added later is reported as `regression` when it breaks, also
  when it was added or fixed while the baseline was held.
- **O2.** A broken first run is replaced by the next run that is no worse.
- **O3.** A run that made a passing test fail never becomes the baseline,
  `flaky` failures included.
- **O4.** A partial or empty run does not move an existing pointer.
- **O5.** A damaged pointer or run record (bad JSON, not UTF-8, wrong shape,
  missing run) does not crash the run. A baseline that cannot be read is logged,
  never accepts a break, and is replaced only by a full run with no failing test.
- **O6.** A failed baseline write keeps the old baseline and the run's reports.

## Design

Decided by the manager on the owner's pre-approval of 2026-12-23.

- `orchestrator.py`: `_advance_baseline`, called after the reports are written.
  It does nothing for a partial (impact-selected or `lanes`) or empty run.
  Otherwise it calls `set_baseline`, unless a test that did not fail in the
  baseline fails now. Then it logs the tests that hold the baseline.
  An `OSError` from the write is logged, not raised.
- `orchestrator.py`: when `baseline.json` exists but no run can be read from it,
  the baseline is an empty run with the id `unreadable`. `_with_earlier_passes`
  fills it from the stored runs, so a test that ever passed and fails now is a
  `regression`. Any failing test holds the pointer, because a failed read
  (`OSError`) can hide the only pass. A missing `baseline.json` still accepts
  the run.
- "Accepted" is "no worse than the baseline", not "all green". With all green,
  one old failure would freeze the baseline and keep this bug. A new failing
  test therefore does not hold the baseline. It is recorded as already failing.
- `orchestrator.py`: `_with_earlier_passes` adds stored passes to the
  comparison baseline. No new file or format. Its result replaces `baseline`, so
  `diff_runs` and `_advance_baseline` both read it, never the raw
  `load_baseline` result. Else a test whose only pass is in a held run is
  reported once and then accepted.
  - A stored pass is a `PASSED` entry. `SKIPPED` and `QUARANTINED` entries give
    no pass. In the baseline they count as not failing, as in `diff.py`, so a
    later failure is a `regression` and holds the baseline.
  - A test the baseline lacks takes a pass from any stored run. So tests added
    while the baseline is held, and tests removed and restored, are gated.
  - A test the baseline records as failing, and that fails now, takes a pass
    only from a run after the baseline run (run ids sort by time:
    every caller takes them from `cli.now_run_id()`). The pass
    replaces the failed entry. So a test fixed later is gated when it breaks
    again, and deleting `baseline.json` still accepts a failure. A test that
    passes now stays `fixed`.
  - It reads stored runs only while such a test exists.
- `store.py`: `_read_json` also catches non-UTF-8 text. `load_run` returns None
  for a wrong-shape record. `load_baseline` warns when the pointer file exists
  but no run can be read from it. `save_run`
  sets the pointer only when the file does not exist, not when it cannot be
  read, so a partial run cannot replace it. Writes stay `write_json` (temp, then rename).
- No new setting or command. The `baseline.json` format is unchanged.

Known limits, written into the guide:

- A new or renamed test that has never passed does not gate.
- A flaky failure of a passing test holds the baseline while the gate is green.
- The first run, or the run after `baseline.json` is missing, becomes the
  baseline whatever it contains (`save_run`).
- While the baseline cannot be read, a failing test that never passed holds the
  pointer. Deleting `baseline.json` ends this.
- A stored run other than the baseline that cannot be read gives no pass. If it
  held a test's only pass, that test is not gated in that run, and a full run
  can then accept its failure.
- Two runs of one project at once are not supported. There is no lock, and
  `_io.write_json` uses one temp name, so a write can fail or publish a partial
  file. This is older behaviour; the baseline write adds one more such write.
  Not fixed here.

Accepting a failure as the new normal: delete `baseline.json` and run a full
regression. No command is added.

Existing installations: the first run after the upgrade diffs against the old
first-run baseline plus the passes in the stored runs (all later than it). A test
that passed once and fails now is a `regression` and holds the baseline, even if it has been
failing for a while. The guide says so.

## Done when

- O1 to O6 each have a passing test in
  `tests/test_regression_baseline_advance.py`.
- Skipped entries, new failing tests and pointer removal have tests.
- A test whose only pass is in a held run is a `regression` on the next two
  failing runs. A first run with no baseline is covered.
- A damaged pointer, a damaged run record and a failed read of it do not accept
  a break.
- The other regression tests still pass.

## Steps

1. Add `tests/test_regression_baseline_advance.py` and see it fail. Then:
   - `orchestrator.py`: import `set_baseline`, add `_advance_baseline`, call it
     after `_write_reports` with `partial=selected or bool(request.lanes)`.
   - `orchestrator.py`: add `_with_earlier_passes`, call it on the loaded
     baseline.
   - `store.py`: the logger, the warning in `load_baseline`, one docstring line,
     `UnicodeDecodeError` caught in `_read_json` (as `ValueError`), a new
     `try`/`except` in `load_run`, and `save_run` testing that the pointer file
     does not exist.
   - `docs/regression-suite.md`, under step 3 of "What a run does": the baseline
     rule, its limits and the upgrade note.
   - `CHANGELOG.md`, `## Unreleased` / `### Fixed`: one line.

   red: `pytest tests/test_regression_baseline_advance.py` on the old code.
   Check: the Tests section.
   Deps: none
   Traps: `diff_baseline` is filtered for partial runs; pass `baseline`, not it.
   Skills: none

## Post-merge

1. Nothing.

## Tests

`pytest tests/test_regression*.py tests/test_mcp_regression_tool.py`.
`ruff check` and `ruff format --check` on the changed Python files.

Tried on a copy of `dev`: the new file gave 19 failed, 10 passed on the old code
(the 10 that pass guard the new rule). With the fix, 168 passed in the
regression files, `test_mcp_regression_tool.py`, `test_mcp_server.py` and
`test_mcp_projects_shape.py`.

## Rollback

Revert the commit. `baseline.json` keeps the format old code reads; it then
stays at the run it last pointed to.

## Deviations

## Evidence

- 1 red: `pytest tests/test_regression_baseline_advance.py` on dev → 19 failed, 10 passed
- 1: `pytest` on every root test that names the regression code or its MCP tool → 1133 passed, 1 skipped
- 1: `ratchet_lint.py --base origin/dev` → no changed file regressed
- O1: `pytest tests/test_regression_baseline_advance.py` → 29 passed
- O2: `pytest tests/test_regression_baseline_advance.py` → 29 passed
- O3: `pytest tests/test_regression_baseline_advance.py` → 29 passed
- O4: `pytest tests/test_regression_baseline_advance.py` → 29 passed
- O5: `pytest tests/test_regression_baseline_advance.py` → 29 passed
- O6: `pytest tests/test_regression_baseline_advance.py` → 29 passed

## Review triage

- agy-plan r1: 4 findings
- agy-plan r1 F1 [blocker] plan does not say the advance check reads the augmented baseline => fixed (plan/2026-12-25-1912-regression-baseline-advance.md Design; tests/test_regression_baseline_advance.py::test_pass_seen_only_while_held_keeps_gating. The tried code was already right)
- agy-plan r1 F2 run id ordering assumes now_run_id-style ids => fixed (apps/backend/agents/regression/orchestrator.py comment and the plan Design; the CLI, trigger and HTTP route all take ids from cli.now_run_id, so ran_at is not compared)
- agy-plan r1 F3 store.py wording mismatches; a partial run overwrites an unreadable baseline.json => fixed (apps/backend/agents/regression/store.py save_run now tests that the pointer file does not exist; tests/test_regression_baseline_advance.py::test_partial_run_does_not_replace_a_damaged_pointer; docs/regression-suite.md; plan Step 1 and Design)
- agy-plan r1 F4 SKIPPED rule not stated in Design => fixed (plan/2026-12-25-1912-regression-baseline-advance.md Design; docs/regression-suite.md now names skipped and quarantined; no code change, it matches diff.py)
- agy-diff r1: 2 findings
- agy-diff r1 F1 the dropped-test case passes without the change => fixed (tests/test_regression_baseline_advance.py)
- agy-diff r1 F2 the failed-write case never proved that the write was tried => fixed (tests/test_regression_baseline_advance.py)
