---
status: approved
issue: 1810
author: olafkfreund
---

# Intent: a stored git credential is used only for an `https://` clone URL

## Problem

`POST /api/projects` with a stored `gitCredentialId` passes the `(username, token)` pair to `clone_or_update` (`apps/web-server/server/routes/projects.py:690-700`) whatever the scheme of `gitUrl`. `clone_or_update` (`apps/web-server/server/services/project_workspace_service.py:357-366`) then sets `GIT_ASKPASS` with the token for any URL. Only a github.com `https://` URL gets a prompt binding (`_bound_prompt_host`); for every other URL the helper answers any password prompt. With an `http://` URL the token leaves as cleartext Basic auth when the server asks for it. With an `ssh://`, `git://` or `user@host:path` URL the token sits in the environment of a git process that has no use for it.

The pod-token path is not affected: `pod_github_credential` returns a credential only for `https://github.com/<owner>/<repo>` (#1779). Ingest cannot reach this path. It is the user's own stored token and their own URL.

## Proposed outcome

- **O1.** A clone or update with a credential and a URL that does not start with `https://` runs git without `GIT_ASKPASS`, `GIT_USER` and `GIT_PASS`, and with the URL unchanged.
- **O2.** A clone or update with a credential and an `https://` URL behaves as before.

## Affected users and systems

TFactory web server: `clone_or_update` and its four callers (`routes/projects.py`, `routes/specs.py` three times, `services/auto_fix_service.py`). A user who stored a token and registers a project by an `http://` URL: the clone now runs without the token, so a private repository on a plain-http host fails to clone.

## Constraints

- Never log or echo the token.
- No change for `https://` URLs or for calls without a credential.
- No new setting or opt-in for plain http.

## Open questions

None. The owner pre-approved the recommendation on 2026-12-19: drop the credential, do not reject the request.
