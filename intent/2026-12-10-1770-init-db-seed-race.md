---
status: approved
issue: 1770
author: olafkfreund
---

# Intent: concurrent init_db does not fail on the default user

## Problem

When auth is disabled, `init_db()` (`apps/web-server/server/database/engine.py`, around line 246) checks whether the `default` user exists and inserts it if not. Two workers starting at once can both see no row and both insert. The second insert fails with `UniqueViolationError ... users_pkey ... Key (id)=(default)`, and that worker's startup fails.

CI hit this twice on 2026-12-09: `tests/postgres/test_p1_alembic.py::test_concurrent_init_db_applies_migrations_once`, on PR #1769 (PG 16) and PR #1771 (PG 15). A rerun passed each time.

## Proposed outcome

- **O1.** When two `init_db()` calls race on seeding the default user, neither raises, and exactly one `default` user exists afterwards.
- **O2.** A single `init_db()` still creates the default user when it is missing and leaves an existing one unchanged.

## Affected users and systems

TFactory web-server startup with `DISABLE_AUTH` (local mode, CI postgres acceptance job). Multi-replica deployments that start pods together.

## Constraints

- Works on SQLite and PostgreSQL.
- No schema or migration change.

## Open questions

None.
