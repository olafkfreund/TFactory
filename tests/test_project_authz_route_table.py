"""Keep project-bearing routes and MCP tools behind the shared authorization rule."""

from __future__ import annotations

import importlib
import inspect
import sys
from collections.abc import Awaitable
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.routing import APIRoute, APIWebSocketRoute
from httpx import ASGITransport, AsyncClient

_WEB_SERVER = Path(__file__).resolve().parents[1] / "apps" / "web-server"
if str(_WEB_SERVER) not in sys.path:
    sys.path.insert(0, str(_WEB_SERVER))

from server.database.engine import get_db  # noqa: E402
from server.main import create_app  # noqa: E402
from server.mcp_remote import tools as remote_tools  # noqa: E402
from server.mcp_remote.auth import AuthenticatedKey  # noqa: E402
from server.mcp_remote.server import router as mcp_remote_router  # noqa: E402
from server.mcp_stdio import auth as stdio_auth  # noqa: E402
from server.rmux import console_router  # noqa: E402
from server.routes import execution, project_authz, projects  # noqa: E402
from server.websockets import task_access  # noqa: E402

stdio_router = importlib.import_module("server.mcp_stdio.router")


# Routes that pass without a project guard, grouped by the reason each is exempt.
_NON_PROJECT_GROUPS: dict[str, tuple[tuple[str, str], ...]] = {
    "browser error log: accepted without a session": (("POST", "/api/logs/frontend"),),
    "public or pre-login: served without a session": (
        ("GET", "/.well-known/agent-skills/index.json"),
        ("GET", "/api/auth/oidc/enabled"),
        ("GET", "/api/auth/oidc/login"),
        ("GET", "/api/health"),
        ("POST", "/api/auth/login"),
        ("POST", "/api/auth/logout"),
        ("POST", "/api/auth/oidc/logout"),
    ),
    "refresh: the handler checks the refresh token in the request": (
        ("POST", "/api/auth/refresh"),
        ("POST", "/api/auth/oidc/refresh"),
    ),
    "metrics scrape: needs the METRICS_SCRAPE_TOKEN bearer when one is set; no user session": (
        ("GET", "/metrics"),
    ),
    "OIDC callback: authorize_access_token checks the state against the session that started it": (
        ("GET", "/api/auth/oidc/callback"),
    ),
    "mail OAuth callback: a one-time state value identifies the user who started it": (
        ("GET", "/api/email/auth/outlook/callback"),
        ("GET", "/api/email/auth/gmail/callback"),
    ),
    "handback webhook: the handler compares the shared handback secret; no user session": (
        ("POST", "/api/handback/aifactory-complete"),
    ),
    "public badge: serves only aggregate counts for a README, by design (#241)": (
        ("GET", "/api/badges/{project_id}/{spec_id}/test-acceptance.svg"),
    ),
    "MCP transport: authenticates the acw key; projects are authorized per tool call": (
        ("GET", "/api/mcp-remote/sse"),
        ("POST", "/api/mcp-remote/messages/"),
    ),
    "caller's own account: rows are selected or created for the signed-in user's id": (
        ("GET", "/api/auth/me"),
        ("GET", "/api/orgs"),
        ("POST", "/api/orgs"),
        ("GET", "/api/keys"),
        ("GET", "/api/notifications"),
        ("GET", "/api/notifications/unread-count"),
        ("GET", "/api/llm-endpoints"),
        ("GET", "/api/llm-endpoints/{endpoint_id}"),
        ("GET", "/api/email/accounts"),
        ("GET", "/api/email/auth/outlook/start"),
        ("GET", "/api/email/auth/gmail/start"),
        ("POST", "/api/keys"),
        ("POST", "/api/notifications/{notification_id}/read"),
        ("POST", "/api/notifications/read-all"),
        ("POST", "/api/llm-endpoints"),
        ("POST", "/api/email/test/{account_id}"),
        ("PUT", "/api/llm-endpoints/{endpoint_id}"),
        ("DELETE", "/api/keys/{key_id}"),
        ("DELETE", "/api/llm-endpoints/{endpoint_id}"),
        ("DELETE", "/api/email/accounts/{account_id}"),
    ),
    "organization routes: an org-role dependency or an in-handler membership check; no project named": (
        ("GET", "/api/orgs/{org_id}"),
        ("GET", "/api/orgs/{org_id}/members"),
        ("GET", "/api/orgs/{org_id}/audit"),
        ("GET", "/api/audit/export"),
        ("GET", "/api/git-credentials"),
        ("GET", "/api/test-credentials"),
        ("POST", "/api/orgs/{org_id}/members/invite"),
        ("POST", "/api/git-credentials"),
        ("POST", "/api/test-credentials"),
        ("PUT", "/api/orgs/{org_id}"),
        ("PUT", "/api/orgs/{org_id}/members/{user_id}"),
        ("DELETE", "/api/orgs/{org_id}"),
        ("DELETE", "/api/orgs/{org_id}/members/{user_id}"),
        ("DELETE", "/api/git-credentials/{cred_id}"),
        ("DELETE", "/api/test-credentials/{cred_id}"),
    ),
    "fixed reply or pure function of the request: reads and changes nothing": (
        ("GET", "/api/terminals/session-dates"),
        ("GET", "/api/terminals/sessions/{date}"),
        ("GET", "/api/settings/source-env"),
        ("GET", "/api/settings/source-token-check"),
        ("GET", "/api/memory/databases"),
        ("GET", "/api/updates/source/version"),
        ("POST", "/api/terminals/generate-name"),
        ("POST", "/api/memory/test-connection"),
        ("POST", "/api/memory/validate-api-key"),
        ("POST", "/api/memory/test-graphiti"),
    ),
    "deployment-wide read: host or deployment state, no project named; any signed-in caller": (
        ("GET", "/api/settings/tab-state"),
        ("GET", "/api/settings/auto-switch"),
        ("GET", "/api/settings/local-llm/detect"),
        ("GET", "/api/provider-runtimes"),
        ("GET", "/api/cloud/assessments"),
        ("GET", "/api/cloud/assessments/{assessment_id}"),
        ("GET", "/api/cloud/assessments/{assessment_id}/download/{kind}"),
        ("GET", "/api/cloud/assessment"),
        ("GET", "/api/portal-tests/portals"),
        ("GET", "/api/visual-inspections"),
        ("GET", "/api/visual-inspections/{run_id}"),
        ("GET", "/api/visual-inspections/{run_id}/download/{kind}"),
        ("GET", "/api/visual-inspections/{run_id}/screenshots/{name}"),
        ("GET", "/api/email/credentials-status"),
        ("GET", "/api/github/cli/check"),
        ("GET", "/api/capabilities"),
        ("GET", "/api/ollama/installed"),
        ("GET", "/api/claude-code/version"),
        ("GET", "/api/mcp/detect"),
        ("GET", "/api/updates/source/check"),
        ("GET", "/api/memory/infrastructure"),
        ("GET", "/api/skills/categories"),
        ("GET", "/api/skills/list"),
        ("GET", "/api/skills/search"),
        ("GET", "/api/skills/suggest"),
        ("GET", "/api/skills/{category}/{skill_name}"),
        ("POST", "/api/tasks/worktree/detect-tools"),
    ),
    "settings read: stored secrets go to administrators only": (
        ("GET", "/api/settings"),
    ),
}
NON_PROJECT_ROUTES = {
    route: reason for reason, routes in _NON_PROJECT_GROUPS.items() for route in routes
}

# Path names a project or task, but no dependency can check it.
PATH_ROUTES_WITHOUT_DEPENDENCY: dict[tuple[str, str], str] = {
    (
        "POST",
        "/api/specs/{project_id}/{spec_id}/pr",
    ): "the id may be a name or slug: the handler resolves it, then checks member",
    (
        "GET",
        "/api/badges/{project_id}/{spec_id}/test-acceptance.svg",
    ): "public by design",
    (
        "GET",
        "/api/mcp-stdio/spec-tasks/{project_id}/{spec_id}",
    ): "scope dependency only; the handler resolves the id, then checks viewer",
    (
        "POST",
        "/api/mcp-stdio/projects/{project_id}/tasks/archive",
    ): "scope dependency only; the handler resolves the id, then checks member",
    (
        "POST",
        "/api/mcp-stdio/spec-tasks/{project_id}/{spec_id}/rerun",
    ): "scope dependency only; the handler resolves the id, then checks member",
}

# The walk cannot look for a guard on a mount or a plain route, so each is named here.
# The docs pages exist only with DEBUG on.
OTHER_ROUTES = {
    ("Mount", ""),  # the built frontend
    ("Route", "/openapi.json"),
    ("Route", "/docs"),
    ("Route", "/docs/oauth2-redirect"),
    ("Route", "/redoc"),
}

_RESOURCE_PARAMS = {"project_id", "projectId", "task_id", "spec_id"}


def _dependency_guard(route: APIRoute | APIWebSocketRoute) -> bool:
    """A mounted guard for one of the route's own project or task parameters."""
    required = route.param_convertors.keys() & _RESOURCE_PARAMS

    def walk(dependant: Any) -> bool:
        return any(
            project_authz.dependency_guard_params(dep.call) & (required | {"*"})
            or walk(dep)
            for dep in dependant.dependencies
        )

    return walk(route.dependant)


def _route_is_guarded(route: APIRoute | APIWebSocketRoute) -> bool:
    return _dependency_guard(route) or route.endpoint in project_authz.ENDPOINT_GUARDS


def _names(obj: Any, seen: set[int]) -> set[str]:
    """Names the handler and its same-module helpers refer to."""
    code = getattr(obj, "__code__", obj)
    if id(code) in seen:
        return set()
    seen.add(id(code))
    names = set(code.co_names) | set(code.co_freevars)
    for const in code.co_consts:
        if inspect.iscode(const):
            names |= _names(const, seen)
    module_globals = getattr(obj, "__globals__", {})
    for name in code.co_names:
        helper = module_globals.get(name)
        if inspect.isfunction(helper) and helper.__module__ == obj.__module__:
            names |= _names(helper, seen)
    return names


def _app() -> FastAPI:
    app = create_app()
    # create_app() mounts these two only when their feature is enabled.
    app.include_router(console_router)
    app.include_router(mcp_remote_router)
    return app


def _keys(route: APIRoute | APIWebSocketRoute) -> list[tuple[str, str]]:
    if isinstance(route, APIWebSocketRoute):
        return [("WS", route.path)]
    return [(method, route.path) for method in route.methods]


def test_every_route_is_guarded_or_listed() -> None:
    """A registered guard dependency, a guarded_by declaration or a listed reason."""
    listed = NON_PROJECT_ROUTES.keys()
    seen: set[tuple[str, str]] = set()
    unguarded: set[tuple[str, str]] = set()
    no_dependency: set[tuple[str, str]] = set()
    other: set[tuple[str, str]] = set()
    for route in _app().routes:
        if not isinstance(route, (APIRoute, APIWebSocketRoute)):
            other.add((type(route).__name__, getattr(route, "path", "")))
            continue
        guarded = _route_is_guarded(route)
        for key in _keys(route):
            seen.add(key)
            if not guarded:
                unguarded.add(key)
            if (
                isinstance(route, APIRoute)
                and route.param_convertors.keys()
                & {"project_id", "projectId", "task_id"}
                and not _dependency_guard(route)
            ):
                no_dependency.add(key)

    assert not other - OTHER_ROUTES, f"not looked at: {sorted(other - OTHER_ROUTES)}"
    assert not unguarded - listed, f"unguarded: {sorted(unguarded - listed)}"
    assert not listed - seen, f"stale entries: {sorted(listed - seen)}"
    assert not listed - unguarded, f"now guarded: {sorted(listed - unguarded)}"
    assert no_dependency == PATH_ROUTES_WITHOUT_DEPENDENCY.keys()
    assert sum(map(len, _NON_PROJECT_GROUPS.values())) == len(NON_PROJECT_ROUTES)
    reasons = [*NON_PROJECT_ROUTES.values(), *PATH_ROUTES_WITHOUT_DEPENDENCY.values()]
    assert all(reason.strip() for reason in reasons)


def _depends_on(dependant: Any, factory: Any) -> bool:
    """A registered closure made by exactly this factory."""
    return any(
        (
            project_authz.is_project_guard(dep.call)
            and dep.call.__module__ == factory.__module__
            and dep.call.__qualname__.startswith(f"{factory.__qualname__}.")
        )
        or _depends_on(dep, factory)
        for dep in dependant.dependencies
    )


def _unreferenced_guards(app: FastAPI) -> list[str]:
    """Declared guards the handler neither refers to nor runs as a dependency."""
    missing = []
    for route in app.routes:
        if not isinstance(route, (APIRoute, APIWebSocketRoute)):
            continue
        endpoint = route.endpoint
        names = _names(endpoint, set())
        for guard in project_authz.ENDPOINT_GUARDS.get(endpoint, ()):
            # A factory guard appears by its factory's name.
            name = guard.__qualname__.split(".")[0]
            # require_acw_access is only ever used as a dependency.
            if name == "require_acw_access":
                used = _depends_on(route.dependant, guard)
            else:
                used = name in names
            if not used:
                missing.append(f"{endpoint.__module__}.{endpoint.__name__}: {name}")
    return sorted(set(missing))


def test_declared_guards_are_referenced_by_their_handler() -> None:
    missing = _unreferenced_guards(_app())
    assert not missing, "\n".join(missing)


def test_route_guard_rules() -> None:
    app = FastAPI()
    viewer = Depends(project_authz.ProjectAccessChecker("viewer"))

    @app.get("/api/loaded-only")
    async def loaded_only() -> dict[str, bool]:
        return {"ok": bool(project_authz.require_project_role)}

    @app.get("/api/tasks/{task_id}/x", dependencies=[viewer])
    async def project_guard_on_task_route(task_id: str) -> None:
        return None

    @app.get("/api/projects/{project_id}/x", dependencies=[viewer])
    async def guarded(project_id: str) -> None:
        return None

    @app.get("/api/tasks/{task_id}/admin", dependencies=project_authz.ADMIN_ONLY)
    async def admin_only(task_id: str) -> None:
        return None

    @app.get("/api/declared-only")
    @project_authz.guarded_by(stdio_auth.require_acw_access)
    async def declared_only() -> None:
        return None

    @app.get("/api/depends")
    @project_authz.guarded_by(stdio_auth.require_acw_access)
    async def depends(
        _key: Any = Depends(stdio_auth.require_acw_access("task:write")),
    ) -> None:
        return None

    # Same name, but nobody registered it.
    def require_acw_access(scope: str) -> Any:
        async def _check() -> None:
            return None

        return _check

    require_acw_access.__qualname__ = "require_acw_access"
    lookalike_check = require_acw_access("task:write")
    lookalike_check.__qualname__ = "require_acw_access.<locals>._check"

    @app.get("/api/lookalike", dependencies=[Depends(lookalike_check)])
    @project_authz.guarded_by(stdio_auth.require_acw_access)
    async def lookalike() -> None:
        return None

    class Loose(project_authz.ProjectAccessChecker):
        async def __call__(self) -> None:  # type: ignore[override]
            return None

    @app.get(
        "/api/projects/{project_id}/loose", dependencies=[Depends(Loose("viewer"))]
    )
    async def loose(project_id: str) -> None:
        return None

    @app.options("/api/tasks/{task_id}/x")
    async def explicit_options(task_id: str) -> None:
        return None

    assert [m.split(".")[-1] for m in _unreferenced_guards(app)] == [
        "declared_only: require_acw_access",
        "lookalike: require_acw_access",
    ]

    routes = {r.path: r for r in app.routes if isinstance(r, APIRoute)}
    assert not _route_is_guarded(routes["/api/loaded-only"])
    assert not _route_is_guarded(routes["/api/tasks/{task_id}/x"])
    assert _route_is_guarded(routes["/api/projects/{project_id}/x"])
    assert _route_is_guarded(routes["/api/tasks/{task_id}/admin"])
    assert not _route_is_guarded(routes["/api/projects/{project_id}/loose"])
    assert ("OPTIONS", "/api/tasks/{task_id}/x") in [
        key
        for route in app.routes
        if isinstance(route, APIRoute)
        for key in _keys(route)
    ]
    with pytest.raises(ValueError, match="registered project guards"):
        project_authz.guarded_by(loaded_only)
    assert "require_project_role" not in _names(guarded, set())


def test_sensitive_route_dependency_roles() -> None:
    required = {
        ("GET", "/api/projects/{projectId}/env"): "viewer",
        ("PATCH", "/api/projects/{projectId}/env"): "admin",
        ("PUT", "/api/files/{project_id}/write"): "member",
        ("DELETE", "/api/projects/{project_id}"): "admin",
    }
    checked = set()
    for route in create_app().routes:
        if not isinstance(route, APIRoute):
            continue
        for method in route.methods:
            key = (method, route.path)
            if key not in required:
                continue
            roles = [
                dependency.call.minimum_role
                for dependency in route.dependant.dependencies
                if isinstance(dependency.call, project_authz.ProjectAccessChecker)
            ]
            assert (
                roles and max(roles, key=project_authz.ROLE_LEVELS.get) == required[key]
            )
            checked.add(key)
    assert checked == required.keys()


def test_mcp_registries_use_authorized_dispatch() -> None:
    remote_names = {tool["name"] for tool in remote_tools.get_tool_definitions()}
    assert remote_names == set(remote_tools._SCOPE_FOR_TOOL)
    stdio_routes = [
        route for route in stdio_router.router.routes if isinstance(route, APIRoute)
    ]
    assert len(stdio_routes) >= 16


@pytest.mark.parametrize(
    ("case", "principal", "project_id", "role", "expected"),
    [
        ("unknown", {"id": "member", "org_id": "A"}, "missing", "viewer", 404),
        ("non_member", {"id": "outsider", "org_id": "A"}, "pa", "viewer", 404),
        ("insufficient", {"id": "viewer", "org_id": "A"}, "pa", "member", 403),
        (
            "scope_viewer",
            {"id": "owner", "org_id": "A", "api_key_id": "k", "scopes": ["mcp:read"]},
            "pa",
            "viewer",
            200,
        ),
        (
            "scope_ceiling",
            {"id": "owner", "org_id": "A", "api_key_id": "k", "scopes": ["mcp:read"]},
            "pa",
            "member",
            403,
        ),
        (
            "cross_team_service",
            {
                "id": None,
                "org_id": "B",
                "api_key_id": "k",
                "scopes": ["mcp:read"],
                "scoped_service": True,
            },
            "pa",
            "viewer",
            404,
        ),
        (
            "legacy_disabled",
            {"id": "default", "is_legacy_token": True},
            "pa",
            "viewer",
            404,
        ),
        ("local", None, "pa", "member", 200),
    ],
)
@pytest.mark.parametrize("surface", ["rest", "websocket", "mcp"])
@pytest.mark.asyncio
async def test_shared_authz_matrix(  # noqa: PLR0913 - pytest matrix inputs
    monkeypatch: pytest.MonkeyPatch,
    case: str,
    principal: dict[str, Any] | None,
    project_id: str,
    role: str,
    expected: int,
    surface: str,
) -> None:
    settings = SimpleNamespace(
        DISABLE_AUTH=case == "local",
        PROJECTS_BACKEND="json",
        LEGACY_SHARED_TOKEN_FULL_ACCESS=case != "legacy_disabled",
    )
    monkeypatch.setattr(project_authz, "get_settings", lambda: settings)
    monkeypatch.setattr(projects, "load_projects", lambda: {"pa": {"org_id": "A"}})
    monkeypatch.setattr(project_authz, "_load_projects", projects.load_projects)
    members = {"viewer": "viewer", "owner": "owner", "member": "member"}
    db = AsyncMock()
    row = (
        SimpleNamespace(role=members[principal["id"]])
        if principal and principal.get("id") in members
        else None
    )
    db.execute.return_value = SimpleNamespace(scalar_one_or_none=lambda: row)
    monkeypatch.setattr(project_authz, "_audit_authz_denial", AsyncMock())

    check: Awaitable[Any]
    if surface == "rest":
        check = project_authz.ProjectAccessChecker(role).check(
            principal, project_id, db
        )
    elif surface == "websocket":

        @asynccontextmanager
        async def session() -> Any:
            yield db

        monkeypatch.setattr(task_access, "async_session_factory", session)
        # Task streams require viewer; member-only socket actions use the
        # shared rule directly with their higher minimum role.
        check = (
            task_access._authorize_project(principal, project_id)
            if role == "viewer"
            else project_authz.require_project_role(principal, project_id, role, db)
        )
    else:
        monkeypatch.setattr(stdio_router, "acw_principal", lambda _key: principal)
        check = stdio_router._authorize_key(object(), project_id, db, role)
    try:
        result = await check
    except HTTPException as exc:
        assert exc.status_code == expected
    else:
        assert expected == 200
        if surface == "rest":
            assert isinstance(result, dict)
        elif surface == "websocket" and role == "member":
            assert isinstance(result, project_authz.EffectiveProjectAccess)
        else:
            assert result is None
        if case == "scope_viewer":
            access = await project_authz.require_project_role(
                principal, project_id, role, db
            )
            assert access.role == "viewer"


@pytest.mark.asyncio
async def test_uncredited_dependency_route_refuses_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The one route whose dependency reads the project from the raw query (#1875)."""
    db = AsyncMock()
    db.execute.return_value = SimpleNamespace(
        scalar_one_or_none=lambda: SimpleNamespace(role="viewer")
    )
    settings = SimpleNamespace(
        DISABLE_AUTH=False,
        PROJECTS_BACKEND="json",
        LEGACY_SHARED_TOKEN_FULL_ACCESS=False,
    )
    monkeypatch.setattr(project_authz, "get_settings", lambda: settings)
    monkeypatch.setattr(
        project_authz, "_load_projects", lambda: {"p1": {"org_id": "A"}}
    )
    monkeypatch.setattr(project_authz, "_audit_authz_denial", AsyncMock())

    async def authenticate(_header: str | None) -> AuthenticatedKey:
        return AuthenticatedKey(
            key_id="key",
            user_id="viewer",
            org_id="A",
            scopes=frozenset({"task:write"}),
        )

    monkeypatch.setattr(stdio_auth.mcp_remote_auth, "authenticate", authenticate)
    reached = AsyncMock()
    monkeypatch.setattr(execution, "create_and_run_task", reached)
    app = FastAPI()
    app.include_router(stdio_router.router)
    app.dependency_overrides[get_db] = lambda: db

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/mcp-stdio/tasks/create-and-run?project_id=p1&title=t&description=d",
            headers={"Authorization": "Bearer key"},
        )
    assert response.status_code == 403, response.text
    reached.assert_not_awaited()
