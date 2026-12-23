"""Tests for DELETE /api/tasks/{task_id} — task removal.

Regression: a SPEC-INGEST task is keyed by a bare spec_id (no ``project_id:``
prefix), which is exactly what the cockpit's Remove action sends. The old
handler required a colon and 400'd, so a failed/stuck ingested task was
unremovable and kept reappearing via CFactory's reconcile poll. The handler now
resolves a bare spec_id by searching every project's workspace.
"""

import asyncio
from unittest.mock import patch

import pytest


def _make_spec(tmp_path, project_id, spec_id):
    project_path = tmp_path / project_id
    spec_dir = project_path / ".tfactory" / "specs" / spec_id
    spec_dir.mkdir(parents=True)
    (spec_dir / "status.json").write_text("{}")
    return project_path, spec_dir


def test_delete_bare_spec_id_ingest_task(tmp_path):
    from server.routes import tasks

    project_path, spec_dir = _make_spec(tmp_path, "76ddfb71", "bench-go-hello-1")
    with patch.object(
        tasks, "load_projects", return_value={"76ddfb71": {"path": str(project_path)}}
    ):
        # No colon — the spec-ingest / cockpit-Remove shape. Must NOT 400.
        asyncio.run(tasks.delete_task("bench-go-hello-1"))
    assert not spec_dir.exists()


def test_delete_bare_spec_id_in_workspace_tree(tmp_path):
    # The REAL spec-ingest (verify lane) location is the MCP workspace tree —
    # <workspace_root>/workspaces/<project_id>/specs/<spec_id> — NOT under a
    # registered project path. The old handler only checked the project-local
    # layout, so a verify task 404'd on delete and kept resurrecting via the
    # reconcile poll ("Remove says done but the card stays").
    from server.routes import tasks

    ws_spec = tmp_path / "workspaces" / "76ddfb71" / "specs" / "049-go-hello"
    ws_spec.mkdir(parents=True)
    (ws_spec / "status.json").write_text("{}")
    with (
        patch.object(tasks, "load_projects", return_value={}),
        patch.dict("os.environ", {"TFACTORY_WORKSPACE_ROOT": str(tmp_path)}),
    ):
        asyncio.run(tasks.delete_task("049-go-hello"))
    assert not ws_spec.exists()


def test_delete_project_qualified_task(tmp_path):
    from server.routes import tasks

    project_path, spec_dir = _make_spec(tmp_path, "proj-1", "042-feat")
    with patch.object(
        tasks, "load_projects", return_value={"proj-1": {"path": str(project_path)}}
    ):
        asyncio.run(tasks.delete_task("proj-1:042-feat"))
    assert not spec_dir.exists()


def test_delete_unknown_spec_404(tmp_path):
    from fastapi import HTTPException
    from server.routes import tasks

    project_path = tmp_path / "proj-1"
    (project_path / ".tfactory" / "specs").mkdir(parents=True)
    with patch.object(
        tasks, "load_projects", return_value={"proj-1": {"path": str(project_path)}}
    ):
        with pytest.raises(HTTPException) as ei:
            asyncio.run(tasks.delete_task("does-not-exist"))
    assert ei.value.status_code == 404


def test_delete_unknown_project_for_qualified_id_404(tmp_path):
    from fastapi import HTTPException
    from server.routes import tasks

    with patch.object(tasks, "load_projects", return_value={}):
        with pytest.raises(HTTPException) as ei:
            asyncio.run(tasks.delete_task("ghost:spec"))
    assert ei.value.status_code == 404


# ── one writer per task folder (#1843) ───────────────────────────────────


def _ws_task(tmp_path):
    spec_dir = tmp_path / "workspaces" / "p1" / "specs" / "001-x"
    spec_dir.mkdir(parents=True)
    (spec_dir / "status.json").write_text("{}")
    return spec_dir


def _delete(tmp_path, task_id="001-x", projects=None):
    from server.routes import tasks

    with (
        patch.object(tasks, "load_projects", return_value=projects or {}),
        patch.dict("os.environ", {"TFACTORY_WORKSPACE_ROOT": str(tmp_path)}),
    ):
        asyncio.run(tasks.delete_task(task_id))


@pytest.mark.parametrize("registered", [False, True])
def test_delete_of_a_locked_task_is_refused(tmp_path, registered):
    from agents import task_lock
    from fastapi import HTTPException

    spec_dir = _ws_task(tmp_path)
    projects = {"p1": {"path": str(tmp_path / "p1")}} if registered else {}
    with task_lock.task_lock(spec_dir):
        with pytest.raises(HTTPException) as ei:
            _delete(tmp_path, projects=projects)
    assert ei.value.status_code == 409
    assert (spec_dir / "status.json").exists()


def test_delete_of_an_interrupted_replacement_removes_all_of_it(tmp_path):
    from agents import task_lock

    spec_dir = _ws_task(tmp_path)
    aside = tmp_path / "workspaces" / "p1" / ".replaced" / "001-x-abc"
    aside.mkdir(parents=True)
    sidecar = aside.with_name("001-x-abc.identity.json")
    sidecar.write_text("{}")
    task_lock.start(spec_dir, aside)

    _delete(tmp_path)

    assert not spec_dir.exists() and not aside.exists() and not sidecar.exists()
    assert task_lock.read_marker(spec_dir) is None


def test_delete_of_a_task_moved_aside_is_404_and_changes_nothing(tmp_path):
    from agents import task_lock
    from fastapi import HTTPException

    spec_dir = _ws_task(tmp_path)
    aside = tmp_path / "workspaces" / "p1" / ".replaced" / "001-x-abc"
    aside.parent.mkdir()
    task_lock.start(spec_dir, aside)
    spec_dir.rename(aside)

    with pytest.raises(HTTPException) as ei:
        _delete(tmp_path, "p1:001-x", {"p1": {"path": str(tmp_path / "p1")}})

    assert ei.value.status_code == 404
    assert aside.exists() and task_lock.read_marker(spec_dir) is not None
