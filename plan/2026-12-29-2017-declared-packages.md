---
status: approved
issue: 2017
tiers:
  1: "standard — one more check before a generated test is kept, with regression tests"
reviewers:
  - codex   # diff review: the check must not refuse tests that work in the project
files:
  - plan/2026-12-29-2017-declared-packages.md
  - apps/backend/agents/preflight_static.py
  - apps/backend/agents/gen_functional.py
  - frameworks/pytest/descriptor.yaml
  - tests/*.py
  - CHANGELOG.md
dependencies: []
---

# Plan: a committed test uses only what the project declares

## Why

TFactory committed a test with `import requests` to a project that declares only `pytest` and
`httpx`. After that, the project's own `pytest` stopped at collection and ran no test at all. The
instructions for API tests say to use `requests`, "already installed". It is installed in TFactory.

## Proposed outcome

- **O1.** A generated Python test that imports an HTTP client the project does not declare is
  refused before it is kept, and the reason names what to use.
- **O2.** The instructions for API tests ask for a declared client, or the standard library.
- **O3.** Tests that work in the project are not refused.

## Design

The check covers `requests` and `httpx`: TFactory's own environment adds these two to every project.
Any other undeclared package is missing in the test job as well, so such a test already fails there.

A client counts as declared when a `pyproject.toml`, `requirements*.txt`, `setup.cfg`, `setup.py` or
`Pipfile` of the project names it, down to two folders deep. `httpx` also comes with
`fastapi[standard]` and `fastapi[all]`. A project with none of these files has no Python environment
of its own to break, and is not checked.

Rejected: installing the project a second time and running every test there. It costs minutes for each
run and finds nothing more than this. Adding the package to the project: TFactory adds tests, and does
not change what the project depends on.

Risk: a client that comes only through another package is refused. The generator then uses the
standard library, which always works.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 an undeclared client is refused | `tests/test_declared_packages.py` | pre-merge |
| O2 the instructions ask for a declared client | `tests/test_declared_packages.py` | pre-merge |
| O3 a working test is kept | `tests/test_declared_packages.py` | pre-merge |

## Steps

1. `preflight_static.py`: `undeclared_client()`; `gen_functional.py`: the first guard; `frameworks/pytest/descriptor.yaml`: the API lane text → verify by `pytest tests/test_declared_packages.py tests/test_preflight_static.py tests/test_framework_registry.py`
   Deps: none
   Traps: only Python tests; the reason must reach the generator's next try.
   Skills: none

## Tests

The command of the step, then the whole suite in CI.

## Rollback

Revert the commit.

## Deviations

- Step 1: files in a `requirements/` folder, and files included with `-r`, count as well. Only a
  dependency entry counts, not every mention of the name.

## Evidence

- 1: `pytest tests/test_declared_packages.py tests/test_preflight_static.py tests/test_framework_registry.py tests/test_lang_registry_descriptors.py` → 153 passed
- 1: `pytest tests/test_gen_functional*.py` → 177 passed
- 1 red: `pytest tests/test_declared_packages.py on origin/dev` → ImportError, undeclared_client does not exist
- O1: tests/test_declared_packages.py
- O2: tests/test_declared_packages.py
- O3: tests/test_declared_packages.py

## Review triage

- codex r1: 7 findings
- codex r1 F1 [blocker] a comment counted as a declaration => fixed (apps/backend/agents/preflight_static.py)
- codex r1 F2 upper and lower case were different names => fixed (apps/backend/agents/preflight_static.py)
- codex r1 F3 the extras of fastapi as a table were missed => fixed (apps/backend/agents/preflight_static.py)
- codex r1 F4 an import for types only is refused => rejected: rare, and the generator then writes the test without it
- codex r1 F5 an import by name at run time is missed => rejected: generated tests do not import a client this way
- codex r1 F6 a linked folder outside the project was read => fixed (apps/backend/agents/preflight_static.py)
- codex r1 F7 included requirement files were missed => fixed (apps/backend/agents/preflight_static.py)
