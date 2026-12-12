---
status: approved
issue: 1797
author: olafkfreund
---

# Intent: the handback fetches the fix commit with the same git auth as spec ingest

## Problem

When a handback webhook carries `head_sha`, `advance_to_fix` (`apps/backend/agents/handback/rerun.py`) asks `_add_spec_worktree` to pin the spec's worktree to that commit. If the commit is not in the base clone yet, `_add_spec_worktree` fetches the branch from `origin`.

Spec ingest gives that fetch a credential: `routes/specs.py` builds an askpass environment from the pod's GitHub token (`_pod_git_auth`) and passes it as `git_env`. `advance_to_fix` passes no `git_env`. For a private repository the fetch fails, and the handback answers 409 `checkout_failed` instead of testing the fix.

#1795 makes this path more common, because it rebuilds a missing worktree through the same call.

## Proposed outcome

- **O1.** A handback with `head_sha` for a project the server cloned from a github.com HTTPS URL fetches the fix commit with the pod token, offered only to github.com's password prompt.
- **O2.** For any other project (no recorded clone URL, or a URL that is not an exact github.com HTTPS repository URL) the handback gives git no credential, as today.
- **O3.** A project whose checkout is not the folder the server cloned its recorded URL into gets no credential, even when the recorded URL is a github.com one.
- **O4.** The token does not appear in the 409 reason, in `status.json`, in `context/source.json` or in argv, and the askpass helper file is gone when the request ends.

## Affected users and systems

TFactory handback webhook (`POST` AIFactory completion with `head_sha`) for private github.com repositories. Public repositories and local projects behave as today.

## Constraints

- Reuse `_pod_git_auth` and the rules behind it (`pod_github_credential`, `_bound_prompt_host`). No new URL matching.
- The credential travels in the environment of the git subprocess only.
- Keep the change to passing `git_env` from the route through `advance_to_fix`. PRs #1799 (#1795) and the work on #1798 edit nearby lines in `rerun.py`.
- No deploy, cluster or secret change.

## Open questions

None.
