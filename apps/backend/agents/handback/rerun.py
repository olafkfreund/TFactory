"""Pipeline rerun core — shared by the ``task_rerun`` MCP tool and the inbound
AIFactory completion webhook (epic #182, the automatic fail→handback→fix→re-test
loop).

Resets a TFactory task's lane + status to ``pending`` and re-fires the Planner,
which auto-chains Gen-Functional → Executor → Evaluator → Triager through the
``TFACTORY_AUTO_*`` gated ``schedule_<next>`` calls. ``schedule_planner`` runs the
Planner in-process as an ``asyncio`` task (``asyncio.create_task``), so this is
callable from any running event loop — the MCP tool *and* a FastAPI request
handler — without spawning a subprocess.

Self-contained path helpers (stdlib only) so importing this stays cheap and
avoids a circular import with ``task_control`` (which calls into here).
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import time
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agents import evaluation_files, source_identity, task_lock
from agents.workspace_status import worker_ref_lock
from core.file_utils import write_json_atomic

_DEFAULT_ROOT = Path.home() / ".tfactory"


def _workspace_root(root: Path | None = None) -> Path:
    """Resolve the TFactory workspace root. Explicit arg > env > default."""
    if root is not None:
        return root
    env = os.environ.get("TFACTORY_WORKSPACE_ROOT")
    return Path(env).expanduser() if env else _DEFAULT_ROOT


def spec_dir_for(project_id: str, spec_id: str, root: Path | None = None) -> Path:
    """Absolute path to a task's spec directory."""
    return _workspace_root(root) / "workspaces" / project_id / "specs" / spec_id


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class RerunRefusedError(RuntimeError):
    """A rerun that cannot succeed; raised before anything is written."""

    def __init__(self, reason: str) -> None:
        # Server-authored text that routes may return, unlike str(exc).
        self.reason = reason
        super().__init__(reason)


class NoBaseCloneError(RerunRefusedError):
    """A spec has no worktree of its own and its project has no base clone."""

    def __init__(self, project_id: str) -> None:
        super().__init__(_no_base_clone(project_id))


class NoSourceRevisionError(RerunRefusedError):
    """The criteria name a test file, but no source revision is recorded."""


def _revision_refusal(spec_dir: Path, *, fix: bool = False) -> str | None:
    """Why the planner would refuse this task's source suite, or ``None``.

    The planner makes the same check, but only after a paid model call (#1849).
    With ``fix`` an existing record is enough: the fix supplies its revision.
    """
    from agents import source_suite  # noqa: PLC0415

    try:
        needed = bool(source_suite.required_suites(spec_dir))
    except (OSError, ValueError):
        return "this task's acceptance criteria cannot be read; create a new task"
    if not needed:
        return None
    try:
        if not (fix and not source_identity.load(spec_dir).get("identity_missing")):
            source_suite.pinned_revision(spec_dir)
    except ValueError:
        return (
            "this task has no recorded source revision, which its acceptance "
            "criteria need; create a new task from the same spec"
        )
    return None


def _no_base_clone(project_id: str) -> str:
    return (
        f"no base clone for project {project_id!r}: projects.json is unreadable, "
        "does not list it, or lists it without a path"
    )


def _project_root(project_id: str, root: Path | None = None) -> Path | None:
    """The AIFactory project's checkout path, from projects.json.

    ``None`` when the registry is unreadable, does not list the project, or
    lists it without a path: the server's own directory is never a base clone
    (#1798).
    """
    # Shared reader, not a second one: this used to assume the
    # ``{"projects": [...]}`` envelope and so resolved EVERY project to "."
    # against the map-shaped file the web-server writes — silently running the
    # rerun in the wrong tree instead of failing.
    from agents.tools_pkg.tools.task_control import (  # noqa: PLC0415
        ProjectsFileError,
        _load_projects,
    )

    try:
        data = _load_projects(_workspace_root(root))
    except ProjectsFileError:
        return None
    for p in data["projects"]:
        if p.get("id") == project_id:
            root_path = p.get("root_path")
            return Path(root_path).expanduser() if root_path else None
    return None


def _rerun_sut_dir(spec_dir: Path, project_id: str, root: Path | None = None) -> Path:
    """The SUT directory a rerun should verify against.

    The original ingest materialized this spec's build as its OWN git worktree at
    ``<spec_dir>/.worktree`` (#742). A rerun must resolve to THAT worktree, not
    the shared project clone (``root_path``) whose HEAD another spec may now own —
    otherwise the rerun re-introduces the exact cross-spec leak worktrees fixed.
    Falls back to the shared clone when the worktree is absent (target-mode
    ingest, or a worktree GC'd / lost to a pod roll) — no worse than before #742.
    """
    if reason := _revision_refusal(spec_dir):
        raise NoSourceRevisionError(reason)
    worktree = spec_dir / ".worktree"
    if worktree.is_dir():
        return worktree
    base = _project_root(project_id, root)
    if base is None:
        raise NoBaseCloneError(project_id)
    return base


def _git_head(worktree: Path) -> str:
    """Return the HEAD commit SHA of ``worktree``, or ``""`` if unreadable."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")
    }
    try:
        out = subprocess.run(  # noqa: S603
            ["git", "-C", str(worktree), "rev-parse", "HEAD"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def _update_json_file(path: Path, updates: dict[str, Any]) -> None:
    """Merge ``updates`` into a JSON object file, creating parent dirs if needed."""
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    data: dict[str, Any] = raw if isinstance(raw, dict) else {}
    data.update(updates)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def advance_to_fix(  # noqa: PLR0913 - optional git_env keyword
    spec_dir: Path,
    project_id: str,
    head_sha: str,
    branch: str,
    root: Path | None = None,
    *,
    git_env: dict[str, str] | None = None,
) -> str | None:
    """Move ``spec_dir/.worktree`` onto a fixer commit and update spec metadata.

    ``git_env`` is extra environment for the git subprocesses only: the caller's
    credential for fetching the commit from a private repository (#1797).

    Returns ``None`` on success or a short failure reason string. Never touches
    the shared project clone's checkout; a missing ``.worktree`` (startup GC,
    #1795) is rebuilt on the fixer commit.
    """
    from agents.handback.send import _tested_sha  # noqa: PLC0415

    if reason := _revision_refusal(spec_dir, fix=True):
        return reason

    worktree = spec_dir / ".worktree"
    old = (_git_head(worktree) if worktree.is_dir() else "") or _tested_sha(spec_dir)
    base_clone = _project_root(project_id, root)
    if base_clone is None:
        return _no_base_clone(project_id)

    from agents.tools_pkg.tools.task_control import (  # noqa: PLC0415
        _add_spec_worktree,
    )

    # Refuse before the checkout moves: update() below would refuse after it.
    try:
        source_identity.read_for_update(spec_dir)
    except source_identity.IdentityMismatchError as exc:
        return exc.detail

    warning, _ = _add_spec_worktree(
        base_clone,
        worktree,
        branch,
        spec_dir.name,
        sha=head_sha,
        git_env=git_env,
    )
    if warning is not None:
        return warning
    # Another commit now. A correction that is refused next sends its event without
    # a rerun: no deploy result for it, but the last verdicts keep their evidence.
    (spec_dir / "findings" / "deploy_verification.json").unlink(missing_ok=True)

    from agents.handback.change_guard import resolve_base_sha  # noqa: PLC0415

    base_sha, base_kind = resolve_base_sha(spec_dir)
    identity = {"source_sha": head_sha, "source_branch": branch}
    # The Triager prefers ``branch``, so a recorded one moves with the fix.
    if source_identity.load(spec_dir).get("branch"):
        identity["branch"] = branch
    extra = {}
    if base_sha is not None and base_kind != "handback":
        extra["guard_base_sha"] = base_sha
    try:
        source_identity.update(spec_dir, identity, extra)
    except source_identity.IdentityMismatchError as exc:
        return exc.detail
    _update_json_file(
        spec_dir / "status.json",
        {"fix_shas": {"from": old or None, "to": head_sha}},
    )
    return None


_JOB_PROBE_SECONDS = 10
_JOB_UNFINISHED = (
    "the earlier run's verify Job has not ended, or its state cannot be read; "
    "nothing was changed, try again when it has ended"
)


class VerifyJobUnfinishedError(RerunRefusedError):
    """An earlier attempt's verify Job can still write to this task (#1853)."""

    def __init__(self) -> None:
        super().__init__(_JOB_UNFINISHED)


async def refuse_while_verify_job_runs(spec_dir: Path) -> None:
    """Raise unless the task's last verify Job has ended. Every rerun entry calls
    this under the task lock and before its first write; a dispatch holds that
    lock, so no new Job can start before the rerun is done. A probe that fails or
    times out refuses."""
    from agents import verify_dispatch as vd  # noqa: PLC0415 - heavy

    try:
        ref = vd._read_spec_worker_ref(spec_dir / vd.SPEC_WORKER_REF_FILE)
        if not ref or ref.get("kind") != "k8s-job" or not ref.get("job_name"):
            return
        async with asyncio.timeout(_JOB_PROBE_SECONDS):
            exists, active, _ = await vd._probe_job(
                ref.get("namespace") or "factory", ref["job_name"]
            )
    except (OSError, ValueError, TimeoutError) as exc:
        raise VerifyJobUnfinishedError from exc
    # A create with no answer yet may still land (the reconciler waits it out too).
    pending = ref.get("create_pending_until")
    if active or (
        not exists and isinstance(pending, (int, float)) and time.time() < pending
    ):
        raise VerifyJobUnfinishedError


class PlannerBusyError(RuntimeError):
    """A stopped planner of this spec has not ended yet (#1785)."""


def planner_running(spec_dir: Path) -> bool:
    """Whether this process still runs a planner for ``spec_dir``."""
    try:
        from agents.planner import live_planner  # noqa: PLC0415
    except ImportError:  # minimal venv: no planner can be running
        return False
    return live_planner(spec_dir) is not None


_RUN_REPORTS = (
    "triage_report.md",
    "triage_report.json",
    "pr_comment_body.md",
    "ac_fidelity.json",
    "ac_fidelity.md",
)


def _keep_previous_run(spec_dir: Path, status: dict[str, Any]) -> None:
    """Keep the finished run's verdict apart and set its reports aside (#1852).

    A failed rerun deletes ``findings/verdicts.json``, and nothing deletes the
    reports, which would then read as the new run's.
    """
    findings = spec_dir / "findings"
    keep = findings / "previous_run"
    verdicts = findings / "verdicts.json"
    try:
        rows = json.loads(verdicts.read_text()).get("verdicts")
    except (OSError, ValueError, AttributeError):
        rows = None
    reports = [findings / n for n in _RUN_REPORTS if (findings / n).exists()]
    # An empty result never replaces an older kept verdict.
    if isinstance(rows, list) and rows:
        kept = keep / verdicts.name
        # A run that stopped before the Evaluator leaves the kept verdicts in place
        # and writes no report: keep the older copy, its report and its label.
        if (
            not reports
            and kept.is_file()
            and kept.read_bytes() == verdicts.read_bytes()
        ):
            return
        # Build the new copy first, so a failed copy leaves the older one.
        new = findings / "previous_run.tmp"
        shutil.rmtree(new, ignore_errors=True)
        new.mkdir()
        shutil.copy2(verdicts, new / verdicts.name)
        if keep.exists():
            shutil.rmtree(keep)
        new.rename(keep)
        status["previous_run"] = {
            "status": status.get("status"),
            "rerun_count": int(status.get("rerun_count", 0)),
            "finished_at": status.get("updated_at"),
        }
    else:
        rows = None
    for report in reports:
        report.replace(
            keep / report.name if rows else findings / f"{report.name}.superseded"
        )


def rerun_pipeline(
    project_id: str,
    spec_id: str,
    *,
    lane: str = "unit",
    root: Path | None = None,
    locked: bool = False,
) -> dict[str, Any]:
    """Reset a task's lane + status to pending and re-fire the Planner.

    Raises ``FileNotFoundError`` if the task has no ``status.json``,
    ``PlannerBusyError`` while a planner for it is still running, and
    ``RerunRefusedError`` when the rerun cannot succeed (no base clone, or no
    source revision for a named test file); all before anything is written. Returns a
    summary dict (``task_id``, ``rerun_count``, ``status``, ``planner_scheduled``).
    ``planner_scheduled`` is ``False`` when ``TFACTORY_AUTO_PLAN=0`` or the
    Planner isn't importable (minimal venv / tests) — state is still reset so a
    later manual rerun is correct.

    Takes the task lock (``task_lock.TaskBusyError``) unless ``locked`` says the
    caller holds it.
    """
    spec_dir = spec_dir_for(project_id, spec_id, root)
    with nullcontext() if locked else task_lock.writer_lock(spec_dir):
        status_file = spec_dir / "status.json"
        if not status_file.exists():
            raise FileNotFoundError(f"no status.json for {project_id}:{spec_id}")
        if planner_running(spec_dir):
            raise PlannerBusyError(f"planner still running for {project_id}:{spec_id}")
        project_dir = _rerun_sut_dir(spec_dir, project_id, root)
        # Other status writers may hold only this lock (#1856).
        with worker_ref_lock(spec_dir):
            status = json.loads(status_file.read_text())
            _keep_previous_run(spec_dir, status)
            evaluation_files.clear(spec_dir)
            # A stopped attempt's plan is discarded (#1785): move it aside, so the new
            # planner's result is never that file.
            plan_file = spec_dir / "test_plan.json"
            if status.get("phase") == "stopped" and plan_file.exists():
                plan_file.replace(spec_dir / "test_plan.stopped.json")

            rerun_count = int(status.get("rerun_count", 0)) + 1
            status["rerun_count"] = rerun_count
            status.setdefault("lane_progress", {})[lane] = "pending"
            status["status"] = "pending"
            status["phase"] = "created"
            status.pop("dismissed", None)
            status.pop("dismissed_at", None)
            status.pop(
                "stopped_at", None
            )  # a rerun attempt is not a stopped one (#1785)
            status.pop("stop_state", None)
            status.pop("verify_pending", None)  # it belongs to one hand-off (#1857)
            status.pop("handback_delivery", None)  # so does this (#1903)
            status.pop("gen_functional_warnings", None)  # and the new plan's (#1911)
            status["updated_at"] = _now_iso()
            write_json_atomic(status_file, status)

    # Re-fire the Planner against the existing snapshot. schedule_planner is
    # gated by TFACTORY_AUTO_PLAN and each stage's success path auto-chains the
    # next agent, so this one call drives the whole pipeline.
    planner_scheduled = False
    planner_reason = None
    try:
        from agents.planner import schedule_planner

        task = schedule_planner(
            spec_dir=spec_dir,
            project_dir=project_dir,
            mode="initial",
        )
        planner_scheduled = task is not None
        if not planner_scheduled:
            planner_reason = "Automatic planning is disabled"
    except ImportError:
        planner_reason = "Planner is unavailable"

    return {
        "task_id": f"{project_id}:{spec_id}",
        "lane": lane,
        "rerun_count": rerun_count,
        "status": "pending",
        "planner_scheduled": planner_scheduled,
        "planner_reason": planner_reason,
    }
