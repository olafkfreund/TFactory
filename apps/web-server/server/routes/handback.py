"""Inbound AIFactory completion webhook — closes the automatic
fail→handback→fix→re-test loop (epic #182).

AIFactory POSTs here when its QA Fixer finishes correcting a feature TFactory
handed back. We correlate the call to the TFactory workspace, apply the bounded
loop guard (``agents.handback.loop``), and either re-fire the pipeline
(``agents.handback.rerun.rerun_pipeline``) or mark the task ``stuck``.

The whole endpoint is gated by ``APP_INBOUND_HANDBACK_ENABLED`` and a shared
secret in the ``X-TFactory-Handback-Token`` header — the auth middleware exempts
``/api/handback/`` (the caller is AIFactory's server, not a portal user), so this
handler authenticates itself.

Handler is ``async def`` so the in-process ``schedule_planner`` (asyncio task)
fires on the running uvicorn event loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import os
import sys
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

from fastapi import APIRouter, Header, HTTPException, status as http_status
from pydantic import BaseModel, Field, field_validator

from ..config import get_settings
from ..rate_limit import FixedWindowLimiter
from ._specpath import is_safe_slug
from .project_authz import resolve_project_id
from .projects import load_projects

# Throttle re-fires per task so a leaked secret / misbehaving caller can't drive
# unbounded pipeline runs (#242). Generous — a healthy loop fires a handful of
# times per task, bounded anyway by TFACTORY_HANDBACK_MAX_CYCLES.
_RATE_LIMITER = FixedWindowLimiter(max_calls=10, window_seconds=60.0)
_TASK_LOCKS: WeakValueDictionary[Path, asyncio.Lock] = WeakValueDictionary()

# Make apps/backend importable for the loop guard + rerun core.
_BACKEND_DIR = Path(__file__).resolve().parents[3] / "backend"
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

router = APIRouter()

# Statuses that mean a run is already in flight — don't double-fire the pipeline.
_ACTIVE_STATUSES = frozenset(
    {
        "pending",
        "planning",
        "generating",
        "executing",
        "evaluating",
        "triaging",
        "running",
        "in_progress",
    }
)


class AIFactoryCompletePayload(BaseModel):
    """Body AIFactory POSTs when its QA Fixer finishes a correction."""

    tfactory_task_id: str | None = None  # "project_id:spec_id" (echoed back)
    project_id: str | None = None  # alternative to tfactory_task_id
    spec_id: str | None = None
    status: str = "complete"  # "complete" | "failed"
    lane: str = "unit"
    correction_message: str | None = Field(default=None, max_length=20000)
    head_sha: str | None = None
    source_branch: str | None = None

    @field_validator("head_sha")
    @classmethod
    def _validate_head_sha(cls, value: str | None) -> str | None:
        if value is None:
            return None
        from agents.tools_pkg.tools.task_control import _SHA40_RE  # noqa: PLC0415

        cleaned = value.strip().lower()
        if not _SHA40_RE.fullmatch(cleaned):
            raise ValueError("head_sha must be a 40-character hex commit SHA")
        return cleaned

    @field_validator("source_branch")
    @classmethod
    def _validate_source_branch(cls, value: str | None) -> str | None:
        if value is None:
            return None
        from agents.tools_pkg.tools.task_control import _REF_RE  # noqa: PLC0415

        if value.startswith("-") or ".." in value or not _REF_RE.fullmatch(value):
            raise ValueError(f"invalid source_branch: {value!r}")
        return value


def _resolve_workspace_root() -> Path:
    env_val = os.environ.get("TFACTORY_WORKSPACE_ROOT")
    return Path(env_val).expanduser() if env_val else Path.home() / ".tfactory"


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def _resolve_ids(payload: AIFactoryCompletePayload) -> tuple[str, str]:
    """Derive (project_id, spec_id) from the payload, with traversal guards."""
    if payload.tfactory_task_id:
        if ":" not in payload.tfactory_task_id:
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail="tfactory_task_id must be 'project_id:spec_id'",
            )
        project_id, spec_id = payload.tfactory_task_id.split(":", 1)
    elif payload.project_id and payload.spec_id:
        project_id, spec_id = payload.project_id, payload.spec_id
    else:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="provide tfactory_task_id or project_id + spec_id",
        )
    for part in (project_id, spec_id):
        if not is_safe_slug(part):
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail=f"invalid id component: {part!r}",
            )
    return project_id, spec_id


async def _mark_stuck(spec_dir: Path, reason: str) -> None:
    """Flag the task stuck for human review (cap hit / no progress) and emit a
    terminal completion event (#283).

    The bounded loop's terminal must not just stop silently — CFactory needs to
    learn the unit needs a human instead of waiting for a re-test that never
    comes. We keep ``status == "stuck"`` (backward-compat) but add a
    ``needs_human`` marker and emit the RFC-0001 completion event keyed by the
    same ``correlation_key`` as every other transition in this loop. Emission is
    best-effort — a failing webhook must never break the handback handler.
    """
    from agents.workspace_status import (  # noqa: PLC0415 - backend path
        notify_terminal,
        write_status_patch,
    )

    # In a thread: it waits for a lock and posts the stage event.
    await asyncio.to_thread(
        write_status_patch,
        spec_dir,
        "handback",
        status="stuck",
        stuck_reason=reason,
        needs_human=True,
    )

    # Terminal completion event so the cockpit sees the human-handoff: the envelope
    # carries phase=needs_human, status stays "stuck" (its outcome maps to failure).
    with contextlib.suppress(Exception):  # notification is best-effort
        notify_terminal(spec_dir)


def _fix_fetch_auth(
    resolved_id: str,
) -> contextlib.AbstractContextManager[dict[str, str]]:
    """Git auth for fetching a fix commit, built the way spec ingest builds it (#1797).

    The pod token is offered only when the project's recorded ``clonedFrom`` is a
    github.com URL AND the directory the fetch runs in is the folder the server
    cloned that URL into. An admin can re-point a project's ``path`` and keep
    ``clonedFrom``; that directory's origin was never set by the server.
    """
    from agents.handback.rerun import _project_root  # noqa: PLC0415 - backend path

    from server.services.project_workspace_service import (  # noqa: PLC0415 - keeps handback's import light
        pod_github_credential,
        slug_from_git_url,
        workspace_root,
    )

    from .specs import _pod_git_auth  # noqa: PLC0415 - specs pulls the DB layer

    no_auth: contextlib.AbstractContextManager[dict[str, str]] = contextlib.nullcontext(
        {}
    )
    git_url = (load_projects().get(resolved_id) or {}).get("clonedFrom")
    if not isinstance(git_url, str) or pod_github_credential(git_url) is None:
        return no_auth
    base_clone = _project_root(resolved_id, _resolve_workspace_root())
    try:
        managed = workspace_root() / slug_from_git_url(git_url)
        if base_clone is None or base_clone.resolve() != managed.resolve():
            return no_auth
    except (HTTPException, OSError):
        return no_auth
    return _pod_git_auth(git_url)


async def _advance_worktree_for_fix(
    spec_dir: Path,
    resolved_id: str,
    task_id: str,
    payload: AIFactoryCompletePayload,
) -> None:
    """Move ``spec_dir/.worktree`` onto ``payload.head_sha`` before rerunning."""
    if not payload.head_sha:
        return
    if not payload.source_branch:
        reason: str | None = "head_sha without source_branch"
    else:
        from agents.handback.rerun import advance_to_fix  # noqa: PLC0415

        # The askpass helper must exist for the whole git run, so the ``with``
        # encloses the await. The token stays in the git subprocess env.
        with _fix_fetch_auth(resolved_id) as git_env:
            reason = await asyncio.to_thread(
                advance_to_fix,
                spec_dir,
                resolved_id,
                payload.head_sha,
                payload.source_branch,
                root=_resolve_workspace_root(),
                git_env=git_env,
            )
    if reason:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail={
                "action": "checkout_failed",
                "reason": reason,
                "task_id": task_id,
            },
        )


@router.post("/aifactory-complete")
async def aifactory_complete(
    payload: AIFactoryCompletePayload,
    x_tfactory_handback_token: str | None = Header(default=None),
) -> dict[str, Any]:
    """Receive AIFactory's "fix done" signal and auto-re-test (bounded)."""
    settings = get_settings()
    if not settings.INBOUND_HANDBACK_ENABLED:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="inbound handback webhook disabled",
        )

    # Shared-secret auth (the middleware exempts /api/handback/). Constant-time
    # compare to avoid leaking the secret via response timing (#242).
    secret = settings.INBOUND_HANDBACK_SECRET
    if (
        not secret
        or not x_tfactory_handback_token
        or not hmac.compare_digest(x_tfactory_handback_token, secret)
    ):
        raise HTTPException(
            status_code=http_status.HTTP_401_UNAUTHORIZED,
            detail="invalid handback token",
        )

    project_id, spec_id = _resolve_ids(payload)
    task_id = f"{project_id}:{spec_id}"

    # Throttle per task (#242) — bounds re-fires even if the secret leaks.
    if not _RATE_LIMITER.allow(task_id):
        raise HTTPException(
            status_code=http_status.HTTP_429_TOO_MANY_REQUESTS,
            detail="rate limit exceeded for this task; retry shortly",
        )
    try:
        projects = load_projects()
    except (OSError, ValueError):  # unreadable, bad JSON or bad UTF-8
        projects = None
    resolved_id = None
    if isinstance(projects, dict):
        # An entry that is not an object (the {"projects": [...]} envelope) lists nothing.
        entries = {k: v for k, v in projects.items() if isinstance(v, dict)}
        resolved_id = resolve_project_id(project_id, entries)
    spec_dir = (
        _resolve_workspace_root()
        / "workspaces"
        / (resolved_id or project_id)
        / "specs"
        / spec_id
    )
    if isinstance(projects, dict) and not (spec_dir / "status.json").exists():
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"unknown task {task_id}",
        )
    # A task whose project cannot be looked up is refused, not "unknown" (#1837).
    if resolved_id is None:
        from agents.handback.rerun import NoBaseCloneError  # noqa: PLC0415

        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail={
                "action": "checkout_failed",
                "reason": NoBaseCloneError(project_id).reason,
                "task_id": task_id,
            },
        )

    # Let an in-flight scan finish under its lock even if the request is cancelled.
    return await asyncio.shield(_complete_task(payload, task_id, resolved_id, spec_dir))


def _require_task(spec_dir: Path) -> None:
    """404 when a delete finished while this request waited for the lock."""
    if not (spec_dir / "status.json").is_file():
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND, detail="task not found"
        )


async def _complete_task(
    payload: AIFactoryCompletePayload, task_id: str, resolved_id: str, spec_dir: Path
) -> dict[str, Any]:
    from agents import task_lock  # noqa: PLC0415 - backend path

    async with _TASK_LOCKS.setdefault(spec_dir, asyncio.Lock()):
        try:
            with task_lock.writer_lock(spec_dir):
                _require_task(spec_dir)
                return await _complete_task_locked(
                    payload, task_id, resolved_id, spec_dir
                )
        except task_lock.TaskBusyError as exc:
            raise HTTPException(
                status_code=http_status.HTTP_409_CONFLICT, detail=exc.detail
            ) from exc


async def _complete_task_locked(
    payload: AIFactoryCompletePayload, task_id: str, resolved_id: str, spec_dir: Path
) -> dict[str, Any]:
    from agents import source_identity  # noqa: PLC0415 - backend path
    from agents.handback.change_guard import (  # noqa: PLC0415 - backend path
        check_correction,
        resolve_base_sha,
    )
    from agents.handback.loop import (
        decide_loop,
        failure_signature,
        has_verdicts,
        judged_this_run,
        read_loop_state,
        read_round1_ledger,
        record_cycle,
        unrun_failures,
    )
    from agents.handback.rerun import (
        RerunRefusedError,
        VerifyJobUnfinishedError,
        _rerun_sut_dir,
        planner_running,
        refuse_while_verify_job_runs,
        rerun_pipeline,
    )

    def _refuse(exc: RerunRefusedError) -> HTTPException:
        return HTTPException(
            status_code=409,
            detail={
                "action": "checkout_failed",
                "reason": exc.reason,
                "task_id": task_id,
            },
        )

    # Before every early return: a rewritten workspace gets no answer but 409.
    try:
        source_identity.check(spec_dir)
    except source_identity.IdentityMismatchError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_409_CONFLICT, detail=exc.detail
        ) from exc

    def _no_verdict(reason: str) -> HTTPException:
        # Not a pass (#1866): AIFactory records a 4xx as a refused handback.
        return HTTPException(
            status_code=http_status.HTTP_409_CONFLICT,
            detail={"action": "no_verdict", "reason": reason, "task_id": task_id},
        )

    status = _read_json(spec_dir / "status.json") or {}
    # A stopped planner may still be unwinding (#1785): check before the
    # correction moves the worktree.
    if status.get("status") in _ACTIVE_STATUSES or planner_running(spec_dir):
        return {
            "action": "already_running",
            "status": status.get("status"),
            "task_id": task_id,
        }

    # Failing set from the run that triggered the handback vs. the failures
    # recorded at the previous correction (loop progress fingerprint).
    verdicts = _read_json(spec_dir / "findings" / "verdicts.json")
    if verdicts is None or not has_verdicts(verdicts):
        raise _no_verdict(
            "findings/verdicts.json is missing, unreadable or holds no verdict"
        )
    # From round 2 only rejects in the frozen round-1 scope count (#1648).
    current = failure_signature(verdicts, read_round1_ledger(spec_dir))
    cycle, previous = read_loop_state(spec_dir)
    decision = decide_loop(
        cycle=cycle, current_failures=current, previous_failures=previous
    )

    if decision.action == "passed":
        if not judged_this_run(status):
            raise _no_verdict(
                f"the run is at {status.get('status')} without a verdict of its own"
            )
        # A test that failed before and could not run now is not a pass (#1929).
        ledger = read_round1_ledger(spec_dir) or {}
        if unrun := unrun_failures(verdicts, ledger, previous or set()):
            raise _no_verdict(
                "failing test(s) did not run this time: " + ", ".join(sorted(unrun))
            )
        return {"action": "passed", "reason": decision.reason, "task_id": task_id}

    if decision.action == "stuck":
        await _mark_stuck(spec_dir, decision.reason)
        return {"action": "stuck", "reason": decision.reason, "task_id": task_id}

    # Before the worktree moves and the cycle is counted (#1853).
    try:
        await refuse_while_verify_job_runs(spec_dir)
    except VerifyJobUnfinishedError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "action": "verify_job_running",
                "reason": exc.reason,
                "task_id": task_id,
            },
        ) from exc

    baseline = resolve_base_sha(spec_dir)
    await _advance_worktree_for_fix(spec_dir, resolved_id, task_id, payload)

    try:
        sut_dir = _rerun_sut_dir(spec_dir, resolved_id, _resolve_workspace_root())
    except RerunRefusedError as exc:
        raise _refuse(exc) from exc
    guard = await asyncio.to_thread(
        check_correction,
        spec_dir,
        sut_dir,
        payload.correction_message or "",
        baseline,
    )
    if guard["status"] == "rejected":
        # Git paths may contain bytes that cannot be returned as UTF-8 JSON.
        undeclared = [
            path.encode("utf-8", "backslashreplace").decode("utf-8")
            for path in guard["undeclared"]
        ]
        reason = (
            "correction changed tests without a 'Test changed:' line: "
            + ", ".join(undeclared)
        )
        await _mark_stuck(spec_dir, reason)
        return {
            "action": "rejected",
            "reason": reason,
            "undeclared": undeclared,
            "task_id": task_id,
        }

    record_cycle(
        spec_dir, cycle=cycle + 1, failure_signature=current, verdicts=verdicts
    )
    try:
        result = rerun_pipeline(
            resolved_id,
            spec_dir.name,
            lane=payload.lane,
            root=_resolve_workspace_root(),
            locked=True,
        )
    except RerunRefusedError as exc:  # registry changed since the guard
        raise _refuse(exc) from exc
    return {
        "action": "retest",
        "reason": decision.reason,
        "cycle": cycle + 1,
        "planner_scheduled": result["planner_scheduled"],
        "task_id": task_id,
    }
