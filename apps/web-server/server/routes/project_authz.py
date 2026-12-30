"""Project authorization shared by REST, WebSocket, and MCP callers."""

from __future__ import annotations

import contextlib
import importlib
import logging
import os
import re
import time
import weakref
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, TypeVar, cast

from factory_common.logsafe import sanitize_log
from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from server.config import get_settings
from server.database.engine import get_db
from server.database.models import Organization, OrgMember, Project, User
from server.oidc.client import is_oidc_enabled
from server.routes.organizations import ROLE_LEVELS
from server.services.project_store import get_project_store

from ._specpath import contained_path, safe_component, trusted_project_root
from .auth_routes import _admin_only
from .key_guard import ADMIN_SCOPE

logger = logging.getLogger(__name__)
_FORBIDDEN = status.HTTP_403_FORBIDDEN

__all__ = [
    "ADMIN_SCOPE",
    "SCOPE_CEILING",
    "EffectiveProjectAccess",
    "ProjectAccessChecker",
    "TaskAccessChecker",
    "authorize_project_for_user",
    "canonical_project_path",
    "check_project_access",
    "creator_org",
    "is_deployment_admin",
    "is_service_principal",
    "require_admin_principal",
    "require_deployment_admin",
    "require_project_role",
    "require_task_access",
    "resolve_project_id",
    "resolve_task_project",
    "visible_project_ids",
]

SCOPE_CEILING = {
    "mcp:read": "viewer",
    "project:write": "member",
    "task:write": "member",
    "plan:write": "member",
    "mcp:write": "member",
    "task:merge": "admin",
    "api:full": "admin",
}


_T = TypeVar("_T")

# Registry read by the route-table authz test (#1875); nothing here runs on a request.
_PROJECT_GUARDS: weakref.WeakKeyDictionary[object, frozenset[str]] = (
    weakref.WeakKeyDictionary()
)
ENDPOINT_GUARDS: dict[object, tuple[object, ...]] = {}


def project_guard(obj: _T, *, path_params: tuple[str, ...] = ()) -> _T:
    """Register a project-access guard (function, class or dependency closure)."""
    _PROJECT_GUARDS[obj] = frozenset(path_params)
    return obj


def project_guard_for(*path_params: str) -> Callable[[_T], _T]:
    """Register a dependency for the route parameters it authorizes."""

    def register(obj: _T) -> _T:
        return project_guard(obj, path_params=path_params)

    return register


def dependency_guard_params(obj: object) -> frozenset[str]:
    """A class dependency constructs a checker without running its check."""
    if not isinstance(obj, type):
        for guard, params in _PROJECT_GUARDS.items():
            if obj is guard:
                return params
        # The exact class: a subclass may override the check.
        return _PROJECT_GUARDS.get(type(obj), frozenset())
    return frozenset()


def is_project_guard(obj: object) -> bool:
    return any(
        obj is guard or (isinstance(guard, type) and isinstance(obj, guard))
        for guard in _PROJECT_GUARDS
    )


def guarded_by(*guards: object) -> Callable[[_T], _T]:
    """Declare the registered guard(s) a route handler calls in its body, or runs as
    a dependency the route-table test cannot credit (it reads the raw Request)."""
    if not guards or not all(is_project_guard(g) for g in guards):
        raise ValueError("guarded_by needs registered project guards")

    def mark(endpoint: _T) -> _T:
        ENDPOINT_GUARDS[endpoint] = guards
        return endpoint

    return mark


@dataclass(frozen=True)
class EffectiveProjectAccess:
    project_id: str
    org_id: str
    role: str


def _auth_disabled() -> bool:
    """Whether global auth is off (dev mode). Mirrors TokenAuthMiddleware so the
    authz dependency also no-ops under DISABLE_AUTH."""
    return bool(get_settings().DISABLE_AUTH)


def is_service_principal(user: dict[str, Any] | None) -> bool:
    """Whether local mode or the enabled legacy token has host-wide access."""
    return _auth_disabled() or bool(
        isinstance(user, dict)
        and user.get("is_legacy_token") is True
        and get_settings().LEGACY_SHARED_TOKEN_FULL_ACCESS
    )


async def is_deployment_admin(
    principal: dict[str, Any] | None, db: AsyncSession
) -> bool:
    """Who may read deployment secrets, change settings and run host actions.

    Local mode; the full-access shared token; an OIDC user who is admin or owner
    of the OIDC default org (re-synced on every login); any other user whose own
    ``role`` is ``admin``. Owning some other org never counts.
    """
    if is_service_principal(principal):
        return True
    user_id = (principal or {}).get("id")
    # The shared token names user "default"; never resolve it to that account.
    if not user_id or (principal or {}).get("is_legacy_token"):
        return False
    # An API key also needs the ``admin`` scope. ``api:full`` is not enough:
    # every REST key holds it.
    if (principal or {}).get("api_key_id") and ADMIN_SCOPE not in (
        (principal or {}).get("scopes") or ()
    ):
        return False
    user = await db.get(User, user_id)
    if user is None or not user.is_active:
        return False
    # Without the oidc_sub test a local user could create the "default" org first.
    if not (user.oidc_sub and is_oidc_enabled()):
        return user.role == "admin"
    slug = os.environ.get("APP_OIDC_DEFAULT_ORG_SLUG", "default")
    row = (
        await db.execute(
            select(OrgMember.role, OrgMember.org_id)
            .join(Organization, Organization.id == OrgMember.org_id)
            .where(Organization.slug == slug, OrgMember.user_id == user_id)
        )
    ).first()
    return (
        row is not None
        and row.role in ("admin", "owner")
        # an API key limited to another org does not carry the role
        and (principal or {}).get("org_id") in (None, row.org_id)
    )


@project_guard_for("*")
async def require_deployment_admin(
    request: Request, db: Annotated[AsyncSession, Depends(get_db)]
) -> None:
    """403 unless the caller is a deployment administrator."""
    await require_admin_principal(getattr(request.state, "user", None), db)


# The register route's dependency: it only calls require_deployment_admin, in its body.
project_guard(_admin_only, path_params=("*",))


@project_guard
async def require_admin_principal(
    principal: dict[str, Any] | None, db: AsyncSession
) -> None:
    """``require_deployment_admin`` for a handler that already has the principal."""
    if not await is_deployment_admin(principal, db):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator role required",
        )


ADMIN_ONLY = [Depends(require_deployment_admin)]


_MAX_REMEMBERED_PROJECTS = 1024
_shared_token_hour: dict[str, int] = {}


def _first_shared_token_use_this_hour(project_id: str) -> bool:
    """True once per project and clock hour, so the warning cannot fill the log."""
    hour = int(time.time() // 3600)
    if _shared_token_hour.get(project_id) == hour:
        return False
    if (
        len(_shared_token_hour) >= _MAX_REMEMBERED_PROJECTS
    ):  # the id can come from the request
        _shared_token_hour.clear()
    _shared_token_hour[project_id] = hour
    return True


def check_project_access(  # noqa: PLR0912
    user: dict[str, Any] | None,
    project: dict[str, Any] | None,
    membership: OrgMember | None,
    minimum_role: str = "viewer",
) -> EffectiveProjectAccess:
    """Apply visibility, team-grant, and token-scope rules to a loaded project."""
    if not user and not _auth_disabled():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    user = user or {}
    project_id = str(project["id"])
    if _auth_disabled():
        return EffectiveProjectAccess(project_id, "default", "owner")
    if (
        user.get("is_legacy_token") is True
        and get_settings().LEGACY_SHARED_TOKEN_FULL_ACCESS
    ):
        if _first_shared_token_use_this_hour(project_id):
            logger.warning(
                "authz.legacy_token_bypass project=%s", sanitize_log(project_id)
            )
        return EffectiveProjectAccess(
            project_id, str(project.get("org_id") or "default"), "owner"
        )
    if user.get("is_legacy_token") is True:
        raise HTTPException(status_code=404, detail="Project not found")
    if user.get("is_copilot_token") is True:
        if user.get("project_id") == project_id or (
            user.get("org_id") and user["org_id"] == project.get("org_id")
        ):
            return EffectiveProjectAccess(
                project_id, str(project.get("org_id") or "default"), "owner"
            )
        raise HTTPException(404, "Project not found")

    org_id = project.get("org_id")
    if (
        not org_id
        or (user.get("api_key_id") and user.get("org_id") != org_id)
        or (user.get("org_id") and user["org_id"] != org_id)
    ):
        raise HTTPException(status_code=404, detail="Project not found")
    grant = (
        membership.role
        if membership is not None
        else (
            "owner"
            if user.get("scoped_service") and user.get("org_id") == org_id
            else None
        )
    )
    if grant not in ROLE_LEVELS:
        raise HTTPException(status_code=404, detail="Project not found")

    scopes = user.get("scopes")
    if user.get("api_key_id"):
        ceiling = max(
            (
                ROLE_LEVELS[SCOPE_CEILING[scope]]
                for scope in scopes or ()
                if scope in SCOPE_CEILING
            ),
            default=-1,
        )
        if "api:full" in (scopes or ()) and membership is not None and grant == "owner":
            ceiling = ROLE_LEVELS["owner"]
    else:
        ceiling = ROLE_LEVELS["owner"]
    level = min(ROLE_LEVELS[grant], ceiling)
    if level < ROLE_LEVELS["viewer"]:
        raise HTTPException(status_code=404, detail="Project not found")
    if level < ROLE_LEVELS[minimum_role]:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"This action requires at least '{minimum_role}' project role",
        )
    role = next(role for role, role_level in ROLE_LEVELS.items() if role_level == level)
    return EffectiveProjectAccess(project_id, str(org_id), role)


async def authorize_project_for_user(
    user: dict[str, Any] | None,
    project_id: str | None,
    db: AsyncSession,
    minimum_role: str = "viewer",
) -> str | None:
    """Compatibility wrapper for callers that only need the owning org."""
    return (await require_project_role(user, project_id, minimum_role, db)).org_id


def _load_projects() -> dict[str, dict[str, Any]]:
    # projects.py imports this module, so resolve its public store helper lazily.
    return cast(
        "dict[str, dict[str, Any]]",
        importlib.import_module("server.routes.projects").load_projects(),
    )


def canonical_project_path(path: str, *, allow_unregistered: bool = False) -> Path:
    """Resolve a path inside a registered project, or an explicitly trusted local root."""
    try:
        if allow_unregistered:
            return trusted_project_root(path, must_exist=False)
        roots = [p["path"] for p in _load_projects().values() if p.get("path")]
        return contained_path(path, roots, "registered projects", expand_user=True)
    except ValueError:
        raise HTTPException(404, "Project not found") from None


@project_guard
async def require_project_role(
    principal: dict[str, Any] | None,
    project_id: str | None,
    min_role: str = "viewer",
    db: AsyncSession | None = None,
) -> EffectiveProjectAccess:
    """Authorize a project, hiding unknown or invisible projects with 404."""
    if min_role not in ROLE_LEVELS:
        raise ValueError(f"Unknown project role: {min_role}")
    if not principal and not _auth_disabled():
        raise HTTPException(
            401, "Authentication required", headers={"WWW-Authenticate": "Bearer"}
        )
    if db is None:
        from server.database.engine import async_session_factory  # noqa: PLC0415

        async with async_session_factory() as session:
            return await require_project_role(principal, project_id, min_role, session)

    try:
        if (get_settings().PROJECTS_BACKEND or "json").strip().lower() == "db":
            org_id = (
                await db.execute(select(Project.org_id).where(Project.id == project_id))
            ).scalar_one_or_none()
            projects = (
                await get_project_store(session=db, org_id=org_id).load_all()
                if org_id
                else {}
            )
            project = (
                {**projects[project_id], "id": project_id, "org_id": org_id}
                if project_id in projects
                else None
            )
        else:
            projects = _load_projects()
            project = (
                {**projects[project_id], "id": project_id}
                if project_id in projects
                else None
            )
        membership = None
        if (
            project
            and principal
            and principal.get("id")
            and project.get("org_id")
            and not _auth_disabled()
        ):
            result = await db.execute(
                select(OrgMember).where(
                    OrgMember.org_id == project["org_id"],
                    OrgMember.user_id == principal["id"],
                )
            )
            membership = result.scalar_one_or_none()
        return check_project_access(principal or {}, project, membership, min_role)
    except HTTPException as exc:
        if exc.status_code == _FORBIDDEN:
            with contextlib.suppress(Exception):
                await db.rollback()
            await _audit_authz_denial(
                "authz.task.denied", principal, project_id, min_role, exc.detail
            )
        raise
    except Exception:
        with contextlib.suppress(Exception):
            await db.rollback()
        raise


@project_guard
async def visible_project_ids(
    principal: dict[str, Any] | None,
    db: AsyncSession | None = None,
    min_role: str = "viewer",
) -> set[str]:
    """Return only registered projects the caller may see at ``min_role``."""
    if db is None:
        from server.database.engine import async_session_factory  # noqa: PLC0415

        async with async_session_factory() as session:
            return await visible_project_ids(principal, session, min_role)
    if (get_settings().PROJECTS_BACKEND or "json").strip().lower() == "db":
        if is_service_principal(principal):
            org_ids = (
                (await db.execute(select(Project.org_id).distinct())).scalars().all()
            )
        elif principal and principal.get("scoped_service"):
            org_ids = [str(principal["org_id"])] if principal.get("org_id") else []
        elif principal and principal.get("id"):
            org_ids = (
                (
                    await db.execute(
                        select(OrgMember.org_id).where(
                            OrgMember.user_id == principal["id"]
                        )
                    )
                )
                .scalars()
                .all()
            )
        else:
            org_ids = []
        projects = {}
        for org_id in filter(None, org_ids):
            projects.update(
                await get_project_store(session=db, org_id=org_id).load_all()
            )
    else:
        projects = _load_projects()
    visible: set[str] = set()
    for project_id in projects:
        try:
            await require_project_role(principal, project_id, min_role, db)
        except HTTPException as exc:
            if exc.status_code not in (403, 404):
                raise
        else:
            visible.add(project_id)
    return visible


_ID_SHAPED = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.IGNORECASE)


def is_id_shaped(ref: str) -> bool:
    """Whether ``ref`` looks like a project id (a UUID)."""
    return _ID_SHAPED.fullmatch(ref) is not None


def contains_id(value: str) -> bool:
    """Whether an id-shaped string appears anywhere in ``value``."""
    return _ID_SHAPED.search(value) is not None


def project_matches(ref: str, projects: dict[str, dict[str, Any]]) -> list[str]:
    """Every project ``ref`` names; an id-shaped ref only ever names an id."""
    if ref in projects:
        return [ref]
    if is_id_shaped(ref):
        return []
    return [
        pid
        for pid, project in projects.items()
        if ref == project.get("name") or ref in (project.get("aliases") or ())
    ]


def resolve_project_id(
    ref: str, projects: dict[str, dict[str, Any]] | None = None
) -> str | None:
    """Resolve an exact registered ID or an unambiguous project name."""
    projects = _load_projects() if projects is None else projects
    matches = project_matches(ref, projects)
    return matches[0] if len(matches) == 1 else None


def resolve_task_project(
    task_id: str, visible_project_ids: set[str] | None = None
) -> tuple[str, str]:
    """Resolve a task ID only within the caller's visible registered projects."""
    projects = _load_projects()
    allowed = (
        projects.keys()
        if visible_project_ids is None
        else projects.keys() & visible_project_ids
    )
    if ":" in task_id:
        project_id, spec_id = task_id.split(":", 1)
        safe_component(project_id)
        safe_component(spec_id)
        if project_id in allowed:
            return project_id, spec_id
        raise HTTPException(404, "Task not found")
    spec_id = safe_component(task_id)
    from agents import task_lock  # noqa: PLC0415 - backend path

    workspace_root = (
        Path(
            os.environ.get("TFACTORY_WORKSPACE_ROOT") or Path.home() / ".tfactory"
        ).expanduser()
        / "workspaces"
    )
    matches = [
        pid
        for pid in allowed
        if task_lock.holds(workspace_root / pid / "specs" / spec_id)
        or (
            projects[pid].get("path")
            and (Path(projects[pid]["path"]) / ".tfactory" / "specs" / spec_id).is_dir()
        )
    ]
    if len(matches) > 1:
        raise HTTPException(
            409,
            "Specify project_id for this task (project_id:spec_id under /api/tasks, "
            "?project_id= elsewhere)",
        )
    if not matches:
        raise HTTPException(404, "Task not found")
    return matches[0], spec_id


def authorized_task_ref(task_id: str, request: Request) -> str:
    """``task_id`` with the project the access check authorized (#1844).

    A second lookup of a bare id could find another project.
    """
    return getattr(request.state, "task_ref", None) or task_id


async def _audit_authz_denial(
    action: str,
    user: dict[str, Any] | None,
    project_id: str | None,
    minimum_role: str,
    detail: object,
) -> None:
    """Write an authz audit row on its own committed session.

    Not the request-scoped session: nothing commits it after a 403. Fail-safe:
    the caller's outcome never depends on the audit write.
    """
    try:
        from server.services.audit_service import (  # noqa: PLC0415
            log_audit_event_bg,
        )

        await log_audit_event_bg(
            action=action,
            resource_type="project",
            resource_id=project_id,
            user_id=user.get("id") if isinstance(user, dict) else None,
            details={"detail": str(detail), "minimum_role": minimum_role},
        )
    except Exception:  # noqa: BLE001  # pragma: no cover - audit must not mask the outcome
        logger.debug("authz audit write failed", exc_info=True)


@project_guard_for("project_id", "projectId")
class ProjectAccessChecker:
    """FastAPI dependency: authorize the caller against a project's owning org.

    Reads identity from ``request.state.user`` (set by ``TokenAuthMiddleware``).
    """

    def __init__(self, minimum_role: str = "viewer") -> None:
        self.minimum_role = minimum_role

    async def check(
        self,
        user: dict[str, Any] | None,
        project_id: str | None,
        db: AsyncSession,
    ) -> dict[str, Any]:
        try:
            try:
                await require_project_role(user, project_id, self.minimum_role, db)
            finally:
                # Release the pooled connection before the route handler runs.
                with contextlib.suppress(Exception):
                    await db.rollback()
        except HTTPException:
            raise
        return user if isinstance(user, dict) else {"id": "default", "role": "owner"}

    async def _authorize(
        self, project_id: str | None, request: Request, db: AsyncSession
    ) -> dict[str, Any]:
        return await self.check(getattr(request.state, "user", None), project_id, db)

    async def __call__(
        self,
        request: Request,
        db: AsyncSession = Depends(get_db),  # noqa: B008
    ) -> dict[str, Any]:
        project_id = request.path_params.get("project_id") or request.path_params.get(
            "projectId"
        )
        return await self._authorize(project_id, request, db)


@project_guard_for("task_id")
class TaskAccessChecker:
    """Like :class:`ProjectAccessChecker` but keyed on a ``task_id`` path param
    of the form ``project_id:spec_id`` (the form task/execution routes use)."""

    def __init__(self, minimum_role: str = "viewer") -> None:
        self.minimum_role = minimum_role

    async def __call__(
        self,
        task_id: str,
        request: Request,
        db: AsyncSession = Depends(get_db),  # noqa: B008
    ) -> dict[str, Any]:
        if ":" in task_id:
            project_id = task_id.split(":", 1)[0]
        else:
            principal = getattr(request.state, "user", None)
            allowed = await visible_project_ids(principal, db)
            project_id = resolve_task_project(task_id, allowed)[0]
            request.state.task_ref = f"{project_id}:{task_id}"
        return await ProjectAccessChecker(self.minimum_role)._authorize(
            project_id, request, db
        )


def require_task_access(minimum_role: str = "viewer") -> TaskAccessChecker:
    """Factory for the task-scoped access dependency (``task_id`` param)."""
    return TaskAccessChecker(minimum_role)


@project_guard
async def creator_org(
    user: dict[str, Any] | None, db: AsyncSession, *, allow_task_write: bool = False
) -> str | None:
    """The org to stamp on a project this principal creates (#1036).

    Authenticated callers need one org where they hold at least member, and
    keys need a project-write scope. Local mode and the enabled legacy service
    token retain the org-less single-user behavior.
    """
    if is_service_principal(user):
        return None
    if not isinstance(user, dict) or user.get("is_legacy_token"):
        raise HTTPException(403, "Project creation requires org membership")
    scopes = set(user.get("scopes") or ())
    allowed_scopes = {"project:write", "api:full"} | (
        {"task:write"} if allow_task_write else set()
    )
    if user.get("api_key_id") and not (allowed_scopes & scopes):
        raise HTTPException(403, "Project creation requires project:write scope")
    if user.get("scoped_service") and user.get("org_id"):
        return str(user["org_id"])
    orgs: list[str] = []
    if user.get("id"):
        rows = await db.execute(
            select(OrgMember).where(OrgMember.user_id == user["id"])
        )
        orgs = [
            str(row.org_id)
            for row in rows.scalars().all()
            if ROLE_LEVELS.get(row.role, -1) >= ROLE_LEVELS["member"]
            and (not user.get("org_id") or user["org_id"] == row.org_id)
        ]
    if orgs:
        return sorted(orgs)[0]
    logger.warning(
        "project.org_unstamped principal=%s orgs=%d",
        sanitize_log(user.get("id")),
        len(orgs),
    )
    raise HTTPException(
        403, "Project creation requires one org membership with member role"
    )
