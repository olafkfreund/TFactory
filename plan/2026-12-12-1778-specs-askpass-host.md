---
status: approved
issue: 1778
spec: spec/2026-12-12-1778-specs-askpass-host.md
coders:
  1: codex # owner rule (2026-12-10): Codex and agy implement, Claude manages
tiers:
  1: "heavy — routes a secret (the pod GitHub token) to git"
reviewers:
  - codex (plan) # agent-team: default plan reviewer; the step is heavy
  - claude (diff) # a provider other than the implementer (codex)
files:
  - intent/2026-12-12-1778-specs-askpass-host.md
  - spec/2026-12-12-1778-specs-askpass-host.md
  - plan/2026-12-12-1778-specs-askpass-host.md
  - apps/web-server/server/routes/specs.py
  - tests/test_project_clone_pod_token.py
  - apps/web-server/server/services/project_workspace_service.py
  - tests/test_verify_branch_ingest.py
  - tests/test_specs_ingest_ensure_clone.py
dependencies: []
---

# Plan: send the pod GitHub token from the spec routes only to github.com

## Decisions carried from the spec

- **D1** `_clone_and_register_project` and `_clone_named_repo` in `apps/web-server/server/routes/specs.py` pass `credential=pod_github_credential(git_url)`. That function is imported from `server.services.project_workspace_service`. It returns `("x-access-token", token)` only for an exact `https://github.com/<owner>/<repo>[.git][/]` URL, else `None`. Delete the local `token = os.environ...` lines there.
- **D2** Add a module-level helper `_pod_git_auth(git_url: str | None) -> contextlib.AbstractContextManager[dict[str, str]]`. It calls `cred = pod_github_credential(git_url or "")`. With a credential it returns `_git_askpass_env(cred[0], cred[1], host=_bound_prompt_host(git_url, cred[0]))`, otherwise `contextlib.nullcontext({})`. The fetch block at about line 549 becomes `git_auth = _pod_git_auth(git_url) if cluster_clone else contextlib.nullcontext({})`, and the now-unused `token` variable there is removed.
- **D3** `_ensure_project_clone` (specs.py, about line 362) passes `credential=pod_github_credential(git_url)` for the stored `clonedFrom`, and its local `token` lines go.
- **D4** `clone_or_update` in `apps/web-server/server/services/project_workspace_service.py`, existing-clone branch (about line 373): run `git remote set-url origin <fetch_url>` before every fetch. Drop the `if credential is not None:` guard on that first call; `fetch_url` equals `git_url` when there is no credential. The restore in `finally` stays conditional.
- Public clones and stored credentials are unchanged. No new URL rules.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 The spec routes give the pod token only for an exact github.com HTTPS URL | new tests (a)-(c), (e)-(g) | pre-merge |
| O2 The askpass answers only github.com's prompt | _pod_git_auth test asserting GIT_PASS_PROMPT | pre-merge |

## Steps

1. `apps/web-server/server/routes/specs.py`: apply D1, D2 and D3. `project_workspace_service.py`: apply D4. In `tests/test_project_clone_pod_token.py`, add tests:
   - (a) `_clone_named_repo` and `_clone_and_register_project` with `git_url="https://gitlab.example/o/r.git"` and `GITHUB_TOKEN` set call `clone_or_update` with `credential=None`. Monkeypatch `clone_or_update` in `server.services.project_workspace_service`, plus `workspace_root` and `load_projects`/`save_projects` as needed.
   - (b) The same with `https://github.com/o/r.git` passes the pod credential.
   - (c) `_pod_git_auth` yields `{}` for the non-github URL and for `None`.
   - (d) `_pod_git_auth("https://github.com/o/r.git")` yields `GIT_PASS_PROMPT == "Password for 'https://x-access-token@github.com'"`.

   (e) Route wiring in `tests/test_verify_branch_ingest.py`, next to the tests that read `git_env` (about lines 236-289): assert `git_env["GIT_PASS_PROMPT"] == "Password for 'https://x-access-token@github.com'"` for both cluster-clone branches (repo_slug and self-registered). Assert `git_env == {}` for a self-registration with a non-github `git_url`, and for a local registered checkout even when the request names a github repo.
   (f) `tests/test_specs_ingest_ensure_clone.py`: a missing checkout with `clonedFrom="https://gitlab.example/o/r.git"` and `GITHUB_TOKEN` set restores with `credential=None`; with a github.com URL, the pod credential. Make the fake record the credential instead of dropping it.
   (g) D4: with a real `git` (a local bare repo as the remote, the pattern of the existing real-git test in tests/test_project_clone_pod_token.py), a workspace whose origin points elsewhere gets `origin` set to the requested URL after `clone_or_update(credential=None)`.
   Verify with `env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server <venv>/python -m pytest -q tests/test_project_clone_pod_token.py tests/test_specs_ingest*.py tests/test_verify_branch_ingest.py tests/test_project_workspace*.py` and the ratchet `python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts`.
   Deps: none
   Traps: no secrets in argv or logs; ruff test rules (PLC0415 needs a reason, S105 on fake tokens: use a `noqa` with a reason); the ratchet must not report new PLR0912/PLR0915 in `ingest_spec`.

## Post-merge

1. Released with the next TFactory image. Nothing else.

## Tests

The step 1 commands: all pass, ratchet PASSED.

## Rollback

Revert the merge commit.

## Deviations

None yet.

## Evidence

## Review triage
