---
status: approved
issue: 2095
tiers:
  1: "standard, one list of files cleared at three known points, with regression tests"
files:
  - plan/2027-01-02-2095-stale-findings.md
  - apps/backend/agents/evaluation_files.py
  - apps/backend/agents/evaluator.py
  - apps/backend/agents/handback/rerun.py
  - apps/backend/agents/verify_workspace.py
  - apps/backend/agents/nix_env.py
  - apps/backend/agents/deploy_lane.py
  - apps/backend/agents/deploy_policy.py
  - tests/test_evaluation_files.py
  - tests/test_verify_workspace.py
  - tests/test_lane_not_packed.py
  - tests/test_committed_env.py
  - tests/test_deploy_lane.py
  - tests/test_handback_rerun.py
  - CHANGELOG.md
dependencies: []
reviewers:
  - codex   # diff review, default of agent-team mode
---

# An evaluation uses only the findings it made itself

## Why
The triage and the report read files under `findings/`. Some are written only when there is something to say, or only when
a stage gets that far. A later evaluation of the same task then reads the file of an earlier one. The clearest case: a
conflict between acceptance criteria that is solved still sends the run to a person.

## Proposed outcome
- **O1.** A new evaluation or a rerun starts without the files that an earlier evaluation made.
- **O2.** The same holds for a verify Job: what its evaluation removed does not come back with its result.
- **O3.** Browser tests without a report of their own are not graded with the report of an earlier run.
- **O4.** Files that are needed across evaluations stay.

## Design
One new module, `evaluation_files.py`, has the list and two functions.

The list: `criterion_conflict.json`, `dependency_review.json`, `val3_outcome.json`, `verification.json`,
`browser_evidence.json`, `browser_not_run.txt`, `deploy_verification.json`, `ci_lane.json`, and the folders `runs/` and
`_run_artifacts/`.

- `clear` removes them. It runs when a rerun starts and when the evaluator starts. Every writer of these files runs after
  that point, also in a second round of test generation inside the same evaluation.
- `drop_missing` runs when a Job's files are copied back. It removes each file of the list that the Job's result does not
  have, after the copy and before `status.json`, so a reader never sees a final status with an old file. It also covers
  `verdicts.json`, which the evaluator already removes at its start (#1866) but which came back in the same way.

With that, the deploy result (#2094) needs no record to survive the copy. Its own reset goes away. The record with the
reason stays for a lane that failed.

The browser run also reads its report from a folder in the checkout, which an earlier run may have left. Every run now
gets a folder with a new name, as the run with a committed environment already does.

What stays, and why:

- `verdicts.json` at the start of a rerun: a run that stops before the evaluator keeps the last verdicts (#1852).
- `test_change_guard.json`: written by a correction before its rerun, and read again by the next correction. What it
  lists is still part of the tested commit.
- `evidence/`: nothing in the verify run writes it today, and it has its own retention.
- `screenshots/` and `videos/`: not in the issue. The task page shows them; clearing them is a choice of its own.
- `baseline_coverage.xml`: nothing writes it.
- `triage_report.*`, `ac_fidelity.*`: a rerun already sets them aside (#1852).

Rejected: clearing all of `findings/` (it holds the history, the baselines and the previous run).

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 clean start | tests on the rerun and on an evaluator that stops early | pre-merge |
| O2 Job result | a test that restores a Job's result over old files | pre-merge |
| O3 browser report | a test with an old report in the checkout | pre-merge |
| O4 files that stay | a test on the kept files | pre-merge |

## Steps
1. Tests (red), then the change. Check: the test files above, then the suite.
   Deps: none

## Tests
The tests above and the whole suite.

## Rollback
Revert the commit.

## Deviations
- `tests/test_committed_env.py` was not in the file list. It compares each job with the one before Factory#4091; the new
  folder name is mapped back to the old one there, and the value it compares with is unchanged.
- After the review the list also has `lane_runs.json` and `mutants/`, a linked `findings` folder is refused, and a browser run
  removes the folders that earlier runs left in the checkout. A correction's new commit drops the deploy result only.

## Evidence

- 1 red: four test files (`test_evaluation_files.py`, `test_handback_rerun.py`, `test_verify_workspace.py`,
  `test_lane_not_packed.py`) → 8 failed, 238 passed
- 1: the same four files → 246 passed
- 1 whole suite without `tests/docker`: 10430 passed, 1 failed, 93 skipped, 7 xfailed, 1 xpassed. The failure is
  `test_docker_image_runs_echo`: a busybox container did not start within 180 s on the busy host. Alone it failed once
  in the same way and then passed.
- 1, after the review and on the final #2094: whole suite green, the docker smoke test too
- O1: tests/test_evaluation_files.py, tests/test_handback_rerun.py
- O2: tests/test_verify_workspace.py
- O3: tests/test_lane_not_packed.py
- O4: tests/test_evaluation_files.py, tests/test_handback_rerun.py

## Review triage

- codex-diff r1: 5 findings
- codex-diff r1 F1 [blocker] files were removed through a linked `findings` folder => fixed (apps/backend/agents/evaluation_files.py)
- codex-diff r1 F2 a refused correction lost the evidence of the last verdicts => fixed (apps/backend/agents/handback/rerun.py)
- codex-diff r1 F3 browser reports of earlier runs were uploaded too => fixed (apps/backend/agents/nix_env.py)
- codex-diff r1 F4 old mutant files count as proof that a lane ran => fixed (apps/backend/agents/evaluation_files.py)
- codex-diff r1 F5 old failure output stays after a good run => fixed (apps/backend/agents/evaluation_files.py)
