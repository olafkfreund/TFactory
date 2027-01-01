"""Every pytest worker has its own database, outside the home directory (#2073)."""

import os

import pytest


def test_this_worker_has_its_own_database() -> None:
    folder = os.environ.get("TFACTORY_TESTS_DB_DIR")
    if not folder:
        pytest.skip("the caller chose the database")
    worker = os.environ.get("PYTEST_XDIST_WORKER", "main")
    assert os.environ["DATABASE_URL"] == f"sqlite+aiosqlite:///{folder}/{worker}.db"
    assert "tfactory-tests-" in folder
