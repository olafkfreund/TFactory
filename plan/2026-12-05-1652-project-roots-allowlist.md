---
status: draft
issue: 1652
spec: spec/2026-12-05-1652-project-roots-allowlist.md
coders:
  1: claude # Fable-only wave: the team implementer takes the helper and its unit test.
  2: claude # Fable-only wave: depends on step 1, same implementer, same session.
  3: claude # Fable-only wave: depends on step 1, same implementer, same session.
  4: claude # Fable-only wave: documentation, same implementer.
tiers:
  1: "standard — small new parser and gate helper with a unit test; security outcome depends on the fail-closed shape"
  2: "heavy — access-control check on a multi-user route; a wrong branch silently leaves the path unrestricted"
  3: "heavy — the same access-control check on the MCP proxy, which bypasses add_project"
  4: "light — two documentation lines, checked by grep"
reviewers:
  - codex (plan) # Independent check that both entry points and the exemptions are covered before code is written.
  - codex (diff) # A provider other than the implementer checks the diff against this plan.
files:
  - apps/web-server/server/routes/_specpath.py
  - apps/web-server/server/routes/projects.py
  - apps/web-server/server/mcp_stdio/router.py
  - apps/web-server/tests/test_specpath.py
  - tests/test_project_org_stamp.py
  - tests/test_mcp_stdio_authz.py
  - .env.example
  - docs/environment-reference.md
  - plan/2026-12-05-1652-project-roots-allowlist.md
dependencies: []
---

# Plan: Optional APP_PROJECT_ROOTS allowlist for project registration paths

Approved decisions, complete enough to implement without the intent or spec:

- `APP_PROJECT_ROOTS` is an optional, comma-separated list of absolute directories, read from `os.environ` on every call. Entries are stripped; blanks are dropped. Unset, empty or all-blank means no allowlist and no behaviour change.
- When it is set, a multi-user caller may register a **local path** only if its canonical form (`~`, `..` and symlinks resolved) equals a root or lies below one. Otherwise HTTP 403 with detail `Access denied: path is outside the allowed project roots` and no path echoed.
- Enforced at both multi-user entry points, inside their existing `if not is_service_principal(principal):` block, on the local-path branch only: REST `add_project` and MCP stdio `proxy_add_project` (which calls `create_project` directly and bypasses `add_project`).
- The canonical path that passed the check replaces the request's path before `create_project` runs. `create_project` calls `mkdir(parents=True)` on the path it is given; for `<missing>/../<root>/x` that would create `<missing>` outside the roots although the canonical target is inside. With the allowlist unset the path is passed through unchanged.
- Exempt: local mode (`DISABLE_AUTH`) and the legacy full-access shared token (both make `is_service_principal` true); clone registrations (`gitUrl`), whose target `workspace_root()/<slug>` is server-owned; `create_project` and its service callers, which are not edited.
- Fail closed: `project_roots()` returns the entries **unresolved**. `contained_path` resolves each root itself and skips one it cannot resolve, so a set value with no resolvable entry refuses every path. Do not resolve or drop entries in `project_roots()`: an empty list means "unrestricted".
- A listed root need not exist: a path under a listed, missing root is accepted and created, like any missing project directory today. Roots are not checked with `is_dir()`.
- Reuse `within_roots` (it is already a CodeQL path-injection barrier). No new containment logic, no `Settings` field, no chart change.
- Out of scope: the in-process agent tool `project_create` (`apps/backend/agents/tools_pkg/tools/task_control.py`, `tests/test_mcp_project_create.py`), which writes the backend workspace `projects.json` and is not a multi-user web entry point; the `browse_roots()` docstring; a symlink swapped between check and creation; AIFactory and PFactory.

Commands, all from the repo root:

- Tests: `env -u PYTHONPATH apps/backend/.venv/bin/python -m pytest -q -p no:cacheprovider <files>`. In a worktree `apps/backend/.venv` is a symlink to the main clone's venv; `apps/backend/.venv/bin/pytest` fails there with `ImportError: cannot import name '_console_main'` when the shell's `PYTHONPATH` points at a Nix pytest, hence `python -m pytest` with `PYTHONPATH` unset.
- Lint: the pre-commit ruff hooks only match `^apps/backend/` (`.pre-commit-config.yaml:76-80`), so they do not see this change. Run by hand
  `apps/backend/.venv/bin/ruff check <changed .py files>` and `apps/backend/.venv/bin/ruff format --check <changed .py files>`.
  Baseline at `9780e493` for the six Python files in `files:`: `ruff check` reports exactly 1 error, a pre-existing `I001` (unsorted import block) in `apps/web-server/server/mcp_stdio/router.py`; `ruff format --check` reports all six formatted. After the change: still at most that one `I001`, and format clean. Do not run `--fix` on `router.py`; other teams edit it in this wave and CI's ratchet only requires that the count does not rise.

## Steps

1. `apps/web-server/server/routes/_specpath.py`, directly after `browse_roots()` (ends line 198, before the `# Allow-list for request-supplied values` comment at line 201): add two functions.
   - `project_roots() -> list[str]`: `[e.strip() for e in os.environ.get("APP_PROJECT_ROOTS", "").split(",") if e.strip()]`. One-line docstring: comma list, empty means no allowlist, entries left unresolved so an unresolvable value fails closed in `contained_path`.
   - `allowed_project_path(path: str) -> str`: `roots = project_roots()`; if not `roots` return `path` unchanged; otherwise `return str(within_roots(path, roots, "allowed project roots", expand_user=True))`. Docstring: the canonical path when `APP_PROJECT_ROOTS` is set and the path is inside it, HTTP 403 when outside, the input unchanged when unset; callers must register the returned path, not the one they passed in.
   `apps/web-server/tests/test_specpath.py`: add `project_roots` and `allowed_project_path` to the import at lines 19-27 and append two tests after `test_browse_roots_env_not_registry` (line 136):
   (a) with `monkeypatch.delenv("APP_PROJECT_ROOTS", raising=False)`: `project_roots() == []` and `allowed_project_path("~/x/../y") == "~/x/../y"` (unchanged, not resolved); with `setenv("APP_PROJECT_ROOTS", " , ")` still `[]`; with `f" {a} ,, {b} "` it is `[str(a), str(b)]`.
   (b) with the variable set to `tmp_path/"root"`: `allowed_project_path(str(tmp_path/"nope"/".."/"root"/"p")) == str((tmp_path/"root"/"p").resolve())`; `str(tmp_path/"other")` raises `HTTPException` 403 whose detail contains neither `"other"` nor `str(tmp_path)`.
   → verify by `… -m pytest -q -p no:cacheprovider apps/web-server/tests/test_specpath.py` (all pass, 2 new) and the lint commands on both files.
   Deps: none
   Traps: `os`, `contextlib`, `Path`, `HTTPException` are already imported in `_specpath.py`; add no import. Separator is a comma, not `os.pathsep` (the neighbour `browse_roots` uses `os.pathsep`; do not copy that). `.github/codeql/custom-queries/PathInjectionSanitized.ql:50-54,67` lists barrier functions by name; do not rename `within_roots` and do not add the new names there.

2. `apps/web-server/server/routes/projects.py`:
   - line 41: add `allowed_project_path` to the `from ._specpath import …` list, sorted first: `allowed_project_path, browse_roots, safe_component, trusted_project_root, within_roots`.
   - `add_project`, the local branch at lines 639-641 (`else:` / comment / `target = project.path or ""`): replace the line `target = project.path or ""` with
     `target = allowed_project_path(project.path or "")` followed by
     `project = project.model_copy(update={"path": target})`.
     Both lines stay inside the `else:` (not the `gitUrl` branch) and inside `if not is_service_principal(principal):` (line 630), before `trusted_project_root` at line 642. `create_project(project, org_id)` at line 648 then receives the checked path.
   `tests/test_project_org_stamp.py`: append tests that use the existing `env` fixture and the request shape of `test_add_project_stamps_creator_org_and_is_visible_under_enforce` (line 89): `req = SimpleNamespace(state=SimpleNamespace(user={"id": "solo"}))`, `env.run(lambda db: projects.add_project(body, req, db))`. Unless stated, set the variable with `monkeypatch.setenv("APP_PROJECT_ROOTS", f"{tmp_path / 'roots'}, {tmp_path / 'more'}")` after `(tmp_path / "roots").mkdir()`.
     - under a root (`roots/proj`) → returns a project, `env.store[out["id"]]["org_id"] == "A"`, stored `path == str((tmp_path/"roots"/"proj").resolve())`.
     - parametrised refusals, each `pytest.raises(HTTPException)` with `status_code == 403`, `"allowed project roots" in detail`, `str(tmp_path) not in detail`, and the target directory not created: `tmp_path/"outside"`; `tmp_path/"roots"/".."/"outside"`; `tmp_path/"roots"/"link"/"x"` where `link` is a symlink to `tmp_path/"outside-target"` (create that directory and the symlink first; assert `outside-target/x` does not exist).
     - canonical path carried: register `str(tmp_path/"ghost"/".."/"roots"/"p2")` → accepted, stored `path == str((tmp_path/"roots"/"p2").resolve())`, `(tmp_path/"roots"/"p2").is_dir()`, and `not (tmp_path/"ghost").exists()`. This is the regression for the review's blocker: without `model_copy` the registration succeeds but `ghost` is created.
     - listed root that does not exist: `setenv("APP_PROJECT_ROOTS", str(tmp_path / "missing"))`; `tmp_path/"missing"/"p"` → accepted; `tmp_path/"beside"` → 403.
     - legacy token: principal `{"id": "default", "is_legacy_token": True}` registering `tmp_path/"outside"` with the variable set → accepted (fixture has `LEGACY_SHARED_TOKEN_FULL_ACCESS=True`).
     - local mode: `monkeypatch.setattr(env.pa.get_settings(), "DISABLE_AUTH", True)`, principal `None`, outside path → accepted.
     - clone exempt: `monkeypatch.setenv("PROJECT_WORKSPACE_ROOT", str(tmp_path / "ws"))`, patch `server.services.project_workspace_service.clone_or_update` with an async fake returning an existing directory (pattern at lines 116-121 of the same file), body `ProjectCreate(gitUrl="https://x/y.git")`, principal `{"id": "solo"}`, allowlist set to `tmp_path/"roots"` only → accepted.
   Do not edit the existing tests: `test_add_project_stamps_creator_org_and_is_visible_under_enforce` is the "unset → any path" case.
   → verify by `… -m pytest -q -p no:cacheprovider tests/test_project_org_stamp.py tests/test_project_authz_route_table.py tests/test_mcp_stdio_authz.py` and the lint commands on both files. Red first: write the refusal tests and the `ghost` test before the `projects.py` edit and record the failing run (`DID NOT RAISE`) for the Evidence `2 red:` line.
   Deps: 1
   Traps: `target` is annotated `Path | str` at line 631; `allowed_project_path` returns `str`, which fits. `model_copy` does not re-run validators; that is intended. Do not replace `trusted_project_root` at line 642 or reorder the parent lookup at 643-647: a path inside the roots must still reach the 404 hiding of a foreign project (`tests/test_mcp_stdio_authz.py::test_registration_hides_foreign_checkout_and_nested_path`, run above). Do not touch `create_project` (line 651) or `_check_claim` (line 383). `tests/test_project_authz_route_table.py` pins the route table: add no route and no dependency. Other teams edit `projects.py` in this wave: change only these lines.

3. `apps/web-server/server/mcp_stdio/router.py`:
   - line 47: change `from server.routes._specpath import safe_component` to import `allowed_project_path, safe_component`.
   - `proxy_add_project` (line 254): inside `if not is_service_principal(principal):` (line 272), as the first statements before `target = (` at line 273, add
     `if not project.gitUrl:` with the body
     `project = project.model_copy(update={"path": allowed_project_path(project.path or "")})`.
     The existing `target = (…)` expression and `create_project(project, org_id)` at line 283 then use the checked path.
   `tests/test_mcp_stdio_authz.py`: append one test after `test_registration_requires_member_on_rest_and_stdio` (line 398), same client pattern, stdio route only: `env.set_key("member-a", scopes={"project:write"})`, `(tmp_path / "roots").mkdir()`, `env.monkeypatch.setenv("APP_PROJECT_ROOTS", str(tmp_path / "roots"))`; `POST /api/mcp-stdio/projects` with header `{"Authorization": "Bearer acw_member"}` and
     - `{"path": str(tmp_path / "outside")}` → 403 and `not (tmp_path / "outside").exists()`;
     - `{"path": str(tmp_path / "ghost" / ".." / "roots" / "ok")}` → 201, `(tmp_path/"roots"/"ok").is_dir()`, `not (tmp_path/"ghost").exists()`.
   → verify by `… -m pytest -q -p no:cacheprovider tests/test_mcp_stdio_authz.py tests/test_mcp_stdio_proxy.py tests/test_mcp_stdio_spec_tasks.py` and the lint commands on both files (`router.py`: still exactly the one baseline `I001`, nothing new). Red first: run the new test before the `router.py` edit and record the failure (201 instead of 403) for the Evidence `3 red:` line.
   Deps: 1
   Traps: read the `env` fixture (lines 23-200) first: `load_projects` is patched to the in-memory `registered` dict (line 113); if `save_projects` is not patched there, patch `server.routes.projects.save_projects` in the new test with `env.monkeypatch` so a 201 writes nothing to the real projects file. The legacy admin key (`_LegacyAdminKey` → `is_legacy_token`) must stay unrestricted: the check stays inside the `if not is_service_principal` block. Leave the `# noqa: ASYNC240` expression at lines 273-277 as it is. Keep the new long line within the formatter's width (let `ruff format` wrap it; check with `ruff format --check`).

4. Docs.
   - `.env.example`: after line 347 (`# APP_FILE_BROWSE_ROOTS=…`) add
     `# APP_PROJECT_ROOTS=           # comma list of absolute dirs; when set, multi-user project registration only accepts local paths under them (unset: any path)`.
   - `docs/environment-reference.md`: after the `PROJECT_WORKSPACE_ROOT` row (line 478) add
     ``| `APP_PROJECT_ROOTS` | unset | No | — | Comma-separated absolute directories. When set, multi-user project registration (REST and MCP) only accepts local paths that resolve under one of them; clone registrations and local mode are unaffected. Unset: any path. | `server/routes/_specpath.py` |``
   → verify by `grep -c APP_PROJECT_ROOTS .env.example docs/environment-reference.md` (1 each) and the pre-commit run on commit.
   Deps: none
   Traps: `tests/test_scan_secrets.py` reads `.env.example`; keep the value empty. Keep the table's six columns.

Commit steps 1-3 as code with their tests (one commit or one per step), step 4 with them or separately; every commit goes through the pre-commit hooks (pytest, gitleaks, whitespace). Never skip hooks.

## Post-merge

1. None required. The setting is opt-in; an operator who wants it sets `APP_PROJECT_ROOTS` in the portal environment (owner step, not part of this PR). Check on the PR whether the CodeQL path-injection alert on registration changed state; if it stays open with the variable unset by default, record that on the issue rather than widening this change.

## Tests

```
env -u PYTHONPATH apps/backend/.venv/bin/python -m pytest -q -p no:cacheprovider \
  tests/test_project_org_stamp.py apps/web-server/tests/test_specpath.py \
  tests/test_project_authz_route_table.py tests/test_mcp_stdio_authz.py \
  tests/test_mcp_stdio_proxy.py tests/test_mcp_stdio_spec_tasks.py
```

Expected: all pass. Baseline on `origin/dev` at `9780e493` for the first four files: 121 passed. No existing test is edited.

```
F="apps/web-server/server/routes/_specpath.py apps/web-server/server/routes/projects.py \
   apps/web-server/server/mcp_stdio/router.py apps/web-server/tests/test_specpath.py \
   tests/test_project_org_stamp.py tests/test_mcp_stdio_authz.py"
apps/backend/.venv/bin/ruff check $F          # expected: 1 error, the baseline I001 in router.py
apps/backend/.venv/bin/ruff format --check $F # expected: 6 files already formatted
```

## Rollback

Revert the PR's merge commit. No data, schema or configuration is migrated; an `APP_PROJECT_ROOTS` left set in an environment is then ignored.

## Draft review

Codex plan review, round 1 (`codex exec --sandbox read-only`, 2026-12-05): NOT READY, 4 findings, all checked against the code.

- F1 [blocker] CONFIRMED, fixed. The helper discarded the canonical path and `create_project` ran `mkdir(parents=True)` on the request's spelling, so `<missing>/../<root>/x` could create a directory outside the roots. The helper is now `allowed_project_path` and returns the canonical path; both routes register it (`model_copy`). Regression tests added in steps 2 and 3 (`ghost`). Spec revised and re-approved (`fb3c8169`, `73b1d713`).
- F2 [blocker] CONFIRMED in part. Confirmed: the "nonexistent only root" test proved nothing, and the spec's "no usable root refuses" wording was wrong for a root that merely does not exist. Fixed: the test now asserts both sides (under a missing root accepted, beside it refused) and the spec says a listed root need not exist. Rejected: requiring roots to be existing directories. A path under a missing listed root is still inside what the operator named, and registration already creates missing project directories; an `is_dir()` filter would add a "set but zero usable" state for no gain in confinement.
- F3 CONFIRMED, fixed. Step 3's test asserted the REST route, which needs step 2. The REST assertion is gone from step 3; step 2 covers REST.
- F4 CONFIRMED, fixed. The pre-commit ruff hooks only cover `apps/backend/`. The plan now gives explicit `ruff check` / `ruff format --check` commands and the measured baseline. Re-measured with the venv's ruff 0.15.17: one pre-existing `I001` in `router.py`, format clean on all six files (the reviewer's ruff 0.14.10 also reported format drift in `test_specpath.py`; not reproduced with the version CI uses from the venv).
- Reviewer's UNVERIFIED items: the 121-test baseline and the broken `pytest` launcher were both observed in this worktree before the draft; whether the CodeQL alert closes stays unverified until the PR scan.

ROUND2

## Deviations

None yet.

## Evidence

None yet.

## Review triage

None yet.
