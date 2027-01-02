---
status: approved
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
- The swept folder itself, and for the spec walk each level up to the root
  (`workspaces`, project, `specs`, spec), must not be a link, nor may the folder
  beside a lane run. Links above the root are followed: that is the operator's
  configured path.
- Before removing a chosen folder, give the owner rwx on it and the folders in
  it (`copytree` keeps read-only modes). Never chmod through a link, or outside
  a folder already chosen for removal.
- Warn when a removal leaves the folder behind (`os.path.lexists`).
- The daily task deletes in a thread (`asyncio.to_thread`), logs any `Exception`
  and goes on; only cancellation ends it.
- Lane Jobs are not changed: they work on a packed copy and never mount the
  volume (#1391).
- An `OSError` never fails the run.
- The web pod and the regression CronJob both create scratches on the shared
  volume, so no sweeper may assume a scratch is its own. Verify Jobs work in an
  `emptyDir` (`workspace_uri`).

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 an old scratch is removed by the next run | `test_lane_run_sweeps_only_old_scratch_folders` | pre-merge |
| O2 other names, files, links and link targets stay | same test | pre-merge |
| O3 a new scratch with an old mtime, and one 47 h old, stay | `test_a_new_scratch_with_an_old_mtime_is_kept`, `test_a_scratch_younger_than_the_limit_is_kept` | pre-merge |
| O4 finished specs and the volume root are cleaned with no lane run; a link at any level is not followed | `test_leftovers_are_swept_without_a_new_lane_run`, `test_a_linked_root_or_workspaces_folder_is_not_followed` | pre-merge |
| O5 the web server sweeps both roots at start and daily, off the event loop, and goes on after an error | `test_web_server_sweeps_at_start_and_daily` | pre-merge |
| O6 a missing folder or failed removal does not raise, and is logged | `test_a_missing_folder_and_a_failed_removal_do_not_raise` | pre-merge |
| O7 the lifespan schedules the sweep (source check) | `test_the_lifespan_schedules_the_sweep` | pre-merge |
| O8 read-only folders do not keep a stale scratch; modes behind a link are unchanged | `test_read_only_folders_in_a_scratch_do_not_keep_it` | pre-merge |

All tests are in `tests/test_nixrun_sweep.py`.

## Steps

1. Code and test → verify by `pytest tests/test_nixrun_sweep.py tests/test_nix_env.py`
   - `apps/backend/agents/nix_env.py`: above `run_pytest_lane_via_nix` add
     `_SCRATCH_MAX_AGE_S = 48 * 3600`, `_SCRATCH_NAME` and
     `_sweep_stale_scratches(parent: Path)`: `os.scandir`, `fullmatch`,
     `is_dir(follow_symlinks=False)`, `stat(follow_symlinks=False).st_ctime`,
     `_make_folders_removable` (`lstat`, directories only, `os.walk` without
     following links), `shutil.rmtree(..., ignore_errors=True)`, log each path,
     warn if `os.path.lexists`. Return at once when *parent* is a symlink.
     Add `sweep_leftover_scratches(*roots)`: each root and its
     `workspaces/*/specs/*`, skipping a spec when it, `specs`, the project,
     `workspaces` or the root is a symlink.
   - Before `scratch = src.parent / ...` call `_sweep_stale_scratches(src.parent)`.
   - `apps/web-server/server/main.py`: `_sweep_scratches_daily()`, appended to
     `app.state.instance_tasks` in the lifespan (cancelled on shutdown): a loop of
     `await asyncio.to_thread(...)` inside `try/except Exception`, then sleep.
   - Add `tests/test_nixrun_sweep.py`. ctime cannot be set back, so the tests
     move `time.time` forward.
2. Docs → verify by reading the diff
   - `CHANGELOG.md`: one line at the end of the first `### Fixed` list, so it
     applies with or without #1942, which merges first.
   - `docs/nix-reproducible-testing.md`, end of section 4: one paragraph, with
     the limit on root-owned files.

## Tests

In a trial copy with the fix: the new file (9 tests) with the 44 other test files
that use the nix lane, the web server entry module or the regression runner →
894 passed, 27 skipped. The new file on the old code: 9 failed. Each of these
mutations fails it: no linked-folder return, not checking the `workspaces`
level, not checking the root level, no chmod step, chmod through `os.stat`, a
narrower `except` in the daily loop, and sweeping on the event loop. `ruff check` and `ruff format
--check` pass on the changed Python files. The patch applies on `origin/dev`,
with and without #1942.

## Rollback

Revert the commit. Removed folders were throwaway copies and are not restored.

## Deviations

## Evidence

- 1 red: `pytest tests/test_nixrun_sweep.py` with dev's code → 9 failed
- 1: `pytest tests/test_nixrun_sweep.py tests/test_nix_env.py` → 108 passed
- 1: `pytest` over the related tests → 1060 passed, 27 skipped
- 2: f96f500d
- O1: `pytest tests/test_nixrun_sweep.py` → 9 passed
- O2: `pytest tests/test_nixrun_sweep.py` → 9 passed
- O3: `pytest tests/test_nixrun_sweep.py` → 9 passed
- O4: `pytest tests/test_nixrun_sweep.py` → 9 passed
- O5: `pytest tests/test_nixrun_sweep.py` → 9 passed
- O6: `pytest tests/test_nixrun_sweep.py` → 9 passed
- O7: `pytest tests/test_nixrun_sweep.py` → 9 passed
- O8: `pytest tests/test_nixrun_sweep.py` → 9 passed

## Review triage

- agy-plan r1: 5 findings
- agy-plan r1 F1 linked <root>/workspaces could be followed => fixed (apps/backend/agents/nix_env.py skips a linked swept folder and, in the daily walk, a linked spec, specs, project, workspaces or root; test_a_linked_root_or_workspaces_folder_is_not_followed in tests/test_nixrun_sweep.py failed on the earlier fix and now also fails if the root level is not checked; links above the root are followed, as the plan and spec now say)
- agy-plan r1 F2 a read-only subfolder keeps a stale scratch for ever => fixed (apps/backend/agents/nix_env.py _make_folders_removable; test_read_only_folders_in_a_scratch_do_not_keep_it failed on the earlier fix. An lstat walk before rmtree replaces the suggested onexc handler, because the folder needing the write bit is usually the parent of the failing path; it chmods only real directories inside the chosen folder)
- agy-plan r1 F3 daily task needs to_thread, deduplicated roots and a per-tick catch => fixed (apps/web-server/server/main.py already had to_thread and the catch; plan/2026-12-25-1947-stale-scratch-sweep.md and the spec now say so, and test_web_server_sweeps_at_start_and_daily checks both. Deduplication not added: the default roots differ and a second pass over one root is harmless)
- agy-plan r1 F4 spec says retried every 48 hours, sweep is every 24 => fixed (spec/2026-12-25-1947-stale-scratch-sweep.md Risks: retried by each daily sweep, but not before 48 hours after a partial removal, which gives the folder a new ctime)
- agy-plan r1 F5 verify Jobs do not use the shared volume; spec title stale => fixed (intent/2026-12-25-1947-stale-scratch-sweep.md Affected, the plan rule and the spec title; checked in apps/backend/agents/verify_dispatch.py, which passes workspace_uri, and charts/tfactory/templates/regression-cronjob.yaml, which mounts the workspaces volume)
- agy-diff r1: 2 findings
- agy-diff r1 F1 a linked root is still listed, and an unreadable root stops the next one => fixed (tests/test_nixrun_sweep.py::test_an_unreadable_root_does_not_stop_the_next_one)
- agy-diff r1 F2 a missing backend folder ends the daily task and breaks the shutdown => fixed (apps/web-server/server/main.py)
