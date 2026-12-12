---
status: approved
issue: 1778
intent: intent/2026-12-12-1778-specs-askpass-host.md
---

# Spec: send the pod GitHub token from the spec routes only to github.com

## Design

All three clone or fetch spots, and the restore clone (D3), in `apps/web-server/server/routes/specs.py` take their credential from `pod_github_credential(git_url)` (`project_workspace_service.py`). It returns `("x-access-token", token)` only for a URL that fully matches `_GITHUB_HTTPS_URL_RE`, and `None` otherwise.

- **D1** `_clone_and_register_project` and `_clone_named_repo`: `credential=pod_github_credential(git_url)`. `clone_or_update` already binds the askpass host for that form (#1777).
- **D2** Per-spec fetch: a small helper `_pod_git_auth(git_url)` returns `_git_askpass_env(user, token, host=_bound_prompt_host(git_url, user))` when `pod_github_credential(git_url)` returns a credential, and `contextlib.nullcontext({})` otherwise. The route uses it only when `cluster_clone` is true, as today. The fetch uses the checkout's `origin`, which these routes set from `git_url`.

- **D3** `_ensure_project_clone` restores a missing checkout from the stored `clonedFrom`. It passes `credential=pod_github_credential(git_url)` too (plan review F1).
- **D4** `clone_or_update` (`project_workspace_service.py`) points `origin` of an existing clone at the requested URL before every fetch, not only when it has a credential. Workspace directories are named without the host, so without this a reused checkout could keep fetching another host's repository once the token is withheld (plan review F2). The restore to the bare URL afterwards stays as it is.

## Alternatives rejected

- Reading `origin` back from the checkout with git: one more subprocess. These routes already set `origin` from `git_url`.
- An unbound answer for other hosts: that is the bug.

## Risks

A private repository given in a form other than the exact github.com HTTPS URL (an ssh URL, a mixed-case host, or `www.github.com`) no longer gets the pod token. That matches #1777.

## Verification

- O1: route-level tests in `tests/test_verify_branch_ingest.py` assert the `git_env` given to the workspace: a bound github.com prompt for both cluster-clone branches, and no askpass for a non-github self-registration or for a local checkout. A missing-checkout restore with a non-github `clonedFrom` passes `credential=None`. An existing clone with a different origin gets `origin` set to the requested URL before the fetch. Also tests in `tests/test_project_clone_pod_token.py`. With a non-github `git_url`, both clone helpers pass `credential=None` and `_pod_git_auth` yields `{}`. A github.com URL gets the pod credential.
- O2: `_pod_git_auth("https://github.com/o/r.git")` yields `GIT_PASS_PROMPT == "Password for 'https://x-access-token@github.com'"`.
