"""Every stdio-MCP proxy route reaches the function it delegates to (#1879)."""

from __future__ import annotations

import asyncio
import importlib
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, create_autospec

import pytest
from fastapi import Request
from pydantic import BaseModel

sys.path.insert(0, str(Path(__file__).parent))  # for the sibling fixture

# isort: off
from test_mcp_stdio_authz import env  # noqa: F401 - fixture; also puts web-server on sys.path
from server.mcp_stdio.auth import (
    MCP_READ_SCOPE,
    PROJECT_WRITE_SCOPE,
    TASK_MERGE_SCOPE,
    TASK_WRITE_SCOPE,
)
from server.routes.execution import RunningTasksResponse
from server.routes.tasks import TaskList

# isort: on

__all__ = ["env"]  # the fixture is used by pytest, by name

_ALL_SCOPES = {MCP_READ_SCOPE, TASK_WRITE_SCOPE, TASK_MERGE_SCOPE, PROJECT_WRITE_SCOPE}
_AUTH = {"Authorization": "Bearer acw_fake"}
_OK = {"success": True}
_TASK = "/tasks/{task_id}"
_WT = _TASK + "/worktree"

# (method, route): (delegated function, request kwargs, its fake return value)
_ROUTES = {
    ("GET", "/projects"): ("routes.projects.list_projects", {}, []),
    ("POST", "/projects"): (
        "routes.projects.create_project",
        {"json": {"name": "n", "path": "", "gitUrl": "https://example.test/o/r.git"}},
        {"id": "p9"},
    ),
    ("GET", "/tasks"): ("routes.tasks.list_tasks", {}, TaskList(tasks=[], total=0)),
    ("GET", "/tasks/running"): (
        "routes.execution.get_running_tasks",
        {},
        RunningTasksResponse(tasks=[], count=0),
    ),
    ("GET", _TASK): ("routes.tasks.get_task", {}, _OK),
    ("GET", _TASK + "/status"): (
        "routes.execution.get_task_status",
        {},
        MagicMock(model_copy=MagicMock(return_value=_OK)),
    ),
    ("GET", _TASK + "/logs"): ("routes.tasks_logs.get_task_logs", {}, _OK),
    ("GET", _WT + "/diff"): ("routes.tasks_worktree.get_worktree_diff", {}, _OK),
    ("POST", "/tasks/create-and-run"): (
        "routes.execution.create_and_run_task",
        {"params": {"project_id": "p1", "title": "t", "description": "d"}},
        _OK,
    ),
    ("POST", _TASK + "/start"): ("routes.execution.start_task", {}, _OK),
    ("POST", _TASK + "/stop"): ("routes.execution.stop_task", {}, _OK),
    ("POST", _TASK + "/recover"): ("routes.execution.recover_task", {}, _OK),
    ("POST", _TASK + "/approve-plan"): ("routes.tasks_plan.approve_plan", {}, _OK),
    ("POST", _WT + "/create-pr"): (
        "routes.tasks_worktree.create_pr_from_task",
        {},
        _OK,
    ),
    ("POST", _WT + "/merge"): ("routes.tasks_worktree.merge_worktree", {}, _OK),
    ("POST", "/specs/ingest"): (
        "routes.specs.ingest_spec",
        {"json": {"project_id": "p1", "spec_id": "s2", "spec_text": "x"}},
        {"task_id": "p1:s2"},
    ),
    ("POST", "/projects/{project_id}/tasks/archive"): (
        "mcp_stdio.router.archive_tasks",
        {"json": {"taskIds": ["p1:s1"]}},
        _OK,
    ),
    ("POST", "/spec-tasks/{project_id}/{spec_id}/rerun"): (
        "routes.tfactory_tasks.rerun_spec",
        {},
        {"task_id": "p1:s1"},
    ),
    # These two read the workspace themselves and delegate to nothing.
    ("GET", "/spec-tasks"): (None, {}, None),
    ("GET", "/spec-tasks/{project_id}/{spec_id}"): (None, {}, None),
}


def _lookup(target):
    module_name, _, name = f"server.{target}".rpartition(".")
    importlib.import_module(module_name)
    return sys.modules[module_name], name


# Taken at import, before the fixture puts its own fakes in place.
_REAL = {t: getattr(*_lookup(t)) for t, _, _ in _ROUTES.values() if t}


def test_every_proxy_route_reaches_its_function(env, tmp_path, monkeypatch):  # noqa: F811
    proxy = sys.modules["server.mcp_stdio.router"]
    served = {
        (method, route.path.removeprefix("/api/mcp-stdio"))
        for route in proxy.router.routes
        for method in route.methods
    }
    assert served == set(_ROUTES), "add the new or removed proxy route to _ROUTES"

    root = tmp_path / "root"
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(root))
    spec_dir = root / "workspaces" / "p1" / "specs" / "s1"
    spec_dir.mkdir(parents=True)
    (spec_dir / "status.json").write_text(json.dumps({"status": "triaged"}))
    env.set_key(user_id="owner", scopes=_ALL_SCOPES)

    failed = []
    for (method, path), (target, kwargs, value) in _ROUTES.items():
        fake = None
        if target:
            module, name = _lookup(target)
            # autospec: today's signature, so a stale argument fails too
            fake = create_autospec(_REAL[target], return_value=value)
        url = "/api/mcp-stdio" + path.format(
            task_id="p1:s1", project_id="p1", spec_id="s1"
        )
        with monkeypatch.context() as patch:
            if fake:
                patch.setattr(module, name, fake)
            try:
                response = env.client.request(method, url, headers=_AUTH, **kwargs)
            except Exception as exc:  # noqa: BLE001 - report every broken route at once
                failed.append(f"{method} {path}: {type(exc).__name__}: {exc}")
                continue
        if response.status_code not in (200, 201) or (fake and not fake.called):
            failed.append(f"{method} {path}: {response.status_code} {response.text}")
    assert not failed, "\n".join(failed)


@pytest.mark.parametrize(
    ("user_id", "suffix"),
    [
        ("viewer-a", "approve-plan"),
        ("member-a", "worktree/create-pr"),
        ("member-a", "worktree/merge"),
    ],
)
def test_proxy_keeps_the_direct_route_role(env, user_id, suffix):  # noqa: F811
    env.set_key(user_id=user_id, scopes=_ALL_SCOPES)
    response = env.client.post(f"/api/mcp-stdio/tasks/p1:s1/{suffix}", headers=_AUTH)
    assert response.status_code == 403, response.text


_ACTIONS = [
    ("approve-plan", "routes.tasks_plan.approve_plan", {"auto_restart": False}),
    (
        "worktree/create-pr",
        "routes.tasks_worktree.create_pr_from_task",
        {"draft": True, "baseBranch": "dev"},
    ),
    ("worktree/merge", "routes.tasks_worktree.merge_worktree", {"noCommit": True}),
]


def _post_action(env, monkeypatch, suffix, target, **kwargs):  # noqa: F811
    fake = create_autospec(_REAL[target], return_value={"success": False})
    monkeypatch.setattr(*_lookup(target), fake)
    env.set_key(user_id="owner", scopes=_ALL_SCOPES)
    url = f"/api/mcp-stdio/tasks/p1:s1/{suffix}"
    return env.client.post(url, headers=_AUTH, **kwargs), fake


@pytest.mark.parametrize(("suffix", "target", "body"), _ACTIONS)
def test_proxy_passes_the_body_and_records_the_outcome(
    env,  # noqa: F811
    monkeypatch,
    suffix,
    target,
    body,
):
    response, fake = _post_action(env, monkeypatch, suffix, target, json=body)
    assert response.status_code == 200, response.text
    _, options, *rest = fake.await_args.args
    assert options.model_dump(exclude_unset=True) == body
    if suffix != "approve-plan":
        assert isinstance(rest[0], Request)  # the ingested-task refusal reads it
        assert env.audits[-1]["details"]["success"] is False


_WRONG_TYPES = b'{"auto_restart": {}, "draft": {}, "noCommit": {}}'


@pytest.mark.parametrize("content", [b'{"noCommit": true', b"[]", _WRONG_TYPES])
@pytest.mark.parametrize(("suffix", "target", "_body"), _ACTIONS)
def test_bad_body_runs_nothing(env, monkeypatch, suffix, target, _body, content):  # noqa: F811
    response, fake = _post_action(env, monkeypatch, suffix, target, content=content)
    assert response.status_code == 422, response.text
    assert not fake.called and not env.audits


_PROXIES = [
    ("/projects", "routes.projects.create_project", {}),
    (
        "/tasks/create-and-run",
        "routes.execution.create_and_run_task",
        {"project_id": "p1", "title": "t", "description": "d"},
    ),
    ("/tasks/p1:s1/start", "routes.execution.start_task", {}),
    ("/tasks/p1:s1/recover", "routes.execution.recover_task", {}),
]


def _post_proxy(env, monkeypatch, path, target, params, content):  # noqa: F811
    fake = create_autospec(_REAL[target], return_value={"success": True})
    monkeypatch.setattr(*_lookup(target), fake)
    env.set_key(user_id="owner", scopes=_ALL_SCOPES)
    response = env.client.post(
        f"/api/mcp-stdio{path}", headers=_AUTH, params=params, content=content
    )
    return response, fake


@pytest.mark.parametrize(
    "content",
    [
        b'{"gitUrl": ',
        b"[]",
        b"null",
        # A wrong field type for each of the three models.
        b'{"path": 1, "workers": "x", "autoRestart": "x"}',
    ],
)
@pytest.mark.parametrize(("path", "target", "params"), _PROXIES)
def test_bad_proxy_body_runs_nothing(env, monkeypatch, path, target, params, content):  # noqa: F811
    response, fake = _post_proxy(env, monkeypatch, path, target, params, content)
    assert response.status_code == 422, response.text
    assert not fake.called and not env.audits


@pytest.mark.parametrize("sent", [None, {"auto_continue": False, "autoRestart": True}])
@pytest.mark.parametrize(("path", "target", "params"), _PROXIES[1:])
def test_proxy_body_reaches_the_call(env, monkeypatch, path, target, params, sent):  # noqa: F811
    content = b"" if sent is None else json.dumps(sent).encode()
    response, fake = _post_proxy(env, monkeypatch, path, target, params, content)
    assert response.status_code == 200, response.text
    # An empty body passes the defaults; a sent one passes the caller's values.
    options = next(a for a in fake.call_args.args if isinstance(a, BaseModel))
    assert options == type(options)(**(sent or {}))


@pytest.mark.parametrize("content", [b"", b"{}"])
def test_a_project_without_a_source_is_refused(env, monkeypatch, content):  # noqa: F811
    response, fake = _post_proxy(env, monkeypatch, *_PROXIES[0], content)
    assert response.status_code == 422, response.text
    assert not fake.called and not env.audits


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def test_logs_diff_and_merge_run_for_real(env, tmp_path, monkeypatch):  # noqa: F811
    """The real functions on a temporary repository; nothing is pushed."""
    from server.routes import projects, tasks_logs, tasks_worktree

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@x.test")
    _git(repo, "config", "user.name", "t")
    (repo / ".gitignore").write_text(".tfactory/\n")
    (repo / "a.txt").write_text("a\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    (repo / ".tfactory" / "specs" / "s1").mkdir(parents=True)
    worktree = repo / ".tfactory" / "worktrees" / "tasks" / "s1"
    _git(repo, "worktree", "add", "-q", "-b", "tfactory/s1", str(worktree))
    (worktree / "b.txt").write_text("b\n")
    _git(worktree, "add", "-A")
    _git(worktree, "commit", "-qm", "task")

    for target in (
        "routes.tasks_logs.get_task_logs",
        "routes.tasks_worktree.get_worktree_diff",
    ):
        monkeypatch.setattr(*_lookup(target), _REAL[target])

    registry = {"p1": {"path": str(repo)}}
    (tmp_path / "projects.json").write_text(json.dumps(registry))
    monkeypatch.setattr(tasks_logs, "load_projects", lambda: registry)
    monkeypatch.setattr(tasks_worktree, "get_data_dir", lambda: tmp_path)
    monkeypatch.setattr(tasks_worktree, "get_data_file", lambda n: tmp_path / n)
    env.set_key(user_id="owner", scopes=_ALL_SCOPES)
    base = "/api/mcp-stdio/tasks/p1:s1"

    logs = env.client.get(f"{base}/logs?tail=5", headers=_AUTH)
    assert logs.status_code == 200, logs.text
    # The portal's log view delegates to the same moved function.
    assert asyncio.run(projects.get_project_task_logs("p1", "s1")) == logs.json()
    diff = env.client.get(f"{base}/worktree/diff", headers=_AUTH)
    assert diff.status_code == 200 and "b.txt" in diff.text, diff.text
    merge = env.client.post(f"{base}/worktree/merge", headers=_AUTH)
    assert merge.json()["success"] is True, merge.text
    assert (repo / "b.txt").exists()
    merged = [a for a in env.audits if a["action"] == "mcp.task.merge"]
    assert merged[-1]["details"]["success"] is True
