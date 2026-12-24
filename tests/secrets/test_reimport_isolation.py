"""reimport_crypto() must not leave evicted modules behind for later tests (#1835)."""

from __future__ import annotations

import importlib
import sys

import pytest

from tests.secrets.helpers import reimport_crypto, restored_modules

pytestmark = pytest.mark.secrets


def test_restored_modules_undoes_a_reimport(request: pytest.FixtureRequest) -> None:
    # The autouse fixture is what protects later tests; fail if it is unwired.
    assert "restore_reimported_modules" in request.fixturenames
    engine = importlib.import_module("server.database.engine")

    with restored_modules():
        reimport_crypto({})
        assert importlib.import_module("server.database.engine") is not engine

    assert sys.modules["server.database.engine"] is engine
    # monkeypatch.setattr("server.database.engine.x") walks these attributes.
    assert sys.modules["server"].database.engine is engine
