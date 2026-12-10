---
status: draft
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
- Wrap `session.add(User(...))` plus `await session.commit()` in `try/except IntegrityError` (`from sqlalchemy.exc import IntegrityError`). On it, `await session.rollback()` and `logger.info` that another worker created the default user. Do not catch anything else.
- No `ON CONFLICT`, no lock, no schema change.

## Done when

| Outcome | Proven by | When |
|---|---|---|
| O1 Two racing init_db calls do not raise and leave exactly one default user | tests/test_init_db_default_user.py race case | pre-merge |
| O2 A single init_db creates a missing default user and leaves an existing one unchanged | tests/test_init_db_default_user.py create and keep cases | pre-merge |

## Steps

1. `apps/web-server/server/database/engine.py`: apply the decision above. Add `tests/test_init_db_default_user.py` with three async tests against a temporary SQLite file database, with `DISABLE_AUTH` on and `MIGRATIONS_AUTO_APPLY` on:
   - create: no default user → after `init_db()` one exists.
   - keep: a default user with a changed `name` exists → after `init_db()` the name is unchanged.
   - race: run `init_db()` once so the row exists, then make the existence check return nothing (for example monkeypatch so the `select` result's `scalar_one_or_none()` gives `None`) and run `init_db()` again → no exception, still exactly one `default` row.

   Use the settings and engine fixtures the repo's other database tests use (see `tests/test_migration_lock.py`); reset any module-level engine so each test gets its own database.

   → verify by:
   ```bash
   cd apps/backend && PYTHONPATH=.:../web-server /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/pytest ../../tests/test_init_db_default_user.py ../../tests/test_migration_lock.py -q
   /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/ruff check apps/web-server/server/database/engine.py tests/test_init_db_default_user.py
   /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/ruff format --check apps/web-server/server/database/engine.py tests/test_init_db_default_user.py
   ```
   Red run: the race test before the engine change → fails with `IntegrityError`.
   Deps: none
   Traps:
   - Find how `tests/test_migration_lock.py` imports the web-server package and sets `PYTHONPATH`; copy that, do not guess.
   - Use `/mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin`; the worktree has no venv.
   - CI's `scripts/ratchet_lint.py --base origin/dev` fails net-new PLR0911/0912/0913/0915; keep `init_db` within them.

## Post-merge

None.

## Tests

The step's commands, then the full suite: `cd apps/backend && PYTHONPATH=. /mnt/code/Source-home/GitHub/TFactory/apps/backend/.venv/bin/pytest ../../tests -q -x --continue-on-collection-errors` (one known collection error from the stale `mcp` package).

## Rollback

Revert the commit.

## Deviations

None yet.

## Evidence

## Review triage
