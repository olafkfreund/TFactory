"""A task id without a project never reaches another project's task (#1844).

"proj" and "other" both have "spec1". A re-ingest of proj's is killed after its
folder moved aside, so only other's folder is left.
"""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import shutil
import sys
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agents import task_lock
from agents.tools_pkg.tools import task_control
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from tests import test_task_lock as lock_tests

_WEB = Path(__file__).parent.parent / "apps" / "web-server"
if str(_WEB) not in sys.path:
    sys.path.insert(0, str(_WEB))

from server.config import get_settings  # noqa: E402
from server.database.engine import get_db  # noqa: E402
from server.routes import (  # noqa: E402
    execution,
    project_authz,
    tasks,
    tasks_worktree,
    tfactory_tasks,
)

_SPEC = "# S\n\n## Acceptance Criteria\n- it works\n"
_SECRET = "only-in-other"


def _dir(root: Path, project: str) -> Path:
    return root / "workspaces" / project / "specs" / "spec1"


def _ingest(root: Path, project: str, **kwargs: Any) -> None:
    source = root / f"src-{project}"
    source.mkdir(exist_ok=True)
    (source / "c.py").write_text("x = 1\n")
    task_control.create_spec_ingest_workspace(
        project_id=project,
        spec_id="spec1",
        spec_text=_SPEC,
        root=root,
        schedule=False,
        project_root=str(source),
        **kwargs,
    )


def _killed_ingest(root: Path) -> None:
    move = task_control._move_attempt

    def move_and_die(*args: Any) -> None:
        move(*args)
        os._exit(9)

    task_control._move_attempt = move_and_die
    _ingest(root, "proj", target_paths=["new"])


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))
    projects = {
        p: {"name": p, "path": str(tmp_path / f"co-{p}")} for p in ("proj", "other")
    }
    (tmp_path / "projects.json").write_text(json.dumps(projects))
    for module in (project_authz, execution, tasks, tfactory_tasks, tasks_worktree):
        for name in ("_load_projects", "load_projects"):
            if hasattr(module, name):
                monkeypatch.setattr(module, name, lambda: projects)
    monkeypatch.setattr(get_settings(), "DISABLE_AUTH", True)
    for project in projects:
        _ingest(tmp_path, project, target_paths=["old"])
        status_file = _dir(tmp_path, project) / "status.json"
        status = json.loads(status_file.read_text())
        status |= {"status": "planner_failed", "phase": "stopped", "note": project}
        status_file.write_text(json.dumps(status))
    findings = _dir(tmp_path, "other") / "findings"
    findings.mkdir(exist_ok=True)
    (findings / "triage_report.md").write_text(_SECRET)
    (findings / "triage_report.json").write_text(json.dumps({"x": _SECRET}))
    return tmp_path


@pytest.fixture
def replaced(root: Path) -> Path:
    """proj's replacement was killed: its marker stays, its folder is absent."""
    child = multiprocessing.get_context("fork").Process(
        target=_killed_ingest, args=(root,)
    )
    child.start()
    child.join(60)
    assert child.exitcode == 9
    assert not _dir(root, "proj").exists()
    assert task_lock.read_marker(_dir(root, "proj"))["done"] is False
    return root


@pytest.fixture
def client() -> Iterator[TestClient]:
    app = FastAPI()
    app.include_router(tasks.router, prefix="/api/tasks")
    app.include_router(tasks_worktree.router, prefix="/api/tasks")
    app.include_router(execution.router, prefix="/api/tasks")
    app.include_router(tfactory_tasks.router, prefix="/api/tfactory/tasks")

    def no_db() -> SimpleNamespace:
        return SimpleNamespace()

    app.dependency_overrides[get_db] = no_db
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def nothing_runs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Names of the background work and git merges that were started."""
    started: list[str] = []
    for target in (
        "agents.planner.schedule_planner",
        "agents.planner.stop_planner",
        "agents.handback.rerun.rerun_pipeline",
        "server.routes.tfactory_tasks.merge_accepted_tests",
        "subprocess.run",
    ):
        monkeypatch.setattr(target, lambda *_a, _t=target, **_k: started.append(_t))
    return started


def _snapshot(folder: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(folder)): p.read_bytes()
        for p in folder.rglob("*")
        if p.is_file()
    }


# ── O1: actions ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("DELETE", "/api/tasks/spec1"),
        ("POST", "/api/tasks/spec1/stop"),
        ("POST", "/api/tasks/spec1/recover"),
        ("POST", "/api/tasks/spec1/worktree/merge"),
        ("POST", "/api/tfactory/tasks/spec1/merge"),
        ("POST", "/api/tfactory/tasks/spec1/dismiss"),
        ("POST", "/api/tfactory/tasks/spec1/rerun"),
    ],
)
def test_a_bare_action_is_refused(
    replaced: Path,
    client: TestClient,
    nothing_runs: list[str],
    method: str,
    path: str,
) -> None:
    before = _snapshot(_dir(replaced, "other"))
    answer = client.request(method, path, json={} if method == "POST" else None)
    assert answer.status_code == 409, answer.text
    assert "Specify project_id" in answer.json()["detail"]
    assert nothing_runs == []
    assert _snapshot(_dir(replaced, "other")) == before


async def test_the_local_mcp_rerun_asks_for_the_project(
    replaced: Path, nothing_runs: list[str]
) -> None:
    before = _snapshot(_dir(replaced, "other"))
    tools = {t.name: t.handler for t in task_control.create_task_control_tools()}
    answer = await tools["task_rerun"]({"task_id": "spec1"})
    assert "pass project_id" in str(answer)
    assert nothing_runs == []
    assert _snapshot(_dir(replaced, "other")) == before


async def test_a_direct_delete_is_refused(replaced: Path) -> None:
    with pytest.raises(HTTPException) as exc:
        await tasks.delete_task("spec1")  # no request: its own lookup
    assert exc.value.status_code == 409
    assert _dir(replaced, "other").is_dir()


@pytest.mark.parametrize(
    ("method", "path"), [("DELETE", ""), ("POST", "/stop")], ids=["delete", "stop"]
)
def test_one_request_acts_on_the_project_that_was_authorized(
    root: Path,
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
) -> None:
    """proj is the only holder when access is checked; then only other is."""
    kept = _dir(root, "other").rename(root / "kept")
    stopped = []
    authorize = project_authz.ProjectAccessChecker._authorize

    async def authorize_then_change(self: Any, *args: Any) -> Any:
        access = await authorize(self, *args)
        _dir(root, "proj").rename(root / "gone")
        kept.rename(_dir(root, "other"))
        return access

    async def stop(spec_dir: Path) -> None:
        stopped.append(spec_dir)

    monkeypatch.setattr(
        project_authz.ProjectAccessChecker, "_authorize", authorize_then_change
    )
    monkeypatch.setattr("agents.planner.stop_planner", stop)
    assert client.request(method, f"/api/tasks/spec1{path}").status_code == 404
    assert _dir(root, "other").is_dir()
    assert _dir(root, "other") not in stopped


# ── O2: reads ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("path", ["", "/triage-report.md", "/triage-report.json"])
def test_a_bare_read_is_refused(replaced: Path, client: TestClient, path: str) -> None:
    answer = client.get(f"/api/tfactory/tasks/spec1{path}")
    assert answer.status_code == 409
    assert _SECRET not in answer.text


def test_the_log_stream_sends_nothing(replaced: Path, client: TestClient) -> None:
    with (
        client.websocket_connect("/api/tfactory/tasks/spec1/logs/stream") as socket,
        pytest.raises(WebSocketDisconnect) as closed,
    ):
        socket.receive_text()
    assert closed.value.code == 4404
    assert "Specify project_id" in closed.value.reason


def test_a_bare_status_gives_no_data(replaced: Path, client: TestClient) -> None:
    assert client.get("/api/tasks/spec1/status").json()["phase"] is None


def test_a_hidden_project_does_not_change_the_status(
    root: Path, client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def visible(*_a: object, **_k: object) -> set[str]:
        return {"other"}

    monkeypatch.setattr(execution, "visible_project_ids", visible)
    monkeypatch.setattr(project_authz, "visible_project_ids", visible)
    with_hidden = client.get("/api/tasks/spec1/status").json()
    task_lock.start(_dir(root, "proj"))
    with_marker = client.get("/api/tasks/spec1/status").json()
    assert with_hidden["phase"] == with_marker["phase"] == "stopped"


# ── O3, O4: what works today ─────────────────────────────────────────────────


def test_an_id_that_names_the_project_works(replaced: Path, client: TestClient) -> None:
    assert client.get("/api/tasks/other:spec1/status").json()["phase"] == "stopped"
    report = client.get(
        "/api/tfactory/tasks/spec1/triage-report.md", params={"project_id": "other"}
    )
    assert _SECRET in report.text
    assert client.get("/api/tasks/proj:spec1/status").json()["phase"] is None
    hit, _ = task_control._locate_local({"task_id": "spec1", "project_id": "other"})
    assert hit == ("other", "spec1")
    deleted = client.delete("/api/tasks/other:spec1")
    assert deleted.status_code == 204
    assert not _dir(replaced, "other").exists()


def test_a_bare_id_with_one_holder_works(root: Path, client: TestClient) -> None:
    deleted = client.delete("/api/tasks/proj:spec1")
    assert deleted.status_code == 204
    assert client.get("/api/tasks/spec1/status").json()["phase"] == "stopped"
    assert _SECRET in client.get("/api/tfactory/tasks/spec1/triage-report.md").text
    assert task_control._locate_local({"task_id": "spec1"})[0] == ("other", "spec1")


# ── holds() ──────────────────────────────────────────────────────────────────


@pytest.fixture
def absent(tmp_path: Path) -> Path:
    folder = _dir(tmp_path, "p")
    folder.parent.mkdir(parents=True)
    return folder


def test_holds_folder_and_marker_states(absent: Path) -> None:
    assert not task_lock.holds(absent)
    task_lock.start(absent)
    assert task_lock.holds(absent)
    marker = json.loads(task_lock._marker_file(absent).read_text())
    task_lock._marker_file(absent).write_text(json.dumps({**marker, "done": True}))
    assert not task_lock.holds(absent)  # what a delete can leave behind
    for unreadable in ("{", "[]", json.dumps({**marker, "done": "false"})):
        task_lock._marker_file(absent).write_text(unreadable)
        assert task_lock.holds(absent)
    task_lock.abandon(absent)
    absent.mkdir()
    assert task_lock.holds(absent)


def _ends(absent: Path) -> None:
    absent.mkdir()
    task_lock.finish(absent)


def _recovers_and_starts_again(absent: Path) -> None:
    task_lock.abandon(absent)
    absent.mkdir()


@pytest.mark.parametrize("change", [_ends, _recovers_and_starts_again])
def test_holds_during_a_change_between_two_reads(
    absent: Path, monkeypatch: pytest.MonkeyPatch, change: Callable[[Path], None]
) -> None:
    task_lock.start(absent)
    read = task_lock.read_marker
    reads: list[Path] = []

    def read_after_change(folder: Path) -> dict[str, Any] | None:
        reads.append(folder)
        if len(reads) > 1:
            return read(folder)
        monkeypatch.setattr(task_lock, "read_marker", read)
        change(folder)
        monkeypatch.setattr(task_lock, "read_marker", read_after_change)
        seen = read(folder)
        if change is _recovers_and_starts_again:
            task_lock.start(folder)
            folder.rmdir()
        return seen

    monkeypatch.setattr(task_lock, "read_marker", read_after_change)
    assert task_lock.holds(absent)


@pytest.mark.parametrize("task_id", ["../specs/spec1", "..", ".", ""])
def test_the_local_mcp_looks_up_one_path_component_only(
    root: Path, monkeypatch: pytest.MonkeyPatch, task_id: str
) -> None:
    looked = []
    monkeypatch.setattr(task_lock, "holds", looked.append)
    assert task_control._find_tasks(task_id, root) == []
    assert looked == []


# ── #1861: deleting proj:spec1 ends the interrupted ingest ───────────────────


def _left_of(root: Path) -> list[str]:
    workspace = root / "workspaces" / "proj"
    return sorted(
        str(p.relative_to(workspace))
        for p in workspace.rglob("*")
        if p.parent.name in ("specs", ".replaced") or p.name.endswith(".ingest.json")
    )


def test_deleting_the_named_task_frees_the_id(
    replaced: Path, client: TestClient
) -> None:
    before = _snapshot(_dir(replaced, "other"))
    assert any(name.startswith(".replaced/") for name in _left_of(replaced))
    answer = client.delete("/api/tasks/proj:spec1")
    assert answer.status_code == 204, answer.text
    assert _left_of(replaced) == []
    assert _snapshot(_dir(replaced, "other")) == before
    answer = client.delete("/api/tasks/spec1")  # other's, now
    assert answer.status_code == 204
    assert not _dir(replaced, "other").exists()


def test_deleting_clears_the_marker_of_a_first_ingest(
    root: Path, client: TestClient
) -> None:
    shutil.rmtree(_dir(root, "proj"))
    task_lock.start(_dir(root, "proj"))  # killed before it made the folder
    answer = client.delete("/api/tasks/proj:spec1")
    assert answer.status_code == 204, answer.text
    assert task_lock.read_marker(_dir(root, "proj")) is None
    answer = client.delete("/api/tasks/proj:spec1")
    assert answer.status_code == 404


def test_deleting_is_refused_while_the_ingest_is_alive(
    replaced: Path, client: TestClient
) -> None:
    before = _left_of(replaced)
    with task_lock.task_lock(_dir(replaced, "proj")):
        answer = client.delete("/api/tasks/proj:spec1")
    assert answer.status_code == 409, answer.text
    assert _left_of(replaced) == before


async def test_a_bare_delete_never_clears_the_marker(
    replaced: Path, client: TestClient
) -> None:
    shutil.rmtree(_dir(replaced, "other"))  # proj is now the only holder
    before = _left_of(replaced)
    answer = client.delete("/api/tasks/spec1")
    assert answer.status_code == 404
    with pytest.raises(HTTPException) as exc:
        await tasks.delete_task("spec1")
    assert exc.value.status_code == 404
    assert _left_of(replaced) == before


def test_a_delete_that_dies_keeps_the_old_attempt(
    replaced: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The old attempt is back, and the marker still guards it, before removal."""

    def die(*_a: Any, **_k: Any) -> None:
        raise OSError("disk")

    monkeypatch.setattr(shutil, "rmtree", die)
    with pytest.raises(OSError, match="disk"):
        asyncio.run(tasks._delete_task_dir(_dir(replaced, "proj")))
    assert (_dir(replaced, "proj") / "status.json").is_file()
    assert task_lock.read_marker(_dir(replaced, "proj"))["done"] is False


def test_a_delete_keeps_the_worktree_of_the_old_attempt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a real worktree: a prune after a delete that dies loses nothing."""
    kw, sha = lock_tests._stopped_git(tmp_path)
    spec_dir = lock_tests._spec_dir(tmp_path)
    tree = spec_dir / ".worktree"
    (tree / "built.py").write_text("x = 2\n")
    lock_tests._git(tree, "add", "built.py")
    moved = lock_tests._die_after(task_control, "_move_attempt", lambda *_: True)
    lock_tests._kill_at(tmp_path, moved, lambda: lock_tests._ingest(tmp_path, **kw))

    def die(*_a: Any, **_k: Any) -> None:
        raise OSError("disk")

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", die)
        with pytest.raises(OSError, match="disk"):
            asyncio.run(tasks._delete_task_dir(spec_dir))
    lock_tests._git(tmp_path / "clone", "worktree", "prune")
    assert lock_tests._git(tree, "status", "--porcelain").startswith("M  built.py")

    asyncio.run(tasks._delete_task_dir(spec_dir))
    assert lock_tests._ingest(tmp_path, **kw)["status"] == "pending"
    lock_tests._assert_clean(tmp_path, sha)
    assert (tree / "built.py").read_text() == "x = 1\n"
