---
status: approved
issue: 1845
tiers:
  1: "standard — data loss fix that reuses the #1843 recovery under the lock already held; real-git regression checks"
reviewers:
  - codex (plan)  # one read-only review of the draft; the step is not light
  - codex (diff)  # another provider than the implementer
files:
  - apps/backend/agents/tools_pkg/tools/task_control.py
  - apps/backend/agents/task_lock.py
  - tests/test_spec_ingest_workspace.py
  - tests/test_task_lock.py
  - plan/2026-12-23-1845-rollback-keeps-worktree.md
dependencies: []
---

# Plan: a failed re-ingest keeps the stopped task's worktree (#1845)

## Why

A re-ingest over a stopped task moves the old attempt aside. If it then fails,
the rollback moves it back and calls `_restore_spec_worktree`, which replaces
the worktree with a fresh checkout. Modified, staged, untracked and git-ignored
files are all lost. Reproduced with a real clone, failing at
`write_spec_markdown`, at `source_identity.record` and at the `status.json`
write.

The replacement was added in #1785. Since #1843 the git registration follows the
folder, so it is no longer needed.

## Proposed outcome

- **O1.** After a failed re-ingest, the old worktree has the same files
  (modified, staged, untracked, ignored), the same `git status` and the same HEAD.
- **O2.** Its git registration points at `<spec>/.worktree` and TFactory's own
  lock on it is released. If that cannot be done, the task stays marked as
  unfinished, so the next ingest tries again.
- **O3.** An old attempt whose worktree is missing or empty still gets one on its
  recorded commit.
- **O4.** The caller always gets the error that made the ingest fail, never an
  error of the rollback. The rollback's own error is logged.

## Design

The rollback in `create_spec_ingest_workspace` does by hand what `_recover`
already does after a killed ingest: remove the new folder, put the identity
record and the old folder back, repair the registration, check out only a
missing or empty worktree, drop the marker last. So the rollback calls
`_recover`, and its own copy and `_restore_spec_worktree` are deleted.

- An error inside the rollback is logged and the marker stays. The next ingest
  repeats the recovery, and the original error is raised.
- `_recover` ignores a failed registration repair today. It now refuses
  (`task_lock.unlockable`) and keeps the marker (O2).
- `task_lock.undo` moves the folder back before the record. It now puts the
  record back first. The old rollback had this order on purpose: a folder must
  not be back beside the wrong record. Both steps can be repeated after a kill.

Rejected: calling only `_check_out_missing_worktree` from the rollback. It skips
the check of `.worktree.next` that `_recover` makes, ignores a failed
registration repair, and can hide the original error (Codex review).

Risks:

- A worktree with content but a broken checkout is left as it is, where before it
  was rebuilt. This matches #1843, and rebuilding is what loses the work.
- The change of order in `undo` also applies to recovery after a kill.
- `refs/tfactory/specs/<id>` may stay on the failed attempt's commit. The kept
  tree has a detached HEAD, and the next checkout rewrites the ref.

Not in scope: a handback rerun (`agents/handback/rerun.py:221`) and a successful
re-ingest replace the tree on purpose.

Tried in a throwaway copy: 275 related tests pass, including the three
reproductions.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 files, status and HEAD unchanged | new test, three failure points | pre-merge |
| O2 registration correct, or marker kept | new tests: normal case, and a backlink write that fails | pre-merge |
| O3 missing or empty worktree checked out on the recorded commit | new test for both cases, with the branch moved on | pre-merge |
| O4 original error reaches the caller | new test: an unjudgeable `.worktree` and a distinct original error | pre-merge |

## Steps

1. `apps/backend/agents/tools_pkg/tools/task_control.py`: in the
   `except BaseException` of `create_spec_ingest_workspace` (`:1464-1487`), when
   `replace_stopped`, call `_recover(spec_dir, project_root, git_env)` inside
   `try/except Exception` that logs; keep the final `raise`. Delete
   `_restore_spec_worktree` (`:905-931`) and `record_moved`. In `_recover`
   (`:1084`), raise `task_lock.unlockable` when `_keep_registration` returns
   False. `apps/backend/agents/task_lock.py` `undo`: restore the record before the
   folder. Tests as in the table, in `tests/test_spec_ingest_workspace.py` next to
   `test_failed_write_gives_a_stopped_git_spec_back_on_its_commit`; the staging
   path as a link (link and target survive a rollback) there too; the order in
   `undo` in `tests/test_task_lock.py` → verify by the commands under Tests; the
   O1 test must fail before the code change.
   Deps: none
   Traps: `test_stopped_spec_stays_aside_when_its_record_cannot_be_given_back`
   must keep passing unchanged; add no top-level import to `task_control.py`; do
   not run `scripts/ratchet_lint.py` next to the tests.
   Skills: none

## Tests

`pytest tests/test_spec_ingest_workspace.py tests/test_task_lock.py
tests/test_source_identity.py tests/test_handover_worktree.py
tests/test_stop_during_ingest.py` with a temporary `HOME`: all pass.

## Rollback

Revert the commit. No data or schema changes.

## Deviations

- Step 1: `task_lock.release_worktree` now says whether our lock is gone, and
  `_recover` keeps the marker when it is not. O2 needs it: a lock that could not be
  removed was reported as released (Codex diff review).

## Evidence

- 1: `pytest tests/test_spec_ingest_workspace.py tests/test_task_lock.py tests/test_source_identity.py tests/test_handover_worktree.py tests/test_stop_during_ingest.py` → all passed
- 1 red: `pytest tests/test_spec_ingest_workspace.py -k "failed_reingest or unfinished_rollback or cannot_judge"` → 5 failed, 4 passed before the change
- O1: `pytest tests/test_spec_ingest_workspace.py -k keeps_the_work` → 3 passed
- O2: `pytest tests/test_spec_ingest_workspace.py tests/test_task_lock.py -k "keeps_the_work or unfinished_rollback or cannot_be_dropped"` → passed
- O3: `pytest tests/test_spec_ingest_workspace.py -k missing_worktree` → passed
- O4: `pytest tests/test_spec_ingest_workspace.py -k cannot_judge` → passed

## Review triage

- codex-plan r1: 4 findings
- codex-plan r1 F1 [blocker] the rollback skips recovery's check of the staging path => fixed (plan/2026-12-23-1845-rollback-keeps-worktree.md)
- codex-plan r1 F2 a failed registration repair is reported as a completed rollback => fixed (plan/2026-12-23-1845-rollback-keeps-worktree.md)
- codex-plan r1 F3 the original error can be hidden and this is untested => fixed (plan/2026-12-23-1845-rollback-keeps-worktree.md)
- codex-plan r1 F4 the empty worktree case is not tested => fixed (plan/2026-12-23-1845-rollback-keeps-worktree.md)
- codex-diff r1: 3 findings
- codex-diff r1 F1 a lock that cannot be removed is reported as released => fixed (apps/backend/agents/task_lock.py)
- codex-diff r1 F2 a failed checkout of a missing worktree drops the marker => rejected: as before and as in #1843; nothing is lost, and keeping the marker would refuse every later ingest when the commit is gone
- codex-diff r1 F3 an interrupt during the rollback replaces the ingest error => rejected: an interrupt must win; the marker stays, so the next ingest recovers, and Python keeps the first error as context
