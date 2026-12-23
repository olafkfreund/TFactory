---
status: approved
issue: 1852
tiers:
  1: "standard — new copy and move step in the rerun path, with a regression test"
  2: "standard — two read routes, with a test"
  3: "light — one changelog line"
reviewers:
  - agy  # plan review
  - agy  # diff review
files:
  - plan/2026-12-23-1852-failed-rerun-keeps-verdict.md
  - apps/backend/agents/handback/rerun.py
  - apps/web-server/server/routes/tfactory_tasks.py
  - tests/test_handback_rerun.py
  - tests/test_tfactory_routes_tasks.py
  - CHANGELOG.md
dependencies: []
---

# Plan: a failed rerun keeps the earlier verdict (#1852)

## Why

A rerun writes into the same `findings/` folder as the run before it. The
Evaluator deletes `findings/verdicts.json` when it fails
(`agents/evaluator.py`, `_judge_once` and `_finish_without_completed`), or
writes a new empty one. If the rerun then fails, the earlier verdict is gone.

The reports have the opposite problem. Nothing deletes `triage_report.md` and
`.json`, so after a failed rerun they are still served as the current report.

## Proposed outcome

- **O1.** After a failed rerun, the last verdict and its report can still be
  read.
- **O2.** They are labelled as the earlier run.
- **O3.** The earlier run's reports are never shown as the new run's, and no
  current reader looks at the kept copy. O3 covers reports only:
  `verdicts.json` after an early failure is listed under "Not covered".

## Design

Decided by the manager under the owner's delegation of 2026-12-23: the earlier
verdict is kept apart and labelled, never put back as current. It is copied
whenever `findings/verdicts.json` holds a non-empty list, whatever the status,
and the status is recorded. The surviving `triage_report.md` is handled.

`rerun_pipeline` is the one place all reruns pass (web route, handback,
`task_rerun` tool). While it holds both locks, before it changes the status, it
calls `_keep_previous_run(spec_dir, status)`:

- `verdicts` is a non-empty list, it has the same bytes as the kept copy, and
  `findings/` holds no report: do nothing. That run stopped before the
  Evaluator and produced nothing new, so the kept report and label stay.
- `verdicts` is a non-empty list otherwise: build a copy of `verdicts.json` in
  `findings/previous_run.tmp/`, then swap it in as `findings/previous_run/`.
  Set `status.previous_run = {status, rerun_count, finished_at}`.
  `finished_at` is the earlier `updated_at`.
- Then the run's reports are moved out of `findings/`: `triage_report.md`,
  `triage_report.json`, `pr_comment_body.md`, `ac_fidelity.json`,
  `ac_fidelity.md`. With a copied verdict they go into `previous_run/`, so a
  report is paired only with the verdicts of its own run.
- With no verdicts (missing, empty, unreadable), the older copy stays, and the
  reports are renamed to `<name>.superseded` in `findings/`. Nothing reads that
  name.

Only the latest kept copy and the latest superseded reports are retained. A
newer verdict replaces the older copy with its report, also when that newer run
has no report (for example `triager_failed`).

A copy that fails raises before `status.json` is changed. The current
`verdicts.json` and the older kept copy are still there then.

`findings/verdicts.json` itself stays in place, as today. See "Not covered".

Rejected:

- Put the old verdict back into `findings/verdicts.json` when the rerun fails.
  Badges and handback would read it as the new result.
- Stop the Evaluator deleting the file. Same stale-verdict risk.
- Delete the old reports. A rerun would destroy the only report of a run with
  no verdicts.
- Keep every run in a numbered folder. Nobody asked for a history.

Not covered:

- A rerun that fails before the Evaluator (Planner, generation, execution)
  still leaves the old `verdicts.json` as the current one, as today. Moving it
  is not safe yet: the handback route reads a missing `verdicts.json` as
  "passed" (`routes/handback.py:377-391`, `handback/loop.py:108`). That
  already happens today after an Evaluator failure. It needs its own issue.
- No portal UI link to the earlier run. Generated tests and evidence are not
  copied.
- An old verify Job that still runs can still overwrite files (#1853).

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 the earlier verdict survives a failed rerun | `test_earlier_verdict_survives_a_failed_rerun` (`triaged`, `triager_failed`), `test_rerun_after_an_early_failure_keeps_the_report` | pre-merge |
| O2 it is labelled as the earlier run | same test checks `status.previous_run`; `test_previous_run_routes_serve_the_kept_copy` | pre-merge |
| O3 old reports are not shown as current | same test: `findings/triage_report.md` is gone after each rerun | pre-merge |

## Steps

1. `apps/backend/agents/handback/rerun.py`.
   - Add `import shutil` (imports, lines 19-25).
   - Add `_RUN_REPORTS` and `_keep_previous_run` just before
     `def rerun_pipeline` (line 267).
   - Call it right after `status` is read (line 299), inside `worker_ref_lock`
     (line 298) and before the `test_plan.stopped.json` move, so that a failed
     copy leaves nothing half done.
   - Add two tests to the end of `tests/test_handback_rerun.py`. The first
     uses the real `evaluator._finish_without_completed`, then reruns the
     failed run with an empty result; it checks all five reports and
     `finished_at`. The second reruns twice after an early failure, fails the
     copy once, then checks that a newer verdict replaces the kept copy.
   - Verify: `pytest tests/test_handback_rerun.py`.
   - Deps: none. Traps: `write_status_patch` takes `worker_ref_lock` itself, so
     only change the `status` dict in the helper. Skills: none.
2. `apps/web-server/server/routes/tfactory_tasks.py`, after
   `_get_triage_report_md_route` (ends line 579).
   - Add `GET /{spec_id}/previous-run/verdicts.json` and
     `GET /{spec_id}/previous-run/triage-report.md`, each with
     `_authorize_spec_request(..., "viewer", ...)` and `_serve_artefact_file`.
   - Test in `tests/test_tfactory_routes_tasks.py`, after
     `test_get_verdicts_404_when_missing`: 404, then 200, and the `viewer` role.
   - Verify: `pytest tests/test_tfactory_routes_tasks.py
     tests/test_project_authz_route_table.py`.
   - Deps: 1. Traps: keep the viewer check on both routes. `ruff check` already
     reports I001 on this file's imports; leave it. Skills: none.
3. `CHANGELOG.md`, `## Unreleased` / `### Fixed`: one line for #1852.
   - Verify: read the diff. Deps: 1, 2. Skills: none.

### Merging with #1853

#1853 also changes the rerun entry. Its work is expected before any write:
`rerun.py` between the `planner_running` check (line 294) and
`with worker_ref_lock` (line 298), and the web rerun route
`_rerun_route` (`tfactory_tasks.py:1295` onward). This plan touches
`rerun.py` lines 19-25, the insert before line 267 and line 305, and
`tfactory_tasks.py` after line 579. The hunks do not overlap. Whichever merges
second rebases. The call here must stay after any #1853 refusal, so a refused
rerun moves nothing.

## Tests

With a temporary `HOME`:

`pytest tests/test_handback_rerun.py tests/test_tfactory_routes_tasks.py
tests/test_project_authz_route_table.py tests/test_badges_route.py
tests/test_handback_loop.py tests/test_handback_webhook.py
tests/test_handback_283.py tests/test_bare_task_id.py`

On a trial copy these gave 260 passed. On the old code the new tests failed
(4 failed, 123 passed in the two changed files).

## Rollback

Revert the commit. Leftover `findings/previous_run/` folders and
`*.superseded` files are not read.

## Deviations

## Evidence

- 1 red: `pytest tests/test_handback_rerun.py` on the old rerun.py → 3 failed (earlier verdict lost, twice; report lost after an early failure)
- 1: `pytest tests/test_handback_rerun.py tests/test_handback_loop.py tests/test_handback_webhook.py tests/test_handback_283.py` → 115 passed
- 2 red: `pytest tests/test_tfactory_routes_tasks.py` on the old routes → 1 failed (no such route)
- 2: `pytest tests/test_tfactory_routes_tasks.py tests/test_project_authz_route_table.py tests/test_badges_route.py tests/test_bare_task_id.py` → 145 passed
- 3: CHANGELOG.md
- O1: `pytest -k "earlier_verdict_survives or early_failure_keeps"` → passed
- O2: `pytest -k "earlier_verdict_survives or previous_run_routes"` → passed
- O3: `pytest -k earlier_verdict_survives` → passed

## Review triage

- agy-plan r1: 1 finding
- agy-plan r1 F1 a failed copy comes after the stopped plan was moved aside => fixed (f725e242)
- agy-diff r1: 1 finding
- agy-diff r1 F1 the route test would miss a guard dropped on one of the two routes => fixed (tests/test_tfactory_routes_tasks.py)
