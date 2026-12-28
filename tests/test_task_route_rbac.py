"""Task-route RBAC dependency (TFactory#1450; mirrors AIFactory project_authz)."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

_WEB_SERVER_DIR = Path(__file__).parent.parent / "apps" / "web-server"
if str(_WEB_SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(_WEB_SERVER_DIR))

# (module, method, path, role) — task routes that carry the dependency.
_W = "/{task_id}/worktree/"
EXPECTED = [
    *[
        ("execution", "POST", f"/{{task_id}}/{p}", "member")
        for p in ("start", "stop", "recover")
    ],
    ("tasks", "PATCH", "/{task_id}/status", "member"),
    ("tasks", "PUT", "/{task_id}", "member"),
    ("tasks", "PATCH", "/{task_id}", "member"),
    ("tasks", "DELETE", "/{task_id}", "member"),
    *[
        ("tasks_clarifications", "POST", f"/{{task_id}}/{p}", "member")
        for p in ("clarifications", "clarifications/answers")
    ],
    *[
        ("tasks_logs", "POST", f"/{{task_id}}/logs/{p}", "viewer")
        for p in ("watch", "unwatch")
    ],
    ("tasks_views", "GET", "/{task_id}/agent-console/sse", "viewer"),
    *[
        ("tasks_plan", "POST", f"/{{task_id}}/{p}", "member")
        for p in ("approve-plan", "reject-plan")
    ],
    *[
        ("tasks_worktree", "POST", _W + p, "member")
        for p in (
            "resolve-conflicts",
            "resolve-uncommitted",
            "resolve-git-merge",
            "abort-merge",
            "discard",
        )
    ],
    *[("tasks_worktree", "POST", _W + p, "admin") for p in ("create-pr", "merge")],
    *[
        ("tasks_worktree", "GET", _W + p, "viewer")
        for p in ("merge-preview", "status", "diff")
    ],
    ("tasks", "GET", "/{task_id}", "viewer"),
    ("tasks_logs", "GET", "/{task_id}/logs", "viewer"),
    ("tasks_views", "GET", "/{task_id}/qa-report", "viewer"),
    ("tasks_views", "GET", "/{task_id}/plan-html", "viewer"),
    ("execution", "GET", "/{task_id}/running", "viewer"),
]

EXPECTED_PROJECT_ROUTES = [
    ("POST", "/{project_id}/tasks", "member"),
    ("POST", "/{project_id}/tasks/{spec_id}/logs/watch", "viewer"),
    ("POST", "/{project_id}/tasks/{spec_id}/logs/unwatch", "viewer"),
    ("POST", "/{project_id}/tasks/archive", "member"),
    ("POST", "/{project_id}/tasks/unarchive", "member"),
]

PROJECTS = {"p1": {"org_id": "A"}, "legacy": {}}


@pytest.fixture
def env(tmp_path, monkeypatch):
    """execution router on SQLite: org A has viewer-a, member-a."""
    from server.config import get_settings
    from server.database.models import Base, Organization, OrgMember, User
    from server.rmux import bridge
    from server.routes import execution, project_authz
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 't.db'}")
    session_local = async_sessionmaker(engine, expire_on_commit=False)

    async def _init():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with session_local() as db:
            for uid in ("viewer-a", "member-a", "owner"):
                db.add(User(id=uid, email=f"{uid}@x.test", password_hash="x"))
            await db.flush()
            db.add(Organization(id="A", name="a", slug="a", owner_id="owner"))
            await db.flush()
            db.add(OrgMember(org_id="A", user_id="viewer-a", role="viewer"))
            db.add(OrgMember(org_id="A", user_id="member-a", role="member"))
            await db.commit()

    asyncio.run(_init())

    app = FastAPI()
    app.include_router(execution.router, prefix="/api/tasks")
    app.include_router(bridge.router)

    rollbacks: list[bool] = []

    async def _db():
        async with session_local() as session:
            orig_rollback = session.rollback

            async def _tracked_rollback():
                rollbacks.append(True)
                return await orig_rollback()

            monkeypatch.setattr(session, "rollback", _tracked_rollback)
            yield session

    app.dependency_overrides[project_authz.get_db] = _db
    app.dependency_overrides[bridge.get_db] = _db

    @app.middleware("http")
    async def _principal(request: Request, call_next):
        user = {"id": request.headers["X-Test-Principal"], "role": "user"}
        if role := request.headers.get("X-Test-Jwt-Role"):
            user["role"] = role
        if "X-Test-Service" in request.headers:
            user["is_service"] = True
            user["is_legacy_token"] = True
        if key_org := request.headers.get("X-Test-Key-Org"):
            user.update(api_key_id="k1", org_id=key_org, scopes=["api:full"])
        request.state.user = user
        return await call_next(request)

    settings = get_settings()
    monkeypatch.setattr(settings, "DISABLE_AUTH", False)
    monkeypatch.setattr("server.routes.projects.load_projects", lambda: PROJECTS)

    audits: list[dict] = []

    async def _audit(*_args, **kw):
        audits.append(kw)

    monkeypatch.setattr("server.services.audit_service.log_audit_event_bg", _audit)
    monkeypatch.setattr(bridge, "log_audit_event", _audit)

    class Env:
        pass

    e = Env()
    e.settings = settings
    e.audits = audits
    e.rollbacks = rollbacks
    e.client = TestClient(app)
    e.monkeypatch = monkeypatch

    def call(principal, task="p1:s1", path="stop", **headers):
        return e.client.post(
            f"/api/tasks/{task}/{path}",
            headers={"X-Test-Principal": principal, **headers},
        )

    e.call = call
    with e.client:
        yield e
    asyncio.run(engine.dispose())


def test_enforced_viewer_forbidden_on_start(env):
    r = env.call("viewer-a", path="start", **{"Content-Type": "application/json"})
    assert r.status_code == 403
    assert env.audits[0]["action"] == "authz.task.denied"


def test_viewer_cannot_write(env):
    r = env.call("viewer-a")
    assert r.status_code == 403


def test_only_a_member_may_reject(env, tmp_path):
    """apply-correction, the cockpit's reject, needs the member role (#1870)."""
    env.monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))

    assert env.call("viewer-a", path="apply-correction").status_code == 403
    member = env.call("member-a", path="apply-correction")

    assert member.json() == {"detail": "Task/spec not found"}  # past the guard


def test_enforced_member_passes(env):
    assert env.call("member-a").json()["detail"] == "Task is not running"


def test_enforced_service_passes(env):
    r = env.call("svc", task="p1:s1", **{"X-Test-Service": "1"})
    assert r.json()["detail"] == "Task is not running"


def test_enforced_key_bound_to_other_org_forbidden(env):
    assert env.call("member-a", **{"X-Test-Key-Org": "B"}).status_code == 404


def test_enforced_jwt_admin_claim_without_membership_forbidden(env):
    assert env.call("stranger", **{"X-Test-Jwt-Role": "admin"}).status_code == 404


def test_enforced_unowned_project_forbidden(env):
    assert env.call("member-a", task="legacy:s1").status_code == 404


def test_unknown_project_hidden_in_enforced_and_local_modes(env):
    enforced = env.call("member-a", task="nope:s1")
    env.monkeypatch.setattr(env.settings, "DISABLE_AUTH", True)
    local = env.call("member-a", task="nope:s1")
    assert (enforced.status_code, enforced.json()) == (
        local.status_code,
        local.json(),
    )
    assert enforced.json()["detail"] == "Project not found"


def test_org_lookup_failure_fails_closed(env):
    async def _boom(_session, _statement, *args, **kwargs):
        raise RuntimeError("org lookup unavailable")

    env.monkeypatch.setattr("sqlalchemy.ext.asyncio.AsyncSession.execute", _boom)
    with pytest.raises(RuntimeError):
        env.call("member-a")
    assert env.rollbacks


def test_enforced_lookup_failure_propagates(env):
    def _boom():
        raise RuntimeError("projects.json unreadable")

    env.monkeypatch.setattr("server.routes.projects.load_projects", _boom)
    with pytest.raises(RuntimeError):
        env.call("viewer-a")


def test_denied_write_is_audited(env):
    assert env.call("viewer-a").status_code == 403
    assert [a["action"] for a in env.audits] == ["authz.task.denied"]
    assert env.audits[0]["resource_id"] == "p1"


def test_allowed_writes_no_audit(env):
    env.call("member-a")
    assert env.audits == []


def test_worktree_routes_hide_invisible_project(env, tmp_path):
    from server.routes import tasks_worktree

    env.client.app.include_router(tasks_worktree.router, prefix="/api/tasks")
    env.monkeypatch.setattr(tasks_worktree, "get_data_dir", lambda: tmp_path / "empty")

    for method, path in (
        ("GET", "merge-preview"),
        ("GET", "status"),
        ("GET", "diff"),
        ("POST", "resolve-uncommitted"),
        ("POST", "resolve-git-merge"),
    ):
        response = env.client.request(
            method,
            f"/api/tasks/p1:s1/worktree/{path}",
            headers={"X-Test-Principal": "stranger"},
        )
        assert response.status_code == 404
        assert env.audits == []


def test_session_rolled_back_after_allowed_member_call(env):
    env.call("member-a")
    assert env.rollbacks == [True]


def test_session_rolled_back_on_enforced_deny(env):
    assert env.call("viewer-a").status_code == 403
    assert env.rollbacks == [True, True]


def test_every_task_write_route_carries_member_dependency():
    import importlib

    from server.routes.project_authz import TaskAccessChecker

    missing = []
    for module, method, path, role in EXPECTED:
        router = importlib.import_module(f"server.routes.{module}").router
        found = [r for r in router.routes if r.path == path and method in r.methods]
        ok = bool(found) and all(
            any(
                isinstance(d.dependency, TaskAccessChecker)
                and d.dependency.minimum_role == role
                for d in r.dependencies
            )
            for r in found
        )
        if not ok:
            missing.append((module, method, path, role))
    assert not missing
    assert len(EXPECTED) == 29


def test_every_project_task_route_carries_project_access_dependency():
    from server.routes import projects
    from server.routes.project_authz import ProjectAccessChecker

    missing = []
    for method, path, role in EXPECTED_PROJECT_ROUTES:
        found = [
            r for r in projects.router.routes if r.path == path and method in r.methods
        ]
        ok = bool(found) and all(
            any(
                isinstance(d.dependency, ProjectAccessChecker)
                and d.dependency.minimum_role == role
                for d in r.dependencies
            )
            for r in found
        )
        if not ok:
            missing.append((method, path, role))
    assert not missing
    assert len(EXPECTED_PROJECT_ROUTES) == 5


def test_console_attach_audit_records_request_state_actor(env, tmp_path, monkeypatch):
    from server.rmux import bridge
    from server.rmux.session import SessionState
    from server.routes import project_authz

    async def yes(_principal, _db):  # the gate: test_deployment_admin_routes.py
        return True

    monkeypatch.setattr(project_authz, "is_deployment_admin", yes)

    state = SessionState(
        spec_id="s1",
        session_name="tfactory-task-s1",
        fifo_path=tmp_path / "s1.fifo",
        project_id="p1",
    )
    registry = type("_R", (), {"get_state": staticmethod(lambda _sid: state)})()
    env.monkeypatch.setattr(bridge, "get_registry", lambda: registry)
    r = env.client.post(
        "/api/tasks/p1:s1/agent-console/attach",
        headers={"X-Test-Principal": "member-a", "X-Test-Key-Org": "A"},
        json={"connection_id": "conn-1"},
    )
    assert r.status_code == 200
    assert len(env.audits) == 1
    assert env.audits[0]["action"] == "console.attach"
    assert env.audits[0]["user_id"] == "member-a"
    assert env.audits[0]["org_id"] == "A"
    assert env.audits[0]["resource_id"] == "s1"
