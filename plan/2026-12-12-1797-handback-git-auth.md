---
status: draft
issue: 1797
spec: spec/2026-12-12-1797-handback-git-auth.md
tiers:
  1: "heavy — routes a secret (the pod GitHub token) to a git fetch"
reviewers:
  - claude (plan) # batch rule: the manager session reviews the plan; the step is heavy
  - claude (diff) # manager rule for this batch: Opus reviews the diff; the implementer is Fable
files:
  - intent/2026-12-12-1797-handback-git-auth.md
  - spec/2026-12-12-1797-handback-git-auth.md
  - plan/2026-12-12-1797-handback-git-auth.md
  - apps/backend/agents/handback/rerun.py
  - apps/web-server/server/routes/handback.py
  - tests/test_handback_rerun.py
  - tests/test_handback_webhook.py
dependencies: []
---

# Plan: the handback fetches the fix commit with the same git auth as spec ingest

## Decisions carried from the spec

Spec ingest (`apps/web-server/server/routes/specs.py`, about lines 554-585) builds `git_auth = _pod_git_auth(git_url)` and passes the yielded `git_env` to the per-spec fetch. `_pod_git_auth(url)` (specs.py, about line 420) returns `_git_askpass_env("x-access-token", <pod token>, host="github.com")` only when `url` is an exact `https://github.com/<owner>/<repo>[.git][/]` URL and `GITHUB_TOKEN` or `GH_TOKEN` is set; otherwise `contextlib.nullcontext({})`. The handback's `advance_to_fix` (`apps/backend/agents/handback/rerun.py`, about line 115) calls `_add_spec_worktree` without `git_env`, so fetching a fix commit from a private repository fails and the route answers 409.

- **D1** `advance_to_fix` gets a keyword-only parameter after `root`: `*, git_env: dict[str, str] | None = None`. It passes `git_env=git_env` to `_add_spec_worktree`. Add one docstring sentence. Change nothing else in the function.
- **D2** `apps/web-server/server/routes/handback.py`, `_advance_worktree_for_fix` (about lines 168-199), in the `else:` branch:
  ```python
  from .specs import _pod_git_auth  # noqa: PLC0415 - specs pulls the DB layer; keep handback's import light
  git_url = load_projects().get(resolved_id, {}).get("clonedFrom")
  with _pod_git_auth(git_url) as git_env:
      reason = await asyncio.to_thread(
          advance_to_fix, spec_dir, resolved_id, payload.head_sha,
          payload.source_branch, root=_resolve_workspace_root(), git_env=git_env,
      )
  ```
  `load_projects` is the module-level name the route already imports (the tests patch `hb.load_projects`). The `with` must enclose the `await`.
- **D3** The URL is the project entry's `clonedFrom`. No `clonedFrom` means `_pod_git_auth(None)`, which yields `{}`.
- **D4** Add no logging. Do not put `git_env` or the URL into the 409 detail, `status.json` or `source.json`.
- Accepted from the spec: a project registered through `routes/projects.py` with a github.com `clonedFrom` now gets the token on a handback although ingest gives its per-spec fetch none. The token is bound to github.com's prompt.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 A handback with head_sha for a project the server cloned from a github.com HTTPS URL fetches the fix commit with the pod token, offered only to github.com's password prompt | tests (a) and (b) | pre-merge |
| O2 For any other project the handback gives git no credential, as today | test (c) | pre-merge |
| O3 The token does not appear in the 409 reason, in status.json, in context/source.json or in argv, and the askpass helper file is gone when the request ends | tests (b) and (d) | pre-merge |

## Steps

1. Tests first, then the change.
   - `tests/test_handback_rerun.py`, after the #1788 tests, using `_seed_fix_repo` and `_git`:
     - (a) `test_advance_to_fix_passes_git_env_to_the_fetch(tmp_path: Path) -> None`. After seeding, point the base clone's origin at a URL that cannot be fetched: `_git(base_clone, "remote", "set-url", "origin", "https://private.invalid/o/r.git")`. Build `git_env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.{tmp_path / 'origin'}.insteadOf", "GIT_CONFIG_VALUE_0": "https://private.invalid/o/r.git"}`. Assert `advance_to_fix(sd, "proj", sha_b, branch, root=tmp_path)` returns a string and `.worktree` stays on `sha_a`; then the same call with `git_env=git_env` returns `None` and `.worktree` is on `sha_b`. Order matters: the call without the environment runs first, so commit B is not in the clone yet.
   - `tests/test_handback_webhook.py`, after `test_advance_to_fix_runs_via_asyncio_to_thread`, using `_seed_git_task` and `_call`. The fake token is `"ghp_fake_1797"` with `# noqa: S105 - fake token`. Each test sets it with `monkeypatch.setenv("GITHUB_TOKEN", ...)` and `monkeypatch.delenv("GH_TOKEN", raising=False)`, and patches `hb.load_projects` to return `{"demo": {"path": str(base_clone), "clonedFrom": <url>}}` (leave out `clonedFrom` where the test says so).
     - (b) `test_head_sha_handback_gives_github_clone_the_pod_token`: `clonedFrom="https://github.com/o/r.git"`. Patch `agents.handback.rerun.advance_to_fix` with a fake that records `git_env` and whether `Path(git_env["GIT_ASKPASS"]).is_file()` at call time, and returns `None`. Assert `GIT_PASS_PROMPT == "Password for 'https://x-access-token@github.com'"`, the file existed during the call, and it does not exist after `_call` returns.
     - (c) `test_head_sha_handback_gives_other_projects_no_credential`, parametrized over no `clonedFrom` and `clonedFrom="https://gitlab.example/o/r.git"`: the recorded `git_env == {}`.
     - (d) `test_failed_fetch_does_not_leak_the_pod_token`: `clonedFrom="https://github.com/o/r.git"`, real `advance_to_fix`, base clone origin set to `https://private.invalid/o/r.git`. `_call` raises `HTTPException` 409 with `action == "checkout_failed"`. The fake token is in none of: `json.dumps(detail)`, the text of `status.json`, the text of `context/source.json`.
   - Run the tests before the change and keep the output for the `1 red:` Evidence line. Expected red: (a) and (b) fail on the unknown `git_env` argument or the missing key; (c) fails because the fake receives no `git_env` keyword (record it with `kwargs["git_env"]`, not `.get`). (d) passes before the change; it guards the leak after it.
   - `apps/backend/agents/handback/rerun.py`: apply D1.
   - `apps/web-server/server/routes/handback.py`: apply D2.
   - Verify by:
     ```
     V=/mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin
     env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server $V/python -m pytest -q -p no:cacheprovider tests/test_handback_rerun.py tests/test_handback_webhook.py
     PATH=$V:$PATH env -u PYTHONPATH $V/python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts
     $V/ruff format --check apps/backend apps/web-server scripts tests
     ```
     All pass; the ratchet says PASSED; the format check reports no file to reformat.

   Deps: none
   Traps:
   - PR #1799 (#1795) rewrites the first lines of `advance_to_fix` and its docstring, and edits both test files. If it has merged, rebase on `origin/dev` first; the D1 edit is the signature and the `_add_spec_worktree` call only. Work on #1798 (`_project_root` returning `None`) touches the `base_clone` line.
   - No secret in argv, logs or assertion messages: never print `git_env`. A real token must not be used; the tests set a fake one.
   - `.invalid` hosts fail at name resolution. If that is slow on the loaded machine, use `file:///nonexistent/o/r.git` for test (a) and keep `https://github.com/...` only as `clonedFrom` in the route tests, where no real fetch to it happens: in (d) the origin is the unreachable URL, not github.com.
   - The existing webhook tests call `advance_to_fix` through a recording `to_thread` and through fakes; keep `git_env` keyword-only so positional callers are unaffected, and check every caller with `grep -rn "advance_to_fix" apps tests`.
   - The ratchet runs only on committed changes. CI also runs `ruff format --check`. New test functions need `-> None` and typed arguments.
   - The machine is loaded: run only these two test files.

## Post-merge

1. Released with the next TFactory image. Nothing else.

## Tests

The step 1 commands: all pass, ratchet PASSED, format clean. Before the change, tests (a), (b) and (c) fail.

## Rollback

Revert the merge commit.

## Deviations

None yet.

## Evidence

## Review triage
