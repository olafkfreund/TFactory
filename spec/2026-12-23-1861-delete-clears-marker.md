---
status: approved
issue: 1861
intent: intent/2026-12-23-1861-delete-clears-marker.md
---

# Spec: deleting a task ends an interrupted ingest

## Design

In `apps/web-server/server/routes/tasks.py`:

- `delete_task` also calls `_delete_task_dir` when the workspace folder is
  absent, the caller's own `task_id` holds `:`, and `task_lock.holds` is true,
  which for an absent folder means an unfinished marker. It tests the caller's
  id, not `authorized_task_ref`: the access check rewrites a bare id to
  `project:spec`.
- `_delete_task_dir`, inside the task lock, first restores when the folder is
  absent, then runs the removal it already has (`rmtree` only if there is a
  folder), then `task_lock.finish`.

In `apps/backend/agents/tools_pkg/tools/task_control.py`: a public
`restore_interrupted(spec_dir)` that is `task_lock.undo` with the same
`_before_restore` that recovery uses. It moves the saved attempt and its
identity record back, or drops the record a first ingest wrote. As in
recovery, it then points the worktree's git registration at the folder again
(`_keep_registration`) and unlocks it, or refuses with 409. Without this a delete that dies
after the restore leaves the registration on the old `.replaced/` path,
unlocked, and the next `git worktree prune` drops the attempt's HEAD and index.

The lock is the proof that no ingest is alive: a creator holds it for its whole
run and the kernel drops it when the process dies.

The restore keeps O4. The marker stays `done: false` until the attempt is back
in its folder. A kill after that leaves a state #1843 already handles (aside
named but absent: the folder is the old attempt), and a repeated delete works.
No worktree is checked out: it would be removed at once.

All of this is for an absent folder. With a folder present (a killed
replacement can leave a partial one) a delete behaves as #1843 decided: it
removes the folder, the saved attempt and the marker without restoring, for a
bare id too.

## Alternatives rejected

- Call only `task_lock.finish`: smallest, but it writes `done: true` and then
  removes the saved attempt. A kill in between leaves the attempt to be
  swept up, with no recovery.
- Call `_recover`: also checks out a missing worktree, with git and
  credentials, only to delete it.
- Refuse (409) whenever a saved attempt exists: that is the case the issue is
  about.
- Let a bare id clear it: a bare id does not say which task is meant.

## Risks

- The delete removes the saved older attempt, including uncommitted work in its
  worktree. A delete of a present task already does this.
- A delete that arrives as an ingest finishes removes the new task. The same as
  arriving a moment later.
- An unreadable marker with an absent folder now answers 500 instead of 404.
  Nothing is changed. The marker is written atomically, so this needs outside
  damage.
- Git may keep a prunable, unlocked worktree registration for the removed tree.
  A re-ingest afterwards worked in a trial with a real git worktree.
- Unchanged: a task stored under the project's own `.tfactory/specs/` is
  deleted first, and the marker then needs a second delete.

## Verification

- O1: `tests/test_bare_task_id.py`, a replacement killed for real, and a first
  ingest killed before its folder; the changed case in
  `apps/web-server/tests/test_delete_task_route.py`.
- O2: the same file, delete while the lock is held.
- O3: the same file, bare delete with and without a request.
- O4: the same file, `rmtree` fails: the attempt is back and the marker is
  still not done. With a real git worktree: after that failure and a prune the
  staged work is still there; a repeated delete and a re-ingest then work.
