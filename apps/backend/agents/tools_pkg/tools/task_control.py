"""Task-control MCP tools — TFactory MVP, Task 2 (#3).

Seven tools that let a Claude Code session in an AIFactory project
hand a finished spec off to TFactory and observe progress:

  Write tools
  - task_create_and_run  — create a TFactory workspace for an AIFactory
                           spec + (eventually) kick off the pipeline
  - project_create       — register an AIFactory project for handover
  - task_rerun           — re-execute one lane against an existing task

  Read tools
  - task_status   — execution state for a task (phase + lane progress)
  - task_list     — list TFactory tasks, filterable by project / status
  - project_list  — list registered projects
  - report_get    — fetch a task's report (markdown or JSON)

Storage at MVP: filesystem-only, under ``$TFACTORY_WORKSPACE_ROOT``
(default ``~/.tfactory``). Layout:

    ~/.tfactory/
      projects.json
      workspaces/{project_id}/specs/{spec_id}/
        task.md                  # handover payload, agent-readable
        status.json              # task lifecycle state
        findings/triage_report.{md,json}  # populated by the Triager (Task 8)
        context/, tests/, findings/, logs/, memory/  # Task 3+

The REST-backed inherited tool surface (task_start / task_stop / etc.)
has been removed — those were for AIFactory's coder pipeline. The
TFactory FastAPI portal (Task 9) will add HTTP endpoints that mirror
these MCP tools so the React frontend can read the same state.

Registered ONLY from the standalone MCP server
(``apps/backend/mcp_server/tfactory_server.py``), NOT from
``registry.create_all_tools`` — the in-process Claude Agent SDK
shouldn't be able to drive itself recursively.
"""

from __future__ import annotations

import contextlib
import fcntl
import functools
import importlib
import json
import logging
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unicodedata
from collections.abc import Awaitable, Callable, Iterator
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import quote

from agents import source_identity, task_lock
from agents.contract_signature import (
    apply_overlay,
    check_repo_binding,
    verify_contract_signature,
)
from agents.task_contract import validate_task_contract
from agents.workspace_status import now_iso as _now_iso
from core.file_utils import atomic_write, write_json_atomic
from repo_ref import project_of, provider_of
from tools.git_retry import retry_network

try:
    from claude_agent_sdk import tool

    SDK_TOOLS_AVAILABLE = True
except ImportError:
    SDK_TOOLS_AVAILABLE = False
    tool = None  # type: ignore[assignment]

# Snapshotter is independent of the SDK — import unconditionally so tests
# (which skip when the SDK isn't installed) can still verify wiring.
try:
    from workspaces import SnapshotError, snapshot_aifactory_spec
except ImportError:  # apps/backend not on sys.path (e.g. running from repo root)
    try:
        from apps.backend.workspaces import SnapshotError, snapshot_aifactory_spec
    except ImportError:
        SnapshotError = Exception  # type: ignore[assignment,misc]
        snapshot_aifactory_spec = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Storage layout helpers
# ---------------------------------------------------------------------------

_DEFAULT_ROOT = Path.home() / ".tfactory"
# v0.2 modality spine — Decision 2 in the v0.2 design spec.
# 'functional' is accepted as a deprecated v0.1 alias for 'unit'.
_MVP_LANES = ("unit", "browser", "api", "integration", "mutation")
_V01_LANE_ALIASES = {"functional": "unit"}  # for plan-load compatibility


def _workspace_root() -> Path:
    """Resolve the TFactory workspace root. Env override > default."""
    root = os.environ.get("TFACTORY_WORKSPACE_ROOT")
    return Path(root).expanduser() if root else _DEFAULT_ROOT


# ``_now_iso`` is the shared timestamp helper (agents.workspace_status, #451),
# imported under its existing module-local name so call sites stay unchanged.


def write_visual_inspection_meta(
    spec_dir: Path, visual_inspection: dict | None
) -> bool:
    """Write ``context/visual_inspection.json`` when a handover opts in (#170 / P5).

    ``visual_inspection`` is the optional ``task_create_and_run`` arg
    ``{enabled, target, flow}``. Returns True (and writes the file) only when
    ``enabled`` is truthy — so a normal task leaves no metadata + the default
    path is untouched. The run path (P4) reads this to drive the browser lane.
    """
    vi = visual_inspection or {}
    if not vi.get("enabled"):
        return False
    ctx = Path(spec_dir) / "context"
    ctx.mkdir(parents=True, exist_ok=True)
    (ctx / "visual_inspection.json").write_text(
        json.dumps(
            {"enabled": True, "target": vi.get("target"), "flow": vi.get("flow")},
            indent=2,
        )
    )
    return True


_UUID_IN = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def _name_key(value: str) -> str:
    """What the portal compares names by (``server/routes/projects.py``)."""
    text = unicodedata.normalize("NFKD", value).lower()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-") or value


def _projects_file(root: Path | None = None) -> Path:
    return (root or _workspace_root()) / "projects.json"


class ProjectsFileError(RuntimeError):
    """``projects.json`` is present but unreadable or of an unknown shape.

    Raised instead of returning an empty registry: "no projects" and "I could
    not parse your registry" are different answers, and silently collapsing
    the second into the first is how a shape mismatch stayed invisible.
    """


def _normalize_projects(raw: Any, pf: Path) -> list[dict[str, Any]]:
    """Flatten either on-disk ``projects.json`` shape into the tools' entries.

    Two writers share this file. The web-server's ``JsonProjectStore`` owns the
    canonical shape — an id-keyed map ``{id: {name, path, ...}}`` — while these
    tools historically read (and wrote) a ``{"projects": [...]}`` envelope.
    Against a map-shaped file every ``data["projects"]`` raised
    ``KeyError('projects')``, which the MCP layer surfaced as the bare string
    ``'projects'``: a shape bug wearing an auth bug's clothes.

    The map keys the id and names the checkout ``path``; the envelope carries
    ``id``/``root_path`` inline. Both are emitted here as the envelope entry
    shape the tools already return, so no call site changes.
    """
    if isinstance(raw, dict) and isinstance(raw.get("projects"), list):
        return [p for p in raw["projects"] if isinstance(p, dict)]
    if isinstance(raw, dict):
        entries = []
        for pid, meta in raw.items():
            if not isinstance(meta, dict):
                continue
            entry = {**meta, "id": pid}
            # The map stores the checkout as ``path``; the tools speak
            # ``root_path``. Keep both so either key resolves.
            entry.setdefault("root_path", meta.get("path", ""))
            entries.append(entry)
        return entries
    if isinstance(raw, list):
        return [p for p in raw if isinstance(p, dict)]
    raise ProjectsFileError(
        f"{pf} has unsupported top-level type {type(raw).__name__}; expected an "
        'id-keyed object or {"projects": [...]}'
    )


def _load_projects(root: Path | None = None) -> dict[str, Any]:
    """Return ``{"projects": [...]}``; empty if the file doesn't exist."""
    pf = _projects_file(root)
    if not pf.exists():
        return {"projects": []}
    try:
        raw = json.loads(pf.read_text())
    except (ValueError, OSError) as exc:  # ValueError: bad JSON or bad UTF-8
        raise ProjectsFileError(
            f"cannot read {pf}: {type(exc).__name__}: {exc}"
        ) from exc
    return {"projects": _normalize_projects(raw, pf)}


def _principal_org() -> str:
    return os.environ.get("TFACTORY_PRINCIPAL_ORG_ID") or "default"


def _visible_local_projects(root: Path | None = None) -> list[dict[str, Any]]:
    return [
        project
        for project in _load_projects(root)["projects"]
        if project.get("org_id", "default") == _principal_org()
    ]


def _local_project_allowed(project_id: str) -> bool:
    return any(project.get("id") == project_id for project in _visible_local_projects())


def _save_projects(data: dict[str, Any], root: Path | None = None) -> None:
    """Persist the envelope back in the web-server's canonical map shape.

    Writing the envelope here would leave the file unreadable to the portal's
    ``JsonProjectStore`` — the same drift, pointed the other way.
    """
    pf = _projects_file(root)
    pf.parent.mkdir(parents=True, exist_ok=True)
    projects: dict[str, Any] = {}
    for entry in data.get("projects", []):
        meta = {k: v for k, v in entry.items() if k != "id"}
        meta.setdefault("path", meta.get("root_path", ""))
        projects[entry["id"]] = meta
    pf.write_text(json.dumps(projects, indent=2))


def _spec_dir(project_id: str, spec_id: str, root: Path | None = None) -> Path:
    return (root or _workspace_root()) / "workspaces" / project_id / "specs" / spec_id


def _status_file(project_id: str, spec_id: str, root: Path | None = None) -> Path:
    return _spec_dir(project_id, spec_id, root) / "status.json"


def _find_tasks(
    task_id: str, root: Path | None = None, project_id: str | None = None
) -> list[tuple[str, str]]:
    """Every ``(project_id, spec_id)`` holding ``task_id``; one project if given.

    The spec_id IS the task_id in MVP — they're allocated 1:1 when
    task_create_and_run runs. The same spec id can exist in several projects
    (#1583), so callers must not take the first hit blindly.
    """
    workspaces_root = (root or _workspace_root()) / "workspaces"
    if not workspaces_root.exists():
        return []
    found = []
    allowed = {project["id"] for project in _visible_local_projects(root)}
    if task_id in ("", "..") or Path(task_id).name != task_id:  # one component
        return []
    for project_dir in sorted(workspaces_root.iterdir()):
        if (
            not project_dir.is_dir()
            or project_dir.name not in allowed
            or (project_id and project_dir.name != project_id)
        ):
            continue
        if task_lock.holds(project_dir / "specs" / task_id):
            found.append((project_dir.name, task_id))
    return found


def _find_task(task_id: str, root: Path | None = None) -> tuple[str, str] | None:
    """First match of :func:`_find_tasks`, or None (kept for existing callers)."""
    found = _find_tasks(task_id, root)
    return found[0] if found else None


def _locate_local(args: dict[str, Any]) -> tuple[tuple[str, str] | None, str | None]:
    """Resolve a task from ``task_id`` (+ optional ``project_id``): (hit, error)."""
    task_id = args["task_id"]
    try:
        found = _find_tasks(task_id, project_id=args.get("project_id"))
    except ProjectsFileError as exc:
        return None, str(exc)
    if not found:
        return None, f"unknown task_id: {task_id!r}"
    if len(found) > 1:
        ids = ", ".join(p for p, _ in found)
        return None, (
            f"task_id {task_id!r} exists in several projects ({ids}); "
            "pass project_id to pick one"
        )
    return found[0], None


# ---------------------------------------------------------------------------
# Cluster mode (#1574): TFACTORY_API_URL points the tools at a cluster TFactory
# ---------------------------------------------------------------------------


_REPO_DESC = (
    "GitHub repo to verify, owner/name or https URL. The cluster TFactory "
    "(TFACTORY_API_URL) clones it itself and checks out the ref; the project's "
    "local root_path is not used. gitlab:/azure_devops: values are only "
    "recorded: the registered project's clone is verified."
)
_SPEC_TEXT_DESC = (
    "Cluster mode only: the acceptance-criteria text of the spec (the cluster "
    "TFactory cannot read the AIFactory pod's spec dir)"
)
_PID_DESC = (
    "Optional project id or name; needed when the same spec id exists in two projects"
)


# The GitHub shapes the ingest route checks out (specs.py ``_GITHUB_SLUG_RE``).
# Any other unqualified value is only recorded, and the registered clone verified.
# ``gitlab:`` / ``azure_devops:`` are record-only on purpose (#1901).
_GITHUB_REPO_RE = re.compile(
    r"(?:https://github\.com/|git@github\.com:)?[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?(?:\.git)?/?"
)


def _cluster_mode() -> bool:
    return bool(os.environ.get("TFACTORY_API_URL", "").strip())


def _portal_url(task_id: str) -> str:
    base = (
        os.environ.get("TFACTORY_PORTAL_URL")
        or os.environ.get("TFACTORY_API_URL")
        or ""
    ).strip().rstrip("/") or (
        f"http://localhost:{os.environ.get('TFACTORY_PORTAL_PORT', '3103')}"
    )
    return f"{base}/tasks/{task_id}"


def _spec_task_path(located: tuple[str, str]) -> str:
    return "/api/spec-tasks/{}/{}".format(*(quote(s, safe="") for s in located))


async def _api(method: str, path: str, **kwargs: Any) -> Any:
    http_client = importlib.import_module("agents.tools_pkg.http_client")
    return await http_client.request(method, path, **kwargs)


async def _remote_locate(
    args: dict[str, Any],
) -> tuple[tuple[str, str] | None, str | None]:
    """Cluster twin of :func:`_locate_local`: (project_id, spec_id) or an error."""
    task_id, project_id = args["task_id"], args.get("project_id")
    if ":" in task_id and not project_id:  # REST-style "project:spec"
        project_id, task_id = task_id.split(":", 1)
    if project_id:
        return (project_id, task_id), None
    res = await _api("GET", "/api/spec-tasks", params={"task_id": task_id})
    hits = {
        str(r.get("project_id"))
        for r in res.get("tasks", [])
        if task_id in (r.get("spec_id"), r.get("task_id"))
    }
    if not hits:
        return None, f"unknown task_id: {task_id!r}"
    # A project whose folder is being replaced has no row (#1844). It makes the id
    # ambiguous; alone it is no match, as the row may be hidden from this tenant.
    hits |= set(res.get("holders") or [])
    if len(hits) > 1:
        ids = ", ".join(sorted(hits))
        return None, (
            f"task_id {task_id!r} exists in several projects ({ids}); "
            "pass project_id to pick one"
        )
    return (hits.pop(), task_id), None


async def _cluster_create(args: dict[str, Any], *, from_spec: bool) -> dict[str, Any]:
    """Cluster branch of both creation tools: preview first, then one ingest POST."""
    project_id, spec_id = args["project_id"], args["spec_id"]
    confirm = bool(args.get("confirm", False))
    repo = args.get("repo")
    tree = (
        "cluster_clone" if repo and provider_of(repo) == "github" else "cluster_project"
    )
    if from_spec:
        ref = args.get("ref") or args.get("branch")
        spec_text = args["spec_text"]
        extra: dict[str, Any] = {
            "format": args.get("format"),
            "target_paths": args.get("target_paths") or [],
            "ref": ref,
        }
    else:
        spec_text = args.get("spec_text") or ""
        if not spec_text:
            return _format_error(
                "cluster mode needs spec_text: the cluster TFactory cannot read "
                "the AIFactory spec dir. Pass the acceptance criteria as spec_text."
            )
        extra = {"source_branch": args["branch"]}
    if not confirm:
        return _format_json(
            {
                "preview": True,
                "would_create": f"{project_id}:{spec_id} on {tree}",
                "repo": args.get("repo"),
                "branch": args.get("branch"),
                "ref": args.get("ref"),
                "tree": tree,
                "hint": "Re-run with confirm=true to create the task.",
            }
        )
    payload = {
        "project_id": project_id,
        "spec_id": spec_id,
        "spec_text": spec_text,
        "repo": args.get("repo"),
        "pr_number": args.get("pr_number"),
        **extra,
    }
    try:
        return _format_json(await _remote_ingest(payload, tree))
    except Exception as exc:  # noqa: BLE001 - MCPHTTPError et al: one line
        msg = str(exc)
        # 504 / 524: a proxy in front of the web-server gave up first.
        if any(
            s in msg
            for s in (" timed out after ", "returned HTTP 504:", "returned HTTP 524:")
        ):
            msg += (
                f". The cluster may still be cloning: wait, then check task_status "
                f"for {spec_id!r}. Call again only if it is still unknown after "
                "several minutes."
            )
        return _format_error(msg)


async def _cluster_get(args: dict[str, Any], report: str | None) -> dict[str, Any]:
    """Cluster branch of task_status (``report`` None) and report_get."""
    task_id = args["task_id"]
    try:
        located, err = await _remote_locate(args)
        if located is None:
            return _format_error(err or f"unknown task_id: {task_id!r}")
        res = await _api(
            "GET",
            _spec_task_path(located),
            **({"params": {"report": report}} if report else {}),
        )
    except Exception as exc:  # noqa: BLE001 - MCPHTTPError et al: one line
        return _format_error(str(exc))
    if report:
        body = {
            "task_id": task_id,
            "project_id": res["project_id"],
            "format": report,
            "body": res["report"]["body"],
        }
    else:
        body = {
            **res["status_json"],
            "project_id": res["project_id"],
            "source": res["source"],
            "portal_url": _portal_url(task_id),
        }
    return _format_json({**body, "tree": "cluster"})


def _rerun_note(planner_scheduled: object) -> str:
    if planner_scheduled:
        return "Rerun recorded; Planner re-fired (auto-chains the pipeline)."
    return (
        "Rerun recorded. Planner not auto-fired "
        "(TFACTORY_AUTO_PLAN=0 or planner unavailable)."
    )


async def _cluster_rerun(args: dict[str, Any], lane: str) -> dict[str, Any]:
    """Cluster branch of task_rerun; the server's rerun always resets ``unit``."""
    task_id = args["task_id"]
    if lane != "unit":
        return _format_error(
            "a lane cannot be chosen through TFACTORY_API_URL: the server rerun "
            "takes none, so leave lane out"
        )
    try:
        located, err = await _remote_locate(args)
        if located is None:
            return _format_error(err or f"unknown task_id: {task_id!r}")
        res = await _api("POST", _spec_task_path(located) + "/rerun")
    except Exception as exc:  # noqa: BLE001 - MCPHTTPError et al: one line
        return _format_error(str(exc))
    return _format_json(
        {
            **res,
            "task_id": task_id,
            "note": _rerun_note(res["planner_scheduled"]),
            "tree": "cluster",
        }
    )


async def _cluster_task_list(
    project_id: str | None, status: str | None, limit: int
) -> dict[str, Any]:
    params = {"project_id": project_id, "status": status}
    res = await _cluster_list("/api/spec-tasks", {k: v for k, v in params.items() if v})
    if res.get("isError"):
        return dict(res)
    rows = res.get("tasks", [])[:limit]
    return _format_json({"count": len(rows), "tasks": rows, "tree": "cluster"})


async def _cluster_list(path: str, params: dict[str, Any] | None = None) -> Any:
    """GET a listing from the cluster: the parsed body, or an error envelope."""
    try:
        return await _api("GET", path, **({"params": params} if params else {}))
    except Exception as exc:  # noqa: BLE001 - MCPHTTPError et al: one line
        return _format_error(str(exc))


def _verify_args_error(args: dict[str, Any]) -> str | None:
    """Argument checks shared by both creation tools; None when fine."""
    if args.get("repo") and not _cluster_mode():
        return (
            "repo needs a cluster TFactory: set TFACTORY_API_URL (and "
            "TFACTORY_MCP_KEY) in the MCP server environment, or omit repo to "
            "use a local project checkout"
        )
    repo = args.get("repo")
    if (
        repo
        and provider_of(repo) == "github"
        and not _GITHUB_REPO_RE.fullmatch(repo.strip())
    ):
        return (
            "repo must be a GitHub owner/name or https URL, or gitlab:/"
            f"azure_devops: qualified, got {repo!r}"
        )
    if args.get("pr_number") and not (args.get("branch") or args.get("ref")):
        return (
            "pr_number does not select the checkout: pass the pull request's "
            "branch as branch (or ref), else that branch is not selected"
        )
    if args.get("branch") and args.get("ref"):
        return "send either branch or ref, not both"
    return None


async def _remote_ingest(payload: dict[str, Any], tree: str) -> dict[str, Any]:
    """POST the ingest request to the cluster TFactory and shape the reply."""
    res = await _api(
        "POST",
        "/api/specs/ingest",
        json={k: v for k, v in payload.items() if v not in (None, "", [])},
        timeout=660.0,  # a clone can take minutes; no retry (a repeat answers 409)
    )
    return {
        "task_id": res.get("task_id"),
        "project_id": res.get("workspace_project_id") or res.get("project_id"),
        "spec_id": res.get("task_id"),
        "ac_count": res.get("ac_count"),
        "status": res.get("status"),
        "planner_scheduled": res.get("planner_scheduled"),
        "planner_reason": res.get("planner_reason"),
        "warnings": res.get("warnings", []),
        "source_sha": res.get("source_sha"),
        "repo_slug": res.get("repo_slug"),
        "tree": res.get("tree", tree),
        "portal_url": _portal_url(str(res.get("task_id"))),
    }


def _load_status(
    project_id: str, spec_id: str, root: Path | None = None
) -> dict[str, Any] | None:
    sf = _status_file(project_id, spec_id, root)
    if not sf.exists():
        return None
    try:
        return json.loads(sf.read_text())
    except (json.JSONDecodeError, OSError):
        return None


# ---------------------------------------------------------------------------
# Response envelope helpers
# ---------------------------------------------------------------------------


def _format_error(text: str) -> dict[str, Any]:
    """Return the MCP content-block error shape (``isError=True``).

    ``str`` only (#718): every call site in this module already passes a
    developer-written message or a pre-rendered ``str(exc)``, so the
    ``Exception`` overload was dead in practice and, worse, let a raw
    exception reach this response unexamined -- the shape CWE-209 is about.
    Callers that have an exception decide what of it is safe to say, same as
    every route handler in apps/web-server/server/routes does.
    """
    return {
        "content": [{"type": "text", "text": f"Error: {text}"}],
        # Both spellings deliberately. create_sdk_mcp_server's adapter reads
        # ``result.get("is_error", False)`` when it builds the wire
        # CallToolResult, so ``isError`` alone left every tool error flagged as
        # a SUCCESS on the wire -- the text said "Error:", the protocol said
        # fine. ``isError`` stays for the tests and callers that assert on the
        # handler's return value directly.
        "isError": True,
        "is_error": True,
    }


def _format_json(data: Any) -> dict[str, Any]:
    """Return the MCP content-block success shape with JSON payload."""
    return {
        "content": [{"type": "text", "text": json.dumps(data, indent=2, default=str)}]
    }


# ---------------------------------------------------------------------------
# Generic spec ingestion (WS2 / #40) — run TFactory without AIFactory
# ---------------------------------------------------------------------------


# A branch, tag or commit sha (#1404); no leading "-", no ":" or whitespace.
_REF_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_./@+-]*")
# A full 40-character lower-case git commit SHA (#1766).
_SHA40_RE = re.compile(r"[0-9a-f]{40}")


def _pin_spec_ref_to_sha(
    git: Callable[..., subprocess.CompletedProcess[str]],
    sha: str,
    branch: str,
    spec_ref: str,
    base_clone: Path,
) -> tuple[str | None, str]:
    """Verify ``sha`` exists in ``base_clone`` (fetching if absent) and pin ref."""
    has_commit = git("cat-file", "-e", f"{sha}^{{commit}}")
    if has_commit.returncode != 0:
        retry_network(
            lambda: git("fetch", "--no-tags", "--no-write-fetch-head", "origin", branch)
        )
        has_commit = git("cat-file", "-e", f"{sha}^{{commit}}")
    if has_commit.returncode != 0:
        return (
            f"commit {sha[:12]} for ref {branch!r} not found in {base_clone}",
            "",
        )
    upd = git("update-ref", spec_ref, sha)
    if upd.returncode != 0:
        return (
            f"git update-ref for {sha[:12]} failed: {upd.stderr.strip()[:200]}",
            "",
        )
    return None, sha


def _add_spec_worktree(  # noqa: PLR0913 - optional sha pin + git_env keyword
    base_clone: Path,
    worktree: Path,
    branch: str,
    spec_id: str,
    *,
    sha: str | None = None,
    git_env: dict[str, str] | None = None,
) -> tuple[str | None, str]:
    """Materialize ``branch`` (or a known commit ``sha``) as this spec's OWN git
    worktree at ``worktree`` off the shared ``base_clone`` — so concurrent specs
    each get an independent HEAD instead of racing the one shared clone's
    checkout (#742).

    Replaces the old in-place ``git checkout --force FETCH_HEAD``, which moved the
    single shared clone's HEAD for every spec on the project — whichever spec ran
    last owned HEAD for all the others, so a stage could plan/generate/verify a
    different build than the one under test. The worktree shares the base clone's
    object store (cheap: only the working tree is duplicated) but has its own HEAD
    that no other spec can touch.

    The build branch is fetched into a PER-SPEC ref (``refs/tfactory/specs/<id>``)
    and the worktree is added from that ref — never from the shared ``FETCH_HEAD``,
    which a concurrent ingest's fetch would repoint. When ``sha`` is given (#1766),
    the commit is verified locally (fetching ``branch`` first if absent), the
    per-spec ref is pinned to ``sha`` via ``git update-ref``, and the worktree is
    still added from that per-spec ref. That makes the checkout race-free by
    construction, not merely race-detected.

    Returns ``(warning, sha)``: warning ``None`` on success or a short string on
    failure. A non-``None`` warning is terminal at the caller — a named build
    branch that can't be materialized fails the spec loudly rather than verifying
    whatever tree happens to be present (#96). sha is the worktree HEAD.

    Replacing an existing worktree never removes it first (#1788): the new tree
    is added and verified at ``<worktree>.next`` and only then swapped in, so a
    failed checkout leaves the old tree for reruns and retries. One replacement
    runs per spec at a time, under a lock on ``<worktree>.lock``."""

    if sha is not None and (not isinstance(sha, str) or not _SHA40_RE.fullmatch(sha)):
        return (
            f"invalid commit sha {sha!r}: expected 40 lower-case hex characters",
            "",
        )

    # Both go to ``git -C <base_clone>``; a relative path would resolve there.
    base_clone = base_clone.resolve()
    worktree = worktree.resolve()

    # Run git hermetically: an explicit cwd (immune to a caller leaving the
    # process in a since-deleted directory) and a stripped env so an ambient
    # GIT_DIR / GIT_WORK_TREE can't hijack our ``-C`` and point worktree ops at
    # the wrong repo. Credential/askpass env is preserved so a private-repo fetch
    # still authenticates.
    _git_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")
    }
    _git_env.update(git_env or {})

    def _git(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(cwd or base_clone), *args],
            capture_output=True,
            text=True,
            timeout=120,
            cwd=str(cwd or base_clone),
            env=_git_env,
        )

    try:
        if not (base_clone / ".git").exists():
            return (
                f"ref {branch!r} requested but {base_clone} is not a git repo",
                "",
            )
        worktree.parent.mkdir(parents=True, exist_ok=True)
        # The handback route's guard is check-then-act; without this a second
        # call could clear the first call's staging tree mid-swap (#1788).
        with _spec_worktree_lock(worktree):
            return _replace_spec_worktree(
                _git, base_clone, worktree, branch, spec_id, sha
            )
    except Exception as exc:  # noqa: BLE001 — worktree setup must never break ingest
        return f"ref {branch!r} worktree error: {exc}", ""


@contextlib.contextmanager
def _spec_worktree_lock(worktree: Path, *, blocking: bool = True) -> Iterator[bool]:
    """Hold the per-spec lock ``<worktree>.lock`` (#1788) for the ``with`` body.

    Yields ``True`` once the lock is held. With ``blocking=False`` it yields
    ``False`` at once when another holder has it; the caller must then leave
    the spec's worktree paths alone (#1793)."""
    with worktree.with_name(worktree.name + ".lock").open("w") as lock:
        try:
            fcntl.flock(
                lock, fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
            )
            held = True
        except BlockingIOError:
            held = False
        yield held


def _clear_worktree_path(
    git: Callable[..., subprocess.CompletedProcess[str]], path: Path
) -> None:
    """Remove the worktree at ``path`` and its registry entry, best effort.

    The unlock and the double force also drop an entry that a process killed
    during ``git worktree add`` left locked ("initializing"); a plain
    ``remove --force`` and ``prune`` both skip it (#1788)."""
    if path.is_symlink():
        # Before git: ``worktree remove`` follows a link and deletes its target.
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
        if path.is_symlink():
            return
    git("worktree", "unlock", str(path))
    git("worktree", "remove", "-f", "-f", str(path))
    if path.is_file():
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)  # rmtree skips files and links (#1808)
    elif path.exists():
        shutil.rmtree(path, ignore_errors=True)


def _park_residue(worktree: Path) -> None:
    """Move a partly deleted tree out of the way, under ``.worktree.stale``. Raises OSError."""
    stale = worktree.with_name(worktree.name + ".stale")
    try:
        worktree.rename(stale)
    except OSError:
        # .stale still holds residue an earlier call could not delete: park this
        # residue inside it, so the path is never a gutted directory (#1804).
        if stale.is_symlink() or not stale.is_dir():
            raise
        worktree.rename(tempfile.mkdtemp(prefix="residue-", dir=stale))


def _swap_in_staged(
    git: Callable[..., subprocess.CompletedProcess[str]],
    worktree: Path,
    staged: Path,
    branch: str,
) -> str | None:
    """Replace ``worktree`` with the verified tree at ``staged``; a warning on failure."""
    _clear_worktree_path(git, worktree)
    if worktree.exists():
        # A partial delete (read-only cache dirs): park the residue so the path
        # is never a gutted directory.
        try:
            _park_residue(worktree)
        except OSError as exc:
            return f"old worktree for {branch} could not be removed: {str(exc)[:200]}"
    # Drop the old tree's registry entry when its directory is gone but git
    # refused the remove: the move rejects a path git still lists (#1802).
    git("worktree", "prune")
    move = git("worktree", "move", str(staged), str(worktree))
    if move.returncode != 0:
        return f"git worktree move for {branch} failed: {move.stderr.strip()[:200]}"
    return None


def _replace_spec_worktree(  # noqa: PLR0913 - body of _add_spec_worktree, same inputs
    git: Callable[..., subprocess.CompletedProcess[str]],
    base_clone: Path,
    worktree: Path,
    branch: str,
    spec_id: str,
    sha: str | None,
) -> tuple[str | None, str]:
    """The body of :func:`_add_spec_worktree`, run under the per-spec lock."""
    # Scope the ref to THIS spec, so no two specs share FETCH_HEAD.
    spec_ref = f"refs/tfactory/specs/{spec_id}"
    staged = worktree.with_name(worktree.name + ".next")
    stale = worktree.with_name(worktree.name + ".stale")
    replacing = worktree.exists()
    old_head = ""
    if (worktree / ".git").is_file():
        old = git("rev-parse", "HEAD", cwd=worktree)
        old_head = old.stdout.strip() if old.returncode == 0 else ""
    wrote_ref = False

    def _failure(warning: str) -> tuple[str, str]:
        try:
            if replacing:
                _clear_worktree_path(git, staged)
            if wrote_ref:
                # The kept tree is still on its old commit: put the ref back
                # there. With no tree left, drop the ref.
                keep = bool(old_head) and worktree.is_dir()
                undo = git(
                    "update-ref", *([spec_ref, old_head] if keep else ["-d", spec_ref])
                )
                if undo.returncode != 0:
                    warning += (
                        f"; per-spec ref not removed: {undo.stderr.strip()[:200]}"
                    )
        except Exception as exc:  # noqa: BLE001 — cleanup must preserve the failure warning
            warning += f"; per-spec ref not removed: {str(exc)[:200]}"
        return warning, ""

    try:
        warn: str | None = None
        if sha is not None:
            warn, target_sha = _pin_spec_ref_to_sha(
                git, sha, branch, spec_ref, base_clone
            )
            wrote_ref = warn is None
        else:
            # Fetch the build branch into a ref scoped to THIS spec, so no two specs
            # share FETCH_HEAD. --force overwrites a prior ref on a rerun/retry, then
            # resolve it to the pinned sha the worktree will be added from.
            fetch = retry_network(
                lambda: git(
                    "fetch", "--no-tags", "--force", "origin", f"{branch}:{spec_ref}"
                )
            )
            wrote_ref = fetch.returncode == 0
            # ^{commit} peels an annotated tag to its commit, which is what HEAD lands on.
            rp = git("rev-parse", f"{spec_ref}^{{commit}}") if wrote_ref else fetch
            if rp.returncode != 0:
                err = rp.stderr.strip()[:200]
                warn = f"git fetch/resolve of {branch} failed: {err}"
                target_sha = ""
            else:
                target_sha = rp.stdout.strip()
        if warn is not None:
            return _failure(warn)

        # Reap worktree registry entries whose dirs are gone (crash leaks), then
        # clear what a killed process or a partial delete left behind. An
        # existing worktree stays until the new one is verified (#1788).
        git("worktree", "prune")
        target = staged if replacing else worktree
        for leftover in {staged, stale, target}:
            _clear_worktree_path(git, leftover)

        add = git("worktree", "add", "--detach", "--force", str(target), spec_ref)
        if add.returncode != 0:
            return _failure(
                f"git worktree add for {branch} failed: {add.stderr.strip()[:200]}"
            )

        head = git("rev-parse", "HEAD", cwd=target)
        head_sha = head.stdout.strip()
        # The worktree must sit exactly on the commit we pinned; anything else
        # means the add didn't land what we fetched — refuse it.
        if head.returncode != 0 or head_sha != target_sha:
            return _failure(
                f"ref {branch!r} worktree not verified: HEAD "
                f"{head_sha[:12] or '?'} != fetched {target_sha[:12] or '?'} (#742)"
            )
        if replacing:
            swap_warning = _swap_in_staged(git, worktree, staged, branch)
            if swap_warning is not None:
                return _failure(swap_warning)
        return None, head_sha
    except Exception as exc:  # noqa: BLE001 — worktree setup must never break ingest
        return _failure(f"ref {branch!r} worktree error: {exc}")


def _default_branch(
    base_clone: Path, *, git_env: dict[str, str] | None = None
) -> tuple[str | None, str]:
    """The remote's default branch name, asked of ``origin`` itself (#1404).

    Returns ``(warning, name)``. The local ``refs/remotes/origin/HEAD`` is not
    trusted: it is whatever the clone last saw, which is the staleness #1404 is
    about."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")
    }
    env.update(git_env or {})
    argv = ["git", "-C", str(base_clone), "ls-remote", "--symref", "origin", "HEAD"]
    try:
        out = retry_network(
            lambda: subprocess.run(  # noqa: S603 — fixed argv, no request data
                argv,
                check=False,
                capture_output=True,
                text=True,
                timeout=120,
                cwd=str(base_clone),
                env=env,
            )
        )
    except Exception as exc:  # noqa: BLE001 — reported as a failed ingest
        return f"could not ask origin for its default branch: {exc}", ""
    for line in out.stdout.splitlines():
        head, _, tail = line.partition("\t")
        if tail == "HEAD" and head.startswith("ref: refs/heads/"):
            return None, head.removeprefix("ref: refs/heads/")
    err = out.stderr.strip()[:200] or "no symbolic HEAD"
    return f"could not resolve origin's default branch: {err}", ""


def _snapshot_quality_gate(
    base_clone: Path, context_dir: Path, *, git_env: dict[str, str] | None = None
) -> str | None:
    """Keep ``quality_gate:`` from origin's default branch for the Triager (#1908).

    Not from the commit under test: its author could loosen their own gate. A
    file of its own, so no other reader of ``tfactory_yml.json`` changes.
    Returns a warning, or None; without the file the gate stays disabled."""
    warning, name = _default_branch(base_clone, git_env=git_env)
    if warning:
        return f"quality gate policy not read: {warning}"
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")
    }
    env.update(git_env or {})

    def _git(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 — fixed argv; the ref name is prefixed
            ["git", "-C", str(base_clone), *args],  # noqa: S607
            check=False,
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
        )

    # One ref per spec, and no shared ref on the side (--refmap=): two ingests of
    # a project must not fight over one ref.
    ref = f"refs/tfactory/gate/{context_dir.parent.name}"
    try:
        fetch = retry_network(
            lambda: _git(
                "fetch",
                "--no-tags",
                "--no-write-fetch-head",
                "--refmap=",
                "origin",
                f"+refs/heads/{name}:{ref}",
            )
        )
        if fetch.returncode != 0:
            return f"quality gate policy not read: {fetch.stderr.strip()[:200]}"
        listed = _git("ls-tree", "--name-only", ref, "--", ".tfactory.yml")
        if listed.returncode == 0 and not listed.stdout.strip():
            return None  # no .tfactory.yml on the default branch
        blob = _git("cat-file", "blob", f"{ref}:.tfactory.yml")
        if blob.returncode != 0:
            return f"quality gate policy not read: {blob.stderr.strip()[:200]}"
        import yaml  # type: ignore[import-untyped]  # noqa: PLC0415
        from tfactory_yml.parser import load_tfactory_yml_text  # noqa: PLC0415

        # An empty file counts as no file, as for the file loader.
        empty = yaml.safe_load(blob.stdout) is None
        gate = None if empty else load_tfactory_yml_text(blob.stdout).quality_gate
        if gate is not None:
            (context_dir / "quality_gate.json").write_text(
                json.dumps({"quality_gate": gate.model_dump(mode="json")}, indent=2)
            )
    except Exception as exc:  # noqa: BLE001 — the gate must never fail an ingest
        return f"quality gate policy not read: {str(exc)[:200]}"
    finally:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            _git("update-ref", "-d", ref)
    return None


def _correlation_from_contract(contract: dict[str, Any] | None) -> int | None:
    """The origin issue number from the task contract, or None.

    AIFactory threads it at ``provenance.github_issue`` (#964). Read defensively:
    a contract is an external payload, and a malformed one must not break ingest
    -- a task with no correlation key still verifies correctly, it just cannot be
    joined to its card.
    """
    if not isinstance(contract, dict):
        return None
    prov = contract.get("provenance")
    if not isinstance(prov, dict):
        return None
    issue = prov.get("github_issue")
    if isinstance(issue, bool):  # bool is an int subclass; not an issue number
        return None
    if isinstance(issue, int):
        return issue
    if isinstance(issue, str) and issue.strip().isdigit():
        return int(issue.strip())
    return None


def _handoff_key(contract: object) -> str | None:
    """A non-empty string ``correlation_key`` from the handoff contract, else None."""
    key = contract.get("correlation_key") if isinstance(contract, dict) else None
    return key.strip() if isinstance(key, str) and key.strip() else None


def _git_worktree(cwd: Path, *args: str) -> bool:
    """``git -C <cwd> worktree <args>``, best effort: True when it succeeded."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        return (
            subprocess.run(  # noqa: S603 - fixed argv; paths are the spec's own
                ["git", "-C", str(cwd), "worktree", *args],  # noqa: S607
                check=False,
                capture_output=True,
                timeout=60,
                env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
            ).returncode
            == 0
        )
    return False


def _hold_registration(tree: Path) -> None:
    """Lock ``tree``'s registration before a move, from inside it: its owner may
    not be the clone of this request. Refuse if it cannot be locked; a lock
    someone else holds already serves, and stays theirs."""
    try:
        admin = task_lock.worktree_admin(tree)
    except OSError as exc:
        raise task_lock.unlockable(tree.parent.name) from exc
    if admin and not (
        _git_worktree(
            tree, "lock", "--reason", task_lock.OUR_LOCK, str(tree.absolute())
        )
        or (admin / "locked").exists()
    ):
        raise task_lock.unlockable(tree.parent.name)


def _keep_registration(spec_dir: Path) -> bool:
    """Point the registration of ``spec_dir``'s worktree at where it now is.

    False if that fails; its lock then stays."""
    tree = spec_dir / ".worktree"
    try:
        if admin := task_lock.worktree_admin(tree):
            # Not `git worktree repair`: it rewrites every tree of the clone.
            backlink, here = admin / "gitdir", f"{tree.absolute() / '.git'}\n"
            if backlink.read_text() != here:
                with atomic_write(backlink) as fh:
                    fh.write(here)
    except OSError:
        return False
    task_lock.release_worktree(tree)
    return True


def _move_attempt(source: Path, target: Path) -> bool:
    """Rename an attempt's folder without losing its worktree's HEAD and index.

    A prune drops the registration of a tree that is not where it says (#1843).
    The lock keeps a prune out until the registration has followed the folder;
    a kill in between leaves it locked, and recovery or delete releases it."""
    _hold_registration(source / ".worktree")
    try:
        source.rename(target)
    except OSError:
        task_lock.release_worktree(source / ".worktree")
        raise
    return _keep_registration(target)


def _before_restore(spec_dir: Path, aside: Path) -> None:
    """With the failed attempt's folder gone, drop its registration, so that
    only the old one claims ``spec_dir`` when the old folder moves back."""
    tree = aside / ".worktree"
    if not _keep_registration(aside):
        raise task_lock.unlockable(spec_dir.name)
    # Locked if the kill was inside ``git worktree add``.
    _git_worktree(tree, "unlock", str((spec_dir / ".worktree").absolute()))
    _git_worktree(tree, "prune")
    _hold_registration(tree)


def _worktree_has_content(tree: Path) -> bool:
    """Whether ``tree`` holds anything. Raises ``TaskBusyError`` if unjudgeable."""
    try:
        if not stat.S_ISDIR(tree.lstat().st_mode):
            raise task_lock.unrecoverable(tree.parent.name)
        with os.scandir(tree) as entries:
            return any(entries)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise task_lock.unrecoverable(tree.parent.name) from exc


def _check_out_missing_worktree(
    spec_dir: Path, base_clone: Path, git_env: dict[str, str] | None
) -> None:
    """Check out a recovered attempt's worktree, only when it has none.

    A tree with content is left as it is: it may hold uncommitted work. The
    checkout is made aside and moved in, so the path is never half a tree. A
    failure is logged: nothing was there to lose."""
    log = logging.getLogger(__name__)
    tree = spec_dir / ".worktree"
    if why := source_identity.refusal(spec_dir):
        log.warning("recovered attempt %r: no worktree: %s", spec_dir.name, why)
        return
    old = source_identity.load(spec_dir)
    ref, sha = old.get("source_ref"), old.get("source_sha")
    if not (ref and sha and old.get("worktree")) or _worktree_has_content(tree):
        return
    if tree.exists():
        tree.rmdir()  # empty
    staged = spec_dir / ".worktree.next"
    warning, _ = _add_spec_worktree(
        base_clone, staged, ref, spec_dir.name, sha=sha, git_env=git_env
    )
    if warning is None:
        move = subprocess.run(  # noqa: S603 - fixed argv; paths are the spec's own
            ["git", "-C", str(base_clone), "worktree", "move", str(staged), str(tree)],  # noqa: S607
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
            env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        )
        warning = move.stderr.strip()[:200] if move.returncode != 0 else None
    if warning is not None:
        log.warning("recovered attempt %r: no worktree: %s", spec_dir.name, warning)


def _recover(
    spec_dir: Path, project_root: str, git_env: dict[str, str] | None = None
) -> None:
    """Bring a task back to where it was before an interrupted creation (#1843).

    Called by a creator under the task lock. The marker goes last, so a kill at
    any point repeats the whole of it."""
    marker = task_lock.read_marker(spec_dir)
    if marker is None:
        return
    if marker["done"]:
        task_lock.finish(spec_dir)
        if leftover := task_lock.leftover(spec_dir):
            raise task_lock.cleanup_pending(spec_dir.name, leftover)
        return
    base_clone = Path(project_root).expanduser().resolve()
    # Refuse before moving anything. Where a checkout is staged only matters
    # when the old attempt has no tree and one will be made.
    if (old := task_lock.old_attempt(spec_dir)) and not _worktree_has_content(
        old / ".worktree"
    ):
        _worktree_has_content(old / ".worktree.next")
    if task_lock.undo(spec_dir, partial(_before_restore, spec_dir)):
        if not (
            _keep_registration(spec_dir)
            and task_lock.release_worktree(spec_dir / ".worktree")
        ):
            raise task_lock.unlockable(spec_dir.name)
        _check_out_missing_worktree(spec_dir, base_clone, git_env)
    task_lock.abandon(spec_dir)


def restore_interrupted(spec_dir: Path) -> None:
    """Put back what a killed creation set aside, so that a delete can remove it
    (#1861). Called under the task lock."""
    # The registration follows the folder back, or a delete that dies after
    # this leaves the old attempt for a prune to drop.
    if task_lock.undo(spec_dir, partial(_before_restore, spec_dir)) and not (
        _keep_registration(spec_dir)
        and task_lock.release_worktree(spec_dir / ".worktree")
    ):
        raise task_lock.unlockable(spec_dir.name)


def _announces_failure(
    create: Callable[..., dict[str, Any]],
) -> Callable[..., dict[str, Any]]:
    """Announce a failed ingest once the task lock is released (#1846).

    A caller that holds the lock itself (``locked``) announces it (#1952).
    """

    @functools.wraps(create)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        result = create(*args, **kwargs)
        if result["status"] == "failed" and not kwargs.get("locked"):
            from agents.workspace_status import notify_terminal  # noqa: PLC0415

            notify_terminal(Path(result["spec_dir"]))
        return result

    return wrapper


class HandoverNotTestedError(RuntimeError):
    """A known task's new commit was not taken. Its message goes to the sender and
    must not start with "spec already exists", which reads as delivered (#1952).

    ``detail`` is one of the fixed messages of its callers: safe to show a sender."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def _contains(clone: Path, sha: str, head: str) -> bool:
    """True when ``sha`` is ``head`` or an ancestor of it."""
    if not (sha and head):
        return False
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        return (
            subprocess.run(  # noqa: S603 - fixed argv; sha is checked hex
                ["git", "-C", str(clone), "merge-base", "--is-ancestor", sha, head],  # noqa: S607
                check=False,
                capture_output=True,
                timeout=60,
                env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
            ).returncode
            == 0
        )
    return False


def _carry_previous_run(old: Path, new: Path, status: dict[str, Any]) -> None:
    """Keep a replaced attempt's result as ``new``'s previous run (#1952)."""
    from agents.handback.rerun import _RUN_REPORTS, _keep_previous_run  # noqa: PLC0415
    from agents.workspace_status import read_status  # noqa: PLC0415

    before, after = old / "findings", new / "findings"
    if (before / "previous_run").is_dir():
        shutil.copytree(before / "previous_run", after / "previous_run", symlinks=True)
    for name in ("verdicts.json", *_RUN_REPORTS):
        if (before / name).is_file():
            shutil.copy2(before / name, after / name, follow_symlinks=False)
    kept = read_status(old)
    _keep_previous_run(new, kept)
    # A late reaper of an ended attempt's verify Job leaves this one alone.
    # A stopped attempt had none, so its count is only kept.
    count = int(kept.get("rerun_count") or 0) + (kept.get("phase") != "stopped")
    if count:
        status["rerun_count"] = count
    (after / "verdicts.json").unlink(missing_ok=True)
    if "previous_run" in kept:
        status["previous_run"] = kept["previous_run"]


@_announces_failure
@task_lock.holds_task_lock(_spec_dir)
def create_spec_ingest_workspace(
    *,
    project_id: str,
    spec_id: str,
    spec_text: str,
    fmt: str | None = None,
    target_paths: list[str] | None = None,
    project_root: str = ".",
    root: Path | None = None,
    schedule: bool = True,
    contract: dict | None = None,
    source_branch: str | None = None,
    tenant: str = "default",
    repo_ref: str | None = None,
    ref: str | None = None,
    signed_contract: dict[str, Any] | None = None,
    clone_url: str | None = None,
    clone_url_cloned: bool = True,
    originator: str | None = None,
    agent_identity: str | None = None,
    pr_number: int | None = None,
    correlation_key: str | None = None,
    git_env: dict[str, str] | None = None,
    requested_sha: str | None = None,
    live_work: str | None = None,
) -> dict[str, Any]:
    """Create a TFactory workspace from a raw acceptance-criteria spec.

    The "no-AIFactory" front door (WS2): ingest markdown / Gherkin / EARS via
    ``spec_sources``, write ``context/aifactory_spec.md`` + a **target-mode**
    ``source.json`` (no branch/diff — the SUT is named by ``target_paths``) +
    ``status.json``, then optionally schedule the Planner (gated by
    ``TFACTORY_AUTO_PLAN`` like the AIFactory path).

    Parsing happens BEFORE any directory is created, so an unusable spec fails
    without leaving a half-built workspace.

    An existing attempt is replaced when it is stopped, or when it has ended and
    ``requested_sha`` (the sender's full commit) is not the commit it was for
    (#1952). Its verdicts and reports move to ``findings/previous_run``. An ended
    attempt is kept when the checkout fails or does not contain that commit, or
    when ``live_work`` says something may still work on it.

    Raises:
        FileExistsError: the spec_dir already exists.
        HandoverNotTestedError: an ended attempt was kept for one of those reasons.
        ValueError: the spec can't be parsed or has no acceptance criteria, or
            the contract fails the schema in enforce mode
            (``TFACTORY_CONTRACT_SCHEMA_MODE``; default ``enforce``, #1427), or
            its PFactory Ed25519 signature or repo binding is invalid in
            enforce mode (``TFACTORY_CONTRACT_SIGNATURE_MODE``; default
            ``warn``, #1432).
    """
    from spec_sources import SpecFormat, SpecSourceError, ingest, write_spec_markdown

    warnings: list[str] = []
    spec_dir = _spec_dir(project_id, spec_id, root)
    replace_old = False
    requested_sha = (requested_sha or "").lower()
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", requested_sha):
        requested_sha = ""
    _recover(spec_dir, project_root, git_env)
    if spec_dir.exists():
        from agents.workspace_status import (  # noqa: PLC0415
            TERMINAL_STATUSES,
            read_status,
        )

        def _is_stopped(attempt: Path) -> bool:
            # Only an attempt that IS stopped is replaced (#1785). stopped_at
            # alone proves nothing: status writes merge keys, so it outlives a
            # rerun.
            old = read_status(attempt)
            return (
                old.get("status") == "planner_failed" and old.get("phase") == "stopped"
            )

        # A status alone does not prove the run is over: ``live_work`` is that
        # check. ``stalled`` may still recover, so it is not here.
        ended = TERMINAL_STATUSES | {"evaluator_failed", "evaluated_empty", "stuck"}

        def _is_new_commit(attempt: Path) -> bool:
            if not requested_sha:
                return False
            old = source_identity.load(attempt, spec_dir)
            if old.get("identity_missing"):  # its commit is unknown: keep it
                return False
            known = (old.get("source_sha"), old.get("requested_sha"))
            return requested_sha not in known

        def _is_replaceable(attempt: Path) -> bool:
            return _is_stopped(attempt) or (
                read_status(attempt).get("status") in ended and _is_new_commit(attempt)
            )

        def _refusal(attempt: Path) -> Exception:
            # A commit that was not taken must not read as delivered.
            if _is_new_commit(attempt):
                return HandoverNotTestedError(
                    "the named commit was not tested: the earlier run has not "
                    "ended; it is unchanged, send the commit again after it ends"
                )
            return FileExistsError(f"spec_dir already exists: {spec_dir}")

        replace_old = _is_replaceable(spec_dir)
        if replace_old and (
            read_status(spec_dir).get("stop_state") or not _is_stopped(spec_dir)
        ):
            # cancel_pending counts only while that planner is alive in this
            # process; after a restart the mark is stale and must not block.
            try:
                from agents.planner import live_planner  # noqa: PLC0415

                replace_old = live_planner(spec_dir) is None
            except ImportError:  # minimal venv: no planner can be running
                pass
        if not replace_old:
            raise _refusal(spec_dir)
        if live_work and not _is_stopped(spec_dir):
            raise HandoverNotTestedError(live_work)

    try:
        fmt_enum = SpecFormat(fmt) if fmt else None
        spec = ingest(spec_text, fmt=fmt_enum)
    except (SpecSourceError, ValueError) as exc:
        # #718: was f"could not parse spec: {exc}" -- interpolating the inner
        # exception is the shape url_safety.py's docstring warns against.
        # Every raise site that can reach here (SpecSourceError's 4 sites in
        # spec_sources.py, and stdlib ValueError from SpecFormat(fmt) on an
        # unrecognised format string) is developer-written text about the
        # spec/fmt the caller just sent, verified, so exc.args[0] is safe to
        # prefix rather than needing to be discarded like a genuinely unknown
        # exception's text would.
        raise ValueError(f"could not parse spec: {exc.args[0]}") from exc
    if not spec.criteria:
        raise ValueError("spec has no acceptance criteria")
    # ref reaches `git fetch` as a refspec source: no option-shaped or
    # refspec-breaking values from the request body.
    if ref is not None and source_branch:
        raise ValueError("send either ref or source_branch, not both (#1416)")
    if ref is not None and not _REF_RE.fullmatch(ref):
        raise ValueError(f"invalid ref {ref!r}: expected a branch, tag or commit")

    # #1427: same marker predicate as the persist below. Field paths and
    # validator names only, never contract values (#718).
    if isinstance(contract, dict) and (
        "tfactory" in contract or "contract_version" in contract
    ):
        # #1432: verify the PFactory signature on `signed_contract` (else on
        # `contract`), then bind it to the repo the request names. Only a
        # verified signed copy replaces `contract`, plus AIFactory's overlay.
        verified = signed_contract if isinstance(signed_contract, dict) else contract
        sig_errors = verify_contract_signature(verified)
        if not sig_errors:
            sig_errors = check_repo_binding(verified, [repo_ref, clone_url])
            if isinstance(signed_contract, dict):
                contract = apply_overlay(signed_contract, contract)
        errors = validate_task_contract(contract)
        if errors:
            detail = "; ".join(errors)
            mode = (
                os.environ.get("TFACTORY_CONTRACT_SCHEMA_MODE", "enforce")
                .strip()
                .lower()
            )
            if mode == "warn":
                logging.getLogger(__name__).warning(
                    "task contract fails schema for %r: %d error(s)",
                    spec_id,
                    len(errors),
                )
                warnings.append(f"task contract fails schema (warn mode): {detail}")
            else:  # enforce, and any unknown value fails closed
                raise ValueError(f"task contract fails schema: {detail}")
        if sig_errors:
            codes = ", ".join(sig_errors)
            sig_mode = (
                os.environ.get("TFACTORY_CONTRACT_SIGNATURE_MODE", "warn")
                .strip()
                .lower()
            )
            if sig_mode == "warn":
                logging.getLogger(__name__).warning(
                    "task contract signature invalid for %r: %s", spec_id, codes
                )
                warnings.append(f"task contract signature invalid (warn mode): {codes}")
            else:  # enforce, and any unknown value fails closed
                raise ValueError(f"task contract signature invalid: {codes}")

    if replace_old:
        # One rename, so two re-ingests in this process cannot both take the old
        # workspace; the target is outside specs/ so no listing sees a workspace
        # that is being deleted. Another process (a rerun) may have restarted
        # the attempt since the check above, so the moved copy is checked again
        # and put back if it is no longer a stopped one.
        import uuid  # noqa: PLC0415

        aside = spec_dir.parent.parent / ".replaced" / f"{spec_id}-{uuid.uuid4().hex}"
        old_record = aside.with_name(f"{aside.name}.identity.json")
        aside.parent.mkdir(exist_ok=True)
    base_clone = Path(project_root).expanduser().resolve()
    task_lock.start(spec_dir, aside if replace_old else None)
    if replace_old:
        try:
            repaired = _move_attempt(spec_dir, aside)
        except task_lock.TaskBusyError:
            task_lock.abandon(spec_dir)
            raise
        except OSError as exc:
            task_lock.abandon(spec_dir)
            raise FileExistsError(f"spec_dir already exists: {spec_dir}") from exc
        if not (repaired and _is_replaceable(aside)):
            refusal = _refusal(aside)
            _move_attempt(aside, spec_dir)
            task_lock.abandon(spec_dir)
            if not repaired:  # a new checkout here would drop the registration
                raise task_lock.unlockable(spec_id)
            raise refusal

    try:
        spec_dir.mkdir(parents=True, exist_ok=True)
        for sub in ("context", "tests", "findings", "logs", "memory"):
            (spec_dir / sub).mkdir(exist_ok=True)

        context_dir = spec_dir / "context"
        write_spec_markdown(spec, context_dir)

        # Persist the signed Task Contract where read_task_contract() looks first, so
        # the Planner uses the DECLARED tfactory profile (lanes/frameworks/
        # ac_to_code_map) as authoritative instead of inferring (#71 Phase 3). Only
        # when it actually carries the RFC-0002 markers; otherwise inference stands.
        if isinstance(contract, dict) and (
            "tfactory" in contract or "contract_version" in contract
        ):
            (context_dir / "task_contract.json").write_text(
                json.dumps(contract, indent=2)
            )

        # Route the verify lanes to the build's chosen models. The handoff contract
        # carries them in execution.phase_models (set by AIFactory when the build ran
        # on a non-default provider, e.g. Ollama). get_phase_model — used by the
        # evaluator/planner/qa lanes — reads task_metadata.json, so translate the
        # contract's phase_models into one here. Without this, a verify of an
        # Ollama-built task silently falls back to TFactory's default (sonnet).
        exec_block = contract.get("execution") if isinstance(contract, dict) else None
        phase_models = (
            exec_block.get("phase_models") if isinstance(exec_block, dict) else None
        )
        if isinstance(phase_models, dict) and phase_models:
            pm = {
                k: phase_models[k]
                for k in ("spec", "planning", "coding", "qa", "qa_fixer")
                if isinstance(phase_models.get(k), str)
            }
            if pm:
                (spec_dir / "task_metadata.json").write_text(
                    json.dumps({"isAutoProfile": True, "phaseModels": pm}, indent=2)
                )

        # Materialize the AIFactory build branch as this spec's OWN git worktree, so
        # tests run against the ACTUAL built code (#96) AND concurrent specs can't
        # clobber each other's checkout (#742). The SUT dir the whole pipeline is
        # threaded with becomes the worktree, not the shared clone.
        #
        # Target-mode does the same with ``ref`` or, absent one, origin's default
        # branch (#1404): the shared clone may sit on any leftover branch, so it is
        # never verified as-is. Only a non-git root with no ref (nothing to fetch)
        # stays on the on-disk tree.
        source_sha = ""
        checkout_failed_reason: str | None = None
        source_tree_empty = False
        base_clone = Path(project_root).expanduser()
        sut_dir = base_clone  # non-git target-mode: the on-disk tree
        worktree_path: Path | None = None
        source_ref = source_branch or ref
        if source_ref is None and (base_clone / ".git").exists():
            checkout_failed_reason, default = _default_branch(
                base_clone, git_env=git_env
            )
            source_ref = default or None
        if source_ref:
            worktree_path = spec_dir / ".worktree"
            checkout_failed_reason, source_sha = _add_spec_worktree(
                base_clone, worktree_path, source_ref, spec_id, git_env=git_env
            )
        if not checkout_failed_reason and worktree_path is not None:
            # From here the pipeline resolves the SUT to this spec's private
            # worktree — no other spec shares its HEAD.
            sut_dir = worktree_path
        if not checkout_failed_reason and (
            not sut_dir.is_dir()
            or not any(entry.name != ".git" for entry in sut_dir.iterdir())
        ):
            checkout_failed_reason = (
                "source tree is empty or missing: nothing to verify"
            )
            source_tree_empty = True
        if checkout_failed_reason:
            # An unresolved ref or empty tree cannot be verified safely.
            warnings.append(checkout_failed_reason)

        # source.json: target_paths name the SUT; source_branch records which build
        # was checked out (when supplied). The Triager's PR-status side-effect skips
        # cleanly when there's no sha/repo.
        # RFC-0001 correlation: capture the upstream GitHub issue from the signed
        # contract (provenance.github_issue, or a numeric correlation_key) so the
        # cockpit threads this test task with its PFactory plan + AIFactory build.
        github_issue = None
        if isinstance(contract, dict):
            prov = contract.get("provenance")
            if isinstance(prov, dict) and prov.get("github_issue") is not None:
                github_issue = prov.get("github_issue")
            if github_issue is None:
                corr = contract.get("correlation_key")
                tail = str(corr).rsplit("#", 1)[-1] if corr is not None else ""
                if tail.isdigit():
                    github_issue = int(tail)
        contained = not checkout_failed_reason and _contains(
            base_clone, requested_sha, source_sha
        )
        old_source = source_identity.load(aside, spec_dir) if replace_old else {}
        # An ended run is only given up for another tree that has the named
        # commit; the except below gives it back.
        if replace_old and not _is_stopped(aside):
            if not contained:
                raise HandoverNotTestedError(
                    "the named commit was not tested: it could not be checked "
                    "out from source_branch or ref; the earlier run is "
                    "unchanged, send it again"
                )
            if source_sha == old_source.get("source_sha"):  # tested already
                raise FileExistsError(f"spec_dir already exists: {spec_dir}")

        source = {
            "mode": "spec_ingest",
            "project_id": project_id,
            "spec_id": spec_id,
            "source_format": spec.source_format.value,
            "target_paths": list(target_paths or []),
            "source_branch": source_branch,
            "pr_number": pr_number,
            # The ref the worktree was fetched from (#1404): source_branch, the
            # requested ref, or origin's default branch. None for a non-git root.
            "source_ref": source_ref,
            # The commit the ingest checkout actually landed on ("" when unknown or
            # no ref was fetched). Readers compare it to the worktree HEAD before
            # trusting the tree (#742).
            "source_sha": source_sha,
            # This spec's private git worktree (#742) — the SUT dir every stage
            # resolves to. Null in target-mode / on a failed checkout, where readers
            # fall back to the shared clone's root_path.
            "worktree": (
                str(worktree_path)
                if worktree_path and not checkout_failed_reason
                else None
            ),
            "created_at": _now_iso(),
            "aifactory": {"github_issue": github_issue},
            # The handoff's declared correlation key (#1775). A build-only contract
            # has no RFC-0002 markers, so task_contract.json is not written and the
            # key would otherwise be lost; the readers check it before the issue.
            "correlation_key": _handoff_key(contract)
            or _handoff_key({"correlation_key": correlation_key}),
            # Tenant scoping (#683): service-local metadata, lazily backfilled —
            # readers treat a missing value as "default".
            "tenant": tenant or "default",
            # RFC-0020 3.5 (Factory#366): which git HOST this work is on, and the
            # bare project path. The Triager's PR-comment side-effect is gh-CLI-driven,
            # so it reads `provider` to decide whether it may run at all — a GitLab
            # tenant's verdict is written to disk instead of thrown at `gh`. A missing
            # value reads as github, which is what every spec written before this
            # phase meant.
            "provider": provider_of(repo_ref),
            "repo_slug": project_of(repo_ref) or None,
            # Factory#1960: handed on by the sender, echoed in the completion event.
            "originator": originator or None,
            "agent_identity": agent_identity or None,
        }
        if contained:
            source["requested_sha"] = requested_sha
        if replace_old:
            # A new commit does not restart the correction loop (#1952), and the
            # PR attached after the earlier ingest still gets the verdict.
            for key in (
                "correction_cycle",
                "last_failure_signature",
                "round1_ledger",
                "pr_number",
            ):
                if source.get(key) is None and old_source.get(key) is not None:
                    source[key] = old_source[key]
        # The authority for every later stage (#1825): without it, fail the ingest.
        # Before source.json, so a killed ingest never leaves this attempt beside
        # the replaced one's record.
        try:
            if replace_old:
                record_file = source_identity.record_path(spec_dir)
                with contextlib.suppress(FileNotFoundError):
                    record_file.rename(old_record)
            source_identity.record(
                spec_dir,
                source,
                # The origin is the checkout's: a URL nobody cloned is not (#1828).
                (clone_url if clone_url_cloned else None)
                or source_identity.origin_url(base_clone),
            )
        except (OSError, ValueError):
            if not replace_old:
                _rollback_handover(spec_dir, project_root, spec_id)
            raise
        (context_dir / "source.json").write_text(json.dumps(source, indent=2))
        if (
            not checkout_failed_reason
            and (base_clone / ".git").exists()
            and (
                gate_warning := _snapshot_quality_gate(
                    base_clone, context_dir, git_env=git_env
                )
            )
        ):
            warnings.append(gate_warning)

        status: dict[str, Any] = {
            "task_id": spec_id,
            "project_id": project_id,
            "spec_id": spec_id,
            "mode": "spec_ingest",
            "status": "failed" if checkout_failed_reason else "pending",
            "phase": (
                "source_tree_empty"
                if source_tree_empty
                else "source_checkout_failed"
                if checkout_failed_reason
                else "created"
            ),
            "tenant": tenant or "default",
            "lane_progress": dict.fromkeys(_MVP_LANES, "pending"),
            # What this run verifies (#1404); source_sha is also the verdict commit.
            "source_ref": source_ref,
            "source_sha": source_sha,
            "created_at": _now_iso(),
            "updated_at": _now_iso(),
        }
        # The RFC-0001 correlation key, threaded from the contract AIFactory already
        # sends (#964 puts it at provenance.github_issue). Ingest accepted the
        # contract and never read this field, so every verify task was created with
        # no key to join on.
        #
        # The consequence is invisible until someone looks for evidence: TFactory's
        # completion event has nothing to correlate, so CFactory's work item keeps
        # whichever tfactory slice it last had. Observed live -- work item 561 had
        # aifactory=spec 160 and tfactory=spec 150, TEN specs stale, so the portal
        # requested spec 160's screenshots under spec 150 and every image 404'd. The
        # browser lane had produced them correctly and TFactory served them correctly.
        _corr = _correlation_from_contract(contract)
        if _corr is not None:
            status["correlation_key"] = _corr
        if checkout_failed_reason:
            status["source_checkout_error"] = checkout_failed_reason
            status["verify"] = "not_run"
            status["failure_kind"] = "environment"
        from agents.workspace_status import owe_completion  # noqa: PLC0415

        owe_completion(status, None)
        if replace_old:
            _carry_previous_run(aside, spec_dir, status)
        write_json_atomic(_status_file(project_id, spec_id, root), status)
    except BaseException:
        # A failed write gives the old attempt back, so it can be retried.
        if replace_old:
            try:
                _recover(spec_dir, project_root, git_env)
            except Exception:
                # The marker stays: the next ingest repeats the recovery.
                logging.getLogger(__name__).exception(
                    "old attempt %r not given back; it is in %s", spec_id, aside
                )
        raise
    task_lock.finish(spec_dir)
    if replace_old:
        _git_worktree(base_clone, "prune")  # the discarded attempt's registration

    planner_scheduled = False
    planner_reason = (
        "checkout_failed" if checkout_failed_reason else "auto_plan_disabled"
    )
    if schedule and not checkout_failed_reason:
        try:
            from agents.planner import schedule_planner

            task = schedule_planner(
                spec_dir=spec_dir,
                project_dir=sut_dir,
                mode="initial",
            )
            planner_scheduled = task is not None
        except ImportError as exc:
            planner_reason = "scheduler_failed"
            warnings.append(
                f"planner module not importable — task stays at status=pending: {exc}"
            )
        except Exception as exc:  # noqa: BLE001 — don't let a scheduling error
            planner_reason = "scheduler_failed"
            # silently leave the spec at pending; surface it (TFactory #347).
            import logging as _lg

            _lg.getLogger(__name__).error(
                "schedule_planner failed for %s: %r", spec_id, exc, exc_info=exc
            )
            warnings.append(f"planner scheduling failed: {exc}")

    return {
        "spec_dir": str(spec_dir),
        "source_format": spec.source_format.value,
        "ac_count": len(spec.criteria),
        "status": "failed" if checkout_failed_reason else "pending",
        "planner_scheduled": planner_scheduled,
        **({"planner_reason": planner_reason} if not planner_scheduled else {}),
        "warnings": warnings,
        "source_sha": source_sha,
        "repo_slug": project_of(repo_ref) or None,
    }


def _setup_error(exc: Exception) -> str:
    """A SnapshotError keeps its own message; an I/O or JSON fault is named (#1789)."""
    if isinstance(exc, SnapshotError):
        return str(exc)
    return f"handover setup failed: {type(exc).__name__}: {exc}"


def _abandon_if_gone(spec_dir: Path) -> None:
    """Drop the marker only if a rollback, which ignores errors, took the folder."""
    if not spec_dir.exists():
        task_lock.abandon(spec_dir)


def _refusing_busy(
    handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
) -> Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]:
    """Answer a busy or unfinished task with the reason, as a tool error."""

    @functools.wraps(handler)
    async def guarded(args: dict[str, Any]) -> dict[str, Any]:
        try:
            return await handler(args)
        except task_lock.TaskBusyError as exc:
            return _format_error(str(exc))

    return guarded


def _rollback_handover(spec_dir: Path, root_path: str, spec_id: str) -> None:
    """Remove a half-made handover workspace (#1789). Best-effort.

    A worktree this attempt added is unregistered and its per-spec ref deleted.
    """
    worktree = spec_dir / ".worktree"
    if not (worktree / ".git").exists():
        shutil.rmtree(spec_dir, ignore_errors=True)
        return
    base_clone = Path(root_path).expanduser()
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")
    }
    for args in (
        ("worktree", "remove", "--force", str(worktree)),
        ("update-ref", "-d", f"refs/tfactory/specs/{spec_id}"),
    ):
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(  # noqa: S603 - fixed argv; spec_id is a spec dir name
                ["git", "-C", str(base_clone), *args],  # noqa: S607 - git from PATH
                check=False,
                capture_output=True,
                timeout=60,
                cwd=str(base_clone),
                env=env,
            )
    shutil.rmtree(spec_dir, ignore_errors=True)


def _pin_handover_worktree(
    spec_dir: Path,
    project_entry: dict[str, Any],
    branch: str,
    spec_id: str,
    sha_at_handover: str | None,
) -> tuple[str | None, Path]:
    """Pin the handover worktree to ``sha_at_handover`` and update ``source.json``."""
    worktree = spec_dir / ".worktree"
    if not sha_at_handover:
        return (
            f"could not resolve commit sha_at_handover for branch {branch!r}",
            worktree,
        )
    base_clone = Path(project_entry.get("root_path", ".")).expanduser()
    wt_warning, _wt_sha = _add_spec_worktree(
        base_clone,
        worktree,
        branch,
        spec_id,
        sha=sha_at_handover,
    )
    if wt_warning is not None:
        return wt_warning, worktree
    source_path = spec_dir / "context" / "source.json"
    source_data = json.loads(source_path.read_text(encoding="utf-8"))
    source_data["source_sha"] = sha_at_handover
    source_data["source_branch"] = branch
    source_path.write_text(json.dumps(source_data, indent=2), encoding="utf-8")
    return None, worktree


# ---------------------------------------------------------------------------
# Tool factory
# ---------------------------------------------------------------------------


def create_task_control_tools() -> list:
    """Create the seven TFactory MVP task-control tools.

    Returns a list of tool functions decorated with ``@tool`` from
    ``claude_agent_sdk``. The standalone MCP server passes this list
    to ``create_sdk_mcp_server`` to publish them over stdio.
    """
    if not SDK_TOOLS_AVAILABLE:
        return []

    tools: list = []

    # ── task_create_and_run ──────────────────────────────────────────────

    @tool(
        "task_create_and_run",
        "Create a TFactory task for an AIFactory spec and (eventually) "
        "kick off the autonomous test-generation pipeline. At MVP the task "
        "is recorded with status=pending; the pipeline runs once the "
        "Planner/Generator/Executor/Evaluator/Triager agents land "
        "(Tasks 5-8). Returns the new task_id, portal_url, and "
        "workspace spec_dir path.",
        {
            "type": "object",
            "properties": {
                "project_id": {
                    "type": "string",
                    "description": "Project ID (from project_list / project_create)",
                },
                "spec_id": {
                    "type": "string",
                    "description": "AIFactory spec ID — the spec_dir under ~/.aifactory/workspaces/{project_id}/specs/{spec_id}/ that the Planner will read read-only",
                },
                "branch": {
                    "type": "string",
                    "description": "Git branch containing the completed feature code",
                },
                "base_ref": {
                    "type": "string",
                    "description": "Base ref to diff against (typically the PR base, e.g. main)",
                },
                "repo": {
                    "type": "string",
                    "description": _REPO_DESC,
                },
                "pr_number": {
                    "type": "integer",
                    "description": (
                        "Optional PR number the verdict is posted back to; "
                        "needs branch or ref"
                    ),
                },
                "spec_text": {
                    "type": "string",
                    "description": _SPEC_TEXT_DESC,
                },
                "confirm": {
                    "type": "boolean",
                    "default": False,
                    "description": "Pass true to actually create the workspace. If false, returns a preview without side effects.",
                },
                "visual_inspection": {
                    "type": "object",
                    "description": "Optional (#170). When the handover enables a visual inspection, pass {enabled: true, target: <visual target name>, flow: <what to inspect>}. The browser lane then records + packages an automated-test/ run with screenshots + a human report. Omit (or enabled:false) for a normal task.",
                    "properties": {
                        "enabled": {"type": "boolean", "default": False},
                        "target": {
                            "type": "string",
                            "description": "Name of a visual target in .tfactory.yml",
                        },
                        "flow": {
                            "type": "string",
                            "description": "What to inspect (the user flow / acceptance focus)",
                        },
                    },
                },
            },
            "required": ["project_id", "spec_id", "branch", "base_ref"],
        },
    )
    @_refusing_busy
    async def task_create_and_run(args: dict[str, Any]) -> dict[str, Any]:  # noqa: PLR0915
        project_id = args["project_id"]
        spec_id = args["spec_id"]
        branch = args["branch"]
        base_ref = args["base_ref"]
        confirm = bool(args.get("confirm", False))
        # Visual Inspection opt-in (#170 / P5): the handover asks "enable visual
        # inspection?"; when enabled, {enabled, target, flow} threads to the
        # workspace so the browser lane records + packages an automated-test/ run.
        visual_inspection = args.get("visual_inspection") or {}

        if (err := _verify_args_error(args)) or _cluster_mode():
            return (
                _format_error(err)
                if err
                else await _cluster_create(args, from_spec=False)
            )

        projects = {"projects": _visible_local_projects()}
        project_entry = next(
            (p for p in projects["projects"] if p.get("id") == project_id),
            None,
        )
        if project_entry is None:
            return _format_error(
                f"unknown project_id: {project_id!r}. Run project_list to see registered projects "
                f"or project_create to register one."
            )

        task_id = spec_id  # MVP: 1:1 mapping
        spec_dir = _spec_dir(project_id, task_id)

        if not confirm:
            return _format_json(
                {
                    "preview": True,
                    "would_create": str(spec_dir),
                    "project_id": project_id,
                    "spec_id": spec_id,
                    "branch": branch,
                    "base_ref": base_ref,
                    "hint": "Re-run with confirm=true to create the workspace.",
                }
            )

        with task_lock.task_lock(spec_dir):
            _recover(spec_dir, project_entry.get("root_path", "."))
            if spec_dir.exists():
                return _format_error(
                    f"spec_dir already exists: {spec_dir}. Use task_rerun to re-execute a lane "
                    f"against an existing task."
                )
            task_lock.start(spec_dir)

            spec_dir.mkdir(parents=True, exist_ok=True)
            for sub in ("context", "tests", "findings", "logs", "memory"):
                (spec_dir / sub).mkdir(exist_ok=True)

            # Snapshot the AIFactory spec into context/ (Task 3, #4). If the
            # snapshot itself fails (missing source dir), unwind the workspace
            # we just created so a retry isn't blocked by the "already exists"
            # guard above.
            snapshot_warnings: list[str] = []
            setup_err: str | None = None
            worktree = spec_dir / ".worktree"
            if snapshot_aifactory_spec is None:
                setup_err = (
                    f"snapshotter not importable in this environment — cannot resolve "
                    f"commit for branch {branch!r}"
                )
            else:
                try:
                    snap = snapshot_aifactory_spec(
                        project_id=project_id,
                        spec_id=spec_id,
                        branch=branch,
                        base_ref=base_ref,
                        project_root_path=project_entry.get("root_path"),
                        dest_spec_dir=spec_dir,
                    )
                    snapshot_warnings = list(snap.warnings)
                    setup_err, worktree = _pin_handover_worktree(
                        spec_dir,
                        project_entry,
                        branch,
                        spec_id,
                        snap.sha_at_handover,
                    )
                    if setup_err is None:
                        source_identity.record(
                            spec_dir,
                            snap.to_dict()
                            | {
                                "source_branch": branch,
                                "source_sha": snap.sha_at_handover,
                            },
                            project_entry.get("clonedFrom")
                            or source_identity.origin_url(
                                project_entry.get("root_path", ".")
                            ),
                        )
                except (SnapshotError, OSError, ValueError, TypeError) as exc:
                    setup_err = _setup_error(exc)

            if setup_err is not None:
                # Roll back the partial workspace so the user can fix and retry.
                _rollback_handover(
                    spec_dir, project_entry.get("root_path", "."), spec_id
                )
                _abandon_if_gone(spec_dir)
                return _format_error(setup_err)

            # task.md — agent-readable handover payload
            (spec_dir / "task.md").write_text(
                f"# TFactory task\n\n"
                f"- project_id: {project_id}\n"
                f"- spec_id: {spec_id}\n"
                f"- branch: {branch}\n"
                f"- base_ref: {base_ref}\n"
                f"- created_at: {_now_iso()}\n\n"
                f"## Source\n\n"
                f"This task tests the AIFactory spec at "
                f"`~/.aifactory/workspaces/{project_id}/specs/{spec_id}/`.\n"
                f"The Planner agent (Task 5) reads that snapshot and emits a "
                f"lane-tagged `test_plan.json` under this workspace.\n"
            )

            # Visual Inspection metadata (#170 / P5) — written only when opted in,
            # so the default path is untouched. The run path (P4) reads this to
            # drive the browser lane against the named target + package the result.
            vi_enabled = write_visual_inspection_meta(spec_dir, visual_inspection)

            # status.json — lifecycle state
            status = {
                "task_id": task_id,
                "project_id": project_id,
                "spec_id": spec_id,
                "branch": branch,
                "base_ref": base_ref,
                "status": "pending",
                "phase": "created",
                "lane_progress": dict.fromkeys(_MVP_LANES, "pending"),
                "visual_inspection": vi_enabled,
                "created_at": _now_iso(),
                "updated_at": _now_iso(),
            }
            write_json_atomic(_status_file(project_id, task_id), status)
            task_lock.finish(spec_dir)

        # Auto-fire the Planner (Task 5, #6). Skipped when
        # TFACTORY_AUTO_PLAN=0 (used by tests + the manual CLI path).
        # Errors inside the planner do NOT raise here — they show up in
        # status.json as status=planner_failed. See planner.run_planner.
        planner_scheduled = False
        planner_reason = "auto_plan_disabled"
        try:
            from agents.planner import schedule_planner

            task = schedule_planner(
                spec_dir=spec_dir,
                project_dir=worktree,
                mode="initial",
            )
            planner_scheduled = task is not None
        except ImportError as exc:
            planner_reason = "scheduler_failed"
            # planner module not importable (e.g. minimal venv without SDK
            # transitive deps); leave status=pending and surface a warning.
            snapshot_warnings.append(
                f"planner module not importable — task stays at status=pending: {exc}"
            )
        except Exception as exc:  # noqa: BLE001 — don't silently leave pending
            planner_reason = "scheduler_failed"
            import logging as _lg

            _lg.getLogger(__name__).error(
                "schedule_planner failed for %s: %r", task_id, exc, exc_info=exc
            )
            snapshot_warnings.append(f"planner scheduling failed: {exc}")

        return _format_json(
            {
                "task_id": task_id,
                "project_id": project_id,
                "spec_dir": str(spec_dir),
                "portal_url": _portal_url(task_id),
                "tree": "local",
                "status": "pending",
                "snapshot_warnings": snapshot_warnings,
                "planner_scheduled": planner_scheduled,
                **({"planner_reason": planner_reason} if not planner_scheduled else {}),
                "note": (
                    "Workspace created + AIFactory spec snapshotted into context/. "
                    "Pipeline execution (planner + generators + executor + evaluator + triager) "
                    "wires up in Tasks 5-8."
                ),
            }
        )

    tools.append(task_create_and_run)

    # ── task_create_from_spec (WS2 / #40 — no-AIFactory front door) ───────

    @tool(
        "task_create_from_spec",
        "Create a TFactory task from a raw acceptance-criteria spec "
        "(markdown / Gherkin .feature / EARS) WITHOUT an AIFactory branch — "
        "the no-AIFactory front door. Ingests the spec, writes the canonical "
        "context/aifactory_spec.md, and kicks off the Planner. Use this when "
        "you want tests for a spec/feature file rather than a finished branch.",
        {
            "type": "object",
            "properties": {
                "project_id": {
                    "type": "string",
                    "description": "Project ID (from project_list / project_create)",
                },
                "spec_id": {
                    "type": "string",
                    "description": "A new task/spec ID for this ingestion (becomes the workspace spec_dir name)",
                },
                "spec_text": {
                    "type": "string",
                    "description": "The raw acceptance-criteria text (markdown, Gherkin .feature, or EARS)",
                },
                "format": {
                    "type": "string",
                    "enum": ["markdown", "gherkin", "ears"],
                    "description": "Optional format hint; auto-detected from content when omitted",
                },
                "target_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional repo-relative files/modules under test (target-mode; there's no branch diff)",
                },
                "ref": {
                    "type": "string",
                    "description": (
                        "Optional branch, tag or commit to verify; fetched into a "
                        "per-run worktree. Defaults to the remote's default branch."
                    ),
                },
                "repo": {
                    "type": "string",
                    "description": _REPO_DESC,
                },
                "pr_number": {
                    "type": "integer",
                    "description": (
                        "Optional PR number the verdict is posted back to; "
                        "needs branch or ref"
                    ),
                },
                "branch": {
                    "type": "string",
                    "description": "Alias of ref: the branch to verify",
                },
                "confirm": {
                    "type": "boolean",
                    "default": False,
                    "description": "Pass true to actually create the workspace. If false, returns a preview.",
                },
            },
            "required": ["project_id", "spec_id", "spec_text"],
        },
    )
    async def task_create_from_spec(args: dict[str, Any]) -> dict[str, Any]:
        project_id = args["project_id"]
        spec_id = args["spec_id"]
        spec_text = args["spec_text"]
        fmt = args.get("format")
        target_paths = args.get("target_paths") or []
        confirm = bool(args.get("confirm", False))

        ref = args.get("ref") or args.get("branch")
        if (err := _verify_args_error(args)) or _cluster_mode():
            return (
                _format_error(err)
                if err
                else await _cluster_create(args, from_spec=True)
            )

        projects = {"projects": _visible_local_projects()}
        project_entry = next(
            (p for p in projects["projects"] if p.get("id") == project_id),
            None,
        )
        if project_entry is None:
            return _format_error(
                f"unknown project_id: {project_id!r}. Run project_list / project_create first."
            )

        spec_dir = _spec_dir(project_id, spec_id)
        if not confirm:
            return _format_json(
                {
                    "preview": True,
                    "would_create": str(spec_dir),
                    "project_id": project_id,
                    "spec_id": spec_id,
                    "format": fmt or "auto-detect",
                    "target_paths": target_paths,
                    "hint": "Re-run with confirm=true to ingest the spec + start the pipeline.",
                }
            )

        try:
            result = create_spec_ingest_workspace(
                project_id=project_id,
                spec_id=spec_id,
                spec_text=spec_text,
                fmt=fmt,
                target_paths=target_paths,
                project_root=project_entry.get("root_path", "."),
                ref=ref,
                pr_number=args.get("pr_number"),
                clone_url=project_entry.get("clonedFrom"),
            )
        except (FileExistsError, ValueError) as exc:
            return _format_error(str(exc))

        return _format_json(
            {
                "task_id": spec_id,
                "project_id": project_id,
                "spec_id": spec_id,
                "spec_dir": result["spec_dir"],
                "source_format": result["source_format"],
                "ac_count": result["ac_count"],
                "planner_scheduled": result["planner_scheduled"],
                **(
                    {"planner_reason": result.get("planner_reason")}
                    if not result["planner_scheduled"]
                    else {}
                ),
                "warnings": result["warnings"],
                "portal_url": _portal_url(spec_id),
                "tree": "local",
            }
        )

    tools.append(task_create_from_spec)

    # ── task_status ──────────────────────────────────────────────────────

    @tool(
        "task_status",
        "Get the lifecycle state of a TFactory task: status, current phase, "
        "per-lane progress, branch, base_ref, timestamps. Cheap; safe to poll.",
        {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "TFactory task ID"},
                "project_id": {
                    "type": "string",
                    "description": _PID_DESC,
                },
            },
            "required": ["task_id"],
        },
    )
    async def task_status(args: dict[str, Any]) -> dict[str, Any]:
        task_id = args["task_id"]
        if _cluster_mode():
            return await _cluster_get(args, None)
        located, err = _locate_local(args)
        if located is None:
            return _format_error(err or "unknown task_id")
        project_id, spec_id = located
        status = _load_status(project_id, spec_id)
        if status is None:
            return _format_error(
                f"task {task_id!r} has no status.json — workspace likely corrupted"
            )
        # Derived on read, like the portal detail view, so it cannot go stale:
        # after evaluator_failed the stored value is still the creation seed
        # (#1369, #1259). A failure keeps the stored value.
        try:
            from agents.lane_progress import derive_lane_progress  # noqa: PLC0415

            live = derive_lane_progress(_spec_dir(project_id, spec_id))
        except Exception:  # noqa: BLE001 - additive, never breaks the tool
            import logging as _lg  # noqa: PLC0415

            _lg.getLogger(__name__).warning(
                "lane_progress derivation failed; serving the stored value",
                exc_info=True,
            )
            live = None
        if live is not None:
            status["lane_progress"] = live
        status["tree"] = "local"
        return _format_json(status)

    tools.append(task_status)

    # ── task_list ────────────────────────────────────────────────────────

    @tool(
        "task_list",
        "List TFactory tasks. Optionally filter by project_id or status. "
        "Returns lean entries (task_id, project_id, status, phase, created_at, updated_at).",
        {
            "type": "object",
            "properties": {
                "project_id": {
                    "type": "string",
                    "description": "Optional project filter",
                },
                "status": {
                    "type": "string",
                    "description": "Optional status filter (e.g. pending, running, done, failed)",
                },
                "limit": {
                    "type": "integer",
                    "default": 50,
                    "description": "Max results",
                },
            },
        },
    )
    async def task_list(args: dict[str, Any]) -> dict[str, Any]:
        project_filter = args.get("project_id")
        status_filter = args.get("status")
        limit = int(args.get("limit", 50))

        if _cluster_mode():
            return await _cluster_task_list(project_filter, status_filter, limit)

        results: list[dict[str, Any]] = []
        workspaces_root = _workspace_root() / "workspaces"
        if workspaces_root.exists():
            for project_dir in sorted(workspaces_root.iterdir()):
                if not project_dir.is_dir() or not _local_project_allowed(
                    project_dir.name
                ):
                    continue
                if project_filter and project_dir.name != project_filter:
                    continue
                specs_dir = project_dir / "specs"
                if not specs_dir.exists():
                    continue
                for spec_dir in sorted(specs_dir.iterdir()):
                    if not spec_dir.is_dir():
                        continue
                    status = _load_status(project_dir.name, spec_dir.name)
                    if not status:
                        continue
                    if status_filter and status.get("status") != status_filter:
                        continue
                    results.append(
                        {
                            "task_id": status.get("task_id"),
                            "project_id": status.get("project_id"),
                            "status": status.get("status"),
                            "phase": status.get("phase"),
                            "created_at": status.get("created_at"),
                            "updated_at": status.get("updated_at"),
                        }
                    )
                    if len(results) >= limit:
                        break
                if len(results) >= limit:
                    break

        return _format_json({"count": len(results), "tasks": results})

    tools.append(task_list)

    # ── project_list ─────────────────────────────────────────────────────

    @tool(
        "project_list",
        "List AIFactory projects registered with TFactory. Each project "
        "maps to a local AIFactory checkout the user wants to hand specs over from.",
        {"type": "object", "properties": {}},
    )
    async def project_list(args: dict[str, Any]) -> dict[str, Any]:
        if _cluster_mode():
            projects = await _cluster_list("/api/projects")
            if not isinstance(projects, list):
                return dict(projects)  # the error envelope
            return _format_json(
                {"count": len(projects), "projects": projects, "tree": "cluster"}
            )
        data = {"projects": _visible_local_projects()}
        return _format_json(
            {"count": len(data["projects"]), "projects": data["projects"]}
        )

    tools.append(project_list)

    # ── project_create ───────────────────────────────────────────────────

    @tool(
        "project_create",
        "Register an AIFactory project with TFactory. id is the AIFactory "
        "project id (a UUID); a new project with any other id is refused, so "
        "put a readable label in name. "
        "root_path points at the local checkout where the feature branch lives.",
        {
            "type": "object",
            "properties": {
                "id": {
                    "type": "string",
                    "description": "AIFactory project id: a lowercase hyphenated UUID",
                },
                "name": {
                    "type": "string",
                    "description": "Human-readable project name",
                },
                "root_path": {
                    "type": "string",
                    "description": "Absolute path to the local checkout",
                },
            },
            "required": ["id", "name", "root_path"],
        },
    )
    async def project_create(args: dict[str, Any]) -> dict[str, Any]:
        missing = [k for k in ("id", "name", "root_path") if not args.get(k)]
        if missing:
            return _format_error(
                f"project_create requires {', '.join(missing)}. Provide id "
                "(matches the AIFactory project_id), name, and root_path "
                "(absolute path to the local checkout where the feature branch lives)."
            )
        pid = args["id"]
        name = args["name"]
        root_path = args["root_path"]

        data = _load_projects()
        if any(p.get("id") == pid for p in data["projects"]):
            return _format_error(f"project_id already registered: {pid!r}")
        # Only for new records: a readable id could be mistaken for a name (#1660).
        if not (isinstance(pid, str) and _UUID_IN.fullmatch(pid)):
            return _format_error(
                f"project_id must be a UUID, got {pid!r}: any other id could be "
                "mistaken for a project name. Pass the AIFactory project id "
                "(lowercase, hyphenated) as id and put the readable label in name."
            )
        # A renamed project's old name is never issued again (#1660).
        old_names = {
            _name_key(a) for p in data["projects"] for a in p.get("aliases") or ()
        }
        if _name_key(name) in old_names:
            return _format_error("Project name is already taken")
        if _UUID_IN.search(_name_key(name)):
            return _format_error("Project name must not contain a project id")

        entry = {
            "id": pid,
            "org_id": _principal_org(),
            "name": name,
            "root_path": str(Path(root_path).expanduser()),
            "created_at": _now_iso(),
        }
        data["projects"].append(entry)
        _save_projects(data)
        return _format_json(entry)

    tools.append(project_create)

    # ── report_get ───────────────────────────────────────────────────────

    @tool(
        "report_get",
        "Fetch a task's final report. Format is 'md' (default, human-readable) "
        "or 'json' (machine-readable). Reports are populated by the Triager "
        "(Task 8) at the end of the pipeline.",
        {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "TFactory task ID"},
                "project_id": {
                    "type": "string",
                    "description": _PID_DESC,
                },
                "format": {
                    "type": "string",
                    "enum": ["md", "json"],
                    "default": "md",
                    "description": "Report format",
                },
            },
            "required": ["task_id"],
        },
    )
    async def report_get(args: dict[str, Any]) -> dict[str, Any]:
        task_id = args["task_id"]
        fmt = args.get("format", "md")
        if fmt not in ("md", "json"):
            return _format_error(f"format must be 'md' or 'json'; got {fmt!r}")
        if _cluster_mode():
            return await _cluster_get(args, fmt)
        located, err = _locate_local(args)
        if located is None:
            return _format_error(err or "unknown task_id")
        project_id, spec_id = located
        spec_dir = _spec_dir(project_id, spec_id)
        filename = "triage_report.md" if fmt == "md" else "triage_report.json"
        # The Triager writes findings/triage_report.{md,json}. Prefer that;
        # fall back to the legacy report.{md,json} at the spec-dir root for
        # any pre-Triager-wiring workspaces.
        report_path = spec_dir / "findings" / filename
        if not report_path.exists():
            legacy = spec_dir / ("report.md" if fmt == "md" else "report.json")
            if legacy.exists():
                report_path = legacy
            else:
                return _format_error(
                    f"no {fmt} report for task {task_id!r} yet — the Triager (Task 8) hasn't run"
                )
        return _format_json(
            {
                "task_id": task_id,
                "format": fmt,
                "path": str(report_path),
                "body": report_path.read_text(),
                "tree": "local",
            }
        )

    tools.append(report_get)

    # ── task_rerun ───────────────────────────────────────────────────────

    @tool(
        "task_rerun",
        "Re-execute a previously-run task against its existing context "
        "snapshot. Resets the named lane to pending and re-fires the Planner, "
        "which auto-chains the rest of the pipeline (gen → executor → "
        "evaluator → triager). Lane must be one of the v0.2 lit lanes.",
        {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "TFactory task ID"},
                "project_id": {
                    "type": "string",
                    "description": _PID_DESC,
                },
                "lane": {
                    "type": "string",
                    "default": "unit",
                    "description": (
                        "Lane to reset before the rerun (v0.2 lit lanes). "
                        "With TFACTORY_API_URL leave it out."
                    ),
                },
            },
            "required": ["task_id"],
        },
    )
    async def task_rerun(args: dict[str, Any]) -> dict[str, Any]:
        task_id = args["task_id"]
        lane = args.get("lane", "unit")
        # v0.1 alias compatibility — accept old names with a silent remap
        lane = _V01_LANE_ALIASES.get(lane, lane)
        if lane not in _MVP_LANES:
            return _format_error(
                f"lane {lane!r} not supported in v0.2 — lit lanes are {list(_MVP_LANES)}. "
                f"SAST/DAST/Fuzz are out of scope (see Decision 2)."
            )
        if _cluster_mode():
            return await _cluster_rerun(args, lane)
        located, err = _locate_local(args)
        if located is None:
            return _format_error(err or "unknown task_id")
        project_id, spec_id = located
        # Reset the lane + status and re-fire the pipeline via the shared core
        # (also used by the inbound AIFactory completion webhook, epic #182).
        try:
            from agents.handback.rerun import (
                PlannerBusyError,
                RerunRefusedError,
                refuse_while_verify_job_runs,
                rerun_pipeline,
                spec_dir_for,
            )

            spec_dir = spec_dir_for(project_id, spec_id)
            with task_lock.writer_lock(spec_dir):
                await refuse_while_verify_job_runs(spec_dir)
                result = rerun_pipeline(project_id, spec_id, lane=lane, locked=True)
        except FileNotFoundError:
            return _format_error(f"task {task_id!r} has no status.json")
        except (PlannerBusyError, RerunRefusedError, task_lock.TaskBusyError) as exc:
            return _format_error(str(exc))

        result["task_id"] = task_id  # preserve the MCP tool's bare-id contract
        result["note"] = _rerun_note(result["planner_scheduled"])
        return _format_json(result)

    tools.append(task_rerun)

    return tools
