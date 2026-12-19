---
status: approved
issue: 1810
intent: intent/2026-12-19-1810-stored-credential-https-only.md
---

# Spec: a stored git credential is used only for an `https://` clone URL

## Design

One guard in `clone_or_update` (`apps/web-server/server/services/project_workspace_service.py`), directly after `validate_git_url` and the branch check, before `fetch_url` is built:

```python
if credential is not None and not git_url.startswith("https://"):
    # The askpass helper would answer any prompt, in cleartext over http (#1810).
    logger.warning("git credential not used: clone URL is not https")
    credential = None
```

Setting `credential` to `None` sends the call down the existing no-credential path: `fetch_url` is `git_url`, the askpass context is `nullcontext({})`, and the two later `if credential is not None` origin-sanitising branches are skipped. The fix sits in the shared function, so all five call sites are covered. The test is `startswith("https://")`, the same exact, lower-case test `_inject_credential` uses: a URL that would not get the username injected does not get the token either.

The log line names neither the URL (it may carry userinfo) nor the credential.

## Alternatives rejected

- Reject the request with 400 in `routes/projects.py`: covers one caller of five and leaves the service unsafe for the next one. The issue asks for a clone without the credential.
- Bind the prompt for every host: git's prompt keeps the URL's own case, port and scheme, which is why `_bound_prompt_host` covers github.com only; it would still send the token over http.
- Case-insensitive scheme match: `HTTPS://` would pass the guard but `_inject_credential` would not inject the username. Failing closed (no token) is the safe side.

## Risks

- A private repository on a plain-http host no longer clones with a stored token. Accepted: that is the leak being closed.
- An `https://` URL that redirects to `http://` is not covered; git does not resend credentials to another host, same-host downgrade is out of scope here.

## Verification

- O1: new parametrised test in `tests/test_git_credentials.py`: for `http://`, `ssh://`, `git@host:path` and `HTTPS://` URLs with a credential, no captured git call has `GIT_ASKPASS`, `GIT_USER` or `GIT_PASS` in its env, the clone argv holds the URL unchanged, and the token is in no argv. It fails before the fix.
- O2: the existing tests in `tests/test_git_credentials.py`, `tests/test_project_clone_pod_token.py` and `tests/test_project_workspace_cloning.py` pass unchanged.
