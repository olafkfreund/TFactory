---
status: draft
issue: 1845
tiers:
  1: "standard — data loss fix, one call swapped for a helper already in use; real-git regression check"
reviewers:
  - codex (plan)  # one read-only review of the draft; the step is not light
  - codex (diff)  # another provider than the implementer
files:
  - apps/backend/agents/tools_pkg/tools/task_control.py
  - tests/test_spec_ingest_workspace.py
  - plan/2026-12-23-1845-rollback-keeps-worktree.md
dependencies: []
---

# Plan: a failed re-ingest keeps the stopped task's worktree (#1845)

## Why

A re-ingest over a stopped task moves the old attempt aside. If it then fails,
the rollback moves it back and calls `_restore_spec_worktree`, which replaces
the worktree with a fresh checkout. Modified, staged, untracked and git-ignored
files are all lost. Reproduced with a real clone, failing at
`write_spec_markdown` (before any checkout), at `source_identity.record` and at
the `status.json` write.

The replacement was added in #1785, when the failed attempt's checkout took over
the old worktree's git registration. Since #1843 the registration is locked and
follows the folder (`_move_attempt`, `_before_restore`), so the move back alone
leaves a working worktree.

## Proposed outcome

- **O1.** After a failed re-ingest, the old worktree has the same files
  (modified, staged, untracked, ignored), the same `git status` and the same HEAD.
- **O2.** Its git registration points at `<spec>/.worktree` and is not locked.
- **O3.** An old attempt that has no worktree, or an empty one, still gets one
  on its recorded commit.

## Design

In the rollback of `create_spec_ingest_workspace`
(`apps/backend/agents/tools_pkg/tools/task_control.py:1483`), call
`_check_out_missing_worktree` instead: the rule and helper that #1843 recovery
already uses (check out only when `.worktree` is missing or empty; same identity
record checks). Delete `_restore_spec_worktree` (`:905-931`), which then has no
caller.

Rejected: checking `_worktree_has_content` inside `_restore_spec_worktree`
(a second copy of the same rule).

Risks:

- A worktree with content but a broken registration is now left as it is, where
  before it was rebuilt. This matches #1843; later checks refuse a tree that
  does not answer for its commit.
- If `.worktree` cannot be judged (a file or a link), the helper raises
  `TaskBusyError` in place of the original error and the marker stays, so the
  next ingest reports the same. Recovery already behaves this way.
- `refs/tfactory/specs/<id>` may stay on the failed attempt's commit. The kept
  tree has a detached HEAD, and the next checkout rewrites the ref.

Not in scope: a handback rerun (`agents/handback/rerun.py:221`) and a successful
re-ingest replace the tree on purpose.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 files, status and HEAD unchanged | new test in step 1 | pre-merge |
| O2 registration correct and unlocked | new test in step 1 | pre-merge |
| O3 missing worktree still checked out | existing tests in `tests/test_spec_ingest_workspace.py`, plus a removed-tree case added there | pre-merge |

## Steps

1. `task_control.py:1483`: replace the call with
   `_check_out_missing_worktree(spec_dir, Path(project_root).expanduser().resolve(), git_env)`;
   delete `_restore_spec_worktree` (`:905-931`). In
   `tests/test_spec_ingest_workspace.py`, after
   `test_failed_write_gives_a_stopped_git_spec_back_on_its_commit` (`:466`), add:
   a test that dirties the stopped worktree (modified, staged, untracked, and a
   file ignored through `.git/info/exclude`), fails the re-ingest at
   `spec_sources.write_spec_markdown` and at `task_control._status_file`, and
   compares files, `git status --porcelain --ignored`, HEAD, the admin `gitdir`
   backlink and the absence of `locked`; and a case where `.worktree` was removed
   before the re-ingest and comes back on the recorded commit → verify with the
   commands under Tests; the dirty test must fail before the code change.
   Deps: none
   Traps: keep the `task_lock.abandon` call after the checkout; add no top-level
   import to `task_control.py`.
   Skills: none

## Tests

`pytest tests/test_spec_ingest_workspace.py tests/test_task_lock.py
tests/test_source_identity.py tests/test_handover_worktree.py
tests/test_stop_during_ingest.py` with a temporary `HOME`: all pass.

## Rollback

Revert the commit. No data or schema changes.

## Deviations

None yet.

## Evidence

## Review triage
