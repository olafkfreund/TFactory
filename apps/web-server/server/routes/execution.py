"""
Task execution routes.

Handles starting, stopping, and monitoring task execution.
"""

import json
import logging
import os
from pathlib import Path
from typing import Any

from factory_common.logsafe import sanitize_log
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from server.database.engine import get_db
from server.error_ref import client_error
from server.services.agent_service import TaskBusyError, get_agent_service
from server.services.auto_fix_service import (
    HANDED_OVER,
    AlreadyStartedError,
    _read_task_metadata,
    is_handed_over,
    release_unconfirmed_hand_over,
)
from server.services.delegation_runner import _hand_over_claim, hand_over_running

from ..websockets.events import emit_task_status
from ._specpath import safe_component
from .project_authz import (
    authorized_task_ref,
    guarded_by,
    project_guard_for,
    require_project_role,
    require_task_access,
    resolve_project_id,
    resolve_task_project,
    visible_project_ids,
)
from .projects import load_projects
from .tasks import (
    close_active_phases,
    get_worktree_spec_dir,
    sync_worktree_to_main_spec,
)

logger = logging.getLogger(__name__)

router = APIRouter()


# --------------------------------------------------------------------------
# Models
# --------------------------------------------------------------------------


class StartTaskRequest(BaseModel):
    """Request to start task execution."""

    auto_continue: bool = Field(True, description="Auto-continue to next phase")
    complexity: str | None = Field(
        None, description="Complexity override for spec creation"
    )
    # Task execution options (matches frontend TaskStartOptions)
    parallel: bool | None = Field(None, description="Enable parallel execution")
    workers: int | None = Field(None, description="Number of parallel workers")
    model: str | None = Field(None, description="Model override for execution")
    baseBranch: str | None = Field(
        None, description="Base branch for worktree creation"
    )
    mode: str | None = Field(
        "full",
        description="Execution mode: 'quick' for simplified prompts, 'full' for comprehensive",
    )


class RecoverTaskRequest(BaseModel):
    """Request to recover a stuck task."""

    targetStatus: str | None = Field(
        "backlog", description="Target status after recovery"
    )
    autoRestart: bool = Field(False, description="Auto-restart the task after recovery")


class TaskExecutionStatus(BaseModel):
    """Task execution status response."""

    task_id: str
    is_running: bool
    phase: str | None = None
    message: str | None = None


class RunningTasksResponse(BaseModel):
    """Response listing all running tasks."""

    tasks: list[str]
    count: int


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------


@router.get("/running", response_model=RunningTasksResponse)
@guarded_by(visible_project_ids)
async def get_running_tasks(
    request: Request = None,  # type: ignore[assignment]
    db: AsyncSession = Depends(get_db),  # noqa: B008
):
    """Get list of all currently running tasks."""
    agent_service = get_agent_service()
    running = agent_service.get_running_tasks()
    if request is not None:
        principal = getattr(request.state, "user", None)
        db_session = db if isinstance(db, AsyncSession) else None
        visible = await visible_project_ids(principal, db_session, "viewer")
        running = [t for t in running if t.split(":", 1)[0] in visible]
    return RunningTasksResponse(tasks=running, count=len(running))


def _project_key(ref: str) -> str:
    """The registered project id for an id, name or alias (else ``ref``)."""
    return resolve_project_id(ref, load_projects()) or ref


def _workspaces_root() -> Path:
    root = os.environ.get("TFACTORY_WORKSPACE_ROOT") or Path.home() / ".tfactory"
    return Path(root).expanduser() / "workspaces"


def _status_file(project_id: str, spec_id: str) -> Path:
    """``status.json`` of a spec under an already-resolved project id."""
    return (
        _workspaces_root()
        / safe_component(project_id)
        / "specs"
        / safe_component(spec_id)
        / "status.json"
    )


def _ingest_path(task_id: str, visible: set[str] | None = None) -> Path | None:
    """``status.json`` of a spec-ingest task, or None (#1597).

    ``POST /api/specs/ingest`` returns ``task_id`` = the bare spec_id and keys
    the workspace by the resolved project uuid, so a bare id is searched across
    workspaces: only a registered project's workspace, and only when exactly one
    matches (an ambiguous id is never guessed). ``project:spec`` resolves the
    project by id or name.
    """
    root = _workspaces_root()
    project_id, sep, spec_id = task_id.partition(":")
    if not sep:
        spec = safe_component(task_id)
        known = load_projects() if visible is None else visible
        # Literal join, not a glob: safe_component permits * ? [ in an id.
        from agents import task_lock  # noqa: PLC0415 - backend path

        holders = [
            d / "specs" / spec
            for d in (root.iterdir() if root.is_dir() else [])
            if d.name in known and task_lock.holds(d / "specs" / spec)
        ]
        path = holders[0] / "status.json" if len(holders) == 1 else None
        return path if path and path.is_file() else None
    path = _status_file(_project_key(project_id), spec_id)
    return path if path.is_file() else None


# Returns normally when `ingest_missing` is set: a handler using this must check
# that flag.
@project_guard_for("task_id")
async def _status_access(
    task_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> None:
    """Project-level read access (#1597).

    A bare ingest id is authorized against the project whose workspace holds it;
    one that resolves to no registered project returns nothing, so needs no check.
    """
    if ":" in task_id:
        project_id, _, spec_id = task_id.partition(":")
        # One resolution: what is authorized here is what the handler reads.
        # "a:b:c" can be split two ways unless "a" is itself a project id.
        if ":" in spec_id and project_id not in load_projects():
            raise HTTPException(404, "Task not found")
        key = _project_key(project_id)
        task_id = f"{key}:{spec_id}"
        request.state.ingest_task_id = task_id
        request.state.ingest_path = _status_file(key, spec_id)
    else:
        principal = getattr(request.state, "user", None)
        path = _ingest_path(task_id, await visible_project_ids(principal, db))
        if path is None:
            request.state.ingest_missing = True
            return
        # The handler reads this same path: no second lookup after the await.
        request.state.ingest_path = path
        task_id = f"{path.parents[2].name}:{task_id}"
    try:
        await require_task_access("viewer")(task_id, request, db)
    except HTTPException as exc:
        if (
            ":" not in request.path_params["task_id"]
            and exc.status_code == status.HTTP_404_NOT_FOUND
        ):
            request.state.ingest_missing = True
            return
        raise


def _ingest_status(task_id: str, path: Path | None = None) -> dict[str, str]:
    """The persisted ``status.json`` of a spec-ingest task, or ``{}`` (#1597).

    Ingest tasks run in-process / as k8s Jobs and never join ``running_tasks``;
    their truth is the spec workspace.
    """
    path = path or _ingest_path(task_id)
    if path is None:
        return {}
    spec_id = task_id.partition(":")[2] or task_id
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    # A status.json that names another task must never answer for this one (#1597).
    if any(
        isinstance(data.get(k), str) and data[k] != spec_id
        for k in ("task_id", "spec_id")
    ):
        return {}
    # Only strings are usable downstream (set membership, response model).
    return {k: v for k, v in data.items() if isinstance(v, str)}


@router.get(
    "/{task_id}/status",
    response_model=TaskExecutionStatus,
    dependencies=[Depends(_status_access)],
)
async def get_task_status(
    task_id: str,
    request: Request = None,  # type: ignore[assignment]
) -> TaskExecutionStatus:
    """Get execution status for a specific task.

    Combines the in-process registry with the spec workspace's ``status.json``
    (#1597): a running spec-ingest task is in the latter only.
    """
    from agents.liveness import ACTIVE_STATUSES  # noqa: PLC0415

    if getattr(getattr(request, "state", None), "ingest_missing", False):
        return TaskExecutionStatus(task_id=task_id, is_running=False)
    path = getattr(getattr(request, "state", None), "ingest_path", None)
    persisted = _ingest_status(task_id, path)
    run_id = getattr(getattr(request, "state", None), "ingest_task_id", task_id)
    is_running = get_agent_service().is_running(run_id) or (
        persisted.get("status") in ACTIVE_STATUSES
    )
    return TaskExecutionStatus(
        task_id=task_id,
        is_running=is_running,
        phase=persisted.get("phase"),
        message=persisted.get("failed_reason") or persisted.get("reaped_reason"),
    )


@router.get(
    "/{task_id}/running",
    dependencies=[Depends(require_task_access("viewer"))],
)
async def is_task_running(task_id: str):
    """Check if a specific task is currently running."""
    agent_service = get_agent_service()
    is_running = agent_service.is_running(task_id)

    return {
        "task_id": task_id,
        "is_running": is_running,
    }


def _task_busy() -> HTTPException:
    """409 for a second start while the first is starting or running (#1958)."""
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Task is already starting or running",
    )


def _handed_over() -> HTTPException:
    """409 for a task a coding agent has, or may have (#1973)."""
    return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=HANDED_OVER)


# TFactory has no coder of its own (#1114): the way out is AIFactory (#1981).
_BUILD_THERE = "TFactory does not write code itself: to have it built, use AIFactory."
NO_LINKED_ISSUE = (
    "Not started: this task is set to be delegated, but it has no linked issue. "
    "Start the issue with Auto-Fix to delegate it. " + _BUILD_THERE
)
NO_AGENT = (
    "Not started: this task is set to be delegated, but this project's provider "
    "has no coding agent. " + _BUILD_THERE
)
NO_SPEC = (
    "Not started: this task is set to be delegated, but it has no spec to hand "
    "over. Create the task again."
)
NOT_APPROVED = (
    "Not started: this task is set to be delegated, but it needs a review before "
    "coding and is not approved. Approve it with "
    "POST /api/tasks/{task_id}/approve-plan, then press Start."
)
PRESS_START = (
    "This task is set to be delegated: nothing was started here. "
    "Press Start to hand it over."
)


def _issue_number(value: object) -> int | None:
    """A linked issue's number: a positive int or digit string, never a bool."""
    if isinstance(value, str) and value.isdecimal():
        value = int(value)
    return value if type(value) is int and value > 0 else None


@router.post("/{task_id}/start", dependencies=[Depends(require_task_access("member"))])
async def start_task(task_id: str, request: StartTaskRequest, raw_request: Request):
    """Start execution of a task.

    The task must already exist (have a spec directory).
    This will run the planner, coder, and QA agents.
    """
    import logging

    logger = logging.getLogger(__name__)
    logger.info(
        f"[StartTask] ===== START ENDPOINT CALLED ===== task_id: {sanitize_log(task_id)}"
    )

    # Parse task ID
    if ":" not in task_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid task ID format. Expected 'project_id:spec_id'",
        )

    project_id, spec_id = task_id.split(":", 1)
    spec_id = safe_component(spec_id)
    projects = load_projects()

    if project_id not in projects:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found",
        )

    project_path = Path(projects[project_id]["path"])
    spec_dir = project_path / ".tfactory" / "specs" / spec_id

    if not spec_dir.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Task/spec not found",
        )

    # Check if plan was manually approved - if so, use --force to bypass review check
    force_execution = False
    review_state_file = spec_dir / "review_state.json"
    if review_state_file.exists():
        try:
            review_data = json.loads(review_state_file.read_text())
            if review_data.get("approved", False):
                force_execution = True
                logger.info(
                    "[StartTask] Plan was manually approved for %s, using --force",
                    sanitize_log(task_id),
                )
        except (json.JSONDecodeError, OSError):
            pass  # unreadable: treated as not approved, run.py checks it again

    # One check before anything is written: a second start changes no file (#1958).
    # A running task with an approved plan still stops and starts again below.
    agent_service = get_agent_service()
    if agent_service.is_starting(task_id) or (
        agent_service.is_running(task_id) and not force_execution
    ):
        raise _task_busy()

    # Being handed over: change nothing, also not for an approved plan (#1973).
    if hand_over_running(project_path, spec_id):
        raise _task_busy()

    # A coding agent has it: a local run would fail and hide that (#1973).
    if is_handed_over(project_id, spec_dir):
        raise _handed_over()
    delegation = _read_task_metadata(spec_dir)
    settings = projects[project_id].get("settings") or {}
    provider_type = (settings.get("gitProvider") or "github").lower()
    wants_delegation = bool(delegation.get("enableDelegation"))
    issue_number = _issue_number(delegation.get("githubIssueNumber"))
    delegates = (
        wants_delegation
        and provider_type in ("github", "gitlab")
        and issue_number is not None
    )
    # A task to delegate is never built here; a refusal writes nothing (#1981).
    if wants_delegation and not delegates:
        has_agent = provider_type in ("github", "gitlab")
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=NO_LINKED_ISSUE if has_agent else NO_AGENT,
        )
    # The planner-only run makes the plan itself, so a failed one is retried.
    plans_itself = (
        delegates
        and (spec_dir / "spec.md").exists()
        and (force_execution or not delegation.get("requireReviewBeforeCoding"))
    )

    # Fix 3: Check if a VALID test_plan.json exists - if not, run spec creation first
    # This handles the case where projects.py created the spec directory but spec_runner.py hasn't run yet
    # A valid plan MUST have "phases" array - minimal plans with just {"status": "..."} are invalid
    import logging

    logger = logging.getLogger(__name__)
    test_plan = spec_dir / "test_plan.json"
    logger.info(f"[StartTask] Checking for test_plan.json at {sanitize_log(test_plan)}")
    logger.info(f"[StartTask] test_plan.json exists: {test_plan.exists()}")

    # Check if plan is valid (has phases/subtasks structure)
    plan_is_valid = False
    if test_plan.exists():
        try:
            plan_data = json.loads(test_plan.read_text())
            # Valid plan must have "phases" key (even if empty array)
            plan_is_valid = "phases" in plan_data and isinstance(
                plan_data.get("phases"), (list, dict)
            )
            logger.info(
                f"[StartTask] Plan validity check: has_phases={plan_is_valid}, keys={list(plan_data.keys())}"
            )

            # Guard against re-starting a completed task
            if plan_data.get("status") == "done":
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Cannot start a completed task. Reset the task status first.",
                )
        except (json.JSONDecodeError, OSError) as e:
            logger.warning(f"[StartTask] Failed to parse test_plan.json: {e}")
            plan_is_valid = False

    if not plans_itself and (not test_plan.exists() or not plan_is_valid):
        # Need to run spec creation first - read title/description from requirements.json
        from datetime import datetime

        logger.info(
            "[StartTask] No valid implementation plan found, will run spec creation for %s",
            sanitize_log(task_id),
        )
        requirements_file = spec_dir / "requirements.json"
        if not requirements_file.exists():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Task has no implementation plan and no requirements.json for spec creation",
            )

        try:
            requirements = json.loads(requirements_file.read_text())
            title = requirements.get("title", spec_id)
            description = requirements.get("description", "")
        except json.JSONDecodeError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid requirements.json format",
            )

        # Read complexity from request, or fall back to task metadata
        complexity = request.complexity
        if not complexity:
            metadata = requirements.get("metadata", {})
            meta_complexity = metadata.get("complexity")
            if meta_complexity in ("simple", "standard", "complex"):
                complexity = meta_complexity

        # === FAST PATH: Simple tasks skip spec creation entirely ===
        if complexity == "simple":
            logger.info(
                "[StartTask] Simple task fast path: generating spec + plan programmatically for %s",
                sanitize_log(task_id),
            )

            # 1. Generate minimal spec.md
            spec_file = spec_dir / "spec.md"
            if not spec_file.exists():
                spec_content = f"# {title}\n\n{description}\n"
                spec_file.write_text(spec_content)

            # 2. Generate test_plan.json with 1 subtask
            plan_data = {
                "feature": title,
                "workflow_type": "feature",
                "status": "in_progress",
                "current_phase": "coding",
                "phases": [
                    {
                        "phase": 1,
                        "name": "Implementation",
                        "subtasks": [
                            {
                                "id": "1.1",
                                "description": f"{title}: {description}"
                                if description
                                else title,
                                "status": "pending",
                            }
                        ],
                    }
                ],
                "last_updated": datetime.now().isoformat(),
            }
            test_plan.write_text(json.dumps(plan_data, indent=2))

            # 3. Pre-approve (skip review gate)
            review_state_file = spec_dir / "review_state.json"
            review_state_file.write_text(
                json.dumps(
                    {
                        "approved": True,
                        "approved_by": "auto-simple",
                        "approved_at": datetime.now().isoformat(),
                    },
                    indent=2,
                )
            )

            # 4. Set task_metadata for quick mode + reduced thinking
            task_metadata_file = spec_dir / "task_metadata.json"
            task_metadata = {}
            if task_metadata_file.exists():
                try:
                    task_metadata = json.loads(task_metadata_file.read_text())
                except (json.JSONDecodeError, OSError):
                    pass
            task_metadata["complexity"] = "simple"
            task_metadata["mode"] = "quick"
            task_metadata["isAutoProfile"] = True
            task_metadata["phaseThinking"] = {
                "spec": "low",
                "planning": "low",
                "coding": "medium",
                "qa": "low",
            }
            task_metadata_file.write_text(json.dumps(task_metadata, indent=2))

            # Mark plan as valid so we fall through to the execution path below
            plan_is_valid = True
            logger.info(
                "[StartTask] Fast path: spec + plan generated, proceeding to execution"
            )

        else:
            # === STANDARD PATH: Run full spec creation ===
            # Spec creation runs run.py: never for a task to delegate (#1981).
            if wants_delegation:
                reviewing = (spec_dir / "spec.md").exists()
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=NOT_APPROVED if reviewing else NO_SPEC,
                )
            agent_service = get_agent_service()

            try:
                await agent_service.start_spec_creation(
                    task_id=task_id,
                    project_path=project_path,
                    title=title,
                    description=description,
                    complexity=complexity,
                    auto_continue=request.auto_continue,
                )

                # Persist status to test_plan.json for page refresh survival
                # Create minimal plan file if it doesn't exist
                try:
                    if test_plan.exists():
                        plan = json.loads(test_plan.read_text())
                    else:
                        plan = {}
                    plan["status"] = "in_progress"
                    plan["phase"] = "spec_creation"
                    test_plan.write_text(json.dumps(plan, indent=2))
                    logger.info(
                        "[StartTask] Persisted status=in_progress (spec creation) to %s",
                        sanitize_log(test_plan),
                    )
                except (json.JSONDecodeError, OSError) as e:
                    logger.warning(
                        f"[StartTask] Failed to persist spec creation status: {e}"
                    )

                # Emit status to show spec creation in progress
                await emit_task_status(task_id, "in_progress")
                return {
                    "success": True,
                    "task_id": task_id,
                    "message": "Spec creation started (no implementation plan found)",
                }
            except TaskBusyError as e:
                raise _task_busy() from e
            except Exception as e:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail=client_error(logger, "Failed to start spec creation", e),
                )

    # Sync runtime options to task_metadata.json for backend to read
    # This ensures model/thinking/baseBranch overrides are available to run.py
    task_metadata_file = spec_dir / "task_metadata.json"
    task_metadata = {}
    if task_metadata_file.exists():
        try:
            task_metadata = json.loads(task_metadata_file.read_text())
        except json.JSONDecodeError:
            pass

    # Apply runtime overrides
    if request.model:
        task_metadata["model"] = request.model
    if request.baseBranch:
        task_metadata["baseBranch"] = request.baseBranch

    # Write updated task_metadata.json if we have any settings
    if task_metadata:
        task_metadata_file.write_text(json.dumps(task_metadata, indent=2))

    # Determine mode: use request mode if provided, otherwise fall back to task_metadata
    effective_mode = request.mode
    if not effective_mode or effective_mode == "full":
        # Check if mode was set during task creation
        effective_mode = task_metadata.get("mode", "full")

    # Auto-derive quick mode from simple complexity
    if effective_mode == "full":
        task_complexity = task_metadata.get("complexity")
        if task_complexity == "simple":
            effective_mode = "quick"
            logger.info("[StartTask] Auto-derived quick mode from simple complexity")

    if agent_service.is_running(task_id) and force_execution:
        # Plan was approved — clean up stale spec creation process before starting execution
        logger.info(
            "[StartTask] Cleaning up stale spec creation process for approved task %s",
            sanitize_log(task_id),
        )
        try:
            await agent_service.stop_task(task_id)
        except Exception as stop_err:
            logger.warning(f"[StartTask] Failed to stop stale process: {stop_err}")
            agent_service.running_tasks.pop(task_id, None)

    # If review is required but not yet approved, set human_review status
    # and return early WITHOUT starting the subprocess (which would just exit)
    if not force_execution:
        # Both files, as above: an older task has the choice only in requirements.json.
        require_review = _read_task_metadata(spec_dir).get("requireReviewBeforeCoding")

        if require_review:
            try:
                if test_plan.exists():
                    plan = json.loads(test_plan.read_text())
                    plan["status"] = "human_review"
                    plan["reviewReason"] = "plan_review"
                    test_plan.write_text(json.dumps(plan, indent=2))
                    logger.info(
                        "[StartTask] Plan requires approval for %s, set human_review",
                        sanitize_log(task_id),
                    )
            except (json.JSONDecodeError, OSError) as e:
                logger.warning(
                    f"[StartTask] Failed to persist human_review status: {e}"
                )

            await emit_task_status(task_id, "human_review", "plan_review")

            return {
                "success": True,
                "task_id": task_id,
                "message": "Task requires plan approval before coding can begin",
                "status": "human_review",
                "reviewReason": "plan_review",
            }

    # Extract user_id from auth context for email notifications
    _user = getattr(raw_request.state, "user", None)
    _user_id = _user["id"] if isinstance(_user, dict) and _user.get("id") else ""

    # Delegation branch (gap #1 from #144) — when the task asks for
    # Copilot delegation AND the project's git provider is GitHub AND we
    # know which issue this task came from, hand off to the shared
    # delegation runner instead of running the local coder/QA pipeline.
    if delegates:
        from server.services.delegation_runner import (
            PlannerFailedError,
            run_delegation,
        )

        from ..services.auto_fix_service import _provider_for

        try:
            provider = _provider_for(project_id)
            result = await run_delegation(
                project_id=project_id,
                project_path=project_path,
                spec_id=spec_id,
                issue_number=int(str(issue_number)),
                provider=provider,
            )
        except TaskBusyError as e:
            raise _task_busy() from e
        except AlreadyStartedError as e:
            raise _handed_over() from e
        except PlannerFailedError as e:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Not delegated: {e.reason}. Start the task to retry.",
            ) from e
        except Exception as e:
            logger.exception(
                f"[StartTask] Delegation failed for {sanitize_log(task_id)}"
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=client_error(logger, "Delegation failed", e),
            )
        return {
            "success": True,
            "task_id": task_id,
            "status": "delegated",
            "delegatedAt": result["delegatedAt"],
            "commentPosted": result["commentPosted"],
            "commentSkippedAsDuplicate": result["commentSkippedAsDuplicate"],
            "copilotAssigned": result["copilotAssigned"],
        }

    try:
        await agent_service.start_task_execution(
            task_id=task_id,
            project_path=project_path,
            spec_id=spec_id,
            auto_continue=request.auto_continue,
            base_branch=request.baseBranch,
            mode=effective_mode,
            force=force_execution,
            user_id=_user_id,
        )

        # Persist status to test_plan.json for page refresh survival
        # This ensures the task shows as "in_progress" even after browser refresh
        try:
            if test_plan.exists():
                plan = json.loads(test_plan.read_text())
                plan["status"] = "in_progress"
                test_plan.write_text(json.dumps(plan, indent=2))
                logger.info(
                    "[StartTask] Persisted status=in_progress to %s",
                    sanitize_log(test_plan),
                )
        except (json.JSONDecodeError, OSError) as e:
            logger.warning(f"[StartTask] Failed to persist status: {e}")

        # Emit status change for real-time frontend update
        await emit_task_status(task_id, "in_progress")
    except TaskBusyError as e:
        raise _task_busy() from e
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=client_error(logger, "Failed to start task", e),
        )

    return {
        "success": True,
        "task_id": task_id,
        "message": "Task execution started",
    }


def _ingest_spec_dir(project_id: str, spec_id: str) -> Path:
    """The workspace of an ingested spec, rooted as resolve_task_project roots it."""
    root = Path(
        os.environ.get("TFACTORY_WORKSPACE_ROOT") or Path.home() / ".tfactory"
    ).expanduser()
    return (
        root
        / "workspaces"
        / safe_component(project_id)
        / "specs"
        / safe_component(spec_id)
    )


def ingest_only_dir(ref: str) -> Path | None:
    """The workspace of ``project:spec`` when it is an ingested task only (#1870).

    None when the project's ``.tfactory/specs`` also has the spec: the planner
    task's routes then keep it. ``ref`` must already be authorized.
    """
    from agents import task_lock  # noqa: PLC0415 - backend path

    project_id, sep, spec_id = ref.partition(":")
    if not sep:
        return None
    spec_dir = _ingest_spec_dir(project_id, spec_id)
    if not task_lock.holds(spec_dir):
        return None
    path = load_projects().get(project_id, {}).get("path")
    if path and (Path(path) / ".tfactory" / "specs" / spec_dir.name).is_dir():
        return None
    return spec_dir


async def _stop_ingest_planner(task_id: str, request: Request) -> str | None:
    """Cancel the inline planner of the spec ``task_id`` names; see stop_planner."""
    try:
        from agents.planner import stop_planner  # noqa: PLC0415 - backend is lazy here
    except ImportError:  # no planner here, as at ingest: nothing to stop
        return None

    task_id = authorized_task_ref(task_id, request)
    if ":" in task_id:
        # Safe to split by hand: require_task_access authorised this project.
        project_id, spec_id = task_id.split(":", 1)
    else:
        allowed = await visible_project_ids(getattr(request.state, "user", None))
        project_id, spec_id = resolve_task_project(task_id, allowed)
    return await stop_planner(_ingest_spec_dir(project_id, spec_id))


async def _refuse_stop_of_verify_job(ref: str) -> None:
    """409 while an ingested task's verify Job runs: stop cannot end it (#1870)."""
    spec_dir = ingest_only_dir(ref)
    if spec_dir is None:
        return
    from agents.handback.rerun import (  # noqa: PLC0415 - backend path
        VerifyJobUnfinishedError,
        refuse_while_verify_job_runs,
    )

    try:
        await refuse_while_verify_job_runs(spec_dir)
    except VerifyJobUnfinishedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The verify Job has not ended, or its state cannot be read; "
            "it cannot be stopped",
        ) from exc


@router.post("/{task_id}/stop", dependencies=[Depends(require_task_access("member"))])
async def stop_task(task_id: str, request: Request):
    """Stop a running task, or an ingested spec's background planner (#1785)."""
    agent_service = get_agent_service()

    if not agent_service.is_running(task_id):
        stopped = await _stop_ingest_planner(task_id, request)
        if stopped == "stopping":
            # The planner has not unwound yet: accepted, not confirmed.
            return JSONResponse(
                {"success": True, "task_id": task_id, "status": "stopping"},
                status_code=status.HTTP_202_ACCEPTED,
            )
        if stopped == "stopped":
            return {"success": True, "task_id": task_id, "message": "Planner stopped"}
        if stopped == "dispatching":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The verify Job is being started; it cannot be stopped",
            )
        await _refuse_stop_of_verify_job(authorized_task_ref(task_id, request))
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Task is not running",
        )

    success = await agent_service.stop_task(task_id)

    if not success:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to stop task",
        )

    # Emit status change for real-time frontend update
    await emit_task_status(task_id, "backlog")

    return {
        "success": True,
        "task_id": task_id,
        "message": "Task stopped",
    }


@router.post(
    "/{task_id}/recover", dependencies=[Depends(require_task_access("member"))]
)
async def recover_task(
    task_id: str,
    request: RecoverTaskRequest = RecoverTaskRequest(),
    raw_request: Request = None,  # type: ignore[assignment]
):
    """Recover a stuck task by resetting its status.

    Use this when a task shows as running but the process has died.
    Optionally auto-restart the task after recovery.

    An ingested task is re-run (#1870): it has no board status to reset, so
    ``targetStatus`` and ``autoRestart`` do not apply.
    """
    ref = task_id
    if raw_request is not None:
        ref = authorized_task_ref(task_id, raw_request)
    if ref.partition(":")[0] in load_projects():
        ingest_dir = ingest_only_dir(ref)
        if ingest_dir is not None:
            return await _recover_ingested_task(ingest_dir)
    # The id as it was sent: a bare id still gets 400 for a planner task, which
    # this would reset to backlog.
    return await _recover_planner_task(task_id, request)


async def _recover_ingested_task(ingest_dir: Path) -> dict[str, Any]:
    from .tfactory_tasks import rerun_spec  # noqa: PLC0415 - import cycle

    rerun = await rerun_spec(ingest_dir)
    message = "Task recovered and re-run"
    if not rerun["planner_scheduled"]:
        message = (
            f"Task reset to pending; planner not started: {rerun['planner_reason']}"
        )
    return {
        "success": True,
        "data": {
            "task_id": rerun["task_id"],
            "message": message,
            "newStatus": rerun["status"],
            "autoRestarted": rerun["planner_scheduled"],
            "autoRestartError": rerun["planner_reason"],
            "recovered": True,
        },
    }


def _release_hand_over(project_id: str, project_path: Path, spec_dir: Path) -> None:
    """Recover is the way back from an unconfirmed hand-over (#1973)."""
    from agents import task_lock  # noqa: PLC0415 - backend path

    try:
        with _hand_over_claim(project_path, spec_dir.name):
            release_unconfirmed_hand_over(project_id, spec_dir)
    except task_lock.TaskBusyError as e:
        raise _task_busy() from e
    except AlreadyStartedError as e:
        raise _handed_over() from e


async def _recover_planner_task(
    task_id: str, request: RecoverTaskRequest
) -> dict[str, Any]:
    # Parse task ID
    if ":" not in task_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid task ID format. Expected 'project_id:spec_id'",
        )

    project_id, spec_id = task_id.split(":", 1)
    spec_id = safe_component(spec_id)
    projects = load_projects()

    if project_id not in projects:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found",
        )

    project_path = Path(projects[project_id]["path"])
    spec_dir = project_path / ".tfactory" / "specs" / spec_id

    if not spec_dir.exists():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Task/spec not found",
        )

    _release_hand_over(project_id, project_path, spec_dir)

    # Clean up from running_tasks if present
    agent_service = get_agent_service()
    if task_id in agent_service.running_tasks:
        try:
            proc = agent_service.running_tasks[task_id]
            proc.terminate()
            await proc.wait()
        except Exception:
            pass
        # Only delete if still present (might have been cleaned up by monitor)
        if task_id in agent_service.running_tasks:
            del agent_service.running_tasks[task_id]

    # Sync from worktree to main spec first to preserve progress
    sync_worktree_to_main_spec(project_path, spec_id)

    # A killed build leaves its phase `active`, which beats the plan status below (#1368)
    close_active_phases(spec_dir, "pending")
    wt_spec_dir = get_worktree_spec_dir(project_path, spec_id)
    if wt_spec_dir:
        close_active_phases(wt_spec_dir, "pending")

    # Reset status in test_plan.json
    plan_file = spec_dir / "test_plan.json"
    plan = {}
    if plan_file.exists():
        try:
            plan = json.loads(plan_file.read_text())
        except json.JSONDecodeError:
            pass

    # Reset status from request body or default to backlog
    reset_status = request.targetStatus or "backlog"
    # A task to delegate is never built here: Start delegates it again (#1973).
    auto_restart = request.autoRestart and not _read_task_metadata(spec_dir).get(
        "enableDelegation"
    )
    auto_restarted = False
    auto_restart_error = (
        PRESS_START if request.autoRestart and not auto_restart else None
    )

    # Reset any reviewReason when moving out of human review states
    if reset_status in ("backlog", "in_progress", "ai_review", "done"):
        plan.pop("reviewReason", None)

    plan["status"] = reset_status
    plan_file.write_text(json.dumps(plan, indent=2))

    # Auto-restart if requested
    if auto_restart:
        try:
            await agent_service.start_task_execution(
                task_id=task_id,
                project_path=project_path,
                spec_id=spec_id,
                auto_continue=True,
            )
            auto_restarted = True
            reset_status = "in_progress"

            # Persist updated status so UI doesn't immediately revert to backlog on refresh
            plan["status"] = reset_status
            plan.pop("reviewReason", None)
            plan_file.write_text(json.dumps(plan, indent=2))
        except Exception:
            # If auto-restart fails, still return success for recovery
            import logging

            logging.getLogger(__name__).exception(
                "Auto-restart failed for %s",
                sanitize_log(task_id),
            )
            auto_restart_error = "Auto-restart failed"

    # Emit status change via WebSocket (single final status to avoid UI flicker)
    await emit_task_status(task_id, reset_status)

    # Return wrapped response to match frontend expectations
    return {
        "success": True,
        "data": {
            "task_id": task_id,
            "message": "Task recovered"
            + (" and restarted" if auto_restarted else f" and reset to {reset_status}"),
            "newStatus": reset_status,
            "autoRestarted": auto_restarted,
            "autoRestartError": auto_restart_error,
            "recovered": True,
        },
    }


@router.post(
    "/{task_id}/apply-correction",
    dependencies=[Depends(require_task_access("member"))],
)
async def apply_correction(task_id: str, request: Request) -> None:
    """Refuse a reject from the cockpit with a reason (#1870).

    TFactory has no fixer to send a task back to.
    """
    project_id, _, spec_id = authorized_task_ref(task_id, request).partition(":")
    if ingest_only_dir(f"{project_id}:{spec_id}") is None:
        path = load_projects().get(project_id, {}).get("path")
        spec = safe_component(spec_id)
        if not path or not (Path(path) / ".tfactory" / "specs" / spec).is_dir():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Task/spec not found",
            )
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="TFactory cannot send a task back to a fixer; nothing was changed. "
        "Reject the AIFactory task instead.",
    )


@router.post("/create-and-run")
@guarded_by(require_project_role)
async def create_and_run_task(
    project_id: str,
    title: str,
    description: str,
    request: StartTaskRequest,
    http_request: Request = None,  # type: ignore[assignment]
):
    """Author a spec for a new task. This route does NOT run verification.

    #1253: this shares a name with the ``task_create_and_run`` MCP *agent*
    tool, which is a different thing entirely -- that one takes
    ``spec_id``/``branch``/``base_ref`` and is the real verify entry point.
    This route takes a title and a description and calls
    ``start_spec_creation``: it authors a spec, and the test-generation
    pipeline never runs. An end-to-end PARR run lost a cycle picking this
    route for a verification and getting a generic single-subtask "coding"
    plan with zero tests back.

    The response says so rather than leaving the caller to infer it from a
    bare ``success: true``. The general guard is in the triager
    (``zero_tests``): whichever route a run arrives by, a terminal verify that
    generated nothing can no longer read as a completed verification.
    """
    if http_request is not None:
        principal = getattr(http_request.state, "user", None)
        await require_project_role(principal, project_id, "member")

    projects = load_projects()

    if project_id not in projects:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Project not found",
        )

    project_path = Path(projects[project_id]["path"])
    agent_service = get_agent_service()

    # Generate a temporary task ID for spec creation
    import uuid

    temp_task_id = f"{project_id}:pending-{uuid.uuid4().hex[:8]}"

    try:
        await agent_service.start_spec_creation(
            task_id=temp_task_id,
            project_path=project_path,
            title=title,
            description=description,
            complexity=request.complexity,
            auto_continue=request.auto_continue,
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=client_error(logger, "Failed to start task creation", e),
        )

    return {
        "success": True,
        "task_id": temp_task_id,
        # `verification: "not_started"` is stated, not implied. A caller reading
        # only `success: true` cannot otherwise tell this apart from a route
        # that verified something (#1253).
        "verification": "not_started",
        "message": (
            "Spec creation started; this route does NOT run verification. "
            "Connect to WebSocket for progress updates."
        ),
    }
