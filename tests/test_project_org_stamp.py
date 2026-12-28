"""New projects carry the creating principal's org, so enforce mode shows them (#1036)."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_WEB_SERVER_DIR = Path(__file__).parent.parent / "apps" / "web-server"
if str(_WEB_SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(_WEB_SERVER_DIR))

from fastapi import HTTPException  # noqa: E402

# solo: member of A only; multi: member of A and B.
MEMBERS = [("solo", "A", "member"), ("multi", "A", "member"), ("multi", "B", "member")]


@pytest.fixture(autouse=True)
def _callers_are_deployment_admins(monkeypatch):
    """This file is about project tenancy; who is a deployment administrator is tested in
    test_deployment_admin_routes.py."""
    from server.routes import project_authz

    async def yes(_principal, _db):
        return True

    monkeypatch.setattr(project_authz, "is_deployment_admin", yes)


@pytest.fixture
def env(tmp_path, monkeypatch):
    from server.database.models import Base, Organization, OrgMember, User
    from server.routes import project_authz as pa
    from server.routes import projects
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 't.db'}")
    session_local = async_sessionmaker(engine, expire_on_commit=False)

    async def _init():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_local() as db:
            for uid in ("solo", "multi", "owner"):
                db.add(User(id=uid, email=f"{uid}@x.test", password_hash="x"))
            await db.flush()
            for oid in ("A", "B"):
                db.add(Organization(id=oid, name=oid, slug=oid, owner_id="owner"))
            await db.flush()
            for uid, oid, role in MEMBERS:
                db.add(OrgMember(org_id=oid, user_id=uid, role=role))
            await db.commit()

    asyncio.run(_init())
    settings = SimpleNamespace(
        DISABLE_AUTH=False,
        RBAC_ENFORCE_TASK_ROUTES=True,
        PROJECTS_BACKEND="json",
        LEGACY_SHARED_TOKEN_FULL_ACCESS=True,
    )
    monkeypatch.setattr(pa, "get_settings", lambda: settings)
    store: dict = {}
    monkeypatch.setattr(pa, "_load_projects", lambda: store)
    monkeypatch.setattr(projects, "load_projects", lambda: store)
    monkeypatch.setattr(projects, "save_projects", lambda data: None)

    def run(coro_fn):
        async def _go():
            async with session_local() as db:
                return await coro_fn(db)

        return asyncio.run(_go())

    return SimpleNamespace(run=run, pa=pa, store=store)


def test_creator_org_by_principal(env):
    cases = [
        ({"id": "solo"}, "A"),  # one membership
        ({"id": "multi"}, "A"),  # deterministic first org
        (
            {
                "id": "x",
                "api_key_id": "k",
                "org_id": "B",
                "scopes": ["project:write"],
                "scoped_service": True,
            },
            "B",
        ),  # org service key
        ({"id": "default", "is_legacy_token": True}, None),  # legacy service principal
    ]
    for principal, expected in cases:
        assert env.run(lambda db, p=principal: env.pa.creator_org(p, db)) == expected


def test_add_project_stamps_creator_org_and_is_visible_under_enforce(env, tmp_path):
    from server.routes import projects

    req = SimpleNamespace(state=SimpleNamespace(user={"id": "solo"}))
    body = projects.ProjectCreate(path=str(tmp_path / "proj"))
    out = env.run(lambda db: projects.add_project(body, req, db))
    assert env.store[out["id"]]["org_id"] == "A"
    env.run(
        lambda db: env.pa.authorize_project_for_user({"id": "solo"}, out["id"], db)
    )  # no 403


def test_unstamped_project_is_404_for_non_service(env, tmp_path):
    from server.routes import projects

    body = projects.ProjectCreate(path=str(tmp_path / "orphan"))
    out = asyncio.run(projects.create_project(body))  # service caller: no org
    assert "org_id" not in env.store[out["id"]]
    with pytest.raises(HTTPException) as exc:
        env.run(
            lambda db: env.pa.authorize_project_for_user({"id": "solo"}, out["id"], db)
        )
    assert exc.value.status_code == 404


def test_clone_register_stamps_org(env, tmp_path, monkeypatch):
    from server.routes import specs

    async def fake_clone(**_kw):
        return tmp_path

    monkeypatch.setattr(
        "server.services.project_workspace_service.clone_or_update", fake_clone
    )
    pdata, pid = asyncio.run(
        specs._clone_and_register_project(
            "https://x/y.git", branch=None, name="y", org_id="A"
        )
    )
    assert pdata["org_id"] == "A" and env.store[pid]["org_id"] == "A"


# --- APP_PROJECT_ROOTS allowlist on add_project (#1652) ---------------------


@pytest.fixture
def roots(tmp_path, monkeypatch):
    (tmp_path / "roots").mkdir()
    monkeypatch.setenv(
        "APP_PROJECT_ROOTS", f"{tmp_path / 'roots'}, {tmp_path / 'more'}"
    )
    return tmp_path / "roots"


def _add(env, path, user=None):
    from server.routes import projects

    principal = {"id": "solo"} if user is None else user
    req = SimpleNamespace(state=SimpleNamespace(user=principal or None))
    body = projects.ProjectCreate(path=str(path))
    return env.run(lambda db: projects.add_project(body, req, db))


def test_allowlist_accepts_path_under_root(env, roots):
    out = _add(env, roots / "proj")
    assert env.store[out["id"]]["org_id"] == "A"
    assert env.store[out["id"]]["path"] == str((roots / "proj").resolve())


@pytest.mark.parametrize("case", ["outside", "dotdot", "symlink"])
def test_allowlist_refuses_path_outside_roots(env, roots, tmp_path, case):
    created = tmp_path / "outside"
    target = {
        "outside": tmp_path / "outside",
        "dotdot": roots / ".." / "outside",
        "symlink": roots / "link" / "x",
    }[case]
    if case == "symlink":
        (tmp_path / "outside-target").mkdir()
        (roots / "link").symlink_to(tmp_path / "outside-target")
        created = tmp_path / "outside-target" / "x"
    with pytest.raises(HTTPException) as exc:
        _add(env, target)
    assert exc.value.status_code == 403
    assert "allowed project roots" in exc.value.detail
    assert str(tmp_path) not in exc.value.detail
    assert not created.exists()


def test_allowlist_registers_canonical_path_not_request_spelling(env, roots, tmp_path):
    # mkdir(parents=True) on the request's spelling would create ``ghost``.
    out = _add(env, tmp_path / "ghost" / ".." / "roots" / "p2")
    assert env.store[out["id"]]["path"] == str((roots / "p2").resolve())
    assert (roots / "p2").is_dir()
    assert not (tmp_path / "ghost").exists()


def test_allowlist_root_need_not_exist(env, tmp_path, monkeypatch):
    monkeypatch.setenv("APP_PROJECT_ROOTS", str(tmp_path / "missing"))
    assert _add(env, tmp_path / "missing" / "p")["id"]
    with pytest.raises(HTTPException) as exc:
        _add(env, tmp_path / "beside")
    assert exc.value.status_code == 403


def test_allowlist_exempts_legacy_token(env, roots, tmp_path):
    out = _add(env, tmp_path / "outside", {"id": "default", "is_legacy_token": True})
    assert out["id"] in env.store


def test_allowlist_exempts_local_mode(env, roots, tmp_path, monkeypatch):
    monkeypatch.setattr(env.pa.get_settings(), "DISABLE_AUTH", True)
    out = _add(env, tmp_path / "outside", {})
    assert out["id"] in env.store


def test_allowlist_exempts_clone_registration(env, roots, tmp_path, monkeypatch):
    from server.routes import projects

    monkeypatch.setenv("PROJECT_WORKSPACE_ROOT", str(tmp_path / "ws"))
    (tmp_path / "ws" / "y").mkdir(parents=True)

    async def fake_clone(**_kw):
        return tmp_path / "ws" / "y"

    monkeypatch.setattr(
        "server.services.project_workspace_service.clone_or_update", fake_clone
    )
    req = SimpleNamespace(state=SimpleNamespace(user={"id": "solo"}))
    body = projects.ProjectCreate(gitUrl="https://x/y.git")
    out = env.run(lambda db: projects.add_project(body, req, db))
    assert out["id"] in env.store


def _update(pid, path, user):
    from server.routes import projects

    req = SimpleNamespace(state=SimpleNamespace(user=user))
    return asyncio.run(
        projects.update_project(pid, projects.ProjectCreate(path=str(path)), req, None)
    )


def test_update_refuses_outside_path_and_preserves_registration(env, roots, tmp_path):
    pid = _add(env, roots / "original")["id"]
    original = env.store[pid]["path"]
    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(HTTPException) as exc:
        _update(pid, outside, {"id": "solo"})
    assert exc.value.status_code == 403
    assert (
        exc.value.detail == "Access denied: path is outside the allowed project roots"
    )
    assert env.store[pid]["path"] == original


def test_update_stores_canonical_path_under_root(env, roots):
    pid = _add(env, roots / "original")["id"]
    destination = roots / "destination"
    destination.mkdir()
    _update(pid, roots / "missing" / ".." / "destination", {"id": "solo"})
    assert env.store[pid]["path"] == str(destination.resolve())


@pytest.mark.parametrize(
    ("local_mode", "user"),
    [(False, {"id": "default", "is_legacy_token": True}), (True, None)],
    ids=["legacy-token", "local-mode"],
)
def test_update_exempts_service_principal(
    env, roots, tmp_path, monkeypatch, local_mode, user
):
    pid = _add(env, roots / "original")["id"]
    monkeypatch.setattr(env.pa.get_settings(), "DISABLE_AUTH", local_mode)
    outside = tmp_path / "outside"
    outside.mkdir()
    _update(pid, outside, user)
    assert env.store[pid]["path"] == str(outside.resolve())
