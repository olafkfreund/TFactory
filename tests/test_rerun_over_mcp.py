"""``task_rerun`` against a server TFactory (#1999).

The real tool, HTTP client, proxy route and rerun core; only the network is an
in-process transport, and the planner is switched off.
"""

from __future__ import annotations

import importlib
import json
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from agents.tools_pkg import http_client
from agents.tools_pkg.tools import task_control
from fastapi import FastAPI

_WEB = Path(__file__).parent.parent / "apps" / "web-server"
if str(_WEB) not in sys.path:
    sys.path.insert(0, str(_WEB))

from server.config import get_settings  # noqa: E402
from server.database.engine import get_db  # noqa: E402
from server.routes import project_authz  # noqa: E402

# The package re-exports its APIRouter as ``router``; this is the module.
proxy = importlib.import_module("server.mcp_stdio.router")

_Tool = Callable[..., Awaitable[dict[str, Any]]]


@pytest.fixture
def audits(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    actions: list[str] = []

    async def audit(**kwargs: Any) -> None:
        actions.append(kwargs["action"])

    monkeypatch.setattr(proxy, "log_audit_event_bg", audit)
    return actions


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    projects = {"proj": {"name": "proj", "path": str(tmp_path / "co")}}
    (tmp_path / "co").mkdir()
    (tmp_path / "projects.json").write_text(json.dumps(projects))
    monkeypatch.setattr(project_authz, "_load_projects", lambda: projects)
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "0")
    return tmp_path


@pytest.fixture
async def rerun(
    root: Path, monkeypatch: pytest.MonkeyPatch, audits: list[str]
) -> AsyncIterator[_Tool]:
    """``task_rerun`` in cluster mode, its requests served by the real proxy."""
    app = FastAPI()
    app.include_router(proxy.router)

    def no_db() -> SimpleNamespace:
        return SimpleNamespace()

    app.dependency_overrides[get_db] = no_db
    settings = get_settings()
    monkeypatch.setattr(settings, "API_TOKEN", "test-token")
    monkeypatch.setattr(settings, "LEGACY_SHARED_TOKEN_FULL_ACCESS", True)
    monkeypatch.setenv("TFACTORY_API_URL", "http://tfactory.test")
    monkeypatch.setenv("TFACTORY_MCP_KEY", "test-token")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://tfactory.test"
    ) as client:

        async def get_client() -> httpx.AsyncClient:
            return client

        monkeypatch.setattr(http_client._state, "get_client", get_client)
        tools = {t.name: t.handler for t in task_control.create_task_control_tools()}
        yield tools["task_rerun"]


def _spec_dir(root: Path) -> Path:
    return root / "workspaces" / "proj" / "specs" / "001-x"


def _status(root: Path) -> dict[str, Any]:
    return json.loads((_spec_dir(root) / "status.json").read_text())


def _planner_task(root: Path, status: str, **extra: Any) -> None:
    spec_dir = _spec_dir(root)
    spec_dir.mkdir(parents=True)
    (spec_dir / "status.json").write_text(json.dumps({"status": status, **extra}))


def _ingested_task(root: Path, status: str) -> None:
    source = root / "src"
    source.mkdir()
    (source / "c.py").write_text("x = 1\n")
    task_control.create_spec_ingest_workspace(
        project_id="proj",
        spec_id="001-x",
        spec_text="# S\n\n## Acceptance Criteria\n- it works\n",
        root=root,
        schedule=False,
        project_root=str(source),
        target_paths=["c.py"],
    )
    (_spec_dir(root) / "status.json").write_text(
        json.dumps(_status(root) | {"status": status})
    )


@pytest.mark.parametrize("make", [_planner_task, _ingested_task])
async def test_rerun_runs_on_the_server(
    root: Path, rerun: _Tool, audits: list[str], make: Callable[[Path, str], None]
) -> None:
    make(root, "planner_failed")

    answer = await rerun({"task_id": "001-x", "project_id": "proj"})

    assert not answer.get("isError"), answer
    body = json.loads(answer["content"][0]["text"])
    assert (body["task_id"], body["rerun_count"], body["tree"]) == (
        "001-x",
        1,
        "cluster",
    )
    assert body["planner_scheduled"] is False
    assert "Planner not auto-fired" in body["note"]
    assert _status(root)["status"] == "pending"
    assert audits == ["mcp.task.rerun"]


@pytest.mark.parametrize("status", ["triaged", "triaged_empty"])
async def test_a_finished_result_is_refused_until_dismissed(
    root: Path, rerun: _Tool, audits: list[str], status: str
) -> None:
    _planner_task(root, status)

    answer = await rerun({"task_id": "proj:001-x"})

    assert answer["isError"] is True
    text = answer["content"][0]["text"]
    assert "HTTP 409" in text
    assert "dismiss it" in text
    assert "already active" not in text
    assert _status(root) == {"status": status}
    assert audits == []


async def test_a_dismissed_result_runs_again(root: Path, rerun: _Tool) -> None:
    _planner_task(root, "triaged", dismissed=True)

    answer = await rerun({"task_id": "001-x", "project_id": "proj"})

    assert not answer.get("isError"), answer
    assert _status(root)["status"] == "pending"


async def test_a_running_task_is_still_active(root: Path, rerun: _Tool) -> None:
    _planner_task(root, "executing")

    answer = await rerun({"task_id": "001-x", "project_id": "proj"})

    assert "Task is already active" in answer["content"][0]["text"]
    assert _status(root) == {"status": "executing"}


async def test_a_running_planner_is_not_a_finished_result(
    root: Path, rerun: _Tool, monkeypatch: pytest.MonkeyPatch
) -> None:
    _planner_task(root, "triaged")
    monkeypatch.setattr("agents.handback.rerun.planner_running", lambda _dir: True)

    answer = await rerun({"task_id": "001-x", "project_id": "proj"})

    assert "Task is already active" in answer["content"][0]["text"]
    assert _status(root) == {"status": "triaged"}


async def test_a_bare_task_id_is_looked_up_on_the_server(
    root: Path, rerun: _Tool
) -> None:
    _planner_task(root, "failed")

    answer = await rerun({"task_id": "001-x"})

    assert not answer.get("isError"), answer
    assert _status(root)["status"] == "pending"


@pytest.mark.parametrize("lane", ["browser", "api", "integration", "mutation"])
async def test_a_lane_the_server_cannot_take_is_refused(
    root: Path, rerun: _Tool, audits: list[str], lane: str
) -> None:
    _planner_task(root, "failed")

    answer = await rerun({"task_id": "001-x", "project_id": "proj", "lane": lane})

    assert answer["isError"] is True
    assert "leave lane out" in answer["content"][0]["text"]
    assert _status(root) == {"status": "failed"}
    assert audits == []


@pytest.mark.parametrize("lane", ["unit", "functional"])
async def test_the_default_lane_may_be_named(
    root: Path, rerun: _Tool, lane: str
) -> None:
    _planner_task(root, "failed")

    answer = await rerun({"task_id": "001-x", "project_id": "proj", "lane": lane})

    assert not answer.get("isError"), answer
    assert _status(root)["lane_progress"] == {"unit": "pending"}
