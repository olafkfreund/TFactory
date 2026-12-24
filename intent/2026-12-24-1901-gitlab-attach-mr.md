---
status: approved
issue: 1901
---

# Intent: a GitLab project can attach its own merge request

## Problem

AIFactory calls `POST /api/specs/{project}/{spec}/pr` with
`repo_slug: gitlab:group/project` when it opens a merge request. TFactory
answers `404 Project not found` for every GitLab project, so the merge request
number is never recorded on the task.

Reproduced with a test against the route. Three checks only understand GitHub:

1. the registration check compares `_github_slug(clonedFrom)` (nothing for
   GitLab) with the slug: 404;
2. the ingest record holds the bare path (`group/project`) and is compared with
   the qualified slug: 409;
3. `_bound_repo` reads GitHub only or asks `gh`: 404.

One claim in the issue needs correcting. Attaching does not by itself post the
verdict on a merge request. The comment step is `gh pr comment` only, in the
route and in the Triager. For GitLab the report stays on disk.

## Proposed outcome

- **O1.** A GitLab project records its own merge request number.
- **O2.** Any other repository, host, provider or unreadable registration is
  refused, and nothing is written.
- **O3.** The caller is told that no comment was posted, and why. `gh` is not
  run.
- **O4.** `azure_devops:`, `bitbucket:`, `gitea:` and any other prefix get a
  clear 422.
- **O5.** GitHub behaviour is unchanged.

## Affected users and systems

GitLab users of TFactory. AIFactory is the caller and is not changed.

## Constraints

- The check is an access control: at least as strict as today, fail closed.
- Never accept on the strength of a value only the request or an agent-written
  file supplies.
- Credentials in `clonedFrom` are never logged or returned.
- No new setting, dependency or provider posting path.

## Open questions

Settled. Decided by the manager on the owner's pre-approval of 2026-12-23:

- Only `gitlab:` is added. It is the only non-GitHub form AIFactory attaches.
- Posting comments on GitLab is a new feature (token, host) and a separate
  issue.
