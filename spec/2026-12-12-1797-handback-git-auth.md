---
status: approved
issue: 1797
intent: intent/2026-12-12-1797-handback-git-auth.md
---

# Spec: the handback fetches the fix commit with the same git auth as spec ingest

## Design

- **D1 `advance_to_fix` takes the environment.** `apps/backend/agents/handback/rerun.py`: `advance_to_fix` gets a keyword-only parameter `git_env: dict[str, str] | None = None` and passes it to `_add_spec_worktree(..., git_env=git_env)`. `_add_spec_worktree` already merges `git_env` into the environment of every git subprocess it runs and uses it nowhere else.
- **D2 The route builds it the way ingest does.** `apps/web-server/server/routes/handback.py`, `_advance_worktree_for_fix`: read the project's recorded clone URL, `load_projects().get(resolved_id, {}).get("clonedFrom")`, and run the call inside `with <auth> as git_env:`, where `<auth>` is `_pod_git_auth(git_url)` (imported from `routes/specs.py`) when the path guard of D5 passes and an empty environment otherwise. The `with` block encloses the `await asyncio.to_thread(advance_to_fix, ..., git_env=git_env)`, so the askpass helper exists for the whole git run and is removed afterwards.
- **D3 Which URL decides.** The handback request carries no repository URL, so the project entry's `clonedFrom` is used. The server writes it when it clones a repository itself (`_clone_and_register_project` in `routes/specs.py`, and `routes/projects.py`), and it sets the clone's `origin` from the same URL. `_pod_git_auth` yields a credential only when that URL is a `https://github.com/<owner>/<repo>` URL (the host is matched without regard to case, as at ingest) and the pod has a token; the askpass then answers only the prompt `Password for 'https://x-access-token@github.com'`. A project without `clonedFrom` gets `{}`.
- **D4 Nothing else sees the token.** No logging is added. The 409 reason stays git's stderr, which holds no credential. That is structural: the token is only in the `GIT_PASS` variable of the git subprocess, never in a URL, in argv or in git config.
- **D5 Path guard.** The token is used only when the directory the fetch runs in is the folder the server cloned that URL into: `_project_root(resolved_id, <workspace root>).resolve() == (workspace_root() / slug_from_git_url(git_url)).resolve()` (`workspace_root` and `slug_from_git_url` from `project_workspace_service.py`, the same expression ingest uses for its clone folder). Why: an admin `PUT /api/projects/{id}` can re-point a project's `path` and keep `clonedFrom`, and the new directory's `origin` was never set by the server (plan review F1).

## Alternatives rejected

- **Read `origin` from the base clone with git and decide on that.** One more subprocess in the route, and it would give the token to a registered local directory whose origin the server never set. Ingest withholds it there on purpose.
- **Store the ingest's decision (`cluster_clone`) in the spec and reuse it.** A new persisted field and a migration question for existing specs, for the same answer `clonedFrom` gives.
- **Build the environment inside `advance_to_fix`.** The backend would then import the web-server's credential helpers.
- **Move `_pod_git_auth` to the service module.** Not needed to fix this; `routes/specs.py` does not import `routes/handback.py`, so the import is safe.

## Risks

- This is wider than ingest in one case: a project registered through `routes/projects.py` with a github.com URL has `clonedFrom`, but ingest treats it as a registered project and gives its per-spec fetch no token. The handback will give it one when its checkout is still the server's clone folder for that URL (D5). The token is only offered to github.com for the `x-access-token` user. Workspace folders are named by owner and repository, so a github.com origin in that folder is the same repository.
- A project whose `path` was re-pointed gets no token (D5) and still answers 409 for a private repository.
- If the `origin` inside the server's own clone folder was changed by hand to another github.com repository, the fetch would use the pod token against that repository. That needs write access to the server's workspace volume.
- A project whose `clonedFrom` is not the github.com HTTPS form (ssh, `www.`) still gets no token and still answers 409. That matches #1777 and #1778.
- PR #1799 edits the lines above the `_add_spec_worktree` call in `advance_to_fix`. Whichever merges second needs a small rebase.

## Verification

- O1: a route test in `tests/test_handback_webhook.py` with `GITHUB_TOKEN` set and a project entry whose `clonedFrom` is `https://github.com/o/r.git`: the `git_env` that reaches `advance_to_fix` has `GIT_PASS_PROMPT == "Password for 'https://x-access-token@github.com'"` and a `GIT_ASKPASS` file that exists during the call. A real-git test in `tests/test_handback_rerun.py` proves the environment reaches the fetch: the base clone's `origin` is unreachable without a `url.<origin>.insteadOf` override that only `git_env` carries, and `advance_to_fix` lands on the fix commit with it and fails without it.
- O2: the same route test with no `clonedFrom`, and with `clonedFrom="https://gitlab.example/o/r.git"`: `git_env == {}`.
- O3: the same route test with a github.com `clonedFrom` but a checkout that is not the server's clone folder for it: `git_env == {}`.
- O4: after the route test's call the `GIT_ASKPASS` file is gone. A smoke test with real git and an unreachable origin gets 409, and the fake token is in neither the 409 detail nor `status.json` nor `context/source.json`. Git fails there before it asks for a password, so this only guards against the route itself writing the token; argv safety is structural (D4).
- Regression: `tests/test_handback_webhook.py` and `tests/test_handback_rerun.py` stay green.
