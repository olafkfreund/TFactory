"""The cockpit's recover, stop, reject and approve reach an ingested task (#1870)."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

_WEB_SERVER = Path(__file__).resolve().parents[1] / "apps" / "web-server"
if str(_WEB_SERVER) not in sys.path:
    sys.path.insert(0, str(_WEB_SERVER))

from agents import verify_dispatch  # noqa: E402
from server.database.engine import get_db  # noqa: E402
from server.routes import (  # noqa: E402
    execution,
    project_authz,
    tasks_worktree,
)

# Loaded before the fixture fakes the guards: its routes register the real ones.
importlib.import_module("server.routes.tfactory_tasks")


@pytest.fixture
def cockpit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Two visible projects and one hidden; ``spec(pid, sid)`` ingests a task."""
    projects = {p: {"path": str(tmp_path / "repos" / p)} for p in ("p1", "p2", "hid")}
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "0")
    for module in (execution, project_authz):
        monkeypatch.setattr(
            module,
            "load_projects" if module is execution else "_load_projects",
            lambda: projects,
        )
    monkeypatch.setattr(
        project_authz, "visible_project_ids", AsyncMock(return_value={"p1", "p2"})
    )
    monkeypatch.setattr(project_authz, "require_project_role", AsyncMock())
    # Never ask a real cluster: every Job reads as running.
    monkeypatch.setattr(
        verify_dispatch, "_probe_job", AsyncMock(return_value=(True, True, False))
    )

    def spec(pid: str = "p1", sid: str = "s1", status: str = "stalled") -> Path:
        path = tmp_path / "workspaces" / pid / "specs" / sid
        path.mkdir(parents=True)
        (path / "status.json").write_text(json.dumps({"status": status}))
        (path / ".worktree").mkdir()  # the SUT a rerun verifies against
        return path

    app = FastAPI()
    app.include_router(execution.router, prefix="/api/tasks")
    app.include_router(tasks_worktree.router, prefix="/api/tasks")

    def fake_db():  # the class itself would show its parameters to FastAPI
        return AsyncMock()

    app.dependency_overrides[get_db] = fake_db
    return TestClient(app), spec


def _read(spec_dir: Path) -> dict:
    return json.loads((spec_dir / "status.json").read_text())


@pytest.mark.parametrize("task_id", ["p1:s1", "s1"])
def test_recover_reruns_an_ingested_task(cockpit, task_id: str) -> None:
    client, spec = cockpit
    spec_dir = spec()

    answer = client.post(f"/api/tasks/{task_id}/recover", json={"source": "cockpit"})

    assert answer.status_code == 200, answer.text
    assert answer.json()["data"]["task_id"] == "p1:s1"
    assert _read(spec_dir)["status"] == "pending"
    assert _read(spec_dir)["rerun_count"] == 1
    # TFACTORY_AUTO_PLAN=0: the message must not claim a run started.
    assert "planner not started" in answer.json()["data"]["message"]


def test_recover_refuses_an_active_ingested_task(cockpit) -> None:
    client, spec = cockpit
    spec_dir = spec(status="generating")

    answer = client.post("/api/tasks/s1/recover", json={})

    assert answer.status_code == 409, answer.text
    assert _read(spec_dir) == {"status": "generating"}


@pytest.mark.parametrize(
    "action", ["recover", "apply-correction", "worktree/create-pr", "worktree/merge"]
)
def test_a_bare_id_never_picks_another_project(cockpit, action: str) -> None:
    client, spec = cockpit
    hidden = spec("hid")
    assert client.post(f"/api/tasks/s1/{action}", json={}).status_code == 404

    first, second = spec("p1"), spec("p2")
    assert client.post(f"/api/tasks/s1/{action}", json={}).status_code == 409
    for spec_dir in (hidden, first, second):
        assert _read(spec_dir) == {"status": "stalled"}


@pytest.mark.parametrize("task_id", ["p1:s1", "s1"])
def test_reject_is_refused_with_a_reason(cockpit, task_id: str) -> None:
    client, spec = cockpit
    spec_dir = spec(status="triaged")

    answer = client.post(f"/api/tasks/{task_id}/apply-correction", json={"x": 1})

    assert answer.status_code == 409, answer.text
    assert "nothing was changed" in answer.json()["detail"]
    assert _read(spec_dir) == {"status": "triaged"}


def test_reject_of_an_unknown_task_is_404(cockpit) -> None:
    client, _ = cockpit

    answer = client.post("/api/tasks/p1:nope/apply-correction")

    assert answer.status_code == 404
    assert answer.json()["detail"] == "Task/spec not found"  # not an unrouted 404


@pytest.mark.parametrize("task_id", ["p1:s1", "s1"])
@pytest.mark.parametrize("action", ["create-pr", "merge"])
def test_approve_is_refused_with_a_reason(cockpit, task_id: str, action: str) -> None:
    client, spec = cockpit
    spec(status="triaged")

    answer = client.post(f"/api/tasks/{task_id}/worktree/{action}", json={})

    assert answer.status_code == 200, answer.text
    assert answer.json()["success"] is False
    assert "POST /api/tfactory/tasks/{spec_id}/merge" in answer.json()["error"]


@pytest.mark.parametrize(("active", "code"), [(True, 409), (False, 404)])
def test_stop_says_it_cannot_end_a_verify_job(
    cockpit, monkeypatch: pytest.MonkeyPatch, active: bool, code: int
) -> None:
    client, spec = cockpit
    spec_dir = spec(status="generated")
    (spec_dir / verify_dispatch.SPEC_WORKER_REF_FILE).write_text(
        json.dumps({"kind": "k8s-job", "job_name": "j1"})
    )
    monkeypatch.setattr(
        verify_dispatch, "_probe_job", AsyncMock(return_value=(True, active, False))
    )

    answer = client.post("/api/tasks/s1/stop")

    assert answer.status_code == code, answer.text


def test_a_planner_task_keeps_its_own_path(cockpit, tmp_path: Path) -> None:
    client, spec = cockpit
    workspace = spec()
    planner = tmp_path / "repos" / "p1" / ".tfactory" / "specs" / "s1"
    planner.mkdir(parents=True)

    # A verify Job in the workspace of the same name is not the planner task's.
    (workspace / verify_dispatch.SPEC_WORKER_REF_FILE).write_text(
        json.dumps({"kind": "k8s-job", "job_name": "j1"})
    )
    for task_id in ("p1:s1", "s1"):
        assert client.post(f"/api/tasks/{task_id}/stop").status_code == 404

    for action in ("create-pr", "merge"):
        answer = client.post(f"/api/tasks/p1:s1/worktree/{action}", json={})
        assert "ingested" not in answer.text, answer.text
    # A bare id is refused as before: recover would reset the task to backlog.
    assert client.post("/api/tasks/s1/recover", json={}).status_code == 400
    assert not (planner / "test_plan.json").exists()

    answer = client.post("/api/tasks/p1:s1/recover", json={})

    assert answer.status_code == 200, answer.text
    assert answer.json()["data"]["newStatus"] == "backlog"
    assert _read(workspace) == {"status": "stalled"}


@pytest.mark.parametrize(
    "route", [tasks_worktree.create_pr_from_task, tasks_worktree.merge_worktree]
)
def test_a_call_without_a_request_keeps_the_old_answer_for_a_bare_id(
    cockpit, route
) -> None:
    """The MCP stdio proxy passes no request: a bare id is not resolved there."""
    _, spec = cockpit
    spec()

    answer = asyncio.run(route("s1"))

    assert "must include project ID" in answer["error"]
