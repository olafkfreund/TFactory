---
status: approved
issue: 1837
tiers:
  1: "standard — local error handling in two lookups, with regression tests; auth and loop logic unchanged"
reviewers:
  - agy (plan)  # one read-only review of the draft; the step is not light
  - agy (diff)  # another provider than the implementer
files:
  - apps/web-server/server/routes/handback.py
  - apps/backend/agents/tools_pkg/tools/task_control.py
  - tests/test_handback_registry_refusal.py
  - tests/test_task_tools_registry_refusal.py
  - tests/test_mcp_stdio_authz.py
  - guides/aifactory-handback.md
  - CHANGELOG.md
  - plan/2026-12-23-1837-registry-refusal.md
dependencies: []
---

# Plan: an unusable project registry is a clear refusal (#1837)

## Why

Follow-up to #1798, whose intent (O1, O2) promises a 409 when `projects.json`
cannot be read or does not list the project. Still true on `dev` (33f28ef9):

- `routes/handback.py`, `aifactory_complete`: `load_projects()` is not guarded,
  so bad JSON, bad UTF-8, a directory or a number answers 500. An unlisted
  project with an existing task answers 404 "unknown task". Both happen before
  the #1798 refusal is reached.
- `task_control.py`, `_locate_local`: the registry reader raises
  `ProjectsFileError` through `task_rerun` (also `task_status`, `report_get`).

The #1798 tests did not see the first one because they patch `load_projects`.

AIFactory (`pfactory/tfactory_client.py`, read only) treats a 409 as a refusal:
it records `detail.reason`, and the task shows `handback_refused`. A 500 is only
logged. Neither marks the commit as sent, so a later attempt sends it again. It
reads `detail.reason`, so the existing 409 shape fits without a change there.

## Proposed outcome

- **O1.** A handback with an unreadable registry is answered 409 and writes nothing.
- **O2.** A handback for an existing task of an unlisted project is answered 409
  and writes nothing. A task that does not exist is still 404.
- **O3.** `task_rerun` with an unreadable registry returns an error result and
  writes nothing.

## Design

Decided by the manager on the owner's pre-approval of 2026-12-23.

- In `aifactory_complete`, catch `OSError` and `ValueError` around the first
  `load_projects()`, and treat a result that is not an object as unreadable.
- Only object entries are passed to `resolve_project_id`. Any other value (the
  `{"projects": [...]}` envelope, `{"x": null}`) lists no project, so it is a
  409 and not an `AttributeError`. One bad entry does not refuse the good ones.
- Unreadable: skip the lookup and the 404 test, answer 409. We cannot tell
  whether the task's project exists, so "unknown task" would be a guess.
- Readable: the 404 test on `status.json` stays. After it, a project that does
  not resolve is a 409.
- The 409 is `{"action": "checkout_failed", "reason", "task_id"}`, with the
  reason of `NoBaseCloneError`, the same answer #1798 gives. No new shape.
- In `_locate_local`, catch `ProjectsFileError` and return it as the error. This
  is the one place all three tools go through.
- Only the first registry lookup changes. #1853 and #1866 edit other parts of
  `handback.py`.

Rejected: an app-wide exception handler (it would change every route), and
switching the route to the backend reader (a different file and another org
filter).

Risk: the portal writes `projects.json` in place, so a handback that reads it
mid-write is now recorded as refused, where it was a logged 500. It is sent
again on the next attempt.

Limit: `_fix_fetch_auth` reads the registry a second time, unguarded. A file
that turns unreadable between the two reads still answers 500. Nothing is lost,
since the commit is not marked as sent. A file that stays bad is caught by the
first read, so no change for that here.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 | `test_handback_is_refused_409_and_writes_nothing` (unreadable cases) and `test_unreadable_registry_is_409_even_without_the_task` | pre-merge |
| O2 | the same test (`unlisted`, `envelope`, `junk-entry`) and `test_a_task_that_does_not_exist_is_still_404` | pre-merge |
| O3 | `test_task_tools_answer_an_error_result` (all three tools) | pre-merge |

## Steps

1. Fix both lookups, with tests and docs.
   - `apps/web-server/server/routes/handback.py`, `aifactory_complete`: as in Design.
   - `apps/backend/agents/tools_pkg/tools/task_control.py`, `_locate_local`:
     wrap `_find_tasks` in `try/except ProjectsFileError`.
   - `tests/test_task_tools_registry_refusal.py` (new): the MCP tools, without
     web-server imports, so a backend-only test run keeps them.
   - `tests/test_mcp_stdio_authz.py`,
     `test_handback_rejects_unregistered_disk_status`: expects 409, as the issue
     asks for an unlisted project, and an unchanged status file.
   - `tests/test_handback_registry_refusal.py` (new): the real registry readers,
     nothing about the registry patched.
   - `guides/aifactory-handback.md`, section D: one paragraph on the 409 and 404.
   - `CHANGELOG.md`, `## Unreleased` / `### Fixed`: one entry.
   - Verify with the commands under Tests.
   Deps: none
   Traps: run tests with a temporary HOME. `handback.py` already fails
   `ruff check` (I001) on `dev`; leave it.
   Skills: none

## Post-merge

1. None beyond the normal release.

## Tests

`HOME=$(mktemp -d) pytest tests/test_handback_registry_refusal.py tests/test_task_tools_registry_refusal.py tests/test_handback_*.py tests/test_mcp_task_control.py tests/test_mcp_projects_shape.py tests/test_bare_task_id.py`

Expected: all pass. Tried in a copy of `dev`: the new file gives 20 failed, 2
passed on the old code; the whole command gives 289 passed, 1 skipped with the fix.

## Rollback

Revert the commit. No data or format changes.

## Deviations

None yet.

## Evidence

- 1 red: `pytest tests/test_handback_registry_refusal.py tests/test_task_tools_registry_refusal.py` on the old code → 20 failed, 2 passed
- 1: `pytest tests/test_handback_registry_refusal.py tests/test_task_tools_registry_refusal.py tests/test_mcp_stdio_authz.py` → 89 passed
- 1: `pytest` on the handback, MCP, rerun, registry and task control test files → passed
- O1: `pytest tests/test_handback_registry_refusal.py` → passed
- O2: `pytest tests/test_handback_registry_refusal.py` → passed
- O3: `pytest tests/test_task_tools_registry_refusal.py` → passed

## Review triage

- agy-plan r1: 1 finding
- agy-plan r1 F1 a backend-only run would skip the task tool tests => fixed (9750872059)
- agy-diff r1: 3 findings
- agy-diff r1 F1 five other task tools still raise when called directly => rejected: outside the approved scope; the MCP server turns the error into a named error result
- agy-diff r1 F2 no test has a bad entry beside a good one => fixed (c079cb6136)
- agy-diff r1 F3 an unused import => fixed (c079cb6136)
