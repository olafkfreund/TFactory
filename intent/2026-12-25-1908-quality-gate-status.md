---
status: approved
issue: 1908
author: olafkfreund
---

# Intent: the quality-gate commit status is published

## Problem

With `quality_gate.enabled: true` and `TFACTORY_PR_STATUS=1` no status ever
reaches the pull request. A required `TFactory / tests` check then blocks every
PR; without it the gate does nothing. Three causes:

1. The Triager reads `sha` from `context/source.json`. No ingest writes that
   name: both write `source_sha`. `status.json.pr_status` is always
   `skipped: no sha/repo in source.json`.
2. The policy is read only from `context/tfactory_yml.json`, which only the
   AIFactory snapshot path writes. After `/api/specs/ingest` the gate is off.
3. With `TFACTORY_TRIAGER_GIT_WRITE=1` the Triager pushes a commit before it
   posts, so the PR head is no longer the commit the status names.

The AIFactory handover also records no `repo_slug`, so fixing only the name
would still skip there.

## Proposed outcome

- **O1.** A task from `/api/specs/ingest` with the gate on posts its result on
  the commit it verified.
- **O2.** A task from the AIFactory handover does the same.
- **O3.** A commit that TFactory's write-back pushed never gets `success`, and a
  rerun on a tree other than `source_sha` posts nothing.
- **O4.** With no policy, nothing is posted. Nothing is posted to GitHub for
  GitLab work, or to a repository that was not checked out.
- **O5.** `guides/pr-gate.md` describes this.

## Affected users and systems

Operators who enable the gate; `/api/specs/ingest`; the Triager, also inside
verify Jobs.

## Constraints

- Never `success` for a commit that was not the one verified.
- No new setting, nothing added to the verify Job's forwarded list (#1909).
- Nothing is posted unless the gate is on and `TFACTORY_PR_STATUS=1`.
- Tests use the real ingest writers; only GitHub is faked.

## Open questions

None. Settled below, Decided by the manager on the owner's pre-approval of
2026-12-23:

- The policy for `/api/specs/ingest` comes from origin's default branch, so the
  author of the branch under test cannot loosen their own gate.
- A written-back head gets `pending` (gate passed) or `failure` (gate failed).
  A required check therefore stays unmet on such a head; the guide says so.
