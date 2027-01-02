"""A project reference is refused, never guessed (#1660).

Renaming keeps the old name as an alias, that name is never issued again, and
neither an old name, a removed id nor an alias can reach another project.
"""

import json
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

for _root in (
    Path(__file__).resolve().parents[1],
    Path(__file__).resolve().parents[2] / "backend",
):
    if str(_root) not in sys.path:
        sys.path.insert(0, str(_root))

from server.routes import project_authz, projects, specs, tfactory_tasks  # noqa: E402
from server.services import project_workspace_service  # noqa: E402

Write = Callable[..., Path]
GONE = "11111111-1111-4111-8111-111111111111"
A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"


@pytest.fixture
def registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Write:
    """A real ``projects.json`` in ``tmp_path``; returns a writer for it."""
    file = tmp_path / "projects.json"
    monkeypatch.setattr(projects, "get_projects_file", lambda: file)
    monkeypatch.setattr(projects, "is_service_principal", lambda _p: True)
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))

    def write(**records: dict[str, Any]) -> Path:
        data: dict[str, dict[str, Any]] = {}
        for key, record in records.items():
            pid = {"a": A, "b": B}.get(key, key)
            path = tmp_path / f"repo-{len(data)}"
            path.mkdir(exist_ok=True)
            data[pid] = {"path": str(path), **record}
        file.write_text(json.dumps(data))
        return file

    return write


def _body(**fields: Any) -> projects.ProjectCreate:
    return projects.ProjectCreate.model_validate(fields)


def _stored() -> dict[str, dict[str, Any]]:
    stored: dict[str, dict[str, Any]] = projects.load_projects()
    return stored


async def _put(
    pid: str, name: str | None = None, path: str | None = None
) -> dict[str, Any]:
    body = _body(path=path or _stored()[pid]["path"], name=name)
    updated: dict[str, Any] = await projects.update_project(pid, body)
    return updated


def _ingest_request(ref: str, **extra: Any) -> specs.SpecIngestRequest:
    return specs.SpecIngestRequest(
        project_id=ref,
        spec_id="s1",
        spec_text="## Acceptance Criteria\n- works",
        **extra,
    )


@pytest.fixture
def ingest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Stub the clone and the workspace, recording what each was asked for."""
    seen = SimpleNamespace(clones=[], workspaces=[])

    async def clone(*, git_url: str, **_: Any) -> Path:
        seen.clones.append(git_url)
        path = tmp_path / "clone"
        (path / ".git").mkdir(parents=True, exist_ok=True)
        return path

    def workspace(**kw: Any) -> dict[str, str]:
        seen.workspaces.append(kw["project_id"])
        return {"spec_dir": str(tmp_path)}

    monkeypatch.setattr(
        "server.services.project_workspace_service.clone_or_update", clone
    )
    monkeypatch.setattr(
        "agents.tools_pkg.tools.task_control.create_spec_ingest_workspace",
        workspace,
    )
    return seen


async def _refused(call: Any, status_code: int) -> str:
    with pytest.raises(HTTPException) as exc:
        await call
    assert exc.value.status_code == status_code
    return str(exc.value.detail)


# -- resolver ----------------------------------------------------------------


@pytest.mark.parametrize("ref", [GONE, GONE.upper()])
def test_an_id_shaped_reference_is_never_a_name_or_alias(ref: str) -> None:
    records = {B: {"name": ref, "aliases": [ref]}}
    assert project_authz.resolve_project_id(ref, records) is None
    assert project_authz.resolve_project_id(B, records) == B


# -- rename and registration -------------------------------------------------


@pytest.mark.asyncio
async def test_rename_keeps_the_old_name_and_can_be_undone(registry: Write) -> None:
    registry(a={"name": "owner-repo"})

    response = await _put(A, "repo")
    assert response["aliases"] == ["owner-repo"]
    assert _stored()[A]["name"] == "repo"
    await _put(A, "repo")
    assert _stored()[A]["aliases"] == ["owner-repo"]
    await _put(A, "owner-repo")
    assert _stored()[A]["name"] == "owner-repo"
    assert _stored()[A]["aliases"] == ["repo"]


@pytest.mark.asyncio
async def test_unnamed_record_keeps_its_old_basename(
    registry: Write, tmp_path: Path
) -> None:
    registry(a={})
    old = Path(_stored()[A]["path"]).name
    (tmp_path / "moved").mkdir()

    await _put(A, "repo", str(tmp_path / "moved"))

    assert _stored()[A]["aliases"] == [old]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["Taken Name", "taken-name", "old-name", "OLD name"])
async def test_rename_to_a_name_in_use_is_409(registry: Write, name: str) -> None:
    file = registry(
        a={"name": "mine", "org_id": "one"},
        b={"name": "Taken Name", "aliases": ["old-name"], "org_id": "two"},
    )
    before = file.read_bytes()

    detail = await _refused(_put(A, name), 409)

    assert detail == "Project name is already taken"
    assert file.read_bytes() == before


@pytest.mark.asyncio
async def test_path_change_cannot_give_an_unnamed_record_an_old_name(
    registry: Write, tmp_path: Path
) -> None:
    file = registry(a={}, b={"name": "x", "aliases": ["moved"]})
    (tmp_path / "moved").mkdir()
    before = file.read_bytes()

    await _refused(_put(A, path=str(tmp_path / "moved")), 409)

    assert file.read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["old-name", "Old Name"])
async def test_registration_cannot_take_an_old_name(
    registry: Write, tmp_path: Path, name: str
) -> None:
    file = registry(b={"name": "x", "aliases": ["old-name"]})
    before = file.read_bytes()
    body = _body(path=str(tmp_path / "new"), name=name)

    detail = await _refused(projects.create_project(body), 409)

    assert detail == "Project name is already taken"
    assert file.read_bytes() == before


@pytest.mark.asyncio
async def test_an_id_shaped_name_is_refused(registry: Write, tmp_path: Path) -> None:
    registry(a={"name": "mine"})
    body = _body(path=str(tmp_path / "new"), name=GONE)

    await _refused(projects.create_project(body), 400)
    await _refused(_put(A, GONE), 400)


@pytest.mark.asyncio
async def test_writers_hold_the_registry_lock_while_saving(
    registry: Write, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry(a={"name": "mine"})
    held: list[bool] = []
    save = projects.save_projects

    def checking_save(data: dict[str, dict[str, Any]]) -> None:
        held.append(projects.registry_lock.locked())
        save(data)

    monkeypatch.setattr(projects, "save_projects", checking_save)

    await _put(A, "other")
    await projects.create_project(_body(path=str(tmp_path / "new"), name="new"))

    assert held[:2] == [True, True]


# -- spec ingest -------------------------------------------------------------


@pytest.mark.asyncio
async def test_ingest_by_the_old_name_reuses_the_project(
    registry: Write, ingest: SimpleNamespace
) -> None:
    registry(a={"name": "owner-repo"})
    await _put(A, "repo")

    await specs.ingest_spec(_ingest_request("owner-repo", no_register=True))

    assert ingest.workspaces == [A]
    assert list(_stored()) == [A]


@pytest.mark.asyncio
async def test_ingest_of_a_shared_name_registers_nothing(
    registry: Write, ingest: SimpleNamespace
) -> None:
    file = registry(a={"name": "new", "aliases": ["shared"]}, b={"name": "shared"})
    before = file.read_bytes()
    request = _ingest_request("shared", git_url="https://github.com/o/repo.git")

    detail = await _refused(specs.ingest_spec(request), 404)

    assert detail == "Project not found"
    assert ingest.clones == []
    assert ingest.workspaces == []
    assert file.read_bytes() == before


@pytest.mark.asyncio
async def test_ingest_of_a_removed_id_does_not_follow_an_alias(
    registry: Write, ingest: SimpleNamespace
) -> None:
    registry(b={"name": "x", "aliases": [GONE]})

    await _refused(specs.ingest_spec(_ingest_request(GONE, no_register=True)), 404)

    assert ingest.workspaces == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("ingest")
async def test_ingest_of_an_unknown_id_stores_no_alias(
    registry: Write,
) -> None:
    registry()

    await specs.ingest_spec(
        _ingest_request(GONE, git_url="https://github.com/o/repo.git")
    )

    assert [p["aliases"] for p in _stored().values()] == [[]]


@pytest.mark.asyncio
@pytest.mark.usefixtures("ingest")
async def test_fork_of_a_renamed_project_gets_a_suffixed_name(
    registry: Write, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry(a={"name": "new", "aliases": ["repo"]}, b={"name": "repo-2"})
    held: list[bool] = []
    save = projects.save_projects

    def checking_save(data: dict[str, dict[str, Any]]) -> None:
        held.append(projects.registry_lock.locked())
        save(data)

    monkeypatch.setattr(projects, "save_projects", checking_save)

    await specs.ingest_spec(
        _ingest_request("fork/repo", git_url="https://github.com/fork/repo.git")
    )

    (pid,) = set(_stored()) - {A, B}
    assert _stored()[pid]["name"] == "repo-3"
    assert held == [True]
    assert project_authz.resolve_project_id("repo", _stored()) == A


@pytest.mark.asyncio
@pytest.mark.usefixtures("ingest")
async def test_ingest_stores_no_alias_spelled_like_an_old_name(registry: Write) -> None:
    registry(a={"name": "new", "aliases": ["owner-repo"]})

    await specs.ingest_spec(
        _ingest_request("Owner Repo", git_url="https://github.com/o/other.git")
    )

    (pid,) = set(_stored()) - {A}
    assert _stored()[pid]["aliases"] == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("ingest")
async def test_ingest_of_an_id_shaped_repository_is_refused(
    registry: Write,
) -> None:
    file = registry()
    before = file.read_bytes()
    request = _ingest_request("sender", git_url=f"https://github.com/o/{GONE}.git")

    await _refused(specs.ingest_spec(request), 400)

    assert file.read_bytes() == before


# -- task routes: resolve first, then check visibility -------------------------


@pytest.fixture
def only_b_visible(
    registry: Write, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry(a={"name": "new", "aliases": ["shared"]}, b={"name": "shared"})
    for pid in (A, B):
        spec_dir = tmp_path / "workspaces" / pid / "specs" / "s1"
        spec_dir.mkdir(parents=True)
        (spec_dir / "status.json").write_text("{}")
    monkeypatch.setattr(
        tfactory_tasks, "visible_project_ids", AsyncMock(return_value={B})
    )
    monkeypatch.setattr(tfactory_tasks, "require_project_role", AsyncMock())


@pytest.mark.parametrize("ref", ["shared", "unknown", A])
@pytest.mark.usefixtures("only_b_visible")
def test_task_list_refuses_like_an_unknown_name(ref: str) -> None:
    with pytest.raises(HTTPException) as exc:
        tfactory_tasks.list_tasks(visible={B}, project_id=ref)
    assert (exc.value.status_code, exc.value.detail) == (404, "Project not found")


@pytest.mark.asyncio
@pytest.mark.parametrize("ref", ["shared", "unknown", A])
@pytest.mark.usefixtures("only_b_visible")
async def test_task_route_refuses_like_an_unknown_name(ref: str) -> None:
    request = cast(
        Request, SimpleNamespace(state=SimpleNamespace(user={}), query_params={})
    )

    detail = await _refused(
        tfactory_tasks._authorize_spec_request(request, "s1", project_id=ref), 404
    )

    assert detail == "Project not found"


@pytest.mark.parametrize("ref", ["shared", "unknown", A])
@pytest.mark.usefixtures("only_b_visible")
def test_log_websocket_refuses_like_an_unknown_name(
    monkeypatch: pytest.MonkeyPatch, ref: str
) -> None:
    monkeypatch.setattr(
        tfactory_tasks, "authenticate_websocket", AsyncMock(return_value={})
    )
    app = FastAPI()
    app.include_router(tfactory_tasks.router, prefix="/api/tfactory/tasks")
    url = f"/api/tfactory/tasks/s1/logs/stream?project_id={ref}"

    with (
        pytest.raises(WebSocketDisconnect) as closed,
        TestClient(app).websocket_connect(url) as websocket,
    ):
        websocket.receive_text()

    assert (closed.value.code, closed.value.reason) == (4404, "Project not found")


# -- diff review round 1 -------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [f"demo-{GONE}", f"Demo {GONE} 2"])
async def test_a_name_holding_an_id_is_refused(
    registry: Write, tmp_path: Path, name: str
) -> None:
    registry(a={"name": "mine"})
    body = _body(path=str(tmp_path / "new"), name=name)

    await _refused(projects.create_project(body), 400)
    await _refused(_put(A, name), 400)


@pytest.mark.asyncio
async def test_rename_keeps_an_old_name_that_holds_an_id(registry: Write) -> None:
    registry(a={"name": f"demo-{GONE}"})

    await _put(A, "repo")

    # Kept, so the browser still sees that the old link is taken.
    assert _stored()[A]["aliases"] == [f"demo-{GONE}"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("ingest")
@pytest.mark.parametrize("sender", ["owner-repo", f"x-{GONE}"])
async def test_ingest_stores_no_alias_that_could_be_another_link(
    registry: Write, sender: str
) -> None:
    registry(a={"name": "Owner Repo"})

    await specs.ingest_spec(
        _ingest_request(sender, git_url="https://github.com/o/other.git")
    )

    (pid,) = set(_stored()) - {A}
    assert _stored()[pid]["aliases"] == []


@pytest.mark.asyncio
async def test_ingest_of_a_removed_id_does_not_reuse_a_registered_clone(
    registry: Write,
    ingest: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url = "https://github.com/o/repo.git"
    monkeypatch.setattr(
        "server.services.project_workspace_service.workspace_root", lambda: tmp_path
    )
    file = registry(b={"name": "x"})
    path = tmp_path / project_workspace_service.slug_from_git_url(url)
    file.write_text(json.dumps({B: {"name": "x", "path": str(path.resolve())}}))
    before = file.read_bytes()

    await _refused(specs.ingest_spec(_ingest_request(GONE, git_url=url)), 404)

    assert (ingest.clones, ingest.workspaces) == ([], [])
    assert file.read_bytes() == before
