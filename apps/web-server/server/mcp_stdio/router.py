"""Proxy router for the stdio-MCP control plane (Issue #154).

Re-exposes the 15 operations the stdio MCP client exercises today,
under ``/api/mcp-stdio/*`` — each route gated by ``acw_`` key + scope.

Every handler delegates to the same service the regular REST routes
use. The proxy adds nothing but auth + audit: no URL rewriting, no
payload transformation, no extra hop. The archive route records completed
writes even if a later task fails.

Why import-and-call instead of HTTP-forwarding to the existing routes:
- One process, no extra hop, no risk of an MCP request looping back
  through ``TokenAuthMiddleware`` which would reject the ``acw_`` key
  on the regular REST surface.
- Same code path, so behavior identity is mechanical.

Audit logging (Epic #50 acceptance criterion #2):
Each write route fires a background ``log_audit_event_bg`` call for completed
writes. Actions land under the
``mcp.*`` namespace (``mcp.task.start``, ``mcp.project.create``, etc.)
so MCP-initiated mutations stay distinguishable from equivalent
UI-driven actions in the audit log.
"""

from __future__ import annotations

import importlib
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Query,
    Request as FastAPIRequest,
)
from pydantic import BaseModel, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from server.database.engine import get_db
from server.error_ref import client_error
from server.routes import specs as specs_routes, tfactory_tasks as tfactory_tasks_routes
from server.routes._specpath import allowed_project_path, safe_component
from server.routes.project_authz import (
    creator_org,
    guarded_by,
    project_guard,
    require_project_role,
    resolve_project_id,
    resolve_task_project,
    visible_project_ids,
)
from server.routes.projects import ArchiveTasksRequest, archive_tasks
from server.routes.specs import SpecIngestRequest
from server.services.audit_service import (
    ACTION_MCP_PROJECT_CREATE,
    ACTION_MCP_TASK_APPROVE_PLAN,
    ACTION_MCP_TASK_ARCHIVE,
    ACTION_MCP_TASK_CREATE_AND_RUN,
    ACTION_MCP_TASK_CREATE_PR,
    ACTION_MCP_TASK_MERGE,
    ACTION_MCP_TASK_RECOVER,
    ACTION_MCP_TASK_RERUN,
    ACTION_MCP_TASK_START,
    ACTION_MCP_TASK_STOP,
    log_audit_event_bg,
)

from ..mcp_remote.auth import AuthenticatedKey
from .auth import (
    MCP_READ_SCOPE,
    PROJECT_WRITE_SCOPE,
    TASK_MERGE_SCOPE,
    TASK_WRITE_SCOPE,
    _LegacyAdminKey,
    acw_principal,
    require_acw_access,
    require_acw_scope,
)

router = APIRouter(prefix="/api/mcp-stdio", tags=["MCP (stdio)"])
logger = logging.getLogger(__name__)


async def _read_options(request: FastAPIRequest, model: type[BaseModel]):
    """An action's optional body; 422 if it is bad, so defaults never replace it."""
    raw = await request.body()
    if not raw:
        return None
    try:
        return model.model_validate_json(raw)
    except ValidationError as exc:
        errors = exc.errors(
            include_url=False, include_context=False, include_input=False
        )
        raise HTTPException(422, errors) from exc


async def _audit_mcp_write(
    key: AuthenticatedKey | _LegacyAdminKey,
    action: str,
    resource_type: str,
    resource_id: str | None,
    request: FastAPIRequest,
    details: dict | None = None,
) -> None:
    """Fire-and-forget background audit log entry for an MCP write.

    Uses ``log_audit_event_bg`` (self-managed session) so the route
    handler doesn't need a ``Depends(get_db)`` and so a slow audit
    write doesn't block the response. Failures inside the bg call
    are swallowed by audit_service's try/except wrapper — never
    crashes the route.

    The ``key_id`` from the auth key goes into ``details`` so
    operators can correlate audit rows back to a specific minted
    key (useful when investigating a compromised key).
    """
    enriched_details = dict(details or {})
    enriched_details["mcp_key_id"] = (
        key.key_id if isinstance(key, AuthenticatedKey) else "legacy-admin"
    )
    client_ip = request.client.host if request.client else None
    await log_audit_event_bg(
        user_id=key.user_id,
        org_id=key.org_id if isinstance(key, AuthenticatedKey) else None,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        details=enriched_details,
        ip=client_ip,
    )


# =============================================================================
# Read operations — mcp:read
# =============================================================================


@project_guard
async def _authorize_key(
    key: AuthenticatedKey | _LegacyAdminKey,
    project_id: str,
    db: AsyncSession,
    minimum_role: str = "member",
) -> None:
    await require_project_role(acw_principal(key), project_id, minimum_role, db)


def _authorized_key(
    scope: str, minimum_role: str = "member"
) -> Callable[..., Awaitable[AuthenticatedKey | _LegacyAdminKey]]:
    return require_acw_access(scope, minimum_role)


@router.get("/projects")
@guarded_by(visible_project_ids)
async def proxy_list_projects(
    request: FastAPIRequest,
    key: AuthenticatedKey | _LegacyAdminKey = Depends(
        require_acw_scope(MCP_READ_SCOPE)
    ),
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> list[dict[str, Any]]:
    from ..routes.projects import list_projects

    allowed = await visible_project_ids(acw_principal(key), db)
    request.state.user = acw_principal(key)
    return [
        p for p in await list_projects(request=request, db=db) if p.get("id") in allowed
    ]


@router.get("/tasks")
@guarded_by(visible_project_ids, require_project_role)
async def proxy_list_tasks(
    project_id: str | None = Query(default=None),
    status: str | None = Query(default=None),
    key=Depends(require_acw_scope(MCP_READ_SCOPE)),
    db: AsyncSession = Depends(get_db),  # noqa: B008
):
    from server.routes.tasks import TaskList, list_tasks

    allowed = await visible_project_ids(acw_principal(key), db)
    if project_id is not None:
        await require_project_role(acw_principal(key), project_id, db=db)
    res = await list_tasks(project_id=project_id, status=status)
    tasks = [t for t in res.tasks if t.project_id in allowed]
    return TaskList(tasks=tasks, total=len(tasks))


@router.get("/tasks/running")
@guarded_by(visible_project_ids)
async def proxy_get_running_tasks(
    key: AuthenticatedKey | _LegacyAdminKey = Depends(
        require_acw_scope(MCP_READ_SCOPE)
    ),
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> object:
    from server.routes.execution import RunningTasksResponse, get_running_tasks

    allowed = await visible_project_ids(acw_principal(key), db)
    res = await get_running_tasks()
    tasks = [t for t in res.tasks if t.split(":", 1)[0] in allowed]
    return RunningTasksResponse(tasks=tasks, count=len(tasks))


@router.get("/tasks/{task_id}")
async def proxy_get_task(
    task_id: str, _=Depends(_authorized_key(MCP_READ_SCOPE, "viewer"))
):
    from ..routes.tasks import get_task

    return await get_task(task_id)


@router.get("/tasks/{task_id}/status")
async def proxy_get_task_status(
    task_id: str,
    key=Depends(_authorized_key(MCP_READ_SCOPE, "viewer")),
    db: AsyncSession = Depends(get_db),  # noqa: B008
):
    from ..routes.execution import get_task_status

    requested_id = task_id
    if ":" not in task_id:
        allowed = await visible_project_ids(acw_principal(key), db)
        project_id, spec_id = resolve_task_project(task_id, allowed)
        task_id = f"{project_id}:{spec_id}"
    result = await get_task_status(task_id)
    return result.model_copy(update={"task_id": requested_id})


@router.get("/tasks/{task_id}/logs")
async def proxy_get_task_logs(
    task_id: str,
    _=Depends(_authorized_key(MCP_READ_SCOPE, "viewer")),
):
    from ..routes.tasks_logs import get_task_logs

    return await get_task_logs(task_id)


@router.get("/tasks/{task_id}/worktree/diff")
async def proxy_get_worktree_diff(
    task_id: str, _=Depends(_authorized_key(MCP_READ_SCOPE, "viewer"))
):
    from ..routes.tasks_worktree import get_worktree_diff

    return await get_worktree_diff(task_id)


# =============================================================================
# Project mutation — project:write
# =============================================================================


@router.post("/projects", status_code=201)
@guarded_by(creator_org)
async def proxy_add_project(
    request: FastAPIRequest,
    key=Depends(require_acw_scope(PROJECT_WRITE_SCOPE)),
    db: AsyncSession = Depends(get_db),  # noqa: B008
):
    from server.pty.access import project_id_for_path  # noqa: PLC0415
    from server.routes.project_authz import (  # noqa: PLC0415
        is_deployment_admin,
        is_service_principal,
    )
    from server.services.project_workspace_service import (  # noqa: PLC0415
        slug_from_git_url,
        workspace_root,
    )

    from ..routes.projects import ProjectCreate, create_project

    project = await _read_options(request, ProjectCreate)
    if project is None:
        raise HTTPException(422, "A project body is required")
    principal = acw_principal(key)
    org_id = await creator_org(principal, db)
    if not is_service_principal(principal):
        if not project.gitUrl:
            # Same rule as POST /api/projects: a host path is for administrators.
            if not await is_deployment_admin(principal, db):
                raise HTTPException(403, detail="Administrator role required")
            project = project.model_copy(
                update={"path": allowed_project_path(project.path or "")}
            )
        target = (
            workspace_root() / slug_from_git_url(project.gitUrl)
            if project.gitUrl
            else Path(project.path or "").expanduser()  # noqa: ASYNC240
        )
        parent_id = project_id_for_path(str(target.resolve()))
        if parent_id:
            org_id = (
                await require_project_role(principal, parent_id, "member", db)
            ).org_id
    result = await create_project(project, org_id)
    # ``create_project`` returns the project dict with an ``id`` field.
    project_id = result.get("id") if isinstance(result, dict) else None
    await _audit_mcp_write(
        key,
        ACTION_MCP_PROJECT_CREATE,
        "project",
        project_id,
        request,
    )
    return result


# =============================================================================
# Task mutation — task:write
# =============================================================================


@router.post("/tasks/create-and-run")
@guarded_by(require_acw_access)
async def proxy_create_and_run_task(
    request: FastAPIRequest,
    project_id: str = Query(...),
    title: str = Query(...),
    description: str = Query(...),
    key=Depends(_authorized_key(TASK_WRITE_SCOPE)),
):
    from ..routes.execution import StartTaskRequest, create_and_run_task

    options = await _read_options(request, StartTaskRequest)
    result = await create_and_run_task(
        project_id, title, description, options or StartTaskRequest()
    )
    task_id = result.get("task_id") if isinstance(result, dict) else None
    await _audit_mcp_write(
        key,
        ACTION_MCP_TASK_CREATE_AND_RUN,
        "task",
        task_id,
        request,
        details={"project_id": project_id, "title": title},
    )
    return result


def _resolve_project(ref: str) -> str | None:
    return resolve_project_id(ref)


_Key = AuthenticatedKey | _LegacyAdminKey
_ReadKey = Annotated[_Key, Depends(require_acw_scope(MCP_READ_SCOPE))]
_WriteKey = Annotated[_Key, Depends(require_acw_scope(TASK_WRITE_SCOPE))]
_Db = Annotated[AsyncSession, Depends(get_db)]
_Tenant = Annotated[str | None, Header(alias="X-Tenant-Id")]


@router.post("/specs/ingest")
@guarded_by(_authorize_key)
async def proxy_ingest_spec(
    req: SpecIngestRequest,
    request: FastAPIRequest,
    key: _WriteKey,
    db: _Db,
    x_tenant_id: _Tenant = None,
) -> dict[str, Any]:
    resolved_id = _resolve_project(req.project_id)
    if resolved_id is not None:
        await _authorize_key(key, resolved_id, db, "member")
    elif req.no_register or not (req.git_url or req.repo):
        raise HTTPException(404, "Project not found")
    request.state.user = acw_principal(key)
    result = await specs_routes.ingest_spec(
        req, x_tenant_id=x_tenant_id, request=request, db=db
    )
    await _audit_mcp_write(
        key,
        ACTION_MCP_TASK_CREATE_AND_RUN,
        "task",
        result.get("task_id"),
        request,
        details={"project_id": req.project_id, "mode": "spec_ingest"},
    )
    return result


@router.get("/spec-tasks")
@guarded_by(_authorize_key, visible_project_ids)
async def proxy_list_spec_tasks(  # noqa: PLR0913 - query parameters
    key: _ReadKey,
    db: _Db,
    project_id: str | None = Query(default=None),
    status: str | None = Query(default=None),
    task_id: str | None = Query(default=None),
    x_tenant_id: _Tenant = None,
) -> dict[str, Any]:
    resolved_id = None
    if project_id is not None:
        resolved_id = _resolve_project(project_id)
        if resolved_id is None:
            raise HTTPException(404, "Project not found")
        await _authorize_key(key, resolved_id, db, "viewer")
    allowed = await visible_project_ids(acw_principal(key), db)
    rows = [
        row
        for row in tfactory_tasks_routes.list_tasks(x_tenant_id=x_tenant_id)["tasks"]
        if row["project_id"] in allowed
        and (resolved_id is None or row["project_id"] == resolved_id)
        and (status is None or row["status"] == status)
    ]
    result: dict[str, Any] = {"tasks": rows, "count": len(rows)}
    if task_id is not None:
        from agents import task_lock  # noqa: PLC0415 - backend path

        root = tfactory_tasks_routes._resolve_workspace_root() / "workspaces"
        result["holders"] = [
            pid
            for pid in sorted(allowed)
            if resolved_id in (None, pid)
            and task_lock.holds(
                root / safe_component(pid) / "specs" / safe_component(task_id)
            )
        ]
    return result


@router.get("/spec-tasks/{project_id}/{spec_id}")
@guarded_by(_authorize_key)
async def proxy_get_spec_task(
    project_id: str,
    spec_id: str,
    key: _ReadKey,
    db: _Db,
    report: Literal["md", "json"] | None = Query(default=None),
) -> dict[str, Any]:
    resolved_id = _resolve_project(project_id)
    if resolved_id is None:
        raise HTTPException(404, "Project not found")
    await _authorize_key(key, resolved_id, db, "viewer")
    spec_dir = (
        tfactory_tasks_routes._resolve_workspace_root()
        / "workspaces"
        / safe_component(resolved_id)
        / "specs"
        / safe_component(spec_id)
    )
    status_path = spec_dir / "status.json"
    if not status_path.is_file():
        raise HTTPException(404, "Task not found")
    status_doc = tfactory_tasks_routes._read_json(status_path) or {}
    try:
        lane_progress = importlib.import_module("agents.lane_progress")
        live = lane_progress.derive_lane_progress(spec_dir)
    except Exception:  # noqa: BLE001 - keep the stored progress if derivation fails
        live = None
    if live is not None:
        status_doc["lane_progress"] = live
    source_doc = importlib.import_module("agents.source_identity").load(spec_dir)
    result: dict[str, Any] = {
        "task_id": status_doc.get("task_id") or spec_id,
        "project_id": resolved_id,
        "spec_id": spec_id,
        "status_json": status_doc,
        "source": {
            field: source_doc.get(field)
            for field in (
                "source_sha",
                "repo_slug",
                "source_branch",
                "pr_number",
                "source_ref",
            )
        },
    }
    if report is not None:
        report_path = spec_dir / "findings" / f"triage_report.{report}"
        if not report_path.is_file():
            raise HTTPException(404, "Report not found")
        result["report"] = {"format": report, "body": report_path.read_text()}
    return result


@router.post("/spec-tasks/{project_id}/{spec_id}/rerun")
@guarded_by(_authorize_key)
async def proxy_rerun_spec_task(
    project_id: str,
    spec_id: str,
    request: FastAPIRequest,
    key: _WriteKey,
    db: _Db,
) -> dict[str, Any]:
    resolved_id = _resolve_project(project_id)
    if resolved_id is None:
        raise HTTPException(404, "Project not found")
    await _authorize_key(key, resolved_id, db, "member")
    spec_dir = (
        tfactory_tasks_routes._resolve_workspace_root()
        / "workspaces"
        / safe_component(resolved_id)
        / "specs"
        / safe_component(spec_id)
    )
    if not (spec_dir / "status.json").is_file():
        raise HTTPException(404, "Task not found")
    result = await tfactory_tasks_routes.rerun_spec(spec_dir)
    await _audit_mcp_write(
        key,
        ACTION_MCP_TASK_RERUN,
        "task",
        result.get("task_id"),
        request,
    )
    return result


@router.post("/projects/{project_id}/tasks/archive")
@guarded_by(_authorize_key)
async def proxy_archive_tasks(
    project_id: str,
    body: ArchiveTasksRequest,
    request: FastAPIRequest,
    key: _WriteKey,
    db: _Db,
) -> dict[str, Any]:
    resolved_id = _resolve_project(project_id)
    if resolved_id is None:
        raise HTTPException(404, "Project not found")
    await _authorize_key(key, resolved_id, db, "member")
    root = tfactory_tasks_routes._resolve_workspace_root()
    for task_id in body.taskIds:
        task_project, spec_id = resolve_task_project(task_id, {resolved_id})
        if (
            task_project != resolved_id
            or tfactory_tasks_routes._find_spec_dir(
                root, f"{resolved_id}:{spec_id}", {resolved_id}
            )
            is None
        ):
            raise HTTPException(404, "Task not found")
    archived_ids: list[str] = []
    for task_id in body.taskIds:
        try:
            await archive_tasks(
                resolved_id, body.model_copy(update={"taskIds": [task_id]})
            )
        except Exception as exc:
            if archived_ids:
                await _audit_mcp_write(
                    key,
                    ACTION_MCP_TASK_ARCHIVE,
                    "project",
                    resolved_id,
                    request,
                    details={"task_ids": archived_ids},
                )
            raise HTTPException(
                exc.status_code if isinstance(exc, HTTPException) else 500,
                client_error(logger, "could not archive task", exc),
            ) from exc
        archived_ids.append(task_id)
    await _audit_mcp_write(
        key,
        ACTION_MCP_TASK_ARCHIVE,
        "project",
        resolved_id,
        request,
        details={"task_ids": archived_ids},
    )
    return {"success": True, "archivedCount": len(archived_ids), "errors": None}


@router.post("/tasks/{task_id}/start")
async def proxy_start_task(
    task_id: str,
    request: FastAPIRequest,
    key=Depends(_authorized_key(TASK_WRITE_SCOPE)),
):
    from ..routes.execution import StartTaskRequest, start_task

    options = await _read_options(request, StartTaskRequest)
    result = await start_task(task_id, options or StartTaskRequest(), request)
    await _audit_mcp_write(
        key,
        ACTION_MCP_TASK_START,
        "task",
        task_id,
        request,
    )
    return result


@router.post("/tasks/{task_id}/stop")
async def proxy_stop_task(
    task_id: str,
    request: FastAPIRequest,
    key=Depends(_authorized_key(TASK_WRITE_SCOPE)),
):
    from ..routes.execution import stop_task

    request.state.user = acw_principal(key)  # a bare id resolves against it
    result = await stop_task(task_id, request)
    await _audit_mcp_write(
        key,
        ACTION_MCP_TASK_STOP,
        "task",
        task_id,
        request,
    )
    return result


@router.post("/tasks/{task_id}/recover")
async def proxy_recover_task(
    task_id: str,
    request: FastAPIRequest,
    key=Depends(_authorized_key(TASK_WRITE_SCOPE)),
):
    from ..routes.execution import RecoverTaskRequest, recover_task

    options = await _read_options(request, RecoverTaskRequest)
    # ``request`` carries the project a bare id was authorized for.
    result = await recover_task(task_id, options or RecoverTaskRequest(), request)
    await _audit_mcp_write(
        key,
        ACTION_MCP_TASK_RECOVER,
        "task",
        task_id,
        request,
    )
    return result


@router.post("/tasks/{task_id}/approve-plan")
async def proxy_approve_plan(
    task_id: str,
    request: FastAPIRequest,
    key=Depends(_authorized_key(TASK_WRITE_SCOPE)),
):
    from ..routes.tasks_plan import ApprovePlanRequest, approve_plan

    options = await _read_options(request, ApprovePlanRequest)
    result = await approve_plan(task_id, options or ApprovePlanRequest())
    await _audit_mcp_write(
        key,
        ACTION_MCP_TASK_APPROVE_PLAN,
        "task",
        task_id,
        request,
    )
    return result


# =============================================================================
# PR / merge — task:merge (higher blast radius)
# =============================================================================


@router.post("/tasks/{task_id}/worktree/create-pr")
async def proxy_create_pr(
    task_id: str,
    request: FastAPIRequest,
    key=Depends(_authorized_key(TASK_MERGE_SCOPE, "admin")),
):
    from ..routes.tasks_worktree import CreatePRFromTaskOptions, create_pr_from_task

    options = await _read_options(request, CreatePRFromTaskOptions)
    result = await create_pr_from_task(task_id, options, request)
    await _audit_mcp_write(
        key,
        ACTION_MCP_TASK_CREATE_PR,
        "task",
        task_id,
        request,
        details={"success": result.get("success") is not False},
    )
    return result


@router.post("/tasks/{task_id}/worktree/merge")
async def proxy_merge_worktree(
    task_id: str,
    request: FastAPIRequest,
    key=Depends(_authorized_key(TASK_MERGE_SCOPE, "admin")),
):
    from ..routes.tasks_worktree import WorktreeMergeOptions, merge_worktree

    options = await _read_options(request, WorktreeMergeOptions)
    result = await merge_worktree(task_id, options, request)
    await _audit_mcp_write(
        key,
        ACTION_MCP_TASK_MERGE,
        "task",
        task_id,
        request,
        details={"success": result.get("success") is not False},
    )
    return result
