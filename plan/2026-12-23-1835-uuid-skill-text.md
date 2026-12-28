---
status: approved
issue: 1835
tiers:
  1: "standard — test-only isolation fix in three files, with a regression test"
  2: "light — one sentence in two skill files and one changelog line"
reviewers:
  - agy (plan)  # read-only review of the draft; step 1 is not light
  - agy (diff)  # another provider than the implementer
files:
  - tests/secrets/helpers.py
  - tests/secrets/conftest.py
  - tests/secrets/test_reimport_isolation.py  # new
  - .claude/skills/handover-to-tfactory/SKILL.md
  - companion-skills/aifactory-handover-to-tfactory/SKILL.md
  - CHANGELOG.md
  - plan/2026-12-23-1835-uuid-skill-text.md
dependencies: []
---

# Plan: handover skills state the UUID rule; one test no longer depends on order (#1835)

## Why

1. Since #1831 `project_create` refuses a new project id that is not a UUID. The
   two handover skills that call it do not say so. The guide
   (`guides/handover-to-tfactory-skill.md`) and the tool description already do.
2. `test_terminal_creation_requires_project_admin` passes alone and fails with
   `404 Project not found` after `tests/obs/test_p6_main_wiring.py` and
   `tests/secrets/test_p2_rotation.py` (the files are named in PR #1831).

Root cause of 2: `reimport_crypto()` in `tests/secrets/helpers.py` removes
`server.database`, `server.database.engine` and `server.crypto*` from
`sys.modules` and never puts them back. The parent package attributes keep the
old modules. The victim test patches `async_session_factory` through those
attributes, but `require_project_role` imports the module again and gets a fresh,
unpatched one. It then reads the default database, not the test database. The obs
test is needed only because it imports the whole app first.

## Proposed outcome

- **O1.** Both handover skills say the project id must be a UUID.
- **O2.** The terminal test passes alone and in the failing order.

## Design

Decided by the manager on the owner's pre-approval of 2026-12-23:

- Fix the leak at its source, not the victim test. A context manager
  `restored_modules()` in `tests/secrets/helpers.py` saves the modules in
  `_MODULES_TO_EVICT` that are loaded, and puts them back in `sys.modules` and on
  their parent packages. An autouse fixture in `tests/secrets/conftest.py` wraps
  every test of that folder in it. No product code changes.
- Rejected: patching the victim test (the next test that patches the database
  would fail the same way); restoring inside `reimport_crypto` (callers need the
  fresh modules during the test).
- Out of scope: `tests/postgres/test_p1_driver.py` evicts the same way, but it
  only runs with a Postgres server, in its own CI job. `reimport_crypto` also
  leaves `KMS_*` in `os.environ`; that does not cause this failure.
- Risk: a secrets test that relied on a reload made by an earlier test would now
  fail. None does: `tests/secrets` passes.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 Both skills state the UUID rule | `grep -c "must be a UUID" .claude/skills/handover-to-tfactory/SKILL.md companion-skills/aifactory-handover-to-tfactory/SKILL.md` gives 1 each | pre-merge |
| O2 The terminal test passes alone and in the failing order | the pytest commands of step 1 | pre-merge |

No test is added for O1: the change is one sentence of text, and the grep is
enough.

## Steps

1. Isolate the reload. Add `tests/secrets/test_reimport_isolation.py`: inside
   `restored_modules()` call `reimport_crypto({})`; afterwards
   `sys.modules["server.database.engine"]` and `server.database.engine` are the
   original module. It also asserts that
   `restore_reimported_modules` is in `request.fixturenames`, so it fails if the
   autouse fixture is removed. Mark it `secrets`. Then add `restored_modules()` to
   `helpers.py` and the autouse fixture `restore_reimported_modules` to
   `conftest.py` → verify by, with a temporary `HOME`,
   `pytest tests/secrets/test_reimport_isolation.py tests/test_mcp_stdio_authz.py::test_terminal_creation_requires_project_admin`
   and
   `pytest tests/obs/test_p6_main_wiring.py tests/secrets/test_p2_rotation.py tests/test_mcp_stdio_authz.py::test_terminal_creation_requires_project_admin`
   (the second fails before the change), then the terminal test on its own and
   the whole of `pytest tests/secrets`, because the fixture touches every test
   there. `restored_modules()` puts all saved modules back first and only then
   sets each one on its parent, so the order of the list does not matter.
   Deps: none
   Traps: run each pytest with a temporary `HOME`
   Skills: none
2. In both `SKILL.md` files, after the `project_create` call in step 2, add:
   "The id must be a UUID. Put a readable label in the name." Add one line under
   `## Unreleased` / `### Fixed` in `CHANGELOG.md`
   → verify by the grep of O1 and `pytest tests/test_skills.py`.
   Deps: none
   Traps: keep the changelog hunk to one line
   Skills: none

## Rollback

Revert the commit. Only test support and text change.

## Evidence

- 1: `pytest tests/secrets/test_reimport_isolation.py tests/test_skills.py <terminal test>` → 52 passed
- 1: `pytest tests/obs/test_p6_main_wiring.py tests/secrets/test_p2_rotation.py <terminal test>` → 8 passed (1 failed, 7 passed before the change)
- 1: `pytest <terminal test>` → 1 passed
- 1: `pytest tests/secrets` → 18 passed, 6 skipped
- 2: `pytest tests/test_skills.py` → passed
- O1: `grep -c "must be a UUID"` on both skills → 1 each
- O2: `pytest tests/obs/test_p6_main_wiring.py tests/secrets/test_p2_rotation.py <terminal test>` → 8 passed

## Review triage

- agy-plan r1: 3 findings
- agy-plan r1 F1 no command runs the terminal test alone or the whole secrets folder => fixed (cd6f0aa4a1)
- agy-plan r1 F2 the restore order of parents and children is not stated => fixed (cd6f0aa4a1)
- agy-plan r1 F3 O1 has a grep and no test => rejected: the change is one sentence of text, and the grep fails without it
- agy-diff r1: 0 findings
