"""TFactory task endpoints — Task 9 (#10) commit 1.

Read-only endpoints over the TFactory workspace filesystem
(``~/.tfactory/workspaces/{project_id}/specs/{spec_id}/``). Powers the
portal retheme (Task 10's frontend lane status grid).

Endpoints in this commit:
  - GET /api/tfactory/tasks                 — list workspaces
  - GET /api/tfactory/tasks/{spec_id}        — status detail

Future commits add:
  - report.md / report.json / verdicts.json artefact endpoints
  - WebSocket log stream

Workspace root resolution:
  - Env ``TFACTORY_WORKSPACE_ROOT`` if set (typically the value the
    backend agents already use), else ``~/.tfactory``.
  - Workspaces live under ``<root>/workspaces/<project_id>/specs/<spec_id>/``.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any

from server.auth import WebSocketAuthError, authenticate_websocket
from server.error_ref import InputRejectedError, client_error

from ._specpath import safe_component, safe_slug
from .project_authz import (
    _load_projects,
    guarded_by,
    project_guard,
    require_project_role,
    resolve_project_id,
    resolve_task_project,
    visible_project_ids,
)

# Evidence artifact content-type map (mirrors agents.evidence.layout)
_EVIDENCE_CONTENT_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webm": "video/webm",
    ".mp4": "video/mp4",
    ".zip": "application/zip",
    ".har": "application/json",
    ".jsonl": "application/json",
}

import json as _json_mod

from fastapi import (
    APIRouter,
    Header,
    HTTPException,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
    status as http_status,
)
from pydantic import BaseModel

from ._tenancy import DEFAULT_TENANT, multi_tenant_enabled, resolve_tenant

logger = logging.getLogger(__name__)

router = APIRouter()


# ─── Path resolution ────────────────────────────────────────────────────


def _resolve_workspace_root() -> Path:
    """Resolve the TFactory workspace root.

    Defaults to ``~/.tfactory``. Override via env ``TFACTORY_WORKSPACE_ROOT``
    (tests use this to point at a tmp directory)."""
    env_val = os.environ.get("TFACTORY_WORKSPACE_ROOT")
    if env_val:
        return Path(env_val).expanduser()
    return Path.home() / ".tfactory"


# Artifact names: allow subdirectory prefix (e.g. "screenshots/0001.png")
# but forbid path traversal sequences (.., absolute paths, null bytes).
_ARTIFACT_RE = re.compile(r"^[A-Za-z0-9._/-]+$")


def _validate_spec_id(spec_id: str) -> str:
    """Reject path-traversal attempts in the spec_id path parameter."""
    return safe_slug(spec_id, f"invalid spec_id: {spec_id!r}")


def _find_spec_dir(
    root: Path, spec_id: str, visible: set[str] | None = None
) -> Path | None:
    """Locate the spec_dir for ``spec_id`` across visible projects under root.

    Returns the match within ``visible`` (or all projects when ``visible`` is
    None for direct non-HTTP test calls).
    """
    if visible is not None:
        pid, sid = resolve_task_project(spec_id, visible)
        candidate = root / "workspaces" / pid / "specs" / sid
        return candidate if (candidate / "status.json").exists() else None
    workspaces = root / "workspaces"
    if not workspaces.exists():
        return None
    for project_dir in workspaces.iterdir():
        if not project_dir.is_dir():
            continue
        candidate = project_dir / "specs" / spec_id
        if (candidate / "status.json").exists():
            return candidate
    return None


@project_guard
async def _authorize_spec_request(
    request: Request | None,
    spec_id: str,
    min_role: str = "viewer",
    project_id: str | None = None,
) -> set[str] | None:
    """Resolve and authorize ``spec_id`` against the caller's visible projects."""
    if request is None or not hasattr(request, "state"):
        raise HTTPException(401, "Authentication required")
    _validate_spec_id(spec_id)
    principal = getattr(request.state, "user", None)
    q_pid = project_id or (
        request.query_params.get("project_id")
        if hasattr(request, "query_params")
        else None
    )
    visible = await visible_project_ids(principal)
    if q_pid:
        # Resolve against every project, then check visibility (#1660).
        pid_ref = resolve_project_id(q_pid, _load_projects())
        if pid_ref not in visible:
            raise HTTPException(404, "Project not found")
        task_ref = f"{safe_component(pid_ref)}:{spec_id}"
    else:
        task_ref = spec_id
    pid, _ = resolve_task_project(task_ref, visible)
    await require_project_role(principal, pid, min_role)
    return {pid}


# ─── Helpers ────────────────────────────────────────────────────────────


def _load_identity(spec_dir: Path) -> dict[str, Any]:
    """source.json with identity from the ingest record, never the file (#1825)."""
    from agents import source_identity  # noqa: PLC0415 - backend path

    return source_identity.load(spec_dir)


def _read_json(path: Path) -> dict | None:
    """Best-effort JSON read. None on missing / parse failure."""
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return None


_OUTCOME_COUNT_KEYS = (
    "verdicts_count",
    "accepted_count",
    "committed_count",
    "flagged_count",
    "rejected_count",
    "source_suites_passed",
)


def _derived_outcome(spec_dir: Path, status_doc: dict[str, Any]) -> dict[str, str]:
    """``outcome`` (and ``halt_reason``) of a finished task; ``{}`` when unknown."""
    # The portal must colour by the envelope's rule, not by raw status (#1706).
    # Non-terminal statuses are skipped: `_status_verdict` maps them to failure.
    if "verdicts_count" not in status_doc:
        return {}
    for key in _OUTCOME_COUNT_KEYS:
        value = status_doc.get(key)
        # `int(x or 0)` downstream would turn [] or "" into 0; bool and float
        # (1e309 parses to inf) are not counts either.
        if value is not None and type(value) is not int:
            return {}
    try:
        from agents.triager import (  # noqa: PLC0415 - triager is heavy
            _TERMINAL_STATUSES,
            _completion_evidence,
            _status_verdict,
            failed_job_outcome,
            gated_outcome,
            read_gates,
        )
        from agents.verify_workspace import (  # noqa: PLC0415 - backend path
            recorded_ceiling,
            restored_ceiling,
            restored_job_failed,
        )
    except ImportError:
        return {}
    status_value = status_doc.get("status")
    if not (isinstance(status_value, str) and status_value in _TERMINAL_STATUSES):
        return {}
    try:
        outcome, halt_reason = _status_verdict(
            status_value, _completion_evidence(status_doc), status_doc
        )
    except (TypeError, ValueError, OverflowError):
        return {}
    # A run stopped at the token ceiling (#1510) says so, whatever it judged.
    if ceiling := recorded_ceiling(status_doc) or restored_ceiling(status_doc):
        outcome, halt_reason = "failure", ceiling
    if restored_job_failed(status_doc):
        outcome, halt_reason = failed_job_outcome(outcome, halt_reason)
    # A refused identity (#1825) is named last, as in the event.
    if status_value == "triager_failed" and status_doc.get("phase") == (
        "identity_mismatch"
    ):
        outcome, halt_reason = "failure", "identity_mismatch"
    if outcome == "success":  # no other outcome is changed; the list has many rows
        outcome, halt_reason = gated_outcome(read_gates(spec_dir), outcome, halt_reason)
    derived = {"outcome": outcome}
    if halt_reason is not None:
        derived["halt_reason"] = halt_reason
    return derived


def _summary_row(status_path: Path) -> dict[str, Any]:
    """Pluck the public fields from a status.json for the list response.

    Adds derived ``project_id`` + ``spec_id`` (computed from the path)
    + ``updated_at`` (mtime fallback if status.json lacks the field)."""
    status_doc = _read_json(status_path) or {}
    spec_dir = status_path.parent
    project_id = spec_dir.parent.parent.name  # workspaces/<pid>/specs/<sid>/
    spec_id = spec_dir.name

    updated_at = status_doc.get("updated_at")
    if not updated_at:
        try:
            mtime = status_path.stat().st_mtime
            updated_at = datetime.fromtimestamp(mtime).isoformat(timespec="seconds")
        except OSError:
            updated_at = ""

    from agents import source_identity  # noqa: PLC0415 - backend path

    # RFC-0001 correlation: surface the upstream GitHub issue (captured into
    # source.json at ingest) so the cockpit threads this test task with its
    # PFactory plan + AIFactory build.
    source_doc = _load_identity(spec_dir)
    aifactory_src = (
        source_doc.get("aifactory") if isinstance(source_doc, dict) else None
    )

    # Declared key (#1775): CFactory uses it as given. Imported lazily because
    # agents.triager is heavy; omitted when the backend is not importable.
    extra: dict[str, Any] = {}
    try:
        from agents.triager import _correlation_key  # noqa: PLC0415 - triager is heavy

        if key := _correlation_key(spec_dir, status_doc, source_doc):
            extra["correlation_key"] = key
    except ImportError:
        pass

    return {
        "task_id": status_doc.get("task_id") or spec_id,
        "project_id": project_id,
        "spec_id": spec_id,
        # As the completion event names it; null when unknown (#1828).
        "repo": source_identity.event_repo(source_doc),
        # Surface the spec title so the cockpit/Pipeline cards aren't blank.
        "title": status_doc.get("title"),
        "status": status_doc.get("status"),
        "dismissed": bool(status_doc.get("dismissed", False)),
        "phase": status_doc.get("phase"),
        # Tenant scoping (#683): rows written before tenant stamping lazily
        # backfill to "default" at read time.
        "tenant": status_doc.get("tenant") or DEFAULT_TENANT,
        "updated_at": updated_at,
        # Creation time lets CFactory pick the newest task on a key (#484).
        "created_at": status_doc.get("created_at") or source_doc.get("created_at"),
        "source": {"aifactory": aifactory_src}
        if isinstance(aifactory_src, dict)
        else {},
        **extra,
        **_derived_outcome(spec_dir, status_doc),
    }


def _artefact_meta(spec_dir: Path) -> dict[str, dict]:
    """Build the meta block listing artefact paths + existence flags.

    The portal frontend reads this to decide which 'fetch report' buttons
    to enable.
    """
    artefacts = {
        "test_plan": spec_dir / "test_plan.json",
        "verdicts": spec_dir / "findings" / "verdicts.json",
        "triage_report_json": spec_dir / "findings" / "triage_report.json",
        "triage_report_md": spec_dir / "findings" / "triage_report.md",
        "pr_comment_body": spec_dir / "findings" / "pr_comment_body.md",
        # AC fidelity — the honest "verified X/Y acceptance criteria" ledger the
        # portal surfaces (per-AC verified/flagged/unverified + linked screenshots).
        "ac_fidelity_json": spec_dir / "findings" / "ac_fidelity.json",
        "ac_fidelity_md": spec_dir / "findings" / "ac_fidelity.md",
    }
    meta = {
        name: {
            "path": str(path.relative_to(spec_dir)),
            "exists": path.exists(),
        }
        for name, path in artefacts.items()
    }
    # List the collected browser screenshots so the portal can render the visual
    # evidence per acceptance criterion (downloadable via the artifact endpoint).
    shots_dir = spec_dir / "findings" / "screenshots"
    shots = (
        sorted(p.name for p in shots_dir.iterdir() if p.suffix.lower() == ".png")
        if shots_dir.is_dir()
        else []
    )
    meta["screenshots"] = {
        "path": "findings/screenshots",
        "exists": bool(shots),
        "files": shots,
    }
    # Browser-lane Playwright recordings (webm/mp4), rendered as <video> in the
    # cockpit alongside the screenshots.
    vids_dir = spec_dir / "findings" / "videos"
    vids = (
        sorted(
            p.name for p in vids_dir.iterdir() if p.suffix.lower() in (".webm", ".mp4")
        )
        if vids_dir.is_dir()
        else []
    )
    meta["videos"] = {
        "path": "findings/videos",
        "exists": bool(vids),
        "files": vids,
    }
    return meta


# ─── Endpoints ──────────────────────────────────────────────────────────


def list_tasks(
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    visible: set[str] | None = None,
    project_id: str | None = None,
) -> dict[str, Any]:
    """List all TFactory tasks across visible projects.

    Response shape:
        {
          "tasks": [
            {"task_id", "project_id", "spec_id", "repo", "status", "phase",
             "tenant", "updated_at"},
            ...
          ],
          "count": N
        }

    ``repo`` is the completion event's ``repo`` (from the ingest record), or
    null when unknown.

    A finished task also has ``outcome`` and, when the run has one,
    ``halt_reason``, as in the detail response.

    Sorted by ``updated_at`` descending (most recent first). Empty list
    if the workspace root doesn't exist yet.

    Tenant scoping (#683): when ``TFACTORY_MULTI_TENANT`` is on, only rows
    belonging to the request's tenant (``X-Tenant-Id`` header, fallback
    "default") are returned; off = unchanged (all rows).
    """
    projects = _load_projects()
    resolved_id = resolve_project_id(project_id, projects) if project_id else None
    if project_id and (
        resolved_id is None or (visible is not None and resolved_id not in visible)
    ):
        raise HTTPException(404, "Project not found")
    root = _resolve_workspace_root()
    workspaces = root / "workspaces"
    rows: list[dict] = []
    if workspaces.exists():
        for status_path in workspaces.glob("*/specs/*/status.json"):
            row = _summary_row(status_path)
            if (visible is None or row.get("project_id") in visible) and (
                resolved_id is None or row.get("project_id") == resolved_id
            ):
                rows.append(row)
    if multi_tenant_enabled():
        # Direct (non-HTTP) callers pass no header; Header default may be a
        # sentinel object in stubbed-fastapi unit tests — treat both as absent.
        header = x_tenant_id if isinstance(x_tenant_id, str) else None
        tenant = resolve_tenant(header)
        rows = [r for r in rows if r.get("tenant", DEFAULT_TENANT) == tenant]
    rows.sort(key=lambda r: r.get("updated_at", ""), reverse=True)
    return {"tasks": rows, "count": len(rows)}


@router.get("")
@guarded_by(visible_project_ids)
async def _list_tasks_route(
    request: Request,
    project_id: str | None = None,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
) -> dict[str, Any]:
    principal = getattr(request.state, "user", None)
    visible = await visible_project_ids(principal, None, "viewer")
    return list_tasks(x_tenant_id=x_tenant_id, visible=visible, project_id=project_id)


def get_task(spec_id: str, visible: set[str] | None = None) -> dict:
    """Fetch full status.json for a task + artefact-existence meta.

    Returns 400 on malformed spec_id, 404 if no matching spec dir.
    """
    _validate_spec_id(spec_id)
    root = _resolve_workspace_root()
    spec_dir = _find_spec_dir(root, spec_id, visible)
    if spec_dir is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"task not found: {spec_id}",
        )

    status_doc = _read_json(spec_dir / "status.json") or {}
    # Derived on read so it cannot go stale mid-run (#1259); a failure keeps
    # the stored value rather than failing the detail view.
    try:
        from agents.lane_progress import derive_lane_progress  # noqa: PLC0415

        live = derive_lane_progress(spec_dir)
    except Exception:  # noqa: BLE001 — additive, never breaks the view
        # No request value in the message (log injection); the traceback carries
        # the diagnostics.
        logger.warning(
            "lane_progress derivation failed; serving the stored value", exc_info=True
        )
        live = None
    if live is not None:
        status_doc["lane_progress"] = live
    source_doc = _load_identity(spec_dir)
    project_id = spec_dir.parent.parent.name
    return {
        "task_id": status_doc.get("task_id") or spec_id,
        "project_id": project_id,
        "spec_id": spec_id,
        "status_json": status_doc,
        **_derived_outcome(spec_dir, status_doc),
        # The commit the spec's worktree was pinned to, i.e. what was tested.
        # AIFactory's merge gate compares it to the PR head (AIFactory#1766).
        "source_sha": source_doc.get("source_sha") or None,
        "artefacts": _artefact_meta(spec_dir),
    }


@router.get("/{spec_id}")
@guarded_by(_authorize_spec_request)
async def _get_task_route(
    spec_id: str,
    request: Request,
    project_id: str | None = None,
) -> dict[str, Any]:
    visible = await _authorize_spec_request(request, spec_id, "viewer", project_id)
    return get_task(spec_id, visible)


# ─── Artefact endpoints ────────────────────────────────────────────────


def _serve_artefact_file(
    spec_id: str,
    relpath: str,
    media_type: str,
    visible: set[str] | None = None,
) -> Response:
    """Locate ``spec_id`` and serve the file at ``spec_dir/relpath``.

    Returns 400 on malformed spec_id, 404 if spec missing or artefact
    missing. Returns raw bytes verbatim — the frontend parses /
    renders as appropriate.
    """
    _validate_spec_id(spec_id)
    root = _resolve_workspace_root()
    spec_dir = _find_spec_dir(root, spec_id, visible)
    if spec_dir is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"task not found: {spec_id}",
        )
    target = spec_dir / relpath
    if not target.exists():
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"artefact not found: {relpath}",
        )
    try:
        content = target.read_bytes()
    except OSError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=client_error(logger, "could not read artefact", exc),
        ) from exc
    return Response(content=content, media_type=media_type)


def get_verdicts(spec_id: str, visible: set[str] | None = None) -> Response:
    """Stream the Evaluator's verdicts.json verbatim."""
    return _serve_artefact_file(
        spec_id,
        "findings/verdicts.json",
        "application/json",
        visible,
    )


@router.get("/{spec_id}/verdicts.json")
@guarded_by(_authorize_spec_request)
async def _get_verdicts_route(
    spec_id: str, request: Request, project_id: str | None = None
) -> Response:
    visible = await _authorize_spec_request(request, spec_id, "viewer", project_id)
    return get_verdicts(spec_id, visible)


def get_ac_fidelity_json(spec_id: str, visible: set[str] | None = None) -> Response:
    """Stream the AC-fidelity ledger (per-AC verified/flagged/unverified)."""
    return _serve_artefact_file(
        spec_id,
        "findings/ac_fidelity.json",
        "application/json",
        visible,
    )


@router.get("/{spec_id}/ac-fidelity.json")
@guarded_by(_authorize_spec_request)
async def _get_ac_fidelity_json_route(
    spec_id: str, request: Request, project_id: str | None = None
) -> Response:
    visible = await _authorize_spec_request(request, spec_id, "viewer", project_id)
    return get_ac_fidelity_json(spec_id, visible)


def get_ac_fidelity_md(spec_id: str, visible: set[str] | None = None) -> Response:
    """Stream the human-readable AC-fidelity report."""
    return _serve_artefact_file(
        spec_id,
        "findings/ac_fidelity.md",
        "text/markdown",
        visible,
    )


@router.get("/{spec_id}/ac-fidelity.md")
@guarded_by(_authorize_spec_request)
async def _get_ac_fidelity_md_route(
    spec_id: str, request: Request, project_id: str | None = None
) -> Response:
    visible = await _authorize_spec_request(request, spec_id, "viewer", project_id)
    return get_ac_fidelity_md(spec_id, visible)


def get_triage_report_json(spec_id: str, visible: set[str] | None = None) -> Response:
    """Stream the Triager's triage_report.json verbatim."""
    return _serve_artefact_file(
        spec_id,
        "findings/triage_report.json",
        "application/json",
        visible,
    )


@router.get("/{spec_id}/triage-report.json")
@guarded_by(_authorize_spec_request)
async def _get_triage_report_json_route(
    spec_id: str, request: Request, project_id: str | None = None
) -> Response:
    visible = await _authorize_spec_request(request, spec_id, "viewer", project_id)
    return get_triage_report_json(spec_id, visible)


def get_triage_report_md(spec_id: str, visible: set[str] | None = None) -> Response:
    """Stream the Triager's triage_report.md verbatim."""
    return _serve_artefact_file(
        spec_id,
        "findings/triage_report.md",
        "text/markdown",
        visible,
    )


@router.get("/{spec_id}/triage-report.md")
@guarded_by(_authorize_spec_request)
async def _get_triage_report_md_route(
    spec_id: str, request: Request, project_id: str | None = None
) -> Response:
    visible = await _authorize_spec_request(request, spec_id, "viewer", project_id)
    return get_triage_report_md(spec_id, visible)


@router.get("/{spec_id}/previous-run/verdicts.json")
@guarded_by(_authorize_spec_request)
async def _get_previous_verdicts_route(
    spec_id: str, request: Request, project_id: str | None = None
) -> Response:
    """The verdicts of the last run before a rerun that had any (#1852)."""
    visible = await _authorize_spec_request(request, spec_id, "viewer", project_id)
    return _serve_artefact_file(
        spec_id, "findings/previous_run/verdicts.json", "application/json", visible
    )


@router.get("/{spec_id}/previous-run/triage-report.md")
@guarded_by(_authorize_spec_request)
async def _get_previous_triage_report_route(
    spec_id: str, request: Request, project_id: str | None = None
) -> Response:
    """The triage report that belongs to the previous-run verdicts (#1852)."""
    visible = await _authorize_spec_request(request, spec_id, "viewer", project_id)
    return _serve_artefact_file(
        spec_id, "findings/previous_run/triage_report.md", "text/markdown", visible
    )


def get_test_plan(spec_id: str, visible: set[str] | None = None) -> Response:
    """Stream the Planner's test_plan.json verbatim."""
    return _serve_artefact_file(
        spec_id,
        "test_plan.json",
        "application/json",
        visible,
    )


@router.get("/{spec_id}/test-plan.json")
@guarded_by(_authorize_spec_request)
async def _get_test_plan_route(
    spec_id: str, request: Request, project_id: str | None = None
) -> Response:
    visible = await _authorize_spec_request(request, spec_id, "viewer", project_id)
    return get_test_plan(spec_id, visible)


def get_pr_comment_body(spec_id: str, visible: set[str] | None = None) -> Response:
    """Stream findings/pr_comment_body.md — present when the Triager
    skipped a real gh pr comment (no PR number in source.json)."""
    return _serve_artefact_file(
        spec_id,
        "findings/pr_comment_body.md",
        "text/markdown",
        visible,
    )


@router.get("/{spec_id}/pr-comment-body.md")
@guarded_by(_authorize_spec_request)
async def _get_pr_comment_body_route(
    spec_id: str, request: Request, project_id: str | None = None
) -> Response:
    visible = await _authorize_spec_request(request, spec_id, "viewer", project_id)
    return get_pr_comment_body(spec_id, visible)


# ─── Logs endpoint — testable core + WS transport ──────────────────────


# Cap how many lines per log file we send per payload. Keeps the WS
# message size predictable; the frontend can request more via a query
# param in future commits.
DEFAULT_LOG_TAIL_LINES = 200

# Cap how many bytes per file we ever read for tailing — prevents a
# 100MB log file from blowing the memory budget. We seek to the end
# and read at most this many bytes.
_TAIL_READ_CAP_BYTES = 1_000_000


def _resolve_log_files(spec_dir: Path) -> dict[str, Path]:
    """Discover log files under ``spec_dir/logs/``.

    Returns a mapping ``{stem: path}`` where stem is the filename
    without ``.log`` extension (e.g., ``planner``, ``gen_functional``).
    Empty dict if logs/ doesn't exist.
    """
    logs_dir = spec_dir / "logs"
    if not logs_dir.exists() or not logs_dir.is_dir():
        return {}
    out: dict[str, Path] = {}
    for path in sorted(logs_dir.glob("*.log")):
        if path.is_file():
            out[path.stem] = path
    return out


def _tail_lines(path: Path, n: int) -> list[str]:
    """Return the last ``n`` lines of ``path``.

    Caps the read at ``_TAIL_READ_CAP_BYTES`` from EOF — guards against
    huge log files. Lines are stripped of the trailing newline. Returns
    an empty list if the file can't be read.
    """
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > _TAIL_READ_CAP_BYTES:
                fh.seek(size - _TAIL_READ_CAP_BYTES)
                # Discard the (likely partial) leading line
                fh.readline()
            tail_bytes = fh.read()
    except OSError:
        return []
    text = tail_bytes.decode("utf-8", errors="replace")
    # Use splitlines so we don't emit a trailing empty string from a
    # final newline.
    lines = text.splitlines()
    return lines[-n:] if n > 0 else []


def tail_log_payload(
    spec_id: str,
    lines_per_file: int = DEFAULT_LOG_TAIL_LINES,
    visible: set[str] | None = None,
) -> dict:
    """Build the JSON payload the WS endpoint sends.

    Returns:
        {
          "spec_id": "<id>",
          "captured_at": "<iso>",
          "files": {
            "planner": ["line1", "line2", ...],
            "gen_functional": [...],
            ...
          }
        }

    Raises:
        HTTPException 400 — malformed spec_id
        HTTPException 404 — spec dir doesn't exist
    """
    _validate_spec_id(spec_id)
    root = _resolve_workspace_root()
    spec_dir = _find_spec_dir(root, spec_id, visible)
    if spec_dir is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"task not found: {spec_id}",
        )

    files = _resolve_log_files(spec_dir)
    payload_files = {
        name: _tail_lines(path, lines_per_file) for name, path in files.items()
    }
    return {
        "spec_id": spec_id,
        "captured_at": datetime.utcnow().isoformat(timespec="seconds") + "+00:00",
        "files": payload_files,
    }


@router.websocket("/{spec_id}/logs/stream")
@guarded_by(require_project_role)
async def websocket_logs(
    websocket: WebSocket, spec_id: str, project_id: str | None = None
) -> None:
    """WebSocket log tail. Sends one ``tail_log_payload`` snapshot on
    connect; the frontend polls via reconnect for refreshes (live tail
    is a Task 11 follow-up).

    Disconnects cleanly on close. Path-traversal / missing-spec are
    reported by closing with code 4400 / 4404 so the frontend can
    distinguish them.
    """
    await websocket.accept()
    try:
        principal = await authenticate_websocket(websocket)
    except WebSocketAuthError:
        return
    try:
        try:
            _validate_spec_id(spec_id)
            visible = await visible_project_ids(principal, None, "viewer")
            pid_ref = (
                resolve_project_id(project_id, _load_projects()) if project_id else None
            )
            if project_id and pid_ref not in visible:
                raise HTTPException(404, "Project not found")
            pid, _ = resolve_task_project(
                f"{pid_ref}:{spec_id}" if pid_ref else spec_id, visible
            )
            await require_project_role(principal, pid, "viewer")
            visible = {pid}
            payload = tail_log_payload(spec_id, visible=visible)
        except HTTPException as exc:
            # 400 → 4400, 403 → 4003, 404 → 4404.
            code = {400: 4400, 403: 4003}.get(exc.status_code, 4404)
            await websocket.close(code=code, reason=exc.detail)
            return
        await websocket.send_text(_json_mod.dumps(payload))
        # Stay open until the client disconnects. The MVP doesn't
        # push updates — Task 11's e2e smoke will revisit live tail.
        try:
            while True:
                # recv_text raises WebSocketDisconnect on close.
                await websocket.receive_text()
        except WebSocketDisconnect:
            return
    except Exception:  # noqa: BLE001 — protect the ws loop from leaks
        try:
            await websocket.close(code=1011)  # internal error
        except Exception:  # noqa: BLE001
            pass


# ─── Catalog endpoint (Task 14 / #30) ──────────────────────────────────────


def get_catalog(spec_id: str, visible: set[str] | None = None) -> Response:
    """Serve the spec's ``context/tests_catalog.json`` snapshot.

    The snapshot is written by the AIFactory snapshotter (Task 4) when the
    handover happens.  It captures the state of the AIFactory repo's
    ``tests-catalog.json`` at the moment the spec was handed to TFactory.

    Returns the catalog JSON verbatim.

    Returns 400 on malformed spec_id, 404 if the spec is not found or the
    catalog has not been snapshotted for this spec yet.

    URL: ``GET /api/tfactory/tasks/{spec_id}/catalog``
    """
    _validate_spec_id(spec_id)
    root = _resolve_workspace_root()
    spec_dir = _find_spec_dir(root, spec_id, visible)
    if spec_dir is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"task not found: {spec_id}",
        )

    catalog_path = spec_dir / "context" / "tests_catalog.json"
    if not catalog_path.exists():
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail="catalog not snapshotted for this spec",
        )

    try:
        content = catalog_path.read_bytes()
    except OSError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=client_error(logger, "could not read catalog", exc),
        ) from exc

    return Response(content=content, media_type="application/json")


@router.get("/{spec_id}/catalog")
@guarded_by(_authorize_spec_request)
async def _get_catalog_route(
    spec_id: str, request: Request, project_id: str | None = None
) -> Response:
    visible = await _authorize_spec_request(request, spec_id, "viewer", project_id)
    return get_catalog(spec_id, visible)


# ─── Evidence artifact endpoint (Task 16 / #32) ────────────────────────────


def _validate_test_id(test_id: str) -> str:
    """Reject path-traversal attempts in the test_id path parameter."""
    return safe_slug(test_id, f"invalid test_id: {test_id!r}")


def _validate_artifact(artifact: str) -> None:
    """Validate the artifact path segment.

    Rejects:
    * Empty strings
    * Absolute paths (starting with /)
    * Path traversal (contains ``..``)
    * Null bytes or characters outside ``[A-Za-z0-9._/-]``
    """
    if not artifact:
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail="artifact must not be empty",
        )
    if ".." in artifact.split("/"):
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail=f"path traversal rejected: {artifact!r}",
        )
    if artifact.startswith("/"):
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail=f"artifact must be a relative path, got: {artifact!r}",
        )
    if not _ARTIFACT_RE.match(artifact):
        raise HTTPException(
            status_code=http_status.HTTP_400_BAD_REQUEST,
            detail=f"invalid artifact path: {artifact!r}",
        )


def _evidence_content_type(artifact: str) -> str:
    """Return the MIME content-type for *artifact* based on its extension."""
    suffix = Path(artifact).suffix.lower()
    return _EVIDENCE_CONTENT_TYPES.get(suffix, "application/octet-stream")


def get_evidence_artifact(
    spec_id: str,
    test_id: str,
    artifact: str,
    visible: set[str] | None = None,
) -> Response:
    """Serve a raw evidence artifact byte-for-byte.

    URL: ``GET /api/tfactory/tasks/{spec_id}/evidence/{test_id}/{artifact}``

    The ``artifact`` segment is treated as a relative sub-path under
    ``<spec_dir>/findings/evidence/<test_id>/`` (e.g.
    ``screenshots/0001.png``, ``video.webm``, ``trace.zip``,
    ``network.har``).

    Content-type is inferred from the file extension:

    =========  =====================
    Extension  Content-Type
    =========  =====================
    .png       image/png
    .jpg/.jpeg image/jpeg
    .webm      video/webm
    .mp4       video/mp4
    .zip       application/zip
    .har       application/json
    .jsonl     application/json
    other      application/octet-stream
    =========  =====================

    Returns:

    * **200** — raw bytes with the appropriate Content-Type
    * **400** — ``spec_id``, ``test_id``, or ``artifact`` fails validation
      (path traversal / illegal characters)
    * **404** — spec not found, test evidence directory not found, or
      the specific artifact file is absent
    * **405** — method not allowed (only GET is permitted)
    """
    _validate_spec_id(spec_id)
    _validate_test_id(test_id)
    _validate_artifact(artifact)

    root = _resolve_workspace_root()
    spec_dir = _find_spec_dir(root, spec_id, visible)
    if spec_dir is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"task not found: {spec_id}",
        )

    evidence_base = spec_dir / "findings" / "evidence" / test_id
    if not evidence_base.exists():
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"evidence not found for test_id: {test_id}",
        )

    artifact_path = evidence_base / artifact

    # Resolve symlinks and verify the resolved path stays under evidence_base
    try:
        resolved = artifact_path.resolve()
        evidence_base_resolved = evidence_base.resolve()
        if (
            not str(resolved).startswith(str(evidence_base_resolved) + "/")
            and resolved != evidence_base_resolved
        ):
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail=f"path traversal rejected: {artifact!r}",
            )
    except (OSError, ValueError):
        pass  # File doesn't exist yet; the 404 below will handle it

    if not artifact_path.exists():
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"artifact not found: {artifact}",
        )

    if not artifact_path.is_file():
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"artifact is not a file: {artifact}",
        )

    try:
        content = artifact_path.read_bytes()
    except OSError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=client_error(logger, "could not read artifact", exc),
        ) from exc

    return Response(content=content, media_type=_evidence_content_type(artifact))


@router.get("/{spec_id}/evidence/{test_id}/{artifact:path}")
@guarded_by(_authorize_spec_request)
async def _get_evidence_artifact_route(
    spec_id: str,
    test_id: str,
    artifact: str,
    request: Request,
    project_id: str | None = None,
) -> Response:
    _validate_spec_id(spec_id)
    _validate_test_id(test_id)
    _validate_artifact(artifact)
    visible = await _authorize_spec_request(request, spec_id, "viewer", project_id)
    return get_evidence_artifact(spec_id, test_id, artifact, visible)


# ── Browser-lane media (screenshots / recordings) ──────────────────────────
#
# The Nix browser job (RFC-0005 Tier A) writes its PNG screenshots to
# <spec_dir>/findings/screenshots/ and its Playwright videos to
# <spec_dir>/findings/videos/ — NOT under findings/evidence/<test_id>/, so the
# per-test evidence endpoint above can't reach them. These serve them byte-for-
# byte so the cockpit (and CFactory) can actually render the visual proof the
# AC-fidelity ledger references.


def _serve_findings_media(
    spec_id: str,
    subdir: str,
    artifact: str,
    visible: set[str] | None = None,
) -> Response:
    """Serve a file under ``<spec_dir>/findings/<subdir>/`` byte-for-byte.

    ``subdir`` is a fixed caller-supplied constant (``screenshots`` / ``videos``),
    never user input. ``artifact`` is validated + traversal-guarded like the
    per-test evidence endpoint.
    """
    _validate_spec_id(spec_id)
    _validate_artifact(artifact)

    root = _resolve_workspace_root()
    spec_dir = _find_spec_dir(root, spec_id, visible)
    if spec_dir is None:
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"task not found: {spec_id}",
        )

    base = spec_dir / "findings" / subdir
    artifact_path = base / artifact
    try:
        resolved = artifact_path.resolve()
        base_resolved = base.resolve()
        if (
            not str(resolved).startswith(str(base_resolved) + "/")
            and resolved != base_resolved
        ):
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST,
                detail=f"path traversal rejected: {artifact!r}",
            )
    except (OSError, ValueError):
        pass  # the 404 below handles a non-existent path

    if not artifact_path.is_file():
        raise HTTPException(
            status_code=http_status.HTTP_404_NOT_FOUND,
            detail=f"artifact not found: findings/{subdir}/{artifact}",
        )
    try:
        content = artifact_path.read_bytes()
    except OSError as exc:
        raise HTTPException(
            status_code=http_status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=client_error(logger, "could not read artifact", exc),
        ) from exc
    return Response(content=content, media_type=_evidence_content_type(artifact))


def get_screenshot(
    spec_id: str, artifact: str, visible: set[str] | None = None
) -> Response:
    """Serve a browser-lane screenshot: ``findings/screenshots/<artifact>`` (PNG)."""
    return _serve_findings_media(spec_id, "screenshots", artifact, visible)


@router.get("/{spec_id}/screenshots/{artifact:path}")
@guarded_by(_authorize_spec_request)
async def _get_screenshot_route(
    spec_id: str,
    artifact: str,
    request: Request,
    project_id: str | None = None,
) -> Response:
    _validate_spec_id(spec_id)
    _validate_artifact(artifact)
    visible = await _authorize_spec_request(request, spec_id, "viewer", project_id)
    return get_screenshot(spec_id, artifact, visible)


def get_video(spec_id: str, artifact: str, visible: set[str] | None = None) -> Response:
    """Serve a browser-lane recording: ``findings/videos/<artifact>`` (webm/mp4)."""
    return _serve_findings_media(spec_id, "videos", artifact, visible)


@router.get("/{spec_id}/videos/{artifact:path}")
@guarded_by(_authorize_spec_request)
async def _get_video_route(
    spec_id: str,
    artifact: str,
    request: Request,
    project_id: str | None = None,
) -> Response:
    _validate_spec_id(spec_id)
    _validate_artifact(artifact)
    visible = await _authorize_spec_request(request, spec_id, "viewer", project_id)
    return get_video(spec_id, artifact, visible)


# ── Merge / dismiss (the human review gate) ─────────────────────────
#
# The Triager already commits accepted tests to the feature branch
# (dry-run by default per the "no automatic pushes" policy). These
# endpoints let the operator drive that same git_writer from the
# portal's verdict-review surface: a dry-run preview by default, and an
# explicit real commit when they opt in.


class MergeRequest(BaseModel):
    """Body for POST /{spec_id}/merge."""

    dry_run: bool = True
    target_branch: str | None = None
    repo_dir: str | None = None
    include_flagged: bool = False


@contextmanager
def _merge_checkout(spec_dir: Path, branch: str, *, push: bool) -> Iterator[Path]:
    """A throwaway worktree of the task's registered project, removed afterwards.

    The server picks the folder, never the client, and no existing checkout is
    switched or written (#1913).
    """
    from core.child_env import git_env  # noqa: PLC0415 - backend path

    from .projects import load_projects  # noqa: PLC0415

    project = load_projects().get(spec_dir.parent.parent.name) or {}
    git = shutil.which("git")
    if not (git and project.get("path")):
        raise HTTPException(409, "the task's project is not registered here")
    base = [git, "-C", str(project["path"]), "-c", "core.hooksPath=/dev/null"]

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 - fixed git argv, branch is validated
            [*base, *args],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            env=git_env(),
        )

    local = f"refs/heads/{branch}"
    if not push and run("show-ref", "--verify", "--quiet", local).returncode == 1:
        raise HTTPException(400, f"no local branch {branch!r} in the task's project")
    # A killed merge leaves its worktree entry, which keeps the branch held. Drop
    # only our own: `worktree prune` would also drop ones mounted elsewhere.
    for line in run("worktree", "list", "--porcelain").stdout.splitlines():
        old = line.removeprefix("worktree ")
        if old != line and "/tfactory-merge-" in old and not Path(old).exists():
            run("worktree", "remove", "--force", old)
    with tempfile.TemporaryDirectory(prefix="tfactory-merge-") as tmp:
        tree = Path(tmp) / "tree"
        added = run("worktree", "add", "--no-checkout", "--detach", str(tree))
        if added.returncode != 0:
            raise HTTPException(
                409, f"cannot open the project: {added.stderr.strip()[:200]}"
            )
        try:
            yield tree
        finally:
            run("worktree", "remove", "--force", str(tree))


def merge_accepted_tests(  # noqa: PLR0912, PLR0915 - guards before the writes
    spec_id: str, body: MergeRequest, visible: set[str] | None = None
) -> dict[str, Any]:
    """Commit the accepted (and optionally flagged) tests to the feature
    branch via the Triager's git_writer, and push it when the task records an
    origin. Dry-run by default — returns the exact git argv + the files that
    would be committed, nothing written."""
    _validate_spec_id(spec_id)
    if body.repo_dir is not None:
        raise HTTPException(
            status_code=400,
            detail="repo_dir is not accepted: the server takes the folder from the task",
        )
    spec_dir = _find_spec_dir(_resolve_workspace_root(), spec_id, visible)
    if spec_dir is None:
        raise HTTPException(status_code=404, detail=f"spec not found: {spec_id}")

    from agents import source_identity  # noqa: PLC0415 - backend path

    from .projects import load_projects  # noqa: PLC0415

    try:
        source_identity.check(spec_dir)
    except source_identity.IdentityMismatchError as exc:
        raise HTTPException(status_code=409, detail=exc.detail) from exc

    verdicts_doc = _read_json(spec_dir / "findings" / "verdicts.json")
    if not verdicts_doc:
        raise HTTPException(
            status_code=404, detail="no verdicts.json — task hasn't been evaluated"
        )
    wanted = {"accept"} | ({"flag"} if body.include_flagged else set())
    selected = [
        v for v in verdicts_doc.get("verdicts", []) if v.get("verdict") in wanted
    ]
    if not selected:
        raise HTTPException(status_code=400, detail="no accepted tests to merge")

    source = source_identity.load(spec_dir)
    # Spec ingest records `source_branch`, the branch handoff `branch` (#964).
    recorded = source.get("branch") or source.get("source_branch") or ""
    push = bool(source.get("origin"))
    if push and not recorded:
        raise HTTPException(
            status_code=400,
            detail="this task records no branch, so it cannot be merged from here",
        )
    branch = (body.target_branch or recorded).strip()
    if not branch:
        raise HTTPException(
            status_code=400,
            detail="no target branch (set target_branch or context/source.json)",
        )
    if push and branch != recorded:
        raise HTTPException(
            status_code=400,
            detail="the merge pushes to origin, so it only takes the task's "
            f"recorded branch ({recorded})",
        )
    git = shutil.which("git")
    if (
        not git
        or branch.startswith("-")
        or subprocess.run(  # noqa: S603 - fixed git argv
            [git, "check-ref-format", f"refs/heads/{branch}"], check=False
        ).returncode
    ):
        raise HTTPException(status_code=400, detail=f"invalid branch: {branch!r}")

    files: list[tuple[str, str]] = []
    spec_root = spec_dir.resolve()
    for v in selected:
        tf = v.get("test_file")
        if not tf:
            continue
        p = Path(tf)
        if not p.is_absolute():
            p = spec_dir / tf
        # verdicts.json is workspace-written: only the task's own tests/ is
        # committed, else it could push any path of the branch.
        if not (
            p.is_file() and (real := p.resolve()).is_relative_to(spec_root / "tests")
        ):
            continue
        try:
            content = p.read_text(encoding="utf-8")
        except OSError:
            continue
        # e.g. tests/unit/test_x.py
        files.append((str(real.relative_to(spec_root)), content))

    if not files:
        raise HTTPException(
            status_code=400, detail="no readable test files for the selected verdicts"
        )

    from tools.git_writer import GitWriteRequest, write_tests_to_branch

    n_accept = sum(1 for v in selected if v.get("verdict") == "accept")
    n_flag = len(selected) - n_accept
    message = (
        f"tfactory: add {n_accept} accepted"
        + (f" + {n_flag} flagged" if n_flag else "")
        + " test(s)"
    )
    checkout = (
        nullcontext(spec_dir)  # dry run: argv only, nothing is read or written
        if body.dry_run
        else _merge_checkout(spec_dir, branch, push=push)
    )
    with checkout as repo_dir:
        request = GitWriteRequest(
            repo_dir=repo_dir,
            branch=branch,
            files=tuple(files),
            commit_msg=message,
            expected_origin=source.get("origin"),
        )
        try:
            result = write_tests_to_branch(request, dry_run=body.dry_run, push=push)
        except source_identity.IdentityMismatchError as exc:
            raise HTTPException(status_code=409, detail=exc.detail) from exc
        tree = str(repo_dir.resolve())
    error = result.error
    if not body.dry_run and tree in error:
        # A git-metadata recovery command must not name the removed worktree.
        project = load_projects()[spec_dir.parent.parent.name]
        error = error.replace(tree, str(project["path"]))
    return {
        "ok": result.ok,
        "dry_run": result.dry_run,
        "branch": branch,
        "files": [f[0] for f in files],
        "committed_paths": list(result.committed_paths),
        "commit_sha": result.commit_sha,
        "argv": [list(a) for a in result.argv_log],
        "error": error,
        "pushed": push and result.ok and not (body.dry_run or result.unchanged),
        "unchanged": result.unchanged,
    }


@router.post("/{spec_id}/merge")
@guarded_by(_authorize_spec_request)
async def _merge_accepted_tests_route(
    spec_id: str,
    body: MergeRequest,
    request: Request,
    project_id: str | None = None,
) -> dict[str, Any]:
    visible = await _authorize_spec_request(request, spec_id, "admin", project_id)
    import asyncio  # noqa: PLC0415

    return await asyncio.to_thread(merge_accepted_tests, spec_id, body, visible)


def dismiss_run(spec_id: str, visible: set[str] | None = None) -> dict[str, Any]:
    """Mark a run dismissed (operator chose not to merge). Records a
    ``dismissed`` flag on status.json — non-destructive."""
    _validate_spec_id(spec_id)
    spec_dir = _find_spec_dir(_resolve_workspace_root(), spec_id, visible)
    if spec_dir is None:
        raise HTTPException(status_code=404, detail=f"spec not found: {spec_id}")
    from agents import task_lock  # noqa: PLC0415 - backend path
    from core.file_utils import write_json_atomic  # noqa: PLC0415 - backend path

    try:
        with task_lock.writer_lock(spec_dir):
            status_path = spec_dir / "status.json"
            if not status_path.is_file():  # deleted while we waited for the lock
                raise HTTPException(404, f"spec not found: {spec_id}")
            doc = _read_json(status_path) or {}
            doc["dismissed"] = True
            doc["dismissed_at"] = datetime.utcnow().isoformat() + "Z"
            try:
                write_json_atomic(status_path, doc)
            except OSError as exc:
                raise HTTPException(
                    status_code=500,
                    detail=client_error(logger, "could not write status.json", exc),
                ) from exc
    except task_lock.TaskBusyError as exc:
        raise HTTPException(409, exc.detail) from exc
    return {"ok": True, "dismissed": True, "dismissed_at": doc["dismissed_at"]}


@router.post("/{spec_id}/dismiss")
@guarded_by(_authorize_spec_request)
async def _dismiss_run_route(
    spec_id: str, request: Request, project_id: str | None = None
) -> dict[str, Any]:
    visible = await _authorize_spec_request(request, spec_id, "member", project_id)
    return dismiss_run(spec_id, visible)


@router.post("/{spec_id}/rerun")
@guarded_by(_authorize_spec_request)
async def _rerun_route(
    spec_id: str, request: Request, project_id: str | None = None
) -> dict[str, Any]:
    visible = await _authorize_spec_request(request, spec_id, "member", project_id)
    spec_dir = _spec_dir_or_404(spec_id, visible)
    return await rerun_spec(spec_dir)


async def rerun_spec(spec_dir: Path) -> dict[str, Any]:
    """Re-run an ingested task; the caller has authorized ``spec_dir`` (#1870)."""
    spec_id = spec_dir.name
    from agents import task_lock  # noqa: PLC0415
    from agents.handback.rerun import (  # noqa: PLC0415
        RerunRefusedError,
        planner_running,
        refuse_while_verify_job_runs,
        rerun_pipeline,
    )

    # Lock the check and the status reset as one operation across workers.
    try:
        with task_lock.writer_lock(spec_dir):
            # deleted while we waited for the lock
            if not spec_dir.is_dir():  # noqa: ASYNC240
                raise HTTPException(404, f"spec not found: {spec_id}")
            # Before the flock: this waits on the cluster.
            try:
                await refuse_while_verify_job_runs(spec_dir)
            except RerunRefusedError as exc:
                raise HTTPException(409, exc.reason) from exc
            with (spec_dir / "status.json.lock").open("a+b") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                current = _read_json(spec_dir / "status.json") or {}
                run_status = current.get("status")
                active = {
                    "pending",
                    "planning",
                    "planned",
                    "generating",
                    "generated",
                    "executing",
                    "evaluating",
                    "evaluated",
                    "triaging",
                    "running",
                    "in_progress",
                }
                terminal = isinstance(run_status, str) and (
                    run_status.endswith("_failed")
                    or run_status
                    in {
                        "failed",
                        "stuck",
                        "stalled",
                        "replan_needed",
                        "completed",
                        "done",
                        "dismissed",
                    }
                )
                busy = (
                    isinstance(run_status, str) and run_status in active
                ) or planner_running(spec_dir)
                dismissed = current.get("dismissed")
                # Finished, but a result is only replaced once dismissed (#1706).
                if (
                    not busy
                    and not dismissed
                    and run_status in ("triaged", "triaged_empty")
                ):
                    raise HTTPException(
                        409,
                        "The result is finished and not dismissed: dismiss it in "
                        "the portal, then rerun the task",
                    )
                if busy or not (
                    terminal or (dismissed and isinstance(run_status, str))
                ):
                    raise HTTPException(409, "Task is already active")
                try:
                    return rerun_pipeline(
                        spec_dir.parent.parent.name,
                        spec_id,
                        root=_resolve_workspace_root(),
                        locked=True,
                    )
                except RerunRefusedError as exc:
                    raise HTTPException(409, exc.reason) from exc
    except task_lock.TaskBusyError as exc:
        raise HTTPException(409, exc.detail) from exc


# ─── Visual regression baselines (#109) ───────────────────────────────────
#
# Surface the stored visual baselines (agents.evidence.visual_baseline) so the
# portal Evidence tab can list them, view a baseline image, and accept/update a
# captured screenshot as the new baseline. Backed by the per-task workspace
# (findings/visual-baselines/<target>/<snapshot>.png).
import sys as _sys

from fastapi.responses import FileResponse as _FileResponse

_BACKEND_DIR = Path(__file__).resolve().parents[3] / "backend"
if str(_BACKEND_DIR) not in _sys.path:
    _sys.path.insert(0, str(_BACKEND_DIR))


def _spec_dir_or_404(spec_id: str, visible: set[str] | None = None) -> Path:
    _validate_spec_id(spec_id)
    spec_dir = _find_spec_dir(_resolve_workspace_root(), spec_id, visible)
    if spec_dir is None:
        raise HTTPException(status_code=404, detail=f"task not found: {spec_id}")
    return spec_dir


def list_visual_baselines(
    spec_id: str, target: str, visible: set[str] | None = None
) -> dict:
    """List the stored visual baselines for a target (snapshot name + size)."""
    from agents.evidence import visual_baseline as vb

    spec_dir = _spec_dir_or_404(spec_id, visible)
    try:
        entries = vb.list_baselines(spec_dir, target)
    except vb.VisualBaselineError as exc:
        # VisualBaselineError's message is developer-written validation text
        # about the caller's own target/snapshot name (verified: all 3 raise
        # sites in visual_baseline.py, none interpolate an inner exception).
        # It stays a plain ValueError in apps/backend (no HTTP awareness by
        # design), so it is marked safe here at the route boundary instead of
        # via str(exc) -- client_error() reads InputRejectedError.client_message
        # by attribute, not the exception's rendered text.
        raise HTTPException(
            status_code=400,
            detail=client_error(
                logger,
                "invalid visual baseline request",
                InputRejectedError(exc.args[0]),
            ),
        ) from exc
    return {
        "target": target,
        "baselines": [
            {"snapshot": e.snapshot, "sizeBytes": e.size_bytes} for e in entries
        ],
    }


@router.get("/{spec_id}/visual-baselines")
@guarded_by(_authorize_spec_request)
async def _list_visual_baselines_route(
    spec_id: str,
    target: str,
    request: Request,
    project_id: str | None = None,
) -> dict[str, Any]:
    visible = await _authorize_spec_request(request, spec_id, "viewer", project_id)
    return list_visual_baselines(spec_id, target, visible)


def get_visual_baseline(
    spec_id: str, target: str, snapshot: str, visible: set[str] | None = None
):
    """Serve one baseline image (PNG)."""
    from agents.evidence import visual_baseline as vb

    spec_dir = _spec_dir_or_404(spec_id, visible)
    try:
        path = vb.baseline_path(spec_dir, target, snapshot)
    except vb.VisualBaselineError as exc:
        # VisualBaselineError's message is developer-written validation text
        # about the caller's own target/snapshot name (verified: all 3 raise
        # sites in visual_baseline.py, none interpolate an inner exception).
        # It stays a plain ValueError in apps/backend (no HTTP awareness by
        # design), so it is marked safe here at the route boundary instead of
        # via str(exc) -- client_error() reads InputRejectedError.client_message
        # by attribute, not the exception's rendered text.
        raise HTTPException(
            status_code=400,
            detail=client_error(
                logger,
                "invalid visual baseline request",
                InputRejectedError(exc.args[0]),
            ),
        ) from exc
    if not path.is_file():
        raise HTTPException(status_code=404, detail="baseline not found")
    return _FileResponse(path, media_type="image/png", filename=snapshot)


@router.get("/{spec_id}/visual-baselines/{target}/{snapshot}")
@guarded_by(_authorize_spec_request)
async def _get_visual_baseline_route(
    spec_id: str,
    target: str,
    snapshot: str,
    request: Request,
    project_id: str | None = None,
):
    visible = await _authorize_spec_request(request, spec_id, "viewer", project_id)
    return get_visual_baseline(spec_id, target, snapshot, visible)


class _AcceptBaselineBody(BaseModel):
    # path (relative to the task workspace) of the captured screenshot to promote
    source: str


def accept_visual_baseline(
    spec_id: str,
    target: str,
    snapshot: str,
    body: _AcceptBaselineBody,
    visible: set[str] | None = None,
) -> dict:
    """Promote a captured screenshot to the stored baseline (accept/update flow)."""
    from agents.evidence import visual_baseline as vb

    spec_dir = _spec_dir_or_404(spec_id, visible)
    # The source must stay inside the task workspace (no traversal escape).
    src = (spec_dir / body.source).resolve()
    root = spec_dir.resolve()
    if root not in src.parents or not src.is_file():
        raise HTTPException(status_code=400, detail="invalid source image")
    try:
        dest = vb.accept_baseline(spec_dir, target, snapshot, src)
    except vb.VisualBaselineError as exc:
        # VisualBaselineError's message is developer-written validation text
        # about the caller's own target/snapshot name (verified: all 3 raise
        # sites in visual_baseline.py, none interpolate an inner exception).
        # It stays a plain ValueError in apps/backend (no HTTP awareness by
        # design), so it is marked safe here at the route boundary instead of
        # via str(exc) -- client_error() reads InputRejectedError.client_message
        # by attribute, not the exception's rendered text.
        raise HTTPException(
            status_code=400,
            detail=client_error(
                logger,
                "invalid visual baseline request",
                InputRejectedError(exc.args[0]),
            ),
        ) from exc
    return {
        "accepted": True,
        "target": target,
        "snapshot": snapshot,
        "path": str(dest.relative_to(spec_dir)),
    }


@router.post("/{spec_id}/visual-baselines/{target}/{snapshot}/accept")
@guarded_by(_authorize_spec_request)
async def _accept_visual_baseline_route(  # noqa: PLR0913 - FastAPI route parameters
    spec_id: str,
    target: str,
    snapshot: str,
    body: _AcceptBaselineBody,
    request: Request,
    project_id: str | None = None,
) -> dict[str, Any]:
    visible = await _authorize_spec_request(request, spec_id, "member", project_id)
    return accept_visual_baseline(spec_id, target, snapshot, body, visible)
