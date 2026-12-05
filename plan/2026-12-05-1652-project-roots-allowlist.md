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
- Exempt: local mode (`DISABLE_AUTH`) and the legacy full-access shared token (both make `is_service_principal` true); clone registrations (`gitUrl`), whose target `workspace_root()/<slug>` is server-owned; `create_project` and its service callers, which are not edited.
- Fail closed: `project_roots()` returns the entries **unresolved**. `contained_path` resolves each root itself and skips one it cannot resolve, so a set value with no matching root refuses every path. Do not resolve or drop entries in `project_roots()`: an empty list means "unrestricted".
- Reuse `within_roots` (it is already a CodeQL path-injection barrier). No new containment logic, no `Settings` field, no chart change.
- Out of scope: the in-process agent tool `project_create` (`apps/backend/agents/tools_pkg/tools/task_control.py`, `tests/test_mcp_project_create.py`), which writes the backend workspace `projects.json` and is not a multi-user web entry point; the `browse_roots()` docstring; AIFactory and PFactory.

Run every test command from the repo root as
`env -u PYTHONPATH apps/backend/.venv/bin/python -m pytest -q -p no:cacheprovider <files>`.
In a worktree, `apps/backend/.venv` is a symlink to the main clone's venv; `apps/backend/.venv/bin/pytest` fails there with `ImportError: cannot import name '_console_main'` when the shell's `PYTHONPATH` points at a Nix pytest, hence `python -m pytest` with `PYTHONPATH` unset.

## Steps

1. `apps/web-server/server/routes/_specpath.py`, directly after `browse_roots()` (ends line 199, before the `# Allow-list for request-supplied values` comment at line 202): add two functions.
   - `project_roots() -> list[str]`: `[e.strip() for e in os.environ.get("APP_PROJECT_ROOTS", "").split(",") if e.strip()]`. One-line docstring: comma list, empty means no allowlist, entries left unresolved so an unusable value fails closed in `contained_path`.
   - `check_project_roots(path: object) -> None`: `roots = project_roots()`; if `roots`, call `within_roots(path, roots, "allowed project roots", expand_user=True)` and discard the result. Docstring: HTTP 403 when `APP_PROJECT_ROOTS` is set and the path is outside it; no-op when unset.
   `apps/web-server/tests/test_specpath.py`: add `project_roots` and `check_project_roots` to the import at lines 19-27 and append two tests after `test_browse_roots_env_not_registry` (line 136): (a) with `monkeypatch.delenv("APP_PROJECT_ROOTS", raising=False)` `project_roots() == []` and `check_project_roots("/etc")` returns `None`; with `setenv("APP_PROJECT_ROOTS", " , ")` still `[]`; with `f" {a} ,, {b} "` it is `[str(a), str(b)]`. (b) with the variable set to `tmp_path/"root"`: `check_project_roots(tmp_path/"root"/"p")` returns `None`; `tmp_path/"other"` raises `HTTPException` 403 whose detail contains neither `"other"` nor `str(tmp_path)`.
   → verify by `… -m pytest -q -p no:cacheprovider apps/web-server/tests/test_specpath.py` (all pass, 2 new).
   Deps: none
   Traps: `os`, `contextlib`, `Path`, `HTTPException` are already imported in `_specpath.py`; add no import. Separator is a comma, not `os.pathsep` (the neighbour `browse_roots` uses `os.pathsep`; do not copy that). `.github/codeql/custom-queries/PathInjectionSanitized.ql` lists barrier functions by name; do not rename `within_roots` or add the new names there.

2. `apps/web-server/server/routes/projects.py`:
   - line 41: add `check_project_roots` to the `from ._specpath import …` list (keep it sorted: `browse_roots, check_project_roots, safe_component, trusted_project_root, within_roots`).
   - `add_project`, the local branch at lines 639-641 (`else:` / comment / `target = project.path or ""`): after `target = project.path or ""` add `check_project_roots(target)`. It must stay inside the `else:` (not the `gitUrl` branch) and inside `if not is_service_principal(principal):` (line 630), and before `trusted_project_root` at line 642.
   `tests/test_project_org_stamp.py`: append tests that use the existing `env` fixture and the request shape of `test_add_project_stamps_creator_org_and_is_visible_under_enforce` (line 89): `req = SimpleNamespace(state=SimpleNamespace(user={"id": "solo"}))`, `env.run(lambda db: projects.add_project(body, req, db))`. Set the variable with `monkeypatch.setenv("APP_PROJECT_ROOTS", f"{tmp_path / 'roots'}, {tmp_path / 'more'}")` after `(tmp_path / "roots").mkdir()`.
     - under a root (`roots/proj`) → returns a project, `env.store[out["id"]]["org_id"] == "A"`.
     - parametrised refusals, each `pytest.raises(HTTPException)` with `status_code == 403`, `"allowed project roots" in detail`, `str(tmp_path) not in detail`, and the target directory not created: `tmp_path/"outside"`; `tmp_path/"roots"/".."/"outside"`; `tmp_path/"roots"/"link"/"x"` where `link` is a symlink to `tmp_path/"outside-target"` (create that directory and the symlink first).
     - nonexistent only root: `setenv("APP_PROJECT_ROOTS", str(tmp_path / "missing"))`, registering `tmp_path/"proj"` → 403 (set never means unrestricted).
     - legacy token: principal `{"id": "default", "is_legacy_token": True}` registering `tmp_path/"outside"` with the variable set → accepted (fixture has `LEGACY_SHARED_TOKEN_FULL_ACCESS=True`).
     - local mode: `monkeypatch.setattr(env.pa.get_settings(), "DISABLE_AUTH", True)`, principal `None`, outside path → accepted.
     - clone exempt: `monkeypatch.setenv("PROJECT_WORKSPACE_ROOT", str(tmp_path / "ws"))`, patch `server.services.project_workspace_service.clone_or_update` with an async fake returning an existing directory (pattern at line 119 of the same file), body `ProjectCreate(gitUrl="https://x/y.git")`, principal `{"id": "solo"}`, allowlist set to `tmp_path/"roots"` only → accepted.
   Do not edit the existing tests: `test_add_project_stamps_creator_org_and_is_visible_under_enforce` is the "unset → any path" case; add `monkeypatch.delenv("APP_PROJECT_ROOTS", raising=False)` only inside the new tests or not at all.
   → verify by `… -m pytest -q -p no:cacheprovider tests/test_project_org_stamp.py tests/test_project_authz_route_table.py`. Red first: write the refusal tests before the `projects.py` edit and record the failing run (`DID NOT RAISE`) for the Evidence `2 red:` line.
   Deps: 1
   Traps: `target` is annotated `Path | str` at line 631; pass it as is (`check_project_roots` takes `object`). Do not replace `trusted_project_root` at line 642 or reorder the parent lookup at 643-647: a path inside the roots must still reach the 404 hiding of a foreign project (`tests/test_mcp_stdio_authz.py::test_registration_hides_foreign_checkout_and_nested_path`). Do not touch `create_project` (line 651) or `_check_claim` (line 383). `tests/test_project_authz_route_table.py` pins the route table: add no route and no dependency. Other teams edit `projects.py` in this wave: change only these lines.

3. `apps/web-server/server/mcp_stdio/router.py`:
   - line 47: change `from server.routes._specpath import safe_component` to import `check_project_roots, safe_component`.
   - `proxy_add_project` (line 254): inside `if not is_service_principal(principal):` (line 272), as the first statement before `target = (` at line 273, add
     `if not project.gitUrl:` / `check_project_roots(project.path or "")`.
   `tests/test_mcp_stdio_authz.py`: append one test after `test_registration_requires_member_on_rest_and_stdio` (line 398), same client pattern: `env.set_key("member-a", scopes={"project:write"})`, `monkeypatch`-free env handling via `env.monkeypatch.setenv("APP_PROJECT_ROOTS", str(tmp_path / "roots"))` with `(tmp_path / "roots").mkdir()`; `POST /api/mcp-stdio/projects` with `{"path": str(tmp_path / "outside")}` and header `{"Authorization": "Bearer acw_member"}` → 403 and `not (tmp_path / "outside").exists()`; with `{"path": str(tmp_path / "roots" / "ok")}` → 201. Also assert the REST route in the same test: `env.current_principal["value"] = {"id": "member-a", "org_id": "A"}`, `POST /api/projects` outside → 403.
   → verify by `… -m pytest -q -p no:cacheprovider tests/test_mcp_stdio_authz.py tests/test_mcp_stdio_proxy.py tests/test_mcp_stdio_spec_tasks.py`. Red first: run the new test before the `router.py` edit and record the failure (201 instead of 403 on the stdio call) for the Evidence `3 red:` line.
   Deps: 1
   Traps: the fixture's `registered`/`save_projects` handling decides whether a successful 201 writes anywhere: read the `env` fixture (lines 23-200) first; if `save_projects` is not patched there, patch `server.routes.projects.save_projects` in the new test with `env.monkeypatch` so nothing is written to the real projects file. The legacy admin key path (`_LegacyAdminKey` → `is_legacy_token`) must stay unrestricted: the check stays inside the `if not is_service_principal` block. Leave the `# noqa: ASYNC240` expression at lines 273-277 as it is.

4. Docs.
   - `.env.example`: after line 347 (`# APP_FILE_BROWSE_ROOTS=…`) add
     `# APP_PROJECT_ROOTS=           # comma list of absolute dirs; when set, multi-user project registration only accepts local paths under them (unset: any path)`.
   - `docs/environment-reference.md`: after the `PROJECT_WORKSPACE_ROOT` row (line 478) add
     ``| `APP_PROJECT_ROOTS` | unset | No | — | Comma-separated absolute directories. When set, multi-user project registration (REST and MCP) only accepts local paths that resolve under one of them; clone registrations and local mode are unaffected. Unset: any path. | `server/routes/_specpath.py` |``
   → verify by `grep -n APP_PROJECT_ROOTS .env.example docs/environment-reference.md` (one line each) and the pre-commit run on commit.
   Deps: none
   Traps: `tests/test_scan_secrets.py` reads `.env.example`; keep the value empty. Keep the table's six columns.

Commit steps 1-3 as code with their tests (one commit or one per step), step 4 with them or separately; every commit goes through the pre-commit hooks (ruff, ruff-format, pytest, gitleaks). Never skip hooks.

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
`ruff check` and `ruff format --check` run in pre-commit on the changed files and pass.

## Rollback

Revert the PR's merge commit. No data, schema or configuration is migrated; an `APP_PROJECT_ROOTS` left set in an environment is then ignored.

## Deviations

None yet.

## Evidence

None yet.

## Review triage

None yet.
