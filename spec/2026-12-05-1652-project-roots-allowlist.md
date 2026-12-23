---
status: approved
issue: 1652
intent: intent/2026-12-05-1652-project-roots-allowlist.md
---

# Spec: Optional APP_PROJECT_ROOTS allowlist for project registration paths

## Design

**Setting.** `APP_PROJECT_ROOTS` is read from the process environment on every registration (no restart-time cache, same as `APP_FILE_BROWSE_ROOTS`). It is a comma-separated list, as the issue words it; entries are stripped and blank entries dropped. Entries should be absolute directories. Unset, empty or only blanks means "no allowlist".

**Helpers** in `apps/web-server/server/routes/_specpath.py`, next to `browse_roots()`:

- `project_roots() -> list[str]` returns the stripped, non-blank entries, unresolved.
- `allowed_project_path(path: str) -> str` returns `path` unchanged when `project_roots()` is empty, and otherwise returns `str(within_roots(path, roots, "allowed project roots", expand_user=True))`, the canonical path that passed the check.

Each caller replaces the request's path with that return value (`project.model_copy(update={"path": ...})`) before it calls `create_project`. `create_project` runs `mkdir(parents=True)` on the path it is given, and for a spelling such as `<missing>/../<root>/x` that would create `<missing>` outside the roots even though the canonical target is inside. Handing it the canonical path means the directory that is created is the one that was checked. With the allowlist unset the path is passed through byte for byte, so nothing changes.

`within_roots` already resolves the candidate (`~`, `..`, symlinks) before testing containment, resolves each root itself, skips a root it cannot resolve, and raises HTTP 403 `Access denied: path is outside the allowed project roots` without echoing the path. Returning the entries unresolved is deliberate: a value that is set but has no resolvable entry then matches nothing and refuses every path (fail closed), where resolving and dropping entries in `project_roots()` would have produced an empty list, which means "unrestricted".

A listed root does not have to exist yet. A path under a listed, missing root is accepted and registration creates it, as it does for any missing project directory today; the operator named that location. Roots are not checked with `is_dir()`.

**Where it is enforced.** Both multi-user entry points that take a request-chosen local path, inside their existing `if not is_service_principal(principal):` block and only on the local-path branch:

1. `add_project` in `apps/web-server/server/routes/projects.py` (REST `POST /api/projects`).
2. `proxy_add_project` in `apps/web-server/server/mcp_stdio/router.py` (`POST /api/mcp-stdio/projects`). It calls `create_project` directly and never passes through `add_project`, and org API keys reach it, so it needs the same call.

The check runs before the path is resolved for the parent-project lookup. It depends only on operator configuration, so a 403 from it reveals nothing about other teams' projects; a path inside the roots still goes on to the existing 404 hiding and claim checks unchanged.

**Who is exempt.**

- Local mode (`DISABLE_AUTH`) and the legacy shared token with `LEGACY_SHARED_TOKEN_FULL_ACCESS`: `is_service_principal` is true, the block is skipped. This is the issue's "local mode is unaffected".
- Clone registrations (`gitUrl`): the target is `workspace_root()/<slug>`, built by the server from a sanitised slug, not chosen by the caller. They stay exempt, so an operator does not have to repeat `PROJECT_WORKSPACE_ROOT` in the allowlist for clones to keep working.
- `create_project` itself and its service callers (`specs._clone_and_register_project`, tests): unchanged. The allowlist is a rule about request-chosen paths from multi-user principals, and `create_project` has no principal.

Org-scoped service keys (`scoped_service`) are multi-user principals, not service principals, and are restricted.

**Docs.** A commented `# APP_PROJECT_ROOTS=` line under `APP_FILE_BROWSE_ROOTS` in `.env.example`, and one row in the portal table of `docs/environment-reference.md`. The `browse_roots()` docstring ("`POST /projects` accepts any directory") stays: it is still true by default and its reasoning does not depend on the allowlist.

## Alternatives rejected

- **Enforce inside `create_project`.** One place instead of two, but it has no principal, so local mode and service callers would be restricted or it would need a new parameter threaded through every caller. Larger and riskier than two one-line calls.
- **Apply the allowlist to clone targets too.** Forces every operator who sets the variable to also list the workspace root, and protects nothing: the caller does not choose that path.
- **`os.pathsep` separator, like `APP_FILE_BROWSE_ROOTS`.** The issue specifies a comma list; the sibling AIFactory and PFactory changes follow the same wording. Cost: a directory name containing a comma cannot be listed. Accepted.
- **Resolve the roots in `project_roots()`.** Duplicates what `contained_path` does and fails open on an unresolvable value (see above).
- **Reuse `APP_FILE_BROWSE_ROOTS`.** It always includes `$HOME` and governs browsing, a different question; coupling them would change behaviour for operators who already set it.
- **A `Settings` field in `server/config.py`.** `APP_FILE_BROWSE_ROOTS` is read straight from the environment in the same file; following it keeps the change small and lets tests use `monkeypatch.setenv`.

## Risks

- An operator sets the variable and omits a directory people already use: new registrations there get 403. Existing registered projects are not re-checked and keep working. Fix is configuration, not code.
- A symlink swapped between the check and the directory creation is not defended against; that race exists for every registration today and needs filesystem access the caller does not have through the portal.
- A relative entry resolves against the server's working directory. Documented as "absolute directories"; not validated.
- The CodeQL alert may not close from this change alone: the default (unset) path still accepts any directory by design, and `create_project` re-derives the path from the request. Whether the alert closes can only be seen from the scan on the PR.
- Other teams are editing `projects.py` and `mcp_stdio/router.py` in this wave; the diff is a few lines in each, so conflicts are small but possible.

## Verification

- Unit: `project_roots()` parsing (unset, blanks, comma list) in `apps/web-server/tests/test_specpath.py`.
- Route, `tests/test_project_org_stamp.py`: unset accepts any path (existing test, untouched); set accepts a path under a root; set refuses a path outside, `root/../outside`, and a symlink under a root that points outside, each with 403, no path in the detail and no directory created; `missing/../root/x` is accepted and creates nothing outside the root; legacy-token principal and `DISABLE_AUTH` still accepted outside the roots; a `gitUrl` registration is accepted while the workspace root is not listed; with a listed root that does not exist, a path under it is accepted and a path beside it is refused.
- MCP proxy, `tests/test_mcp_stdio_authz.py`: a member key with `project:write` gets 403 outside the roots and 201 inside.
- Regression: `tests/test_project_authz_route_table.py`, `tests/test_mcp_stdio_authz.py` and `apps/web-server/tests/test_specpath.py` stay green with no edits to existing tests.
- `ruff check` and `ruff format --check` run by hand on the changed Python files (the pre-commit ruff hooks only cover `apps/backend/`); the violation count must not rise above the baseline.
