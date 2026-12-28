---
status: approved
issue: 1988
spec: spec/2026-12-28-1988-pack-and-typed-numbers.md
tiers:
  1: "heavy - loosens a security guard at one spot"
  2: "standard - local parsing with a regression check"
reviewers:
  - agy (diff)   # the implementer's blind spots, above all in the guard
files:
  - intent/2026-12-28-1988-pack-and-typed-numbers.md
  - spec/2026-12-28-1988-pack-and-typed-numbers.md
  - plan/2026-12-28-1988-pack-and-typed-numbers.md
  - apps/web-server/server/fs_guard.py
  - apps/backend/agents/criterion_literals.py
  - tests/test_verify_workspace.py
  - tests/test_criterion_literals.py
  - CHANGELOG.md
dependencies: []
---

# Plan: a verify started from the portal runs again, and Java numbers count

Decided by the manager on the owner's pre-approval of 2026-12-23. The code was tried before this
plan was approved, because production is affected; it is committed only after the approval.

The guard lets a `.git` write pass when the real path lies in the server's own `tf-pack-…` or
`tf-restore-…` folder below the temporary folder. The number check removes digit separators and type
suffixes in code before it compares. Nothing else changes.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 A run that a request started is packed for its Job, and its result can be unpacked | `tests/test_verify_workspace.py` with the guard on | pre-merge |
| O2 A request still cannot write into `.git` of a project or task folder | `test_git_files_elsewhere_stay_refused` | pre-merge |
| O3 A number with a type suffix or digit separators counts as its value | `tests/test_criterion_literals.py` | pre-merge |

## Steps

1. `apps/web-server/server/fs_guard.py`: `_own_staging`, used in `_refused`. → `pytest tests/test_verify_workspace.py`
   Deps: none
   Traps: judge the real path, not the path as written
   Skills: none
2. `apps/backend/agents/criterion_literals.py`: `_DIGIT_SEPARATOR` and `_TYPED_NUMBER`; CHANGELOG. → `pytest tests/test_criterion_literals.py`
   Deps: none
   Traps: `0x1300L`, `money1300L` and comments must not count
   Skills: none

## Post-merge

1. Release as 0.15.1, then run one Java and one API verify from MCP.

## Tests

`pytest tests/test_verify_workspace.py tests/test_criterion_literals.py tests/test_literal_gate_waiver.py tests/test_deployment_admin_routes.py` → all pass.

## Rollback

Revert the commit. No data changes.

## Deviations

None yet.

## Evidence

- 1 red: `pytest tests/test_verify_workspace.py` on the guard of 0.15.0 → 1 failed, 168 passed
- 1: `pytest tests/test_verify_workspace.py` → 169 passed
- 2 red: `pytest tests/test_criterion_literals.py tests/test_literal_gate_waiver.py` on dev's code → 9 failed, 61 passed
- 2: `pytest tests/test_criterion_literals.py tests/test_literal_gate_waiver.py` → 70 passed
- 2: CHANGELOG.md
- O1: `pytest tests/test_verify_workspace.py` → 169 passed
- O2: `pytest tests/test_verify_workspace.py` → 169 passed
- O3: `pytest tests/test_criterion_literals.py` → pass, part of the 70 above

## Review triage

- agy-diff r1: 2 findings
- agy-diff r1 F1 `1e+5f` counts as 5, `0755L` as 755 => rejected: the same happens today without a suffix; such numbers do not occur in criteria
- agy-diff r1 F2 The hard link of a `.git` file is still refused and falls back to a copy => rejected: works as intended and is the safer way
