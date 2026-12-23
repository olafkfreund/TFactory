---
status: approved
issue: 1810
spec: spec/2026-12-19-1810-stored-credential-https-only.md
tiers:
  1: "heavy — secrets: decides whether a stored token is offered to a server; small, with a red/green test"
reviewers:
  - claude (plan) # wave rule (2026-12-19, Claude only): the step is heavy, so a fresh Claude agent reviews the plan
  - claude (diff) # wave rule (2026-12-19, Claude only): one fresh Claude agent reviews the diff against this plan
files:
  - apps/web-server/server/services/project_workspace_service.py
  - tests/test_git_credentials.py
  - intent/2026-12-19-1810-stored-credential-https-only.md
  - spec/2026-12-19-1810-stored-credential-https-only.md
  - plan/2026-12-19-1810-stored-credential-https-only.md
dependencies: []
---

# Plan: a stored git credential is used only for an `https://` clone URL

TFactory, branch `fix/1810-stored-credential-https-only` off `origin/dev` at `341154e7`. Lines read at that commit. The PR targets `dev` and says `Closes #1810`. No `coders:`: Claude (the team lead's session) implements the one step.

## Decisions carried from the spec

- **D1** `clone_or_update` (`apps/web-server/server/services/project_workspace_service.py:305`) drops the credential when the URL does not start with `https://`. The guard goes after the `branch` validation (`:342-343`) and before the `fetch_url` block (`:352`):
  ```python
  if credential is not None and not git_url.startswith("https://"):
      # The askpass helper would answer any prompt, in cleartext over http (#1810).
      logger.warning("git credential not used: clone URL is not https")
      credential = None
  ```
- **D2** Nothing else changes. With `credential = None` the existing code takes the no-credential path: `fetch_url = git_url`, `nullcontext({})`, and both later `if credential is not None` origin-sanitising branches are skipped. The module already has `logger` (`:45`).
- **D3** The request is not rejected: the clone runs without the token (owner decision, issue #1810). No 400 in `routes/projects.py`, no setting.
- **D4** The match is the exact lower-case `startswith("https://")`, as in `_inject_credential` (`:160`). `validate_git_url` (`:226`) already rejects upper-case schemes.
- **D5** The log line holds neither the URL nor the credential.
- Accepted limit: an `https://` URL that redirects to `http://` on the same host is not covered.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 A credential with a non-https URL: git runs without GIT_ASKPASS, GIT_USER and GIT_PASS, URL unchanged | new parametrised test in tests/test_git_credentials.py (http, ssh, git, scp-like) | pre-merge |
| O2 A credential with an https URL behaves as before | the existing tests in tests/test_git_credentials.py, tests/test_project_clone_pod_token.py, tests/test_project_workspace_cloning.py and apps/web-server/tests/test_clone_security.py | pre-merge |

## Steps

1. `tests/test_git_credentials.py` (after `test_clone_or_update_without_credential_unchanged`, about `:170`) and `apps/web-server/server/services/project_workspace_service.py:343`: test first, then the guard.
   - Add `test_clone_or_update_drops_credential_for_non_https_url`, `@pytest.mark.asyncio` and `@pytest.mark.parametrize("url", [...])` over `http://git.example.com/me/private.git`, `ssh://git@git.example.com/me/private.git`, `git://git.example.com/me/private.git`, `git@git.example.com:me/private.git`. Copy the `fake_create_subprocess_exec` capture of argv and `env` from `test_clone_or_update_with_credential_injects_then_sanitizes` (`:74-94`), call `svc.clone_or_update(git_url=url, root=tmp_path, credential=("oauth2", "ghp_secret"))`, then check: at least one call was captured; no captured env has `GIT_ASKPASS`, `GIT_USER` or `GIT_PASS`; `"ghp_secret"` is in no argv element and in no env value; the clone argv contains `url` unchanged; no `remote set-url` call was made.
   - Run it and keep the failing output for the `1 red:` Evidence line (expected: `GIT_PASS` present in the clone env for all four URLs).
   - Add the D1 guard. Update the `credential:` paragraph of the docstring (`:326-331`) with one sentence: for any other URL the credential is not used.
   → verify by `python -m pytest tests/test_git_credentials.py tests/test_project_clone_pod_token.py tests/test_project_workspace_cloning.py apps/web-server/tests/test_clone_security.py -q` (all pass) and `python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts` (PASSED).
   Deps: none
   Traps: read the env with plain statements before asserting (CodeQL flags asserts with side effects). Never print the token in an assert message. The captured `env` is the full process env when `extra_env` is merged, so check key absence, not an empty dict. If pre-commit fails on `test_mcp_remote_session_key` (stale `mcp` in the venv), confirm it is that test only, commit with `--no-verify` and record it under Deviations.
   Skills: none

## Post-merge

1. None. The fix ships with the next TFactory release; no deploy by this task.

## Tests

- `python -m pytest tests/test_git_credentials.py -q` → all pass, including four new cases.
- `python -m pytest tests/test_project_clone_pod_token.py tests/test_project_workspace_cloning.py apps/web-server/tests/test_clone_security.py -q` → pass, unchanged.
- `python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts` → PASSED.

## Rollback

Revert the PR's merge commit. No data or config changes.

## Deviations

- Step 1 test: also `monkeypatch.delenv` of GIT_ASKPASS, GIT_USER and GIT_PASS, so an inherited value in the runner's environment cannot fail the check (plan review minor finding). The env check compares key sets and values, not an empty dict.
- The repo `.venv` lacks fastapi; tests ran in a throwaway venv built from `apps/web-server/requirements.txt` plus pytest and pytest-asyncio.

## Evidence

- 1 red: before the guard, all four parametrised cases failed with `assert not {'GIT_ASKPASS', 'GIT_PASS', 'GIT_USER'}` ("credential env passed to git for a non-https URL").
- 1 green: `pytest tests/test_git_credentials.py tests/test_project_clone_pod_token.py tests/test_project_workspace_cloning.py apps/web-server/tests/test_clone_security.py` gives 62 passed.

## Review triage

None yet.
