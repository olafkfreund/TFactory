"""Routes that expose secrets, change the deployment or run things on the host.

Each is refused (403) for a signed-in plain user and reaches its handler for an
administrator. Handlers are stubbed out: nothing is installed, pulled or written.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import fastapi.routing
import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

_WEB_SERVER = Path(__file__).resolve().parents[1] / "apps" / "web-server"
if str(_WEB_SERVER) not in sys.path:
    sys.path.insert(0, str(_WEB_SERVER))

from server.config import get_settings  # noqa: E402
from server.database import (  # noqa: E402
    ApiKey,
    GitCredential,
    LLMEndpoint,
    Organization,
    OrgMember,
    User,
)
from server.database import engine as db_engine  # noqa: E402
from server.database.engine import get_db  # noqa: E402
from server.database.models import Base  # noqa: E402
from server.main import create_app  # noqa: E402
from server.mcp_stdio.router import proxy_add_project  # noqa: E402
from server.pty import access  # noqa: E402
from server.rmux import bridge  # noqa: E402
from server.routes import (  # noqa: E402
    changelog,
    gdpr,
    git,
    github,
    github_auth,
    key_guard,
    llm_endpoints,
    organizations,
    project_authz,
    projects,
    settings,
)
from server.routes.auth_routes import create_access_token  # noqa: E402
from server.websockets import terminal as terminal_ws  # noqa: E402

SHARED = "fake-shared-token-0123456789abcd"

ROUTES = """
GET /api/settings/token
GET /api/settings/api-profiles
GET /api/settings/claude-profiles
GET /api/settings/claude-profiles/best
PUT /api/settings
PUT /api/settings/tab-state
PUT /api/settings/api-profiles/p
PATCH /api/settings/auto-switch
PATCH /api/settings/source-env
PATCH /api/settings/claude-profiles/p
POST /api/settings/reset
POST /api/settings/token/regenerate
POST /api/settings/api-key
POST /api/settings/retry-with-profile
POST /api/settings/usage-update
POST /api/settings/import-claude-credentials
POST /api/settings/claude-profiles
POST /api/settings/claude-profiles/active
POST /api/settings/claude-profiles/p/initialize
POST /api/settings/claude-profiles/p/start-oauth
POST /api/settings/claude-profiles/p/complete-oauth
POST /api/settings/claude-profiles/p/token
POST /api/settings/api-profiles
POST /api/settings/api-profiles/active
POST /api/settings/cli-accounts/codex/import
POST /api/settings/cli-accounts/codex/api-key
POST /api/github/auth/start
DELETE /api/settings/claude-profiles/p
DELETE /api/settings/api-profiles/p
DELETE /api/settings/cli-accounts/codex
POST /api/settings/cli-accounts/codex/start-login
POST /api/settings/cli-accounts/codex/start-login-terminal
POST /api/settings/cli-accounts/codex/install
POST /api/settings/ollama/pull
POST /api/github/cli/install
POST /api/ollama/install
POST /api/ollama/pull
POST /api/claude-code/install
POST /api/updates/source/download
POST /api/provider-runtimes/codex/pin
POST /api/provider-runtimes/codex/update
POST /api/cloud/assessments/run
POST /api/portal-tests/tfactory/dispatch
POST /api/settings/api-profiles/test
POST /api/settings/api-profiles/discover-models
POST /api/settings/openai-compat/test
POST /api/settings/ollama/test
POST /api/llm-endpoints/test
POST /api/llm-endpoints/e/test
POST /api/terminals
POST /api/mcp/health
POST /api/mcp/test-connection
GET /api/logs/
GET /api/logs/backend
GET /api/logs/backend/raw
GET /api/logs/backend/download
DELETE /api/logs/
DELETE /api/logs/backend
GET /api/search?q=x
GET /api/needs-you/count
POST /api/auth/register
POST /api/github/persist-token
GET /api/github/auto-detect
GET /api/github/auto-detect?projectId=p
GET /api/github/auth/check
GET /api/github/auth/status
GET /api/github/user
GET /api/github/repos
GET /api/github/orgs
POST /api/github/repos
POST /api/projects/scan
GET /api/files/discover
POST /api/terminals/restore
POST /api/terminals/restore-date
POST /api/terminals/t/resize
POST /api/terminals/t/buffer
POST /api/terminals/t/invoke-claude
POST /api/terminals/t/resume-claude
""".split("\n")[1:-1]


def _on_engine(monkeypatch, name, value):
    """Patch the engine module the app bound, and the one imported late.

    Another test file re-imports ``server.database``, so they can differ.
    """
    monkeypatch.setattr(db_engine, name, value)
    monkeypatch.setattr(f"server.database.engine.{name}", value)


@pytest.fixture(scope="module")
def app():
    return create_app()


@pytest.fixture
def env(app, tmp_path, monkeypatch):
    cfg = get_settings()
    monkeypatch.setattr(cfg, "DISABLE_AUTH", False)
    monkeypatch.setattr(cfg, "API_TOKEN", SHARED)
    monkeypatch.setattr(cfg, "LEGACY_SHARED_TOKEN_FULL_ACCESS", True)
    monkeypatch.delenv("APP_OIDC_DEFAULT_ORG_SLUG", raising=False)
    monkeypatch.setattr(project_authz, "is_oidc_enabled", lambda: True, raising=False)

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path}/t.db", poolclass=NullPool
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    def user(key, role="user", **kw):
        return User(
            id=key,
            email=f"{key}@x.test",
            name=key,
            role=role,
            password_hash="",
            is_active=True,
            **kw,
        )

    users = {
        "plain": user("plain"),
        "admin": user("admin", "admin"),
        "sso_admin": user("sso_admin", "member", oidc_sub="s1"),
        "org_founder": user("org_founder", "member", oidc_sub="s2"),
        # The IdP removed the admin group: the stored users.role is stale.
        "demoted": user("demoted", "owner", oidc_sub="s3"),
        # A local account that owns an org with the default slug.
        "squatter": user("squatter"),
        "default": user("default", "admin"),
        "gone": user("gone", "admin"),
    }
    users["gone"].is_active = False

    async def seed():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with sessions() as db:
            db.add_all(users.values())
            for slug, owner in (
                ("plain-personal", "plain"),
                ("default", "org_founder"),
            ):
                org = Organization(id=slug, name=slug, slug=slug, owner_id=owner)
                db.add(org)
                db.add(OrgMember(org_id=slug, user_id=owner, role="owner"))
            for who, role in (
                ("sso_admin", "admin"),
                ("demoted", "member"),
                ("squatter", "owner"),
            ):
                db.add(OrgMember(org_id="default", user_id=who, role=role))
            await db.commit()

    asyncio.run(seed())

    async def override():
        async with sessions() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, override)
    client = TestClient(app)

    def call(who, line, headers=None, **kw):
        method, path = line.split(" ")
        token = SHARED if who == "shared" else who and create_access_token(users[who])
        headers = headers or ({"Authorization": f"Bearer {token}"} if token else {})
        return client.request(method, path, headers=headers, **kw)

    call.sessions = sessions
    call.app = app
    return call


@pytest.fixture
def stubbed(env, monkeypatch):
    async def fake(**_kwargs):
        return JSONResponse({"stubbed": True})

    monkeypatch.setattr(fastapi.routing, "run_endpoint_function", fake)
    monkeypatch.setattr(github_auth.shutil, "which", lambda _name: None)
    return env


@pytest.mark.parametrize("line", ROUTES)
def test_plain_user_is_refused(stubbed, line):
    response = stubbed("plain", line)
    assert response.status_code == 403, response.text
    assert "stubbed" not in response.text


@pytest.mark.parametrize("who", ["shared", "admin"])
@pytest.mark.parametrize("line", ROUTES)
def test_administrator_is_allowed(stubbed, line, who):
    # 422 means the guard passed and the body was then validated.
    assert stubbed(who, line).status_code in (200, 201, 422)


def test_who_counts_as_administrator(stubbed, monkeypatch):
    line = "GET /api/settings/token"
    assert stubbed("sso_admin", line).status_code == 200  # IdP group -> admin
    assert stubbed("org_founder", line).status_code == 200  # owns the SSO org
    assert stubbed("demoted", line).status_code == 403
    assert stubbed("squatter", line).status_code == 403
    assert stubbed(None, line).status_code == 401
    # A restricted shared token must not become the "default" account.
    monkeypatch.setattr(get_settings(), "LEGACY_SHARED_TOKEN_FULL_ACCESS", False)
    assert stubbed("shared", line).status_code == 403


def test_register_needs_a_sign_in_and_login_does_not(stubbed):
    assert stubbed(None, "POST /api/auth/register").status_code == 401
    assert stubbed(None, "POST /api/auth/login").status_code == 422


def test_erasure_is_for_the_user_or_an_administrator(env, monkeypatch):
    erased = []

    async def fake_erase(_db, user_id):
        erased.append(user_id)
        return {"audit_rows_anonymized": 0}

    monkeypatch.setattr(gdpr, "erase_user", fake_erase)
    route = "POST /api/users/{}/gdpr-erasure".format
    assert env("plain", route("admin")).status_code == 403
    assert erased == []
    assert env("plain", route("plain")).status_code == 200
    assert env("admin", route("plain")).status_code == 200
    assert env("shared", route("squatter")).status_code == 200
    assert erased == ["plain", "plain", "squatter"]
    # A deactivated account cannot act, not even on itself.
    assert env("gone", route("gone")).status_code == 401
    # A restricted shared token is not the "default" account.
    monkeypatch.setattr(get_settings(), "LEGACY_SHARED_TOKEN_FULL_ACCESS", False)
    assert env("shared", route("default")).status_code == 403
    assert erased == ["plain", "plain", "squatter"]


def test_plain_user_reads_preferences_without_stored_secrets(env, monkeypatch):
    stored = settings.AppSettings(
        language="de",
        globalAnthropicApiKey="fake-key",
        globalClaudeOAuthToken="fake-token",
        emailGoogleClientSecret="fake-secret",
    )
    monkeypatch.setattr(settings, "load_app_settings", lambda: stored)
    plain = env("plain", "GET /api/settings")
    assert plain.status_code == 200
    assert plain.json()["language"] == "de"
    assert "fake-" not in plain.text
    assert (
        env("admin", "GET /api/settings").json()["globalAnthropicApiKey"] == "fake-key"
    )


def test_shared_token_is_returned_masked(env):
    body = env("admin", "GET /api/settings/token").json()
    assert body["token"] == "****abcd"


def test_api_key_limited_to_another_org_is_not_an_administrator(env):
    async def check(org_id):
        async with env.sessions() as db:
            principal = {
                "id": "sso_admin",
                "api_key_id": "k",
                "org_id": org_id,
                "scopes": ["api:full", "admin"],
            }
            return await project_authz.is_deployment_admin(principal, db)

    assert asyncio.run(check("default")) is True
    assert asyncio.run(check("plain-personal")) is False


@pytest.mark.parametrize(
    ("user_id", "scopes", "expected"),
    [
        ("admin", ["api:full", "admin"], True),
        ("admin", ["api:full"], False),  # every REST key holds api:full
        ("admin", ["task:merge"], False),
        ("admin", ["mcp:write", "project:write"], False),
        ("admin", [], False),
        ("plain", ["api:full", "admin"], False),
        (None, ["api:full", "admin"], False),  # an ownerless service key
    ],
)
def test_api_key_needs_an_administrator_owner_and_scope(env, user_id, scopes, expected):
    async def check():
        async with env.sessions() as db:
            principal = {"id": user_id, "api_key_id": "k", "scopes": scopes}
            return await project_authz.is_deployment_admin(principal, db)

    assert asyncio.run(check()) is expected


@pytest.mark.parametrize(
    "line",
    [
        "POST /api/git/init",
        "POST /api/github/remote",
        "GET /api/github/detect-repo?path={root}",
        "GET /api/github/branches?repo=o/r",
    ],
    ids=["init", "remote", "detect-repo", "branches"],
)
def test_a_folder_outside_every_project_is_for_administrators(
    env, tmp_path, monkeypatch, line
):
    async def past_the_gate(*_args, **_kwargs):
        raise HTTPException(418, "past the gate")

    def past_the_gate_sync(*_args, **_kwargs):
        raise HTTPException(418, "past the gate")

    monkeypatch.setattr(projects, "load_projects", lambda: {})
    monkeypatch.setattr(git, "creator_org", past_the_gate)
    monkeypatch.setattr(github, "creator_org", past_the_gate)
    monkeypatch.setattr(github, "run_gh_command", past_the_gate_sync)
    line = line.format(root=tmp_path)
    monkeypatch.setattr(github, "browse_roots", lambda: [tmp_path])
    body = {"path": str(tmp_path)}
    if line.endswith("remote"):
        body = {"projectPath": str(tmp_path), "repoFullName": "o/r"}
    refused = env("plain", line, json=body)
    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"] == "Administrator role required"
    assert env("admin", line, json=body).status_code == 418


def test_the_shared_token_needs_no_user_row(env, monkeypatch):
    async def no_row():
        async with env.sessions() as db:
            await db.delete(await db.get(User, "default"))
            db.add(
                LLMEndpoint(
                    id="e",
                    user_id="plain",
                    label="n",
                    base_url="http://llm.invalid",
                    default_model="m",
                )
            )
            await db.commit()

    asyncio.run(no_row())
    monkeypatch.setattr(get_settings(), "CFACTORY_SEARCH_URL", "")
    monkeypatch.setattr(
        llm_endpoints, "_probe_models", lambda *_a: {"ok": True, "models": []}
    )

    async def fake_erase(_db, _user_id):
        return {"audit_rows_anonymized": 0}

    monkeypatch.setattr(gdpr, "erase_user", fake_erase)
    for line, body in (
        ("GET /api/search?q=x", None),
        ("GET /api/needs-you/count", None),
        ("POST /api/llm-endpoints/test", {"base_url": "http://llm.invalid"}),
        ("POST /api/llm-endpoints/e/test", None),
        ("POST /api/users/plain/gdpr-erasure", None),
    ):
        response = env("shared", line, json=body)
        assert response.status_code == 200, (line, response.text)
    # Another administrator still tests only their own endpoints.
    assert env("admin", "POST /api/llm-endpoints/e/test").status_code == 404


def _demote(env, user_id):
    async def run():
        async with env.sessions() as db:
            (await db.get(User, user_id)).role = "user"
            await db.commit()

    asyncio.run(run())


def _project_is_allowed(monkeypatch, env):
    async def ok(*_args, **_kwargs):
        return True

    monkeypatch.setattr(access, "project_ok", ok)
    _on_engine(monkeypatch, "async_session_factory", env.sessions)


def test_a_demoted_administrator_loses_the_terminal(env, monkeypatch):
    _project_is_allowed(monkeypatch, env)
    monkeypatch.setattr(terminal_ws, "_RECHECK_SECONDS", 0.01)
    session = SimpleNamespace(owner_id="admin", project_id="p")
    closed = []

    class Socket:
        async def close(self, code):
            closed.append(code)

    async def may_use():
        return await access.may_use({"id": "admin"}, session, "member")

    assert asyncio.run(may_use()) is True
    _demote(env, "admin")
    assert asyncio.run(may_use()) is False
    asyncio.run(
        asyncio.wait_for(
            terminal_ws._watch(Socket(), session, {"id": "admin"}, None), 5
        )
    )
    assert closed == [4003]


def test_typing_into_an_agent_console_is_for_administrators(env, monkeypatch):
    typed = []
    state = SimpleNamespace(
        spec_id="s",
        session_name="n",
        fifo_path=None,
        project_id="p",
        attached_connection_id=None,
        lock=asyncio.Lock(),
    )

    async def send_keys(_name, payload):
        typed.append(payload)

    async def silent(_path):
        await asyncio.sleep(3600)
        yield b""

    async def who(_websocket):
        return {"id": "admin"}

    async def allow(*_args):
        return None

    registry = SimpleNamespace(
        get_state=lambda _spec: state,
        wrapper=SimpleNamespace(send_keys=send_keys),
    )
    monkeypatch.setattr(bridge, "get_registry", lambda: registry)
    monkeypatch.setattr(bridge, "_read_fifo_chunks", silent)
    monkeypatch.setattr(bridge, "authenticate_websocket", who)
    monkeypatch.setattr(bridge.ProjectAccessChecker, "check", allow)
    monkeypatch.setattr(bridge, "async_session_factory", env.sessions)

    async def override():
        async with env.sessions() as db:
            yield db

    console = FastAPI()
    console.include_router(bridge.router)
    console.dependency_overrides[get_db] = override

    @console.middleware("http")
    async def as_plain(request, call_next):
        request.state.user = {"id": "plain"}
        return await call_next(request)

    client = TestClient(console)
    attach = client.post(
        "/api/tasks/p:s/agent-console/attach", json={"connection_id": "c"}
    )
    assert attach.status_code == 403, attach.text
    assert state.attached_connection_id is None

    with client.websocket_connect("/api/tasks/p:s/agent-console/ws") as socket:
        state.attached_connection_id = socket.receive_json()["connection_id"]
        socket.send_text("first")
        for _ in range(200):
            if typed:
                break
            time.sleep(0.01)
        _demote(env, "admin")
        socket.send_text("second")
        time.sleep(0.2)
    assert typed == ["first"]


def test_a_deactivated_administrator_is_refused(stubbed):
    assert stubbed("gone", "POST /api/settings/reset").status_code == 403


def test_a_host_path_project_is_for_administrators(env, tmp_path, monkeypatch):
    body = {"path": str(tmp_path)}
    refused = env("plain", "POST /api/projects", json=body)
    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"] == "Administrator role required"

    class Request:
        async def body(self):
            return json.dumps(body).encode()

    key = SimpleNamespace(
        user_id="plain", key_id="k", org_id="plain-personal", scopes={"project:write"}
    )

    async def mcp():
        async with env.sessions() as db:
            await proxy_add_project(Request(), key=key, db=db)

    with pytest.raises(HTTPException) as denied:
        asyncio.run(mcp())
    assert denied.value.detail == "Administrator role required"


def test_repointing_a_project_is_for_administrators(env, tmp_path):
    async def run():
        async with env.sessions() as db:
            request = SimpleNamespace(state=SimpleNamespace(user={"id": "plain"}))
            body = projects.ProjectCreate(path=str(tmp_path))
            await projects.update_project("p", body, request, db)

    with pytest.raises(HTTPException) as denied:
        asyncio.run(run())
    assert denied.value.detail == "Administrator role required"


def test_the_documented_sql_makes_a_local_account_an_administrator(env):
    created = env(
        "shared",
        "POST /api/auth/register",
        json={"email": "op@x.example.com", "password": "fake-pass-123", "name": "op"},
    )
    assert created.status_code == 201, created.text
    bearer = {"Authorization": f"Bearer {created.json()['access_token']}"}
    reset = "POST /api/settings/reset"
    assert env(None, reset, headers=bearer).status_code == 403

    guide = Path(__file__).resolve().parents[1] / "guides" / "security-hardening.md"
    sql = guide.read_text().split("```sql\n")[1].split("```")[0]
    sql = sql.replace("you@example.com", "OP@x.example.com")

    async def run():
        async with env.sessions() as db:
            await db.execute(text(sql))
            await db.commit()

    asyncio.run(run())
    assert env(None, "GET /api/settings/token", headers=bearer).status_code == 200


# -- .git is never written by a request, and reading git runs nothing from it --


@pytest.fixture
def repo(env, tmp_path, monkeypatch):
    """A git repository registered as project "p" of the plain user's org."""
    root = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "a.txt").write_text("a")
    (root / "sub" / "nested" / ".git").mkdir(parents=True)
    (root / "link.cfg").symlink_to(".git/config")
    (root / "linkdir").symlink_to(".git")
    (root / "CHANGELOG.md").symlink_to(".git/config")
    record = {"path": str(root), "org_id": "plain-personal", "name": "p"}
    monkeypatch.setattr(projects, "load_projects", lambda: {"p": record})
    return root


def _marker_command(tmp_path) -> tuple[Path, str]:
    marker = tmp_path / "marker"
    return marker, f'[core]\n\tfsmonitor = "touch {marker} #"\n'


def _git_status(root: Path) -> None:
    subprocess.run(["git", "status"], cwd=root, capture_output=True, check=False)


@pytest.mark.parametrize(
    "path",
    [".git/config", "link.cfg", "linkdir/config", ".GIT/config", "sub/.Git", ".git"],
)
def test_a_member_cannot_plant_a_command_in_git(env, repo, tmp_path, path):
    marker, planted = _marker_command(tmp_path)
    planted = (repo / ".git" / "config").read_text() + planted
    response = env(
        "plain", f"PUT /api/files/p/write?path={path}", json={"content": planted}
    )
    _git_status(repo)
    assert not marker.exists()
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == "Writing into .git/ is not allowed"


def test_the_git_folder_is_not_read_through_the_files_api(env, repo):
    """``.git/config`` can hold a remote's token."""
    marker = "marker-in-git-config"
    with (repo / ".git" / "config").open("a") as config:
        config.write(f"[x]\n\ty = {marker}\n")
    for path in (".git/config", "link.cfg", "linkdir/config"):
        for url in (
            f"/api/files/p/read?path={path}",
            f"/api/files/read?path={repo}/{path}",
            f"/api/files/serve?path={repo}/{path}&root={repo}",
        ):
            response = env("plain", f"GET {url}")
            assert response.status_code >= 400, url
            assert marker not in response.text
    for pattern in ("*", "config", "link.cfg"):
        url = f"/api/files/p/search?query={marker}&file_pattern={pattern}"
        response = env("plain", f"GET {url}")
        assert response.status_code == 200, response.text
        assert response.json()["results"] == [], pattern


def test_a_route_with_a_fixed_file_name_does_not_follow_a_link_into_git(
    env, repo, tmp_path
):
    marker, planted = _marker_command(tmp_path)
    before = (repo / ".git" / "config").read_text()
    env(
        "plain",
        "POST /api/projects/p/changelog/save",
        json={"content": planted, "version": "1.0.0"},
    )
    _git_status(repo)
    assert not marker.exists()
    assert (repo / ".git" / "config").read_text() == before


@pytest.mark.parametrize(
    "path", [".git/config", "link.cfg", "linkdir", ".git", "sub", "sub/nested"]
)
def test_a_member_cannot_delete_git(env, repo, path):
    response = env("plain", f"DELETE /api/files/p/delete?path={path}")
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == "Deleting inside .git/ is not allowed"
    assert (repo / ".git" / "config").is_file()
    assert (repo / "sub" / "nested" / ".git").is_dir()


def test_the_guard_covers_every_way_to_change_a_file(tmp_path):
    from server import fs_guard as guard

    git_dir = tmp_path / ".git"
    (git_dir / "hooks").mkdir(parents=True)
    (git_dir / "config").write_text("c")
    out = tmp_path / "out"
    out.write_text("o")
    (tmp_path / "link").symlink_to(".git/config")
    attempts = [
        lambda: (tmp_path / "link").write_text("x"),
        lambda: os.open(git_dir / "new", os.O_WRONLY | os.O_CREAT),
        lambda: os.remove(git_dir / "config"),
        lambda: os.rmdir(git_dir / "hooks"),
        lambda: os.mkdir(git_dir / "d"),
        lambda: os.rename(out, git_dir / "config"),
        lambda: os.rename(git_dir / "config", tmp_path / "taken"),
        lambda: os.link(out, git_dir / "hard"),
        lambda: os.symlink(out, git_dir / "soft"),
        lambda: os.truncate(git_dir / "config", 0),
        lambda: shutil.rmtree(git_dir / "hooks"),
        lambda: shutil.copy(out, git_dir / "config"),
    ]
    token = guard._IN_REQUEST.set({})
    try:
        for attempt in attempts:
            with pytest.raises(PermissionError, match="is not allowed"):
                attempt()
        assert (tmp_path / "link").read_text() == "c"
        # The server's own private exclude file stays writable.
        (git_dir / "info").mkdir(parents=True, exist_ok=True)
        (git_dir / "info" / "exclude").write_text(".tfactory/\n")
        # Removing a whole checkout (a worktree) still works.
        shutil.rmtree(tmp_path)
    finally:
        guard._IN_REQUEST.reset(token)


@pytest.mark.parametrize(
    "line",
    ["GET /api/git/status?path={root}", "GET /api/files/p/diff"],
)
def test_reading_git_state_runs_no_configured_command(env, repo, tmp_path, line):
    marker, planted = _marker_command(tmp_path)
    with (repo / ".git" / "config").open("a") as fh:
        fh.write(planted)
    for args in (["add", "a.txt"], ["commit", "-qm", "a"]):
        subprocess.run(
            [
                "git",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@x.test",
                *args,
            ],
            cwd=repo,
            check=True,
        )
    marker.unlink(missing_ok=True)
    response = env("plain", line.format(root=repo))
    assert response.status_code == 200, response.text
    assert not marker.exists()


def test_every_git_call_of_the_reading_routes_is_pinned():
    unpinned = []
    for name in ("files", "projects", "changelog", "context"):
        source = (_WEB_SERVER / "server" / "routes" / f"{name}.py").read_text()
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.Call) or not node.args:
                continue
            if ast.unparse(node.func) != "subprocess.run":
                continue
            command = ast.unparse(node.args[0])
            env = [ast.unparse(k.value) for k in node.keywords if k.arg == "env"]
            if command.startswith(("['git'", "cmd")) and env != ["git_env()"]:
                unpinned.append(f"{name}.py:{node.lineno}")
    assert unpinned == []


def test_a_git_credential_is_for_its_own_organisation(env, tmp_path, monkeypatch):
    from server.services import project_workspace_service as workspace

    used = []

    async def clone(**kwargs):
        used.append(kwargs["credential"])
        raise workspace.GitOperationError("stop here")

    async def seed():
        async with env.sessions() as db:
            db.add(
                GitCredential(
                    id="cred",
                    org_id="default",
                    name="n",
                    kind="pat",
                    host="example.test",
                    token="fake-pat",
                )
            )
            await db.commit()

    async def session():
        async with env.sessions() as db:
            yield db

    monkeypatch.setenv("KMS_FERNET_KEY", Fernet.generate_key().decode())
    asyncio.run(seed())
    _on_engine(monkeypatch, "get_db", session)
    monkeypatch.setattr(workspace, "clone_or_update", clone)
    monkeypatch.setattr(workspace, "workspace_root", lambda: tmp_path)
    monkeypatch.setattr(projects, "load_projects", lambda: {})
    body = projects.ProjectCreate(
        gitUrl="https://example.test/o/r.git", gitCredentialId="cred"
    )
    for org in ("plain-personal", "default", None):
        with pytest.raises(HTTPException):
            asyncio.run(projects.create_project(body, org))
    assert used == [None, ("oauth2", "fake-pat"), ("oauth2", "fake-pat")]


@pytest.mark.parametrize(
    "line,body",
    [
        ("POST /api/orgs", {"name": "Corp"}),
        ("POST /api/orgs", {"name": "n", "slug": "corp"}),
        ("PUT /api/orgs/plain-personal", {"slug": "corp"}),
    ],
)
def test_only_an_administrator_takes_the_default_org_slug(env, monkeypatch, line, body):
    monkeypatch.setenv("APP_OIDC_DEFAULT_ORG_SLUG", "corp")

    async def join():
        async with env.sessions() as db:
            db.add(OrgMember(org_id="plain-personal", user_id="admin", role="owner"))
            await db.commit()

    asyncio.run(join())
    refused = env("plain", line, json=body)
    assert refused.status_code == 403, refused.text
    assert refused.json()["detail"] == "Administrator role required"
    allowed = env("admin", line, json=body)
    assert allowed.status_code < 300, allowed.text


def test_the_api_key_scope_decides_on_real_routes(env, tmp_path, monkeypatch):
    from server.mcp_remote import auth as mcp_auth

    scopes: set[str] = set()

    async def authenticate(_header):
        return mcp_auth.AuthenticatedKey(
            key_id="k", user_id="admin", org_id=None, scopes=frozenset(scopes)
        )

    monkeypatch.setattr(mcp_auth, "authenticate", authenticate)

    async def join():
        async with env.sessions() as db:
            db.add(OrgMember(org_id="default", user_id="admin", role="owner"))
            await db.commit()

    asyncio.run(join())
    key = {"Authorization": "Bearer acw_fake"}

    async def add_host_path(path):
        class Request:
            client = None
            headers: dict[str, str] = {}
            state = SimpleNamespace()

            async def body(self):
                return json.dumps({"path": path}).encode()

        async with env.sessions() as db:
            await proxy_add_project(Request(), key=await authenticate(""), db=db)

    scopes.update({"task:merge"})
    assert env(None, "GET /api/settings/token", headers=key).status_code == 403
    scopes.add("project:write")
    with pytest.raises(HTTPException) as denied:
        asyncio.run(add_host_path(str(tmp_path)))
    assert denied.value.detail == "Administrator role required"
    scopes.add("api:full")
    assert env(None, "GET /api/settings/token", headers=key).status_code == 403
    scopes.add("admin")
    assert env(None, "GET /api/settings/token", headers=key).status_code == 200
    # Past the administrator check: the folder itself is what is refused now.
    try:
        asyncio.run(add_host_path(str(tmp_path / "missing")))
    except HTTPException as exc:
        assert exc.detail != "Administrator role required"

    async def demote():
        async with env.sessions() as db:
            (await db.get(User, "admin")).role = "user"
            await db.commit()

    asyncio.run(demote())
    assert env(None, "GET /api/settings/token", headers=key).status_code == 403


def test_undeclared_settings_keys_are_hidden_or_masked(env, monkeypatch, tmp_path):
    monkeypatch.setattr(get_settings(), "PROJECTS_DATA_DIR", str(tmp_path))
    stored = {
        "language": "de",
        "acmeToken": "fake-acme-0123456789",
        "acme": {"api_key": "fake-nested-012345678", "hosts": [{"password": "fake-p"}]},
        "note": "fake-note",
        "phaseModels": {"planning": "opus"},
    }
    file = settings.get_settings_file()
    file.write_text(json.dumps(stored))

    plain = env("plain", "GET /api/settings")
    assert plain.json()["language"] == "de"
    assert plain.json()["phaseModels"] == {"planning": "opus"}
    assert "fake-" not in plain.text

    shown = env("admin", "GET /api/settings").json()
    assert shown["acmeToken"] == "****6789"
    assert shown["acme"] == {"api_key": "****5678", "hosts": [{"password": "****"}]}
    assert shown["note"] == "fake-note"

    # Saving the whole page back keeps the stored secrets and answers masked.
    saved = env("admin", "PUT /api/settings", json={**shown, "language": "en"})
    assert saved.status_code == 200, saved.text
    assert saved.json()["acmeToken"] == "****6789"
    after = json.loads(file.read_text())
    assert after["language"] == "en"
    for name in ("acmeToken", "acme"):
        assert after[name] == stored[name]
    env("admin", "PUT /api/settings", json={"acmeToken": "fake-new"})
    assert json.loads(file.read_text())["acmeToken"] == "fake-new"


def test_an_administrator_uses_the_terminal_routes(env, tmp_path, monkeypatch):
    from server.pty.manager import PTYManager
    from server.pty.session import PTYSession
    from server.routes import terminal

    repo = tmp_path / "repo"
    repo.mkdir()
    found = {"p": {"path": str(repo), "org_id": "default"}}
    for target in (projects, terminal):
        monkeypatch.setattr(target, "load_projects", lambda: found)
    monkeypatch.setattr(project_authz, "_load_projects", lambda: found)
    _on_engine(monkeypatch, "async_session_factory", env.sessions)
    sizes = []
    monkeypatch.setattr(
        PTYManager, "_resolve_claude_token", lambda self: (None, None, None)
    )
    monkeypatch.setattr(PTYSession, "start", lambda self: None)
    monkeypatch.setattr(PTYSession, "is_alive", lambda self: True)
    monkeypatch.setattr(PTYSession, "close", lambda self: None)
    monkeypatch.setattr(PTYSession, "resize", lambda self, c, r: sizes.append((c, r)))
    manager = PTYManager()
    monkeypatch.setattr(terminal, "get_pty_manager", lambda: manager)

    async def join():
        async with env.sessions() as db:
            db.add(OrgMember(org_id="default", user_id="admin", role="owner"))
            await db.commit()

    asyncio.run(join())

    made = env("admin", "POST /api/terminals", json={"projectId": "p", "id": "t"})
    assert made.status_code == 201, made.text
    assert list(manager.sessions) == ["t"]
    size = {"cols": 100, "rows": 30}
    assert env("admin", "POST /api/terminals/t/resize", json=size).status_code == 200
    assert sizes == [(100, 30)]
    kept = env("admin", "POST /api/terminals/t/buffer", json={"buffer": "hello"})
    assert kept.status_code == 200, kept.text
    assert env("admin", "GET /api/terminals/t/alive").json()["data"] is True
    for line in ("invoke-claude", "resume-claude"):
        called = env("admin", f"POST /api/terminals/t/{line}", json={})
        assert called.status_code == 200, called.text
    assert env("plain", "DELETE /api/terminals/t").status_code == 404
    assert env("admin", "DELETE /api/terminals/t").status_code == 204
    assert not manager.sessions


def test_a_cloned_repository_cannot_bring_links(tmp_path, monkeypatch):
    from server.services import project_workspace_service as workspaces

    for name, value in (
        ("HOME", str(tmp_path)),
        ("GIT_CONFIG_NOSYSTEM", "1"),
        ("GIT_AUTHOR_NAME", "a"),
        ("GIT_AUTHOR_EMAIL", "a@x.test"),
        ("GIT_COMMITTER_NAME", "a"),
        ("GIT_COMMITTER_EMAIL", "a@x.test"),
    ):
        monkeypatch.setenv(name, value)

    def git(*args, cwd=tmp_path):
        subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)

    outside = tmp_path / "outside"
    outside.write_text("host secret")
    source, bare = tmp_path / "source", tmp_path / "bare.git"
    git("init", "-q", "-b", "main", str(source))
    (source / "out").symlink_to(outside)
    (source / "conf").symlink_to(".git/config")
    git("add", "-A", cwd=source)
    git("commit", "-qm", "a", cwd=source)
    git("clone", "-q", "--bare", str(source), str(bare))
    git("remote", "add", "origin", str(bare), cwd=source)

    monkeypatch.setattr(workspaces, "workspace_root", lambda: tmp_path / "ws")
    monkeypatch.setattr(workspaces, "validate_git_url", lambda url: url)

    def update():
        return asyncio.run(workspaces.clone_or_update(str(bare), slug="r"))

    def check(folder, *names):
        for name in names:
            link = folder / name
            assert not link.is_symlink(), name
            link.read_text()
            link.write_text("written")
        assert outside.read_text() == "host secret"
        assert "written" not in (folder / ".git" / "config").read_text(errors="ignore")

    clone = update()
    check(clone, "out", "conf")
    git("checkout", "--force", "--", ".", cwd=clone)

    (source / "later").symlink_to(outside)
    git("add", "-A", cwd=source)
    git("commit", "-qm", "b", cwd=source)
    git("push", "-q", "origin", "main", cwd=source)
    # A clone from before the fix has no such setting; the update sets it.
    git("config", "--unset", "core.symlinks", cwd=clone)
    assert update() == clone
    check(clone, "later")
    git("worktree", "add", "-q", "-b", "w", str(tmp_path / "tree"), cwd=clone)
    assert not (tmp_path / "tree" / "later").is_symlink()


MARK = "harmless-marker-7f3a"


@pytest.fixture
def linked(env, tmp_path, monkeypatch):
    """Project "p" whose files are links to a secret outside of it."""
    secret = tmp_path / "private" / "token"
    secret.parent.mkdir()
    # One line that is valid JSON and text, so every reader can show it.
    secret.write_text(f'{{"KEY": "{MARK}", "status": "{MARK}"}}')
    root, home = tmp_path / "proj", tmp_path / "tf"
    cfg = get_settings()
    monkeypatch.setattr(cfg, "PROJECTS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(home))
    monkeypatch.setenv("PROJECT_WORKSPACE_ROOT", str(tmp_path / "clones"))
    (tmp_path / "data").mkdir()
    _on_engine(monkeypatch, "async_session_factory", env.sessions)
    record = {"path": str(root), "org_id": "plain-personal", "name": "p"}
    (tmp_path / "data" / "projects.json").write_text(json.dumps({"p": record}))
    repo_spec = root / ".tfactory" / "specs" / "001-x"
    task = home / "workspaces" / "p" / "specs" / "001-x"
    for folder in (repo_spec, task / "context", task / "findings", task / "logs"):
        folder.mkdir(parents=True, exist_ok=True)
    (task / "status.json").write_text('{"status": "done"}')
    return SimpleNamespace(
        call=env,
        secret=secret,
        root=root,
        spec=repo_spec,
        task=task,
        monkeypatch=monkeypatch,
    )


def _end_the_console_stream(monkeypatch):
    """The stream waits 30 idle seconds; let each poll count as 40."""
    real_time, real_sleep = asyncio.BaseEventLoop.time, asyncio.sleep
    skipped = [0]

    async def sleep(seconds, *args, **kwargs):
        skipped[0] += 40 if seconds == 1.0 else 0
        return await real_sleep(0 if seconds == 1.0 else seconds, *args, **kwargs)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(
        asyncio.BaseEventLoop, "time", lambda self: real_time(self) + skipped[0]
    )


_TOOL_CALL = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "tools/call",
    "params": {"name": "tfactory_get_spec", "arguments": {"task_id": "p:001-x"}},
}

# (link to plant, what it lives in, request, body)
_READERS = [
    ("qa_report.md", "spec", "GET /api/tasks/p:001-x/qa-report", None),
    ("build-progress.txt", "spec", "GET /api/tasks/p:001-x/agent-console/sse", None),
    ("build-progress.txt", "spec", "GET /api/tasks/p:001-x/logs", None),
    ("spec.md", "spec", "GET /api/tasks", None),
    ("spec.md", "spec", "GET /api/tasks/p:001-x", None),
    (".worktree_path", "spec", "GET /api/tasks/p:001-x", None),
    ("status.json", "task", "GET /api/tfactory/tasks/001-x", None),
    (
        "findings/verdicts.json",
        "task",
        "GET /api/tfactory/tasks/001-x/verdicts.json",
        None,
    ),
    (
        "context/tests_catalog.json",
        "task",
        "GET /api/tfactory/tasks/001-x/catalog",
        None,
    ),
    ("status.json", "task", "GET /api/mcp-stdio/spec-tasks/p/001-x", None),
    (
        "findings/triage_report.md",
        "task",
        "GET /api/mcp-stdio/spec-tasks/p/001-x?report=md",
        None,
    ),
    ("spec.md", "task", "POST /mcp", _TOOL_CALL),
    ("CHANGELOG.md", "root", "GET /api/projects/p/changelog", None),
    ("spec.md", "spec", "POST /api/projects/p/changelog/specs", {"taskIds": ["001-x"]}),
    (".tfactory/project_index.json", "root", "GET /api/projects/p/context", None),
    (".tfactory/.env", "root", "GET /api/projects/p/env", None),
]


@pytest.mark.parametrize(("name", "where", "line", "body"), _READERS)
def test_a_link_out_of_a_project_is_not_read(linked, name, where, line, body):
    link = getattr(linked, where) / name
    link.parent.mkdir(parents=True, exist_ok=True)
    link.unlink(missing_ok=True)
    link.symlink_to(linked.secret)
    if name == "spec.md":
        linked.secret.write_text(f"# {MARK}\n\n{MARK}\n")
    if name == ".tfactory/.env":
        linked.secret.write_text(f"OLLAMA_BASE_URL={MARK}\n")
    linked.monkeypatch.setenv("COPILOT_MCP_TFACTORY_TOKEN", SHARED)
    linked.monkeypatch.setenv("COPILOT_MCP_TFACTORY_PROJECT_ID", "p")
    linked.monkeypatch.setenv("COPILOT_MCP_TFACTORY_ORG_ID", "plain-personal")
    _end_the_console_stream(linked.monkeypatch)
    method, path = line.split(" ")
    token = {"Authorization": f"Bearer {SHARED}"}
    try:
        res = linked.call("shared", f"{method} {path}", headers=token, json=body)
        assert res.status_code != 500, res.text  # a refusal is a 403, not a fault
        answer = res.text
    except RuntimeError as exc:  # a stream that had already begun just ends
        assert isinstance(exc.__cause__, PermissionError), exc
        answer = str(exc.__cause__)
    assert MARK not in answer, answer
    assert str(linked.secret.parent) not in answer


def test_dots_after_a_link_do_not_hide_it(linked):
    """``..`` counts from the link's target, so the path as text says nothing."""
    from server.fs_guard import leaves_project

    outside = linked.secret.parent
    deep = outside.joinpath(*"abcdefgh")  # deeper than the project
    near = linked.root / "x" / "y"
    deep.mkdir(parents=True)
    near.mkdir(parents=True)
    (linked.root / "deep").symlink_to(deep)
    (linked.root / "near").symlink_to(near)

    path = f"{linked.root}/deep/" + "../" * 8 + linked.secret.name
    assert Path(path).samefile(linked.secret)
    assert leaves_project(path)
    assert not leaves_project(f"{linked.root}/near/../y")


def test_the_log_stream_does_not_follow_a_link_out(linked):
    (linked.task / "logs" / "a.log").symlink_to(linked.secret)
    url = f"/api/tfactory/tasks/001-x/logs/stream?token={SHARED}"
    client = TestClient(linked.call.app)
    try:
        with client.websocket_connect(url) as socket:
            answer = socket.receive_text()
    except Exception as exc:
        answer = repr(exc)
    assert MARK not in answer and str(linked.secret.parent) not in answer, answer


@pytest.mark.parametrize("how", ["absolute", "dotdot"])
def test_merge_takes_only_test_files_below_the_task(linked, how):
    path = str(linked.secret)
    if how == "dotdot":
        path = os.path.relpath(linked.secret, linked.task)
    verdicts = {"verdicts": [{"verdict": "accept", "test_file": path}]}
    (linked.task / "findings" / "verdicts.json").write_text(json.dumps(verdicts))
    res = linked.call(
        "shared",
        "POST /api/tfactory/tasks/001-x/merge",
        headers={"Authorization": f"Bearer {SHARED}"},
        json={"target_branch": "b"},
    )
    assert res.status_code == 400 and MARK not in res.text, res.text


def test_a_link_that_stays_in_the_project_is_read(linked):
    """Worktrees, the task workspace and links inside the folder keep working."""
    tree = linked.root / ".tfactory" / "worktrees" / "tasks" / "001-x"
    tree.mkdir(parents=True)
    (linked.root / "real.md").write_text("ok")
    (tree / "inside.md").symlink_to(linked.root / "real.md")
    (linked.task / "shared.md").write_text("ok")
    (linked.root / "to_task.md").symlink_to(linked.task / "shared.md")
    (linked.secret.parent / "alias").symlink_to(linked.root)
    from server import fs_guard

    token = fs_guard._IN_REQUEST.set({})
    try:
        for path in (tree / "inside.md", linked.root / "to_task.md"):
            assert path.read_text() == "ok"
        # A path that goes into the project through a link is not "inside" it.
        assert (linked.secret.parent / "alias" / "real.md").read_text() == "ok"
        # The server's own files are not in a project.
        assert MARK in linked.secret.read_text()
        # A linked folder is neither listed nor read, also from a thread.
        (linked.root / "out").symlink_to(linked.secret.parent)
        (linked.secret.parent / "deeper").mkdir()
        (linked.secret.parent / "deeper" / "f").write_text("x")
        for read in (
            (linked.root / "out" / "deeper" / "f").read_text,  # link two levels up
            lambda: os.listdir(linked.root / "out"),
            lambda: list(os.scandir(linked.root / "out")),
            lambda: asyncio.run(
                asyncio.to_thread((linked.root / "out" / "token").read_text)
            ),
            lambda: (linked.root / "out" / "token").write_text("x"),
        ):
            with pytest.raises(PermissionError, match="leaves its project") as refused:
                read()
            assert str(linked.secret.parent) not in str(refused.value)
    finally:
        fs_guard._IN_REQUEST.reset(token)


def test_a_clone_without_a_registry_entry_is_a_folder_of_its_own(linked, tmp_path):
    clone = tmp_path / "clones" / "c"
    clone.mkdir(parents=True)
    (clone / "out").symlink_to(linked.secret)
    from server import fs_guard

    token = fs_guard._IN_REQUEST.set({})
    try:
        with pytest.raises(PermissionError):
            (clone / "out").read_text()
    finally:
        fs_guard._IN_REQUEST.reset(token)


@pytest.mark.parametrize(
    "line",
    [
        "GET /api/settings/cli-accounts/detect",
        "GET /api/settings/cli-accounts/codex/status",
        "GET /api/settings/auth-status",
        "GET /api/settings/claude-credentials-exist",
        "GET /api/github/token",
    ],
)
def test_host_account_status_is_for_administrators(stubbed, line):
    assert stubbed("plain", line).status_code == 403
    assert stubbed("admin", line).status_code == 200


@pytest.mark.parametrize("scopes", [["mcp:read", "admin"], ["mcp:read, admin"]])
def test_only_an_administrator_mints_an_admin_key(env, scopes):
    async def join():
        async with env.sessions() as db:
            db.add(OrgMember(org_id="default", user_id="admin", role="member"))
            await db.commit()

    asyncio.run(join())
    body = {"name": "k", "org_id": "plain-personal", "scopes": scopes}
    refused = env("plain", "POST /api/keys", json=body)
    assert refused.status_code == 403 and "'admin' scope" in refused.text
    res = env("admin", "POST /api/keys", json=dict(body, org_id="default"))
    assert res.status_code < 300, res.text


def test_one_linked_file_does_not_break_the_task_list(linked):
    for name in ("spec.md", ".worktree_path", "qa_report.md", "test_plan.json"):
        (linked.spec / name).symlink_to(linked.secret)
    token = {"Authorization": f"Bearer {SHARED}"}
    res = linked.call("shared", "GET /api/tasks", headers=token)
    assert res.status_code == 200 and MARK not in res.text, res.text


def test_the_folder_of_a_link_is_the_innermost_project(linked, tmp_path):
    """Projects inside projects, and a project registered through a link."""
    data = tmp_path / "data"
    (tmp_path / "data-alias").symlink_to(data)
    inner = linked.root / "inner"
    inner.mkdir()
    (linked.root / "outer.txt").write_text("outer")
    (inner / "up").symlink_to(linked.root / "outer.txt")
    (tmp_path / "by-link").symlink_to(linked.root)
    projects_json = {
        "p": {"path": str(tmp_path / "by-link")},
        "q": {"path": str(inner)},
    }
    (data / "projects.json").write_text(json.dumps(projects_json))
    (linked.root / "plain.txt").write_text("plain")
    (linked.root / "out").symlink_to(linked.secret)
    # The registry itself is read through a link: the check must not recurse.
    linked.monkeypatch.setattr(
        get_settings(), "PROJECTS_DATA_DIR", str(tmp_path / "data-alias")
    )
    from server import fs_guard

    token = fs_guard._IN_REQUEST.set({})
    try:
        assert (tmp_path / "by-link" / "plain.txt").read_text() == "plain"
        for path in (inner / "up", linked.root / "out"):
            with pytest.raises(PermissionError, match="leaves its project"):
                path.read_text()
    finally:
        fs_guard._IN_REQUEST.reset(token)


# --- a folder is not remembered for long, or when there was nothing to see ----


@contextlib.contextmanager
def _in_a_request():
    from server import fs_guard

    token = fs_guard._IN_REQUEST.set({})
    try:
        yield fs_guard.Refused
    finally:
        fs_guard._IN_REQUEST.reset(token)


def test_a_folder_that_was_absent_is_looked_at_again(linked):
    with _in_a_request() as refused:
        with pytest.raises(FileNotFoundError):
            (linked.root / "later" / "token").read_text()
        (linked.root / "later").symlink_to(linked.secret.parent)
        with pytest.raises(refused):
            (linked.root / "later" / "token").read_text()


def test_a_folder_that_becomes_a_link_in_a_long_request_is_refused(linked):
    sub = linked.root / "sub"
    sub.mkdir()
    (sub / "token").write_text("ok")
    with _in_a_request() as refused:
        assert (sub / "token").read_text() == "ok"
        sub.rename(linked.root / "old")
        sub.symlink_to(linked.secret.parent)
        time.sleep(0.15)  # longer than a folder is remembered
        with pytest.raises(refused):
            (sub / "token").read_text()


# --- nothing is changed through a link out of a project -----------------------

_CHANGES = {
    "remove": lambda out, root: os.remove(out / "token"),
    "rmdir": lambda out, root: os.rmdir(out / "deeper"),
    "mkdir": lambda out, root: os.mkdir(out / "new"),
    "rename from": lambda out, root: os.rename(out / "token", root / "got"),
    "rename to": lambda out, root: os.rename(root / "mine", out / "put"),
    "link from": lambda out, root: os.link(out / "token", root / "got"),
    "link a link": lambda out, root: os.link(root / "shortcut", root / "got"),
    "link to": lambda out, root: os.link(root / "mine", out / "put"),
    "symlink": lambda out, root: os.symlink(root / "mine", out / "put"),
    "truncate": lambda out, root: os.truncate(root / "shortcut", 0),
    "rmtree": lambda out, root: shutil.rmtree(out / "deeper"),
    "rmtree a link/": lambda out, root: shutil.rmtree(f"{out}/"),
}


@pytest.mark.parametrize("change", _CHANGES)
def test_nothing_is_changed_through_a_link_out(linked, change):
    outside = linked.secret.parent
    (outside / "deeper").mkdir()
    (linked.root / "mine").write_text("mine")
    (linked.root / "out").symlink_to(outside)
    (linked.root / "shortcut").symlink_to(linked.secret)
    before = sorted(p.name for p in outside.iterdir())
    with _in_a_request() as refused, pytest.raises(refused):
        _CHANGES[change](linked.root / "out", linked.root)
    assert sorted(p.name for p in outside.iterdir()) == before
    assert MARK in linked.secret.read_text()


def test_a_link_in_the_project_can_itself_be_removed_and_so_can_a_worktree(linked):
    outside = linked.secret.parent
    tree = linked.root / ".tfactory" / "worktrees" / "tasks" / "001-x"
    tree.mkdir(parents=True)
    for link in (tree / "out", linked.root / "gone", linked.root / "moved"):
        link.symlink_to(outside)
    with _in_a_request():
        os.remove(linked.root / "gone")
        os.rename(linked.root / "moved", linked.root / "moved2")
        os.unlink(linked.root / "moved2")
        shutil.rmtree(tree)  # a worktree that holds a link out
    assert not tree.exists() and MARK in linked.secret.read_text()


@pytest.mark.parametrize(
    "line",
    [
        "GET /api/tasks/p:001-x/qa-report",
        "GET /api/tasks/p:001-x/logs",
    ],
)
def test_a_refused_read_is_a_403_without_the_target(linked, line):
    name = "qa_report.md" if "qa" in line else "build-progress.txt"
    (linked.spec / name).symlink_to(linked.secret)
    res = linked.call("shared", line)
    assert res.status_code == 403, res.text
    assert str(linked.secret.parent) not in res.text


# --- host state and addresses -------------------------------------------------


def test_only_an_administrator_learns_how_the_host_is_signed_in(env, monkeypatch):
    from server.services.insights_providers import base, registry

    async def detect():
        return [base.ProviderInfo("claude", True, "Claude", "c", auth_method="oauth")]

    monkeypatch.setattr(registry, "detect_all_providers", detect)
    monkeypatch.setattr(
        "server.services.insights_providers.detect_all_providers", detect
    )

    async def ask(who):
        async with env.sessions() as db:
            request = SimpleNamespace(state=SimpleNamespace(user={"id": who}))
            res = await changelog.detect_insights_providers("p", request, db)
            return res["data"][0]["authMethod"]

    assert asyncio.run(ask("plain")) is None
    assert asyncio.run(ask("admin")) == "oauth"


_ADDRESS_ROUTES = [
    "/api/ollama/status?baseUrl=",
    "/api/ollama/models?baseUrl=",
    "/api/ollama/embedding-models?baseUrl=",
    "/api/settings/ollama/models?ollamaBaseUrl=",
    "/api/settings/openai-compat/models?baseUrl=",
]


@pytest.mark.parametrize("route", _ADDRESS_ROUTES)
def test_only_an_administrator_chooses_the_address(env, tmp_path, monkeypatch, route):
    asked = []

    class Opener:
        def open(self, url, timeout):
            asked.append(url)
            raise OSError("no network in tests")

    async def get(_self, url, **_kw):
        asked.append(str(url))
        raise httpx.ConnectError("no network in tests")

    monkeypatch.setattr(git, "build_no_redirect_opener", Opener)
    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    monkeypatch.setattr(get_settings(), "PROJECTS_DATA_DIR", str(tmp_path))
    saved = {
        "llmOllamaBaseUrl": "http://10.0.0.7:11434/",
        "llmOpenaiBaseUrl": "http://10.0.0.7:11434",
    }
    (tmp_path / "settings.json").write_text(json.dumps(saved))

    res = env("plain", f"GET {route}http://10.0.0.9:1")
    assert res.status_code == 403 and not asked, res.text
    assert env("plain", f"GET {route}http://10.0.0.7:11434").status_code != 403
    assert env("admin", f"GET {route}http://10.0.0.9:1").status_code != 403
    assert len(asked) == 2


def test_the_same_path_does_not_need_a_deployment_administrator(linked):
    same = {"name": "renamed", "path": str(linked.root)}
    res = linked.call("plain", "PUT /api/projects/p", json=same)
    assert res.status_code == 200, res.text
    other = {"name": "renamed", "path": str(linked.root.parent)}
    res = linked.call("plain", "PUT /api/projects/p", json=other)
    assert res.status_code == 403, res.text


# --- what a personal API key may do to accounts -------------------------------

_ACCOUNT_PREFIXES = (
    "/api/orgs",
    "/api/keys",
    "/api/users",
    "/api/audit",
    "/api/git-credentials",
    "/api/test-credentials",
)
KEY_REFUSED = "This API key does not allow this action"


@pytest.fixture
def as_key(env, monkeypatch):
    """Calls with an ``acw_`` key of ``admin``, bound to ``org`` with ``scopes``."""
    from server.mcp_remote import auth as mcp_auth

    bound = {"org": "default", "scopes": {"api:full"}}

    async def authenticate(_header):
        return mcp_auth.AuthenticatedKey(
            key_id="k",
            user_id="admin",
            org_id=bound["org"],
            scopes=frozenset(bound["scopes"]),
        )

    monkeypatch.setattr(mcp_auth, "authenticate", authenticate)
    monkeypatch.setenv("KMS_FERNET_KEY", Fernet.generate_key().decode())

    async def seed():
        async with env.sessions() as db:
            for org in ("default", "plain-personal"):
                db.add(OrgMember(org_id=org, user_id="admin", role="owner"))
                db.add(
                    ApiKey(
                        id=f"key-{org}",
                        user_id="admin",
                        org_id=org,
                        key_hash=f"h-{org}",
                        name=org,
                    )
                )
            db.add(
                GitCredential(
                    id="cred-other",
                    org_id="plain-personal",
                    name="c",
                    kind="pat",
                    token="t",
                )
            )
            await db.commit()

    asyncio.run(seed())

    def call(line, org="default", admin=False, **kw):
        bound["org"] = org
        bound["scopes"] = {"api:full", "admin"} if admin else {"api:full"}
        return env("plain", line, headers={"Authorization": "Bearer acw_fake"}, **kw)

    call.env = env
    return call


def _account_routes(app):
    """Every route that the key rule has to cover, however it was added."""

    def calls(dependant):
        for sub in dependant.dependencies:
            yield sub.call
            yield from calls(sub)

    modules = ("organizations", "api_keys", "gdpr", "audit")
    for route in app.routes:
        if not hasattr(route, "dependant"):
            continue
        found = set(calls(route.dependant))
        if (
            route.path.startswith(_ACCOUNT_PREFIXES)
            or route.endpoint.__module__.rsplit(".", 1)[-1] in modules
            or any(isinstance(c, organizations.OrgRoleChecker) for c in found)
        ):
            yield route, found


def test_every_account_route_carries_the_key_rule(app):
    routes = list(_account_routes(app))
    assert len(routes) >= 20
    missing = [r.path for r, found in routes if key_guard.guard_api_key not in found]
    assert not missing


def test_a_narrow_key_changes_no_account(app, as_key, monkeypatch):
    async def fake(**_kwargs):
        return JSONResponse({"stubbed": True})

    monkeypatch.setattr(fastapi.routing, "run_endpoint_function", fake)
    for route, _found in _account_routes(app):
        if "credentials" in route.path:
            continue  # stored secrets are bound to the org, not admin-only
        for method in route.methods - {"HEAD"}:
            if method == "GET" and "audit" not in route.path:
                continue
            path = re.sub(r"{\w+}", "default", route.path)
            res = as_key(f"{method} {path}")
            assert res.status_code == 403, (method, path, res.text)
            assert KEY_REFUSED in res.text, (method, path, res.text)
    assert as_key("GET /api/orgs/default/members").status_code == 200
    org = {"name": "new org", "slug": "new-org"}
    assert as_key("POST /api/orgs", admin=True, json=org).status_code == 200
    # A session login is not a key: nothing changes for it.
    assert as_key.env("plain", "POST /api/orgs", json=org).status_code == 200


@pytest.mark.parametrize(
    ("line", "org", "body"),
    [
        ("GET /api/orgs/plain-personal/members", "default", None),
        ("GET /api/git-credentials?org_id=plain-personal", "default", None),
        ("POST /api/test-credentials", "default", {"org_id": "plain-personal"}),
        ("DELETE /api/git-credentials/cred-other", "default", None),
        ("DELETE /api/keys/key-plain-personal", "default", None),
        ("GET /api/audit/export?org_id=plain-personal", "default", None),
        ("POST /api/orgs", "plain-personal", {"name": "n", "slug": "nnn"}),
        ("POST /api/users/admin/gdpr-erasure", "plain-personal", None),
    ],
)
def test_a_key_is_refused_outside_its_organisation(
    as_key, monkeypatch, line, org, body
):
    async def fake(**_kwargs):
        return JSONResponse({"stubbed": True})

    monkeypatch.setattr(fastapi.routing, "run_endpoint_function", fake)
    res = as_key(line, org=org, admin=True, json=body)
    assert res.status_code == 403 and KEY_REFUSED in res.text, res.text


def test_a_key_lists_only_its_own_organisation(as_key):
    assert [o["id"] for o in as_key("GET /api/orgs").json()] == ["default"]
    assert [k["org_id"] for k in as_key("GET /api/keys").json()] == ["default"]
