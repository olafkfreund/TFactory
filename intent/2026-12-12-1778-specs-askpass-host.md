---
status: approved
issue: 1778
author: olafkfreund
---

# Intent: send the pod GitHub token from the spec routes only to github.com

## Problem

`apps/web-server/server/routes/specs.py` hands the pod's `GITHUB_TOKEN` to git in three places without checking where git will send it:

- `_clone_and_register_project` and `_clone_named_repo` pass it as the clone credential for any `git_url`. For a URL that is not github.com, `clone_or_update` leaves the askpass unbound, so the helper answers whatever password prompt the remote asks.
- The per-spec fetch builds `_git_askpass_env("x-access-token", token)` with no host, so it also answers any password prompt.

`git_url` can come from the request (`req.git_url`). #1777 fixed the same problem in `routes/projects.py` and the Auto-Fix refresh with `pod_github_credential` and `_bound_prompt_host`.

## Proposed outcome

- **O1.** The spec ingest routes give the pod token to git only for an exact `https://github.com/<owner>/<repo>` URL. Any other URL gets no token.
- **O2.** When they do give it, the askpass answers only github.com's password prompt for `x-access-token`.

## Affected users and systems

TFactory web-server spec ingest (`POST /api/specs/ingest` and the AIFactory handoff). Private github.com repositories keep working.

## Constraints

- Reuse `pod_github_credential` and `_bound_prompt_host` from `project_workspace_service.py`. Add no new matching rules.
- Do not change public github.com clones, or clones that use a stored credential.

## Open questions

None.
