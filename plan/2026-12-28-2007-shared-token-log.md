---
status: approved
issue: 2007
tiers:
  1: "light - one log call and one test, the access decision is not touched"
reviewers:
  - agy (diff)   # the implementer's blind spots
files:
  - plan/2026-12-28-2007-shared-token-log.md
  - apps/web-server/server/routes/project_authz.py
  - tests/test_mcp_stdio_authz.py
  - CHANGELOG.md
dependencies: []
---

# Plan: the shared-token warning does not fill the log

Decided by the manager on the owner's pre-approval of 2026-12-23.

## Why

`check_project_access` logs `authz.legacy_token_bypass` for every project on every request with the shared
token. A service lists 66 projects every few seconds: 2112 lines in two minutes, and nothing else was visible.

## Proposed outcome

- **O1.** The warning appears at most once per project and clock hour, and again in the next hour.
- **O2.** Access with the shared token is the same as before.

## Design

A small function with `functools.lru_cache`, keyed by project and hour, holds the log call. The cache is
limited to 1024 entries, because one caller passes a project id from the request.

Rejected: a lower log level, because the use of the shared token must stay visible; one line per process,
because a long-running server would then hide that it is still used.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 once an hour per project | `tests/test_mcp_stdio_authz.py` | pre-merge |
| O2 same access | the same file | pre-merge |

## Steps

1. `apps/web-server/server/routes/project_authz.py`, the test, CHANGELOG → verify by `pytest tests/test_mcp_stdio_authz.py`
   Deps: none
   Traps: the cache is shared by all tests of a process, so the test clears it.
   Skills: none

## Tests

`tests/test_mcp_stdio_authz.py` and every test that names `project_authz`.

## Rollback

Revert the commit.

## Deviations

None yet.

## Evidence

- 1 red: `pytest tests/test_mcp_stdio_authz.py` without the hourly limit → 1 failed, 70 passed
- 1: `pytest tests/test_mcp_stdio_authz.py` → 71 passed
- 1: `pytest -n 6` over every root test that names `project_authz` → 742 passed, 2 warnings
- 1: `pytest -n 6 tests` in apps/web-server, the files that name it → 228 passed, 34 warnings, 1 error
- O1: `pytest tests/test_mcp_stdio_authz.py` → 71 passed
- O2: `pytest tests/test_mcp_stdio_authz.py` → 71 passed

## Review triage
