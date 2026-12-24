"""An unusable project registry is a clear refusal, read by the real readers (#1837)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

# Make apps/web-server importable for `server.routes`.
_WEB_SERVER = Path(__file__).parent.parent / "apps" / "web-server"
if str(_WEB_SERVER) not in sys.path:
    sys.path.insert(0, str(_WEB_SERVER))

from fastapi import HTTPException  # noqa: E402
from server.routes import handback as hb  # noqa: E402
from server.routes import projects as projects_routes  # noqa: E402

from tests.test_handback_project_root import (  # noqa: E402
    _snapshot,
    _write_registry,
)
from tests.test_handback_webhook import (  # noqa: E402
    _call,
    _env,  # noqa: F401 - autouse fixture: workspace root, AUTO_PLAN=0, route settings
)
from tests.test_handback_webhook import (  # noqa: E402
    _seed as _seed_route_task,
)

UNREADABLE = ("unreadable", "not-utf8", "directory", "number")


def _registry(root: Path, case: str, project_id: str) -> None:
    pf = root / "projects.json"
    if case == "directory":
        pf.unlink()
        pf.mkdir()
    elif case == "number":
        pf.write_text("5", encoding="utf-8")
    elif case == "envelope":
        pf.write_text('{"projects": [{"id": "demo"}]}', encoding="utf-8")
    elif case == "junk-entry":
        pf.write_text('{"x": null}', encoding="utf-8")
    else:
        _write_registry(root, case, project_id)


@pytest.fixture(autouse=True)
def _real_reader(_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo ``_env``'s patched ``load_projects``: read tmp_path/projects.json."""
    monkeypatch.setattr(hb, "load_projects", projects_routes.load_projects)
    settings = projects_routes.get_settings()
    monkeypatch.setattr(settings, "PROJECTS_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(settings, "PROJECTS_BACKEND", "json")


@pytest.mark.parametrize("case", (*UNREADABLE, "unlisted", "envelope", "junk-entry"))
async def test_handback_is_refused_409_and_writes_nothing(
    tmp_path: Path, case: str
) -> None:
    sd = _seed_route_task(tmp_path)
    _registry(tmp_path, case, "demo")
    before = _snapshot(sd)

    with pytest.raises(HTTPException) as exc:
        await _call()

    assert exc.value.status_code == 409
    assert exc.value.detail["action"] == "checkout_failed"
    assert exc.value.detail["task_id"] == "demo:001-login"
    assert "no base clone for project 'demo'" in exc.value.detail["reason"]
    assert _snapshot(sd) == before


async def test_a_bad_entry_does_not_refuse_the_projects_beside_it(
    tmp_path: Path,
) -> None:
    _seed_route_task(tmp_path, failures=())
    (tmp_path / "projects.json").write_text('{"x": null, "demo": {"name": "demo"}}')

    assert (await _call())["action"] == "passed"


@pytest.mark.parametrize("case", ("listed", "unlisted"))
async def test_a_task_that_does_not_exist_is_still_404(
    tmp_path: Path, case: str
) -> None:
    if case == "unlisted":
        _registry(tmp_path, case, "demo")

    with pytest.raises(HTTPException) as exc:
        await _call()

    assert exc.value.status_code == 404


async def test_unreadable_registry_is_409_even_without_the_task(
    tmp_path: Path,
) -> None:
    _registry(tmp_path, "unreadable", "demo")

    with pytest.raises(HTTPException) as exc:
        await _call()

    assert exc.value.status_code == 409
