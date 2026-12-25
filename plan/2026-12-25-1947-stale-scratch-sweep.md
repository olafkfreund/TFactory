---
status: draft
issue: 1947
spec: spec/2026-12-25-1947-stale-scratch-sweep.md
tiers:
  1: "heavy - concurrency: deletes folders on a volume that other running pods share"
  2: "light - changelog and one guide paragraph"
reviewers:
  - agy (plan)  # independent check of the age rule before anything is deleted
  - agy (diff)  # a provider other than the implementer
files:
  - intent/2026-12-25-1947-stale-scratch-sweep.md
  - spec/2026-12-25-1947-stale-scratch-sweep.md
  - plan/2026-12-25-1947-stale-scratch-sweep.md
  - apps/backend/agents/nix_env.py
  - apps/web-server/server/main.py
  - tests/test_nixrun_sweep.py
  - CHANGELOG.md
  - docs/nix-reproducible-testing.md
dependencies: []
---

# Plan: sweep stale `_nixrun-*` scratch copies (#1947)

A killed pytest lane run skips the `finally` that removes its copy of the
project, and nothing else removes it. The web server will, at start and daily.

Rules, Decided by the manager on the owner's pre-approval of 2026-12-23:

- Remove only a full match of `_nixrun-[0-9a-f]{12}` that is a real directory
  (not a symlink) with `st_ctime` more than 48 hours old. Doubt means keep.
- Use ctime, never mtime: `copytree` copies the checkout's mtime onto the scratch.
- Sweep from the web server at start and every 24 hours (volume root, data root,
  every spec folder under both), and beside the current checkout on the way into
  a lane run. No new setting, no lock or heartbeat file.
- Skip symlinked project and spec folders.
- Warn when a removal leaves the folder behind.
- Lane Jobs are not changed: they work on a packed copy and never mount the
  volume (#1391).
- An `OSError` never fails the run.
- The web pod, verify Jobs and the regression CronJob all create scratches on the
  shared volume, so no sweeper may assume a scratch is its own.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 an old scratch is removed by the next run | `test_lane_run_sweeps_only_old_scratch_folders` | pre-merge |
| O2 other names, files, links and link targets stay | same test | pre-merge |
| O3 a new scratch with an old mtime, and one 47 h old, stay | `test_a_new_scratch_with_an_old_mtime_is_kept`, `test_a_scratch_younger_than_the_limit_is_kept` | pre-merge |
| O4 finished specs and the volume root are cleaned with no lane run; linked folders are skipped | `test_leftovers_are_swept_without_a_new_lane_run` | pre-merge |
| O5 the web server sweeps both roots at start and daily | `test_web_server_sweeps_at_start_and_daily` | pre-merge |
| O6 a missing folder or failed removal does not raise, and is logged | `test_a_missing_folder_and_a_failed_removal_do_not_raise` | pre-merge |
| O7 the lifespan schedules the sweep (source check) | `test_the_lifespan_schedules_the_sweep` | pre-merge |

All tests are in `tests/test_nixrun_sweep.py`.

## Steps

1. Code and test → verify by `pytest tests/test_nixrun_sweep.py tests/test_nix_env.py`
   - `apps/backend/agents/nix_env.py`: above `run_pytest_lane_via_nix` add
     `_SCRATCH_MAX_AGE_S = 48 * 3600`, `_SCRATCH_NAME` and
     `_sweep_stale_scratches(parent: Path)`: `os.scandir`, `fullmatch`,
     `is_dir(follow_symlinks=False)`, `stat(follow_symlinks=False).st_ctime`,
     `shutil.rmtree(..., ignore_errors=True)`, log each path, warn if it remains.
     Add `sweep_leftover_scratches(*roots)`: each root and its
     `workspaces/*/specs/*`, skipping symlinked levels.
   - Before `scratch = src.parent / ...` call `_sweep_stale_scratches(src.parent)`.
   - `apps/web-server/server/main.py`: `_sweep_scratches_daily()`, appended to
     `app.state.instance_tasks` in the lifespan (cancelled on shutdown).
   - Add `tests/test_nixrun_sweep.py`. ctime cannot be set back, so the tests
     move `time.time` forward.
2. Docs → verify by reading the diff
   - `CHANGELOG.md`, `## Unreleased` / `### Fixed`: one line.
   - `docs/nix-reproducible-testing.md`, end of section 4: one paragraph, with
     the limit on root-owned files.

## Tests

In a trial copy with the fix: the new file with the 44 other test files that use
the nix lane, the web server entry module or the regression runner → 892 passed,
27 skipped. The new file on the old code: 7 failed. Each of these mutations fails
it: a 30 minute age limit, `st_mtime`, no lifespan start call, no data root, a
prefix match of the name, and no skip of a linked project, `specs` or spec
folder. `ruff check` and `ruff format --check` pass on the changed Python files.

## Rollback

Revert the commit. Removed folders were throwaway copies and are not restored.

## Deviations

## Evidence

## Review triage
