---
status: approved
issue: 1770
intent: intent/2026-12-10-1770-init-db-seed-race.md
---

# Spec: concurrent init_db does not fail on the default user

## Design

In `init_db()` (`apps/web-server/server/database/engine.py`, the `if settings.DISABLE_AUTH:` block), keep the existence check. Wrap the `session.add(...)` and `await session.commit()` in `try/except sqlalchemy.exc.IntegrityError`. On that error, `await session.rollback()` and log at info level that another worker created the default user. Any other exception still propagates.

This is dialect-neutral: both SQLite and asyncpg surface a duplicate primary key as `IntegrityError`.

## Alternatives rejected

- `INSERT ... ON CONFLICT DO NOTHING`: needs a dialect-specific `insert` for SQLite and PostgreSQL. More code for the same result.
- An advisory lock around the seed: the migration step already serialises migrations. Adding a lock for one row is heavier than tolerating the duplicate.

## Risks

- Catching `IntegrityError` could hide a different constraint failure on the users table. The only insert in the block is the fixed `default` row, so the only reachable duplicate is that primary key. The rollback leaves no partial state.

## Verification

- O1: a unit test makes the existence check miss a row that is already present (insert the default user, then force the check to see none), runs the seed and asserts no exception and one `default` row. The CI postgres test `test_concurrent_init_db_applies_migrations_once` keeps passing.
- O2: unit tests: missing user → created; existing user → unchanged.
