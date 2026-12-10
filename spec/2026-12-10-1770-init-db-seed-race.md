---
status: approved
issue: 1770
intent: intent/2026-12-10-1770-init-db-seed-race.md
---

# Spec: concurrent init_db does not fail on the default user

## Design

In `init_db()` (`apps/web-server/server/database/engine.py`, the `if settings.DISABLE_AUTH:` block), keep the existence check. Wrap the `session.add(...)` and `await session.commit()` in `try/except sqlalchemy.exc.IntegrityError`. On that error, `await session.rollback()` and read the `default` user by id again:

- it exists → another worker created it; log at info level and continue;
- it does not exist → the error was something else (for example another user already owns `default@localhost`, since `users.email` is unique too); re-raise the original error, as today.

Any other exception still propagates.

This is dialect-neutral: both SQLite and asyncpg surface a duplicate primary key as `IntegrityError`.

## Alternatives rejected

- `INSERT ... ON CONFLICT DO NOTHING`: needs a dialect-specific `insert` for SQLite and PostgreSQL. More code for the same result.
- An advisory lock around the seed: the migration step already serialises migrations. Adding a lock for one row is heavier than tolerating the duplicate.

## Risks

- Catching `IntegrityError` could hide a different constraint failure on the users table, such as the unique `email`. The re-read by id settles it: startup continues only when the `default` row exists. The rollback leaves no partial state.

## Verification

- O1: a unit test makes the first existence check miss a row that is already present, runs the seed and asserts no exception and one `default` row. The CI `postgres-acceptance` job runs `test_concurrent_init_db_applies_migrations_once` (two processes, real concurrency), passing and not skipped.
- O1 (guard): another user owns `default@localhost` and no `default` row exists → `init_db()` still raises `IntegrityError`.
- O2: unit tests: missing user → created; existing user → unchanged.
