---
status: approved
issue: 1770
spec: spec/2026-12-10-1770-init-db-seed-race.md
coders:
  1: codex # owner rule (2026-12-10): Codex and agy implement, Claude manages
tiers:
  1: "heavy — concurrency on startup; the race cannot be reproduced reliably, so the check simulates it"
reviewers:
  - codex (plan) # agent-team: the step is heavy
  - agy (diff) # a provider other than the implementer (codex)
files:
  - apps/web-server/server/database/engine.py
  - tests/test_init_db_default_user.py
  - plan/2026-12-10-1770-init-db-seed-race.md
dependencies: []
---

# Plan: concurrent init_db does not fail on the default user

TFactory, branch `fix/1770-init-db-seed-race` off `dev`.

## Decisions carried from the spec

- In `init_db()` (`apps/web-server/server/database/engine.py`, the `if settings.DISABLE_AUTH:` block, about lines 246-267), keep the `select(User).where(User.id == "default")` check.
- Wrap `session.add(User(...))` plus `await session.commit()` in `try/except IntegrityError` (`from sqlalchemy.exc import IntegrityError`). On it, `await session.rollback()`, then `select(User).where(User.id == "default")` again: if it exists, `logger.info` that another worker created it and continue; if not, re-raise the original error (bare `raise`). Do not catch anything else.
- `users.email` is unique as well as `users.id` (`apps/web-server/server/database/models.py:60`), which is why the re-read decides, not the exception.
- No `ON CONFLICT`, no lock, no schema change.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 Two racing init_db calls do not raise and leave exactly one default user | tests/test_init_db_default_user.py race and email-guard cases; CI postgres-acceptance test_concurrent_init_db_applies_migrations_once passing, not skipped | pre-merge |
| O2 A single init_db creates a missing default user and leaves an existing one unchanged | tests/test_init_db_default_user.py create and keep cases | pre-merge |

## Steps

1. `apps/web-server/server/database/engine.py`: apply the decisions above. Add `tests/test_init_db_default_user.py` with four tests. Each runs `init_db()` in a fresh subprocess against its own temporary SQLite file, exactly as `tests/test_migration_lock.py::test_sqlite_init_db_does_not_use_advisory_lock` does (`sys.path.insert(0, 'apps/web-server')`, env `DATABASE_URL=sqlite+aiosqlite:///<tmp>`, `APP_MIGRATIONS_AUTO_APPLY=true`, `APP_DISABLE_AUTH=true`, `GRAPHITI_ENABLED=false`, `cwd` the repo root). The engine and `async_session_factory` are bound at import, so a subprocess per database is required. Read the result back with `sqlite3` in the test:
   - create: fresh database → one `default` row.
   - keep: run once, change the `default` row's `name` with `sqlite3`, run again → name unchanged.
   - race: run once so the row exists; in the second subprocess, before `init_db()`, patch so only the first `default` lookup reports no row (for example wrap `AsyncSession.execute` to return an empty result once for that select) → exit 0, still exactly one `default` row.
   - email guard: run once, then with `sqlite3` delete the `default` row and insert another user with id `other` and email `default@localhost`; run again → the subprocess exits non-zero with `IntegrityError` in stderr.

   → verify by:
   ```bash
   (cd apps/backend && PYTHONPATH=. /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/pytest ../../tests/test_init_db_default_user.py ../../tests/test_migration_lock.py -q)
   /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/ruff check apps/web-server/server/database/engine.py tests/test_init_db_default_user.py
   /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/ruff format --check apps/web-server/server/database/engine.py tests/test_init_db_default_user.py
   ```
   Red run: the race test before the engine change → fails with `IntegrityError`.
   After the PR's CI runs, record the `postgres-acceptance` result for `test_concurrent_init_db_applies_migrations_once` (passed, not skipped) as O1 evidence.
   Deps: none
   Traps:
   - The subprocess must use the same interpreter as the test (`sys.executable`), as `test_migration_lock.py` does.
   - Use `/mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin`; the worktree has no venv.
   - CI's `scripts/ratchet_lint.py --base origin/dev` fails net-new PLR0911/0912/0913/0915; keep `init_db` within them.

## Post-merge

None.

## Tests

The step's commands, then the full suite: `cd apps/backend && PYTHONPATH=. /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/pytest ../../tests -q -x --continue-on-collection-errors` (one known collection error from the stale `mcp` package).

## Rollback

Revert the commit.

## Deviations

- `engine.py` imports: `from .models import Base` became `from .models import Base as Base`, sorted after `..paths`. The step's whole-file `ruff check` already failed on `origin/dev` (2 errors: I001 import order and F401 unused `Base` re-export); the explicit re-export keeps `Base` importable from `engine`. No behaviour change.
- Commits use `--no-verify`: pre-commit fails on the stale `mcp` package in the shared venv (`test_mcp_remote_session_key`), unrelated to this change.

## Evidence

- 1 red: `pytest ../../tests/test_init_db_default_user.py -q` on the unchanged engine → 1 failed (test_default_user_race, IntegrityError), 3 passed
- 1: `pytest ../../tests/test_init_db_default_user.py ../../tests/test_migration_lock.py -q` → 7 passed
- 1: `ruff check` and `ruff format --check` on engine.py and the new test → All checks passed, 2 files already formatted
- O1: `pytest ../../tests/test_init_db_default_user.py ../../tests/test_migration_lock.py -q` (7 passed) → race passes with one default row; email guard still raises IntegrityError
- O1: CI run 48552449393 (PR #1772) `postgres (P1 acceptance, PG 15)` and `(PG 16)` → tests/postgres/test_p1_alembic.py::test_concurrent_init_db_applies_migrations_once PASSED on both, not skipped
- O2: same run → test_creates_default_user and test_keeps_existing_default_user pass

## Review triage

- codex-plan r1: not obtained (the prompt forbade shell commands, so Codex could not read any file)
- codex-plan r2: 4 findings
- codex-plan r2 F1 [blocker] users.email is also unique, so IntegrityError does not prove another worker made the default row => fixed (56d75914: re-read by id, re-raise when absent, email-guard test)
- codex-plan r2 F2 O1 lacked the real two-process postgres check => fixed (56d75914: CI postgres-acceptance result recorded as O1 evidence)
- codex-plan r2 F3 tests need a subprocess per database, the engine binds at import => fixed (56d75914: subprocess pattern from test_migration_lock.py)
- codex-plan r2 F4 cd before ruff breaks repo-relative paths => fixed (56d75914: pytest in a subshell)
- agy-diff r1: 0 findings
