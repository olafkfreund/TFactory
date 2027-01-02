---
status: approved
issue: 1913
author: olafkfreund
---

# Intent: the portal merge works for ingested tasks, and merge_method is honest

## Problem

All three points of the issue are still true on `dev`.

- The portal merge reads only `branch` from `source.json`. Spec ingest writes
  `source_branch`, so the preview answers 400 "no target branch".
- A real merge needs `repo_dir`. The portal never sends it, so it always fails.
  The server also takes that path from the client, and checks it only when the
  caller's project list is not empty.
- `POST /api/tasks/{id}/worktree/merge` drops `merge_method`. Asking for squash
  does a plain merge, reports success and deletes the task branch.

Found while tracing: the GitLab provider does a plain merge when asked to
rebase, and reports success.

## Proposed outcome

- **O1.** An ingested task's preview finds the branch without typing it.
- **O2.** A real merge works with what the portal sends, lands on the task's
  branch at its recorded origin, and changes no existing checkout.
- **O3.** No client value chooses a folder, and nothing is written outside the
  temporary checkout or read from outside the task.
- **O4.** A merge method that cannot be done is refused with a clear text and
  nothing changes, on GitHub and GitLab. Known limit: a GitLab `merge` still
  follows the merge request's own squash setting (the provider is vendored from
  the Factory hub).
- **O5.** Dry run stays the default.

## Affected users and systems

Portal operators (role admin), MCP clients of `tfactory.merge_pr`, the web pod.

## Constraints

No new dependency, setting, table or service. The Triager's own git write keeps
its behaviour, apart from what it shares: the symlink check, and tests already on
the branch count as delivered.

## Open questions

Settled. Decided by the manager on the owner's pre-approval of 2026-12-23.

- A real merge pushes when ingest recorded an origin. A commit that stays in a
  server-side clone reaches nobody.
- It pushes only to the recorded branch.
- It does not depend on `TFACTORY_TRIAGER_GIT_WRITE`: the operator unticks Dry
  run, which is the explicit choice.
- `squash` and `rebase` on a task worktree are refused, not built.
