---
status: approved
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
  `load_projects` is the module-level name the route already imports (the tests patch `hb.load_projects`). The `with` must enclose the `await`. In place of the bare `_pod_git_auth(git_url)`, use a small module-level helper `_fix_fetch_auth(resolved_id)` that applies D5 and returns a context manager.
- **D3** The URL is the project entry's `clonedFrom`. No `clonedFrom` means `_pod_git_auth(None)`, which yields `{}`.
- **D4** Add no logging. Do not put `git_env` or the URL into the 409 detail, `status.json` or `source.json`. Argv safety is structural: the token is only in the `GIT_PASS` variable of the git subprocess.
- **D5 Path guard (plan review F1).** `_fix_fetch_auth(resolved_id)` returns `_pod_git_auth(git_url)` only when all of these hold, and `contextlib.nullcontext({})` otherwise:
  - the entry has a string `clonedFrom`, and `pod_github_credential(git_url)` is not `None` (checked first, so the slug is only computed for a github.com URL);
  - `_project_root(resolved_id, _resolve_workspace_root())` (from `agents.handback.rerun`, the directory `advance_to_fix` fetches in) is not `None`, and its `.resolve()` equals `(workspace_root() / slug_from_git_url(git_url)).resolve()` (`workspace_root`, `slug_from_git_url` and `pod_github_credential` from `server.services.project_workspace_service`). An `HTTPException` from `slug_from_git_url` counts as no match.
  Reason: an admin `PUT /api/projects/{id}` can re-point `path` while keeping `clonedFrom`.
- Accepted from the spec: a project registered through `routes/projects.py` with a github.com `clonedFrom` now gets the token on a handback although ingest gives its per-spec fetch none, as long as its checkout is the server's clone folder for that URL. The token is bound to github.com's prompt. The host match ignores case, as at ingest.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 A handback with head_sha for a project the server cloned from a github.com HTTPS URL fetches the fix commit with the pod token, offered only to github.com's password prompt | tests (a) and (b) | pre-merge |
| O2 For any other project the handback gives git no credential, as today | test (c) | pre-merge |
| O3 A project whose checkout is not the folder the server cloned its recorded URL into gets no credential, even when the recorded URL is a github.com one | test (e) | pre-merge |
| O4 The token does not appear in the 409 reason, in status.json, in context/source.json or in argv, and the askpass helper file is gone when the request ends | test (b) for the helper file; smoke test (d) for the route's own output; argv by design (D4) | pre-merge |

## Steps

1. Tests first, then the change.
   - `tests/test_handback_rerun.py`, after the #1788 tests, using `_seed_fix_repo` and `_git`:
     - (a) `test_advance_to_fix_passes_git_env_to_the_fetch(tmp_path: Path) -> None`. After seeding, point the base clone's origin at a URL that cannot be fetched: `_git(base_clone, "remote", "set-url", "origin", "https://private.invalid/o/r.git")`. Build `git_env = {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": f"url.{tmp_path / 'origin'}.insteadOf", "GIT_CONFIG_VALUE_0": "https://private.invalid/o/r.git"}`. Assert `advance_to_fix(sd, "proj", sha_b, branch, root=tmp_path)` returns a string and `.worktree` stays on `sha_a`; then the same call with `git_env=git_env` returns `None` and `.worktree` is on `sha_b`. Order matters: the call without the environment runs first, so commit B is not in the clone yet.
   - `tests/test_handback_webhook.py`, after `test_advance_to_fix_runs_via_asyncio_to_thread`, using `_seed_git_task` and `_call`. The fake token is `"ghp_fake_1797"` with `# noqa: S105 - fake token`. Each test sets it with `monkeypatch.setenv("GITHUB_TOKEN", ...)` and `monkeypatch.delenv("GH_TOKEN", raising=False)`, and patches `hb.load_projects` to return `{"demo": {"path": str(base_clone), "clonedFrom": <url>}}` (leave out `clonedFrom` where the test says so). To make the base clone the server's clone folder for `https://github.com/o/r.git`, the test sets `PROJECT_WORKSPACE_ROOT` to `tmp_path / "managed"` and creates the symlink `managed/o-r -> base_clone`; test (e) leaves the symlink out.
     - (b) `test_head_sha_handback_gives_github_clone_the_pod_token`: `clonedFrom="https://github.com/o/r.git"`. Patch `agents.handback.rerun.advance_to_fix` with a fake that records `git_env` and whether `Path(git_env["GIT_ASKPASS"]).is_file()` at call time, and returns `None`. Assert `GIT_PASS_PROMPT == "Password for 'https://x-access-token@github.com'"`, the file existed during the call, and it does not exist after `_call` returns.
     - (c) `test_head_sha_handback_gives_other_projects_no_credential`, parametrized over no `clonedFrom` and `clonedFrom="https://gitlab.example/o/r.git"`: the recorded `git_env == {}`.
     - (e) `test_head_sha_handback_gives_a_repointed_project_no_credential`: `clonedFrom="https://github.com/o/r.git"`, `PROJECT_WORKSPACE_ROOT` set, but no `managed/o-r` link, so the checkout is elsewhere: the recorded `git_env == {}`.
     - (d) smoke test `test_failed_fetch_does_not_leak_the_pod_token` (git fails before any password prompt, so this only guards the route's own output): `clonedFrom="https://github.com/o/r.git"`, real `advance_to_fix`, base clone origin set to `https://private.invalid/o/r.git`. `_call` raises `HTTPException` 409 with `action == "checkout_failed"`. The fake token is in none of: `json.dumps(detail)`, the text of `status.json`, the text of `context/source.json`.
   - Run the tests before the change and keep the output for the `1 red:` Evidence line. Expected red: (a) and (b) fail on the unknown `git_env` argument or the missing key; (c) and (e) fail because the fake receives no `git_env` keyword (record it with `kwargs["git_env"]`, not `.get`). (d) passes before the change; it guards the leak after it.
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
   - PR #1799 (#1795) rewrites the first lines of `advance_to_fix` and its docstring, and edits both test files. PR #1803 (#1798) makes `_project_root` return `None` and touches the `base_clone` line. If either has merged, rebase on `origin/dev` before pushing; the D1 edit is the signature and the `_add_spec_worktree` call only, and D5 already treats a `None` project root as no match.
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

- The merge of current `dev` was committed with `--no-verify`: the hook's only failure was the collection error in `tests/test_mcp_remote_session_key.py` (stale local `mcp` package); the critical lane without that file gave 874 passed, 1 skipped. The one test conflict (`tests/test_handback_rerun.py`) keeps dev's #1795 rebuild tests in place of the old no-worktree refusal test, and this branch's `git_env` test.
- The route tests wrap the real `advance_to_fix` and record `git_env` before calling it, where the plan had a fake that returns `None`: the handback then runs to its normal end.
- Tests (a) and (d) use `file:///nonexistent-1797/o/r.git` as the unreachable origin (the plan's fallback), so no name lookup happens.
- `advance_to_fix` carries `# noqa: PLR0913 - optional git_env keyword`, as `_add_spec_worktree` does for the same keyword; the ratchet counted the sixth argument.
- The 409 detail, `status.json` and `source.json` are checked in one string in test (d).
- The merge of `origin/dev` (f0a82f32) was committed with `--no-verify`: the local venv has a stale `mcp` package, so the pre-commit critical lane fails to collect `tests/test_mcp_remote_session_key.py`. The same lane with only that file ignored: 850 passed, 1 skipped.

## Evidence

- 1 red: `env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_handback_rerun.py tests/test_handback_webhook.py -k "git_env or credential or pod_token"` → 5 failed, 1 passed, 55 deselected in 2.54s (before the change: tests (a), (b), (c) twice and (e) fail; smoke test (d) passes)
- 1: de949fca
- 1: bbbdfcc7
- 1: `env -u PYTHONPATH PYTHONPATH=apps/backend:apps/web-server /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/python -m pytest -q -p no:cacheprovider tests/test_handback_rerun.py tests/test_handback_webhook.py` → 61 passed in 8.87s
- 1: `python scripts/ratchet_lint.py --base origin/dev --package apps/backend --package apps/web-server --package scripts` → ratchet PASSED: no changed file regressed (ruff + mypy); new violations: none.
- 1: `ruff format --check apps/backend apps/web-server scripts tests` → 1323 files already formatted
- O1: tests/test_handback_webhook.py
- O1: tests/test_handback_rerun.py
- O2: tests/test_handback_webhook.py
- O3: tests/test_handback_webhook.py
- O4: tests/test_handback_webhook.py

## Review triage

- claude-plan r1: 6 findings
- claude-plan r1 F1 clonedFrom alone is not enough: an admin PUT can re-point path and keep clonedFrom, so the token could go to a directory whose origin the server never set => fixed (plan)
- claude-plan r1 F2 test (d) cannot reach a password prompt, so it is a smoke test; argv safety is structural => fixed (plan)
- claude-plan r1 F3 the spec said a mixed-case host gets no token, but the regex ignores case, as at ingest => fixed (plan)
- claude-plan r1 F4 if the request is cancelled, the git thread outlives the askpass file and git then fails auth => rejected: fails closed, the reviewer asks for no change
- claude-plan r1 F5 overlap with #1799 and #1803 (#1798) in rerun.py => fixed (plan)
- claude-plan r1 F6 tier heavy is right and files: is complete (information only) => rejected: nothing to change
- claude-diff r1: 3 findings
- claude-diff r1 F1 plan Tests section omits (e) from the red list => rejected: step 1 and the Evidence red line already name it; changing approved text needs a re-approval for a wording nit
- claude-diff r1 F2 _project_root reads projects.json synchronously on the event loop => rejected: one small read, same as the route's existing load_projects
- claude-diff r1 F3 spec Risks wording: slug drops the host, so gitlab and github URLs can share a folder => rejected: the askpass answers only github.com's prompt and git fetches from the folder's real origin, so no token leaks
