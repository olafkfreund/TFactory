---
status: approved
issue: 1652
author: Olaf Krasicki-Freund
---

# Intent: Optional APP_PROJECT_ROOTS allowlist for project registration paths

## Problem

In multi-user mode any org member can register a project at any directory the server process can reach: `POST /api/projects` and the MCP stdio `POST /api/mcp-stdio/projects` both accept a request-chosen local path. Phase 2 of Factory#3857 (TFactory#1651) kept that on purpose so nobody was locked out, and only protected paths inside another team's project. An operator who runs a shared portal has no way to confine registration to the directories meant for projects, and CodeQL keeps a path-injection alert open on registration for the same reason.

## Proposed outcome

- An operator can set `APP_PROJECT_ROOTS` to a comma-separated list of directories. While it is set, a multi-user caller can register a local path only when its canonical form (after `~`, `..` and symlinks are resolved) is one of those directories or below one. Anything else is refused with HTTP 403 and no path in the message.
- While it is unset or blank, registration behaves exactly as today.
- Local mode (`DISABLE_AUTH`) and the legacy full-access shared token are never restricted by it.
- The setting is documented next to the other portal path settings.

## Affected users and systems

- Operators of multi-user TFactory portals (opt-in; default unchanged).
- Org members and org API keys that register local paths through the REST route or the MCP stdio proxy.
- Code: `apps/web-server/server/routes/_specpath.py`, `routes/projects.py`, `mcp_stdio/router.py`, their tests, `.env.example`, `docs/environment-reference.md`.
- AIFactory and PFactory have the same pattern; they are separate issues and not part of this change.

## Constraints

- Unset must mean no behaviour change: no existing test may need editing to stay green.
- Must reuse the existing containment helper (`within_roots` / `contained_path`), which resolves before comparing, so the check and the CodeQL barrier stay in one place.
- Must fail closed: a set but unusable value (for example only unresolvable entries) restricts everything rather than nothing.
- Must not change who may register (role and claim checks stay as they are) or the order in which a foreign project is hidden (404).
- No Helm chart, cluster or factory-gitops change.

## Open questions

None. Decided in the spec: clone (`gitUrl`) registrations stay exempt because their target is server-owned, and the in-process agent tool `project_create` is out of scope.
