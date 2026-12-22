"""Default user seeding during auth-disabled startup."""

import os
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest


def _init_db(db: Path, setup: str = "") -> subprocess.CompletedProcess[str]:
    code = f"""
import asyncio, sys
sys.path.insert(0, 'apps/web-server')
from server.database.engine import init_db
{setup}
asyncio.run(init_db())
"""
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=Path(__file__).resolve().parents[1],
        env={
            **os.environ,
            "DATABASE_URL": f"sqlite+aiosqlite:///{db}",
            "APP_MIGRATIONS_AUTO_APPLY": "true",
            "APP_DISABLE_AUTH": "true",
            "GRAPHITI_ENABLED": "false",
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.fixture
def seeded_db(tmp_path: Path) -> Path:
    db = tmp_path / "seed.db"
    result = _init_db(db)
    assert result.returncode == 0, result.stderr
    return db


def test_creates_default_user(seeded_db: Path) -> None:
    with sqlite3.connect(seeded_db) as conn:
        assert conn.execute("SELECT id FROM users").fetchall() == [("default",)]


def test_keeps_existing_default_user(seeded_db: Path) -> None:
    with sqlite3.connect(seeded_db) as conn:
        conn.execute("UPDATE users SET name='Renamed' WHERE id='default'")
    result = _init_db(seeded_db)
    assert result.returncode == 0, result.stderr
    with sqlite3.connect(seeded_db) as conn:
        assert conn.execute("SELECT name FROM users WHERE id='default'").fetchone() == (
            "Renamed",
        )


def test_default_user_race(seeded_db: Path) -> None:
    # Simulate the losing worker's initial read, before the winner committed.
    setup = """
from sqlalchemy import event, select
from sqlalchemy.orm import Session
from server.database.models import User

lookup = select(User).where(User.id == "default")
hidden = False
@event.listens_for(Session, "do_orm_execute")
def hide_default_once(state):
    global hidden
    if not hidden and state.statement.compare(lookup):
        state.statement = state.statement.where(False)
        print("simulated missing default")
        hidden = True
"""
    result = _init_db(seeded_db, setup)
    assert result.returncode == 0, result.stderr
    assert result.stdout.count("simulated missing default") == 1
    with sqlite3.connect(seeded_db) as conn:
        assert conn.execute("SELECT id FROM users").fetchall() == [("default",)]


def test_default_email_taken_by_other_user(seeded_db: Path) -> None:
    with sqlite3.connect(seeded_db) as conn:
        conn.execute("DELETE FROM users WHERE id='default'")
        conn.execute(
            "INSERT INTO users (id, email, password_hash, role, is_active) "
            "VALUES ('other', 'default@localhost', 'disabled', 'user', 1)"
        )
    result = _init_db(seeded_db)
    assert result.returncode != 0
    assert "sqlalchemy.exc.IntegrityError" in result.stderr
    with sqlite3.connect(seeded_db) as conn:
        assert conn.execute("SELECT id FROM users").fetchall() == [("other",)]
