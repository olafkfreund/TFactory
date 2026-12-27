---
status: approved
issue: 1953
author: olafkfreund
---

# Intent: the triage report is posted on GitLab merge requests (#1953)

## Problem

A GitHub run posts its triage report on the pull request. A GitLab run does
not. `_run_pr_side_effect` (`apps/backend/agents/triager.py`) writes
`findings/pr_comment_body.md` and skips every provider but GitHub. The
attach route (`POST /{project_id}/{spec_id}/pr`,
`apps/web-server/server/routes/specs.py`) answers "TFactory posts comments on
GitHub only". Confirmed on `dev` (2026-12-25) by reading both
paths and by tests that fail on that code.

## Proposed outcome

- **O1.** A GitLab run with posting on puts the report on its merge request.
- **O2.** A later run updates that note; no second one appears.
- **O3.** Nothing is sent unless posting is on, and only to the recorded project on the configured GitLab instance, never to an issue.
- **O4.** A failed post does not change the test result; the report stays on disk.
- **O5.** The verify Job and the attach route post too.

## Affected users and systems

GitLab projects. The shared provider layer (Factory hub) gains one method.
GitHub and Azure DevOps behave as before.

## Constraints

- The shared provider files stay equal to the hub: the change is made there first.
- No new setting. The switch is the GitHub one, `TFACTORY_TRIAGER_PR_COMMENT`.
- Tests use stand-in HTTP only.

## Open questions

None open. Decided by the manager on the owner's pre-approval of 2026-12-23:

1. "Project settings allow posting": there is no per-project posting setting.
   The GitHub switch is used.
2. Credentials: `GITLAB_TOKEN` and `GITLAB_INSTANCE_URL`, which the chart
   already injects. A project's stored `gitToken` is not read.
3. One note per merge request, shared by all tasks of that merge request.
4. GitHub still adds a new comment on each run. Changing that is not part of
   this issue.
