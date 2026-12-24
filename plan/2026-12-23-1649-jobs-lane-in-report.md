---
status: approved
issue: 1649
tiers:
  1: "standard — report text from a decision already made, with regression tests; grants nothing and changes no gate"
  2: "light — one guide paragraph and one changelog line"
reviewers:
  - agy  # plan review
  - agy  # diff review
files:
  - plan/2026-12-23-1649-jobs-lane-in-report.md
  - apps/backend/agents/ci_native_lane.py
  - tests/test_ci_native_lane.py
  - guides/credentials.md
  - CHANGELOG.md
dependencies: []
---

# Plan: the triage report says what the Jobs lane was granted

Part of olafkfreund/TFactory#1649. The PR body says "Part of #1649" and must
not contain "Closes" or "Fixes" for it. Base branch: `dev`.

## Why

The first slice (PR #1824) records two things in `findings/ci_lane.json`: the CI
run (`ci_run`) and the Jobs lane decision (`jobs_lane`: `allowed`, `secrets`,
`reason`). The triage report renders only `ci_run`.

So when a policy lists `ci` but not `jobs`, the run shows `passed`, the Jobs
lane gets no credentials, and the report does not say so. Integration tests then
fail for a reason the report hides. The issue asks that a denied privileged run
is reported as such.

Reproduced: on `origin/dev` at 31f99c01 the report tests and the write-failure
test fail (6 failed, 7 passed with the `-k` filter under Tests).

## Proposed outcome

- **O1.** The `## CI-native lane` section says whether Jobs lane credentials are
  limited to the policy's refs, or withheld and why.

## Design

Decided by the manager on the owner's pre-approval of 2026-12-23.

One line at the end of the section, one of:

- `- Jobs lane credentials: limited to the policy's secret refs`
- `- Jobs lane credentials: withheld (<reason>)`

`<reason>` is the string already stored: a fixed text plus a status code, or
`lane error:` with the class name of the exception. No ref, no value and no
exception message is printed. A record without `jobs_lane` gets no line.

The decision is kept in process memory (`_JOBS_LANES`, same key as `_CI_RUNS`)
and read only from there. There is no file fallback: `ci_lane.json` is never
removed, so one left by an earlier run would state a restriction that is not in
force, and the candidate's `build:` steps can rewrite it. A report written by a
process that did not run the lane has no line. `_CI_RUNS` keeps its shape, which
`tests/test_verify_pipeline.py` relies on.

Unchanged: the lane flag (default off; the section stays empty with it off), the
gate, the allowlist, the verdict, `status.json` and the job-state row.

Rejected:

- Print the refs. A ref typed wrongly into the policy could be a value, and the
  report travels further than the policy file.
- Report each dropped test credential. It needs a new channel out of the
  credential resolvers.
- Put the refs into `_CI_RUNS`. It changes what the job-state row carries.

Risk: `limited` is an upper bound. The egress opt-in, or an overlapping verify
of the same spec, can still withhold a credential. The guide says so.

Known limit, accepted: an evaluation that stops before the lane (identity halt,
declared services) in the same process keeps the earlier run's line, next to
the earlier run's CI status, which `dev` already shows there.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 the report states the Jobs lane decision | `test_report_says_what_the_jobs_lane_got` (granted, denied, `jobs` with no secrets), `test_report_says_credentials_were_withheld_on_a_blocked_lane`, `test_record_write_failure_is_blocked` (the report shows the replacement) | pre-merge |
| O1 no line from a file or an earlier run | `test_report_takes_no_jobs_line_from_the_file`, `test_report_drops_the_jobs_line_of_an_earlier_run` (the line is there after the first run and gone after the second) | pre-merge |

## Steps

1. Add the tests at the end of `tests/test_ci_native_lane.py` (they reuse
   `POLICY`, `CI_ONLY`, `FakeGitHub`, `_go`, `_file`, `gate_calls`). In the
   `spec_dir` fixture, next to the `_CI_RUNS` reset (line 140), add
   `monkeypatch.setattr(lane, "_JOBS_LANES", {}, raising=False)`. In
   `test_record_write_failure_is_blocked`, also assert the report's
   `withheld (<reason>)` line. See them fail. Then in
   `apps/backend/agents/ci_native_lane.py`:
   - add `_JOBS_LANES` after `_CI_RUNS` (line 79);
   - `_finish`: after the write attempt (so a `_deny` replacement is kept),
     store `document["jobs_lane"]`;
   - `maybe_run_ci_native_lane`: pop it where `_CI_RUNS` is popped;
   - add `_jobs_lane_line(spec_dir)` (memory only) and append its line at the
     end of `report_section`. `read_ci_run` is not changed.

   Verify: the test command below.
   Deps: none
   Traps: run tests with a temporary `HOME`. Do not add a gate or change one.
   Skills: none
2. Documentation.
   - `guides/credentials.md`, "CI-native verify lane", after "at the top of the
     triage report": describe the line, that `limited` is an upper bound, that the
     `not allowed by policy` reason also covers a `jobs` lane with no secrets,
     and when the line is left out.
   - `CHANGELOG.md`, `## Unreleased` / `### Added`: one line, "Part of #1649".

   No API, OpenAPI or chart file changes.
   Verify: `pre-commit run --files guides/credentials.md CHANGELOG.md`
   Deps: 1
   Traps: none
   Skills: none

## Tests

```
pytest tests/test_ci_native_lane.py tests/test_sandbox_credentials.py \
  tests/test_verify_pipeline.py tests/test_verify_dispatch.py -q
ruff check apps/backend/agents/ci_native_lane.py tests/test_ci_native_lane.py
ruff format --check apps/backend/agents/ci_native_lane.py tests/test_ci_native_lane.py
```

All pass. The trial run gave 300 passed. On old code:
`pytest tests/test_ci_native_lane.py -k 'test_report_ or record_write_failure'`.

## Rollback

Revert the commit. No data or state is migrated.

## Deviations

## Evidence

- 1 red: `pytest tests/test_ci_native_lane.py` with the code of origin/dev → 8 failed, 107 passed
- 1: `pytest tests/test_ci_native_lane.py tests/test_sandbox_credentials.py tests/test_verify_pipeline.py tests/test_verify_dispatch.py` → 300 passed
- 2: guides/credentials.md
- 2: CHANGELOG.md
- O1: `pytest tests/test_ci_native_lane.py` → 115 passed

## Review triage

- agy-plan r1: 3 findings
- agy-plan r1 F1 low plan/2026-12-23-1649-jobs-lane-in-report.md:89 (tests/test_ci_native_lane.py:122-140): Step 1 refers to `spec_dir` as "the autouse fixture", but `spec_dir` is a regul => fixed (c52d9f7c70)
- agy-plan r1 F2 low plan/2026-12-23-1649-jobs-lane-in-report.md:45 (apps/backend/agents/ci_native_lane.py:555-559): Design says `<reason>` is "a fixed text plus a status code", omitting  => fixed (c52d9f7c70)
- agy-plan r1 F3 low plan/2026-12-23-1649-jobs-lane-in-report.md:80 (tests/test_ci_native_lane.py:568-570): `test_report_drops_the_jobs_line_of_an_earlier_run` should assert the Jobs lane => fixed (c52d9f7c70)
- agy-diff r1: 1 finding
- agy-diff r1 F1 low [tests/test_ci_native_lane.py:1041-1046]: `test_report_takes_no_jobs_line_from_the_file` passes without the production change. Because the `spec_dir` fixture sets `mo => fixed (3a6e05db93)
