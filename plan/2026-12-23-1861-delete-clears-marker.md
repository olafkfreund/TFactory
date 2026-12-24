---
status: approved
issue: 1861
spec: spec/2026-12-23-1861-delete-clears-marker.md
tiers:
  1: "heavy — concurrency and data loss: removes a task and its saved attempt, and ends a marker"
  2: "light — one changelog entry"
reviewers:
  - agy (plan)  # step 1 is heavy
  - agy (diff)  # another provider than the implementer
files:
  - plan/2026-12-23-1861-delete-clears-marker.md
  - apps/web-server/server/routes/tasks.py  # the route; its docstring is the API description
  - apps/backend/agents/tools_pkg/tools/task_control.py
  - tests/test_bare_task_id.py
  - apps/web-server/tests/test_delete_task_route.py
  - CHANGELOG.md
dependencies: []
---

# Plan: deleting a task ends an interrupted ingest (#1861)

An ingest killed while replacing a task leaves the #1843 marker
(`.locks/<spec>.ingest.json`, `done: false`) and no task folder. The project
then still holds the id (#1844), and `DELETE project:spec` answers 404.

Branch `fix/1861-delete-clears-ingest-marker`, line numbers from `33f28ef9`.

Decided by the manager on the owner's pre-approval of 2026-12-23:

- Only an id that names the project clears a marker. Test the caller's
  `task_id` for `:`, never `authorized_task_ref`, which the access check
  rewrites from a bare id.
- Only under the task lock. A live ingest holds it, so the delete gets 409.
- A saved older attempt is restored first, then removed with the task. The
  marker stays `done: false` until it is back. The worktree's git registration
  follows the folder back.
- With a folder present, even a partial one, delete behaves as #1843 decided:
  it removes the saved attempt too, also for a bare id. No code change.
- No worktree is checked out for a delete. No new route, setting or file.
- An unreadable marker with an absent folder is refused with a 500 (was 404),
  nothing changed.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 A qualified delete ends an interrupted ingest and frees the id | `tests/test_bare_task_id.py` (killed replacement, killed first ingest) and `apps/web-server/tests/test_delete_task_route.py` | pre-merge |
| O2 While an ingest runs the delete is refused and nothing changes | `test_deleting_is_refused_while_the_ingest_is_alive` | pre-merge |
| O3 A bare id never clears a marker | `test_a_bare_delete_never_clears_the_marker` (a guard: it passes on the old code too) | pre-merge |
| O4 The marker is not removed while the saved attempt needs it | `test_a_delete_that_dies_keeps_the_old_attempt`, `test_a_delete_keeps_the_worktree_of_the_old_attempt` | pre-merge |

## Steps

1. Tests first, then the change → verify by
   `pytest tests/test_bare_task_id.py apps/web-server/tests/test_delete_task_route.py`.
   - `tests/test_bare_task_id.py`: add `import shutil` and, at the end, six
     tests using the file's `root`, `replaced` and `client` fixtures:
     `test_deleting_the_named_task_frees_the_id` (204; no `specs/`,
     `.replaced/` or marker entry left for `proj`; `other` unchanged; a bare
     delete then answers 204), `test_deleting_clears_the_marker_of_a_first_ingest`
     (`task_lock.start` with no folder; 204, then 404),
     `test_deleting_is_refused_while_the_ingest_is_alive` (under
     `task_lock.task_lock`; 409, nothing changed),
     `test_a_bare_delete_never_clears_the_marker` (`proj` the only holder; 404
     over HTTP and by direct call), `test_a_delete_that_dies_keeps_the_old_attempt`
     (`shutil.rmtree` raises; the folder is back, marker `done` is false),
     `test_a_delete_keeps_the_worktree_of_the_old_attempt` (real git worktree
     with staged work, helpers from `tests/test_task_lock.py`; kill after
     `_move_attempt`, `rmtree` raises, `git worktree prune`: the work is still
     staged; then delete and re-ingest succeed).
   - `apps/web-server/tests/test_delete_task_route.py:135`: the case that
     expects 404 for a task moved aside is the behaviour this issue changes.
     Rename it `..._removes_it_and_the_marker`: the delete succeeds; folder,
     aside and marker are gone.
   - `apps/backend/agents/tools_pkg/tools/task_control.py`, before
     `_announces_failure` (1074): `restore_interrupted(spec_dir)`, which is
     `task_lock.undo(spec_dir, partial(_before_restore, spec_dir))`, called
     under the task lock; when it returns True and
     `_keep_registration(spec_dir)` or
     `task_lock.release_worktree(spec_dir / ".worktree")` fails, raise
     `task_lock.unlockable`, as `_recover` does.
   - `apps/web-server/server/routes/tasks.py`, `_delete_task_dir` (1603): import
     `restore_interrupted` inside the function; inside the lock call it when
     `spec_dir` does not exist; keep `release_worktree`; `rmtree` only if the
     folder exists; keep `finish`.
   - Same file, `delete_task` (1705): the condition becomes
     `ws_spec_dir.exists() or (":" in task_id and task_lock.holds(ws_spec_dir))`.
     Add to the docstring (1634): only `project_id:spec_id` ends a killed
     ingest that left no folder; 409 while one is running.
   Deps: none
   Traps: the `nothing_runs` fixture stubs `subprocess.run` with `None`; do not
   use it in a test that restores. Run tests with a temporary `HOME`.
   Skills: none
2. `CHANGELOG.md`, `## Unreleased` → `### Fixed`, first entry: deleting
   `project:spec` after a killed ingest ends the task and frees the id; a bare
   id never does; a running ingest is refused (409) (#1861) → verify by reading
   the diff.
   Deps: 1
   Traps: none
   Skills: none

## Tests

`pytest tests/test_bare_task_id.py tests/test_task_lock.py
tests/test_spec_ingest_workspace.py tests/test_handover_worktree.py
tests/test_stop_during_ingest.py tests/test_tfactory_routes_tasks.py
tests/test_mcp_stdio_spec_tasks.py apps/web-server/tests -n 4` → all pass.
`test_scheduler_failure_has_reason` and `test_gherkin_creates_workspace` fail
only in a copy without the repository's `.git`.

`ruff check` and `ruff format --check` on the changed Python files → clean.

## Rollback

Revert the commit. No data or format changes.

## Deviations

None yet.

## Evidence

- 1 red: `pytest tests/test_bare_task_id.py apps/web-server/tests/test_delete_task_route.py` on the old code → 6 failed, 35 passed
- 1: `pytest tests/test_bare_task_id.py apps/web-server/tests/test_delete_task_route.py` → 41 passed
- 1: `pytest` on the lock, ingest and task route tests → 302 passed
- 2: CHANGELOG.md
- O1: `pytest tests/test_bare_task_id.py apps/web-server/tests/test_delete_task_route.py` → 41 passed
- O2: `pytest tests/test_bare_task_id.py -k while_the_ingest_is_alive` → passed
- O3: `pytest tests/test_bare_task_id.py -k bare_delete_never` → passed
- O4: `pytest tests/test_bare_task_id.py -k "dies_keeps or keeps_the_worktree"` → passed

## Review triage

- agy-plan r1: 2 findings
- agy-plan r1 F1 the restore ignores a worktree lock that cannot be released => fixed (9c3bef0cab)
- agy-plan r1 F2 the O3 test is a guard and does not fail on the old code => fixed (9c3bef0cab)
- agy-diff r1: 1 finding
- agy-diff r1 F1 a tampered marker whose done value is text is read as finished => rejected: older behaviour of task_lock; TFactory writes the marker itself, in one atomic step
