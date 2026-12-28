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

The web tests ran as a whole folder. In a selection of only the files that name `project_authz`,
`test_codeql_1428_barriers.py` cannot import `core`; dev gives the same error.

The log call stays where it was and a small dictionary (cleared at 1024 entries) decides, instead of a function
with `lru_cache` that holds the call: moving the line made CodeQL report again what was dismissed as alert 2003.

## Evidence

- 1 red: `pytest tests/test_mcp_stdio_authz.py` without the hourly limit → 1 failed, 70 passed
- 1: `pytest tests/test_mcp_stdio_authz.py` → 71 passed
- 1: `pytest -n 6` over every root test that names `project_authz` → 742 passed, 4 warnings
- 1: `pytest -n 6 tests` in apps/web-server, the whole folder → 625 passed, 1 xfailed, 89 warnings
- O1: `pytest tests/test_mcp_stdio_authz.py` → 71 passed
- O2: `pytest tests/test_mcp_stdio_authz.py` → 71 passed

## Review triage

- agy-diff r1: 2 findings
- agy-diff r1 F1 An error in the web tests is not explained => fixed (plan/2026-12-28-2007-shared-token-log.md)
- agy-diff r1 F2 The test does not clear the cache afterwards => rejected: its keys are hours of 1970, which no real clock gives, and every later test of this log clears it first
- agy-diff r2: 0 findings
