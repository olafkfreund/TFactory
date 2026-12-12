---
status: approved
issue: 1778
intent: intent/2026-12-12-1778-specs-askpass-host.md
---

# Spec: send the pod GitHub token from the spec routes only to github.com

## Design

All three spots in `apps/web-server/server/routes/specs.py` take their credential from `pod_github_credential(git_url)` (`project_workspace_service.py`). It returns `("x-access-token", token)` only for a URL that fully matches `_GITHUB_HTTPS_URL_RE`, and `None` otherwise.

- **D1** `_clone_and_register_project` and `_clone_named_repo`: `credential=pod_github_credential(git_url)`. `clone_or_update` already binds the askpass host for that form (#1777).
- **D2** Per-spec fetch: a small helper `_pod_git_auth(git_url)` returns `_git_askpass_env(user, token, host=_bound_prompt_host(git_url, user))` when `pod_github_credential(git_url)` returns a credential, and `contextlib.nullcontext({})` otherwise. The route uses it only when `cluster_clone` is true, as today. The fetch uses the checkout's `origin`, which these routes set from `git_url`.

## Alternatives rejected

- Reading `origin` back from the checkout with git: one more subprocess. These routes already set `origin` from `git_url`.
- An unbound answer for other hosts: that is the bug.

## Risks

A private repository given in a form other than the exact github.com HTTPS URL (an ssh URL, a mixed-case host, or `www.github.com`) no longer gets the pod token. That matches #1777.

## Verification

- O1: tests in `tests/test_project_clone_pod_token.py`. With a non-github `git_url`, both clone helpers pass `credential=None` and `_pod_git_auth` yields `{}`. A github.com URL gets the pod credential.
- O2: `_pod_git_auth("https://github.com/o/r.git")` yields `GIT_PASS_PROMPT == "Password for 'https://x-access-token@github.com'"`.
