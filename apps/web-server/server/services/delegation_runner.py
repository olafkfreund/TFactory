"""Run the Copilot delegation flow for a prepared spec.

Shared by ``auto_fix_service.start_auto_fix`` and the wizard task-start
route (``routes/execution.py::start_task``). Both paths converge here so
there's exactly one place that knows how to:

1. Spawn the planner-only subprocess.
2. **Await** that subprocess to completion (gap #3 from issue #144 — the
   original V1-B inline path returned immediately after spawn, which meant
   the enrichment comment was rendered before ``test_plan.json``
   was written).
3. Stop with :class:`PlannerFailedError` unless that run produced a plan:
   nothing is posted or assigned (#1951).
4. Render the TFactory enrichment comment.
5. Skip if a previous run already posted an enrichment comment on the same
   issue (bonus dedupe from #144).
6. Post the comment + assign Copilot.
7. Persist the queue/task state + emit a ``task:status`` event.

Caller is responsible for having already verified that the project's
``gitProvider == "github"`` and that the task wants delegation. This
helper does not gate on either — it assumes the policy decision is done.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from factory_common.logsafe import sanitize_log

logger = logging.getLogger(__name__)


# Marker the formatter emits on every enrichment comment. We grep for it to
# detect a prior delegation run on the same issue so we don't double-post.
ENRICHMENT_MARKER = "## ✨ TFactory enrichment"

# How long to wait for the planner subprocess to write
# test_plan.json before killing it and failing the delegation.
# 5 min covers the 95p planner runtime.
PLANNER_TIMEOUT_SECONDS = 300
# How long to wait, after the planner exited, for the process monitor to finish.
MONITOR_TIMEOUT_SECONDS = 60


# A refused hand-over (#1966); shown on the task, the queue item and the 502.
ASSIGNMENT_REFUSED = (
    "the provider did not accept the assignment. Check that Copilot (GitLab: Duo) "
    "is switched on for this repository and that the token may start it"
)
UNCONFIRMED = "The hand-over could not be confirmed"
# In the spec dir: this task was, or may have been, handed over (#1973).
HANDOVER_MARKER = "delegation.json"


class PlannerFailedError(Exception):
    """Not delegated: no plan was made (#1951) or nobody was assigned (#1966).

    ``reason`` is our own fixed text, safe to show to the caller.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


async def run_delegation(
    *,
    project_id: str,
    project_path: Path,
    spec_id: str,
    issue_number: int,
    provider: Any,  # GitProvider — typed loosely to avoid the import dance
) -> dict[str, Any]:
    """Execute the Copilot delegation flow for the given spec + issue.

    Returns a dict describing the outcome: ``{"status": "delegated", ...}``
    on success; ``{"status": "delegated", "warning": "..."}`` if a step
    degraded but the flow still completed (e.g. comment failed to post but
    Copilot was assigned). Raises :class:`PlannerFailedError` when the planner
    failed, timed out or produced an empty plan, or the assignment was refused.
    Raises ``AlreadyStartedError`` when the task was, or may have been, handed
    over before, and ``TaskBusyError`` while another call is handing it over
    (#1973).
    """
    from agents import task_lock  # noqa: PLC0415 - backend path

    from server.services.agent_service import TaskBusyError  # noqa: PLC0415

    from .auto_fix_service import (  # noqa: PLC0415 - cycle
        DELEGATION_FAILED,
        HANDED_OVER,
        AlreadyStartedError,
        get_queue,
        is_handed_over,
        issue_handed_over_elsewhere,
        record_delegated,
        update_queue_item,
    )

    task_id = f"{project_id}:{spec_id}"
    spec_dir = project_path / ".tfactory" / "specs" / spec_id
    # One claim from the planner to the answer: a second call changes nothing.
    try:
        # The issue's claim too: two tasks on it must not both pass the check.
        with (
            _hand_over_claim(project_path, spec_id),
            _hand_over_claim(project_path, f"issue-{issue_number}"),
        ):
            if is_handed_over(project_id, spec_dir) or issue_handed_over_elsewhere(
                project_id, spec_id, issue_number
            ):
                raise AlreadyStartedError(HANDED_OVER)
            earlier: dict[str, Any] = next(
                (i for i in get_queue(project_id) if i.get("specId") == spec_id), {}
            )
            update_queue_item(project_id, spec_id, status="planning")
            try:
                result = await _hand_over(
                    project_id, project_path, spec_id, issue_number, provider
                )
            except TaskBusyError:
                update_queue_item(project_id, spec_id, **earlier)
                raise
            except Exception as e:
                reason = (
                    e.reason if isinstance(e, PlannerFailedError) else DELEGATION_FAILED
                )
                update_queue_item(project_id, spec_id, status="failed", error=reason)
                raise
            record_delegated(project_id, spec_id, issue_number, result["delegatedAt"])
            return result
    except task_lock.TaskBusyError as e:
        raise TaskBusyError(f"Task {task_id} is already running or starting") from e


def _hand_over_claim(project_path: Path, spec_id: str) -> Any:
    """The lock of one hand-over, valid across replicas on one data volume.

    The kernel drops it when its owner dies, so no dead claim is left.
    """
    from agents import task_lock  # noqa: PLC0415 - backend path

    # A name of its own: the task's folder lock belongs to other writers.
    return task_lock.task_lock(
        project_path / ".tfactory" / "specs" / f"{spec_id}.delegation"
    )


def hand_over_running(project_path: Path, spec_id: str) -> bool:
    """Whether some process is handing this task over right now."""
    from agents import task_lock  # noqa: PLC0415 - backend path

    try:
        with _hand_over_claim(project_path, spec_id):
            return False
    except task_lock.TaskBusyError:
        return True


async def _hand_over(
    project_id: str,
    project_path: Path,
    spec_id: str,
    issue_number: int,
    provider: Any,
) -> dict[str, Any]:
    """The steps of :func:`run_delegation`; the caller holds the claim."""
    from server.services.agent_service import (  # noqa: PLC0415
        TaskBusyError,
        TaskLogWriter,
        TaskPhase,
        get_agent_service,
    )
    from server.websockets.events import broadcast_event, emit_task_status  # noqa: PLC0415

    from .delegation_formatter import render_plan_as_comment

    task_id = f"{project_id}:{spec_id}"
    spec_dir = project_path / ".tfactory" / "specs" / spec_id

    # ------------------------------------------------------------------
    # 1. Spawn the planner-only subprocess and AWAIT it (gap #3).
    # ------------------------------------------------------------------
    await emit_task_status(task_id, "planning")
    agent_service = get_agent_service()
    try:
        proc, timed_out = await _run_planner(
            agent_service, task_id, project_path, spec_id
        )
    except TaskBusyError:
        raise  # another call is starting it: nothing failed (#1958)
    except Exception as exc:
        reason = "the planner could not be run"
        await _record_failure(project_path, project_id, spec_id, reason, str(exc))
        raise PlannerFailedError(reason) from exc

    failure = _planner_failure(spec_dir, proc, timed_out)
    if failure:
        reason, detail = failure
        await _record_failure(project_path, project_id, spec_id, reason, detail)
        raise PlannerFailedError(reason)

    # ------------------------------------------------------------------
    # 2. Render the enrichment comment.
    # ------------------------------------------------------------------
    plan_md = render_plan_as_comment(
        spec_dir / "test_plan.json",
        spec_dir / "spec.md",
    )
    # From here the agent may get the task. "in_progress" with no process is
    # what makes the page offer Recover, should this server stop before the answer.
    _write_marker(spec_dir, issue_number, "claimed")
    await agent_service._update_plan_status(
        project_path, spec_id, "in_progress", task_id, emit_events=False
    )
    TaskLogWriter(spec_dir, project_id=project_id).add_entry(
        spec_id,
        TaskPhase.PLANNING,
        "info",
        "Handing the task over. If this does not finish, check the issue first, "
        "then use Recover.",
    )

    posted, skipped_dup = await _post_plan_comment(
        provider, project_id, issue_number, plan_md
    )

    # ------------------------------------------------------------------
    # 4. Assign Copilot.
    # ------------------------------------------------------------------
    try:
        answer = await provider.assign_to_user(str(issue_number), ["Copilot"])
    except NotImplementedError:
        answer = False  # no agent to hand over to
    except Exception:
        # It may have gone through, so the marker stays (#1973).
        await _record_unconfirmed(project_path, project_id, spec_id)
        raise
    # Only False is a refusal. None is "cannot tell": a second paid run is worse
    # than waiting (#1966).
    if answer is False:
        (spec_dir / HANDOVER_MARKER).unlink()
        await _record_failure(
            project_path,
            project_id,
            spec_id,
            ASSIGNMENT_REFUSED,
            "",
        )
        raise PlannerFailedError(ASSIGNMENT_REFUSED)

    _write_marker(spec_dir, issue_number, "assigned")

    # ------------------------------------------------------------------
    # 5. Emit status + broadcast event.
    # ------------------------------------------------------------------
    delegated_at = datetime.now(timezone.utc).isoformat()
    await emit_task_status(task_id, "delegated")
    await broadcast_event(
        "auto_fix:delegated",
        {
            "projectId": project_id,
            "issueNumber": issue_number,
            "specId": spec_id,
            "delegateAgent": "github-copilot",
        },
    )

    return {
        "specId": spec_id,
        "taskId": task_id,
        "status": "delegated",
        "delegatedAt": delegated_at,
        "commentPosted": posted,
        "commentSkippedAsDuplicate": skipped_dup,
        "copilotAssigned": True,
    }


def _write_marker(spec_dir: Path, issue_number: int, state: str) -> None:
    from core.file_utils import write_json_atomic  # noqa: PLC0415 - backend path

    write_json_atomic(
        spec_dir / HANDOVER_MARKER, {"issueNumber": issue_number, "state": state}
    )


async def _record_unconfirmed(
    project_path: Path, project_id: str, spec_id: str
) -> None:
    """Say on the task what to do; it stays in progress so Recover is offered."""
    from server.services.agent_service import (  # noqa: PLC0415
        TaskLogWriter,
        TaskPhase,
    )
    from server.websockets.events import emit_task_status  # noqa: PLC0415

    task_id = f"{project_id}:{spec_id}"
    logger.warning(
        "[delegation_runner] hand-over unconfirmed task=%s", sanitize_log(task_id)
    )
    TaskLogWriter(
        project_path / ".tfactory" / "specs" / spec_id, project_id=project_id
    ).add_entry(
        spec_id,
        TaskPhase.PLANNING,
        "error",
        f"{UNCONFIRMED}. Check the issue first, then use Recover.",
    )
    await emit_task_status(task_id, "in_progress")


async def _post_plan_comment(
    provider: Any, project_id: str, issue_number: int, plan_md: str
) -> tuple[bool, bool]:
    """``(posted, skipped as duplicate)``; a failed post stops nothing."""
    # ------------------------------------------------------------------
    # Dedupe — skip if a previous run already posted the marker.
    # ------------------------------------------------------------------
    posted = False
    skipped_dup = False
    try:
        existing = await _existing_enrichment_comment(provider, issue_number)
        if existing is not None:
            logger.info(
                "[delegation_runner] enrichment comment already exists on "
                "issue=%s (id=%s) — skipping re-post",
                sanitize_log(issue_number),
                sanitize_log(existing),
            )
            skipped_dup = True
        else:
            await provider.add_comment(str(issue_number), plan_md)
            posted = True
    except Exception as e:
        logger.warning(
            "[delegation_runner] comment post failed project=%s issue=%s err=%s",
            sanitize_log(project_id),
            sanitize_log(issue_number),
            sanitize_log(e),
        )
    return posted, skipped_dup


async def _run_planner(
    agent_service: Any, task_id: str, project_path: Path, spec_id: str
) -> tuple[Any, bool]:
    """Start or join the planner and wait for it: ``(last process, timed_out)``."""
    # A second click while the planner runs waits for that run. Its "planned"
    # is left alone.
    proc = agent_service.running_tasks.get(task_id)
    if proc is None:
        # A refused start must leave the other run's files alone (#1958).
        if task_id in agent_service._starting:
            from server.services.agent_service import TaskBusyError  # noqa: PLC0415

            raise TaskBusyError(f"Task {task_id} is already running or starting")
        inner = Path(".tfactory") / "specs" / spec_id
        _forget_planned(project_path / inner)
        # The monitor copies the worktree's status back, so clear that one too.
        worktree = project_path / ".tfactory" / "worktrees" / "tasks" / spec_id
        _forget_planned(worktree / inner)
        proc = await agent_service.start_task_execution(
            task_id=task_id,
            project_path=project_path,
            spec_id=spec_id,
            auto_continue=True,
            force=True,
            stop_after_planning=True,
        )

    timed_out = False
    while True:
        try:
            await asyncio.wait_for(proc.wait(), timeout=PLANNER_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            logger.warning(
                "[delegation_runner] planner timed out after %ss task=%s",
                sanitize_log(PLANNER_TIMEOUT_SECONDS),
                sanitize_log(task_id),
            )
            timed_out = True
            # The monitor retries a failed run only on attempt 1. Our kill must
            # not start a paid run that nothing judges.
            agent_service._task_profiles.setdefault(task_id, {})["attempt"] = 2
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
        await _wait_for_monitor(agent_service, task_id, proc)
        # The monitor may start a retry (profile failover, model fallback), also
        # when the stopped run answers 0. That run is the one to judge.
        retry = agent_service.running_tasks.get(task_id)
        if timed_out or retry in (None, proc):
            break
        proc = retry
    return proc, timed_out


def _forget_planned(spec_dir: Path) -> None:
    """Drop an earlier run's ``planned``: only this run's counts (#1951)."""
    path = spec_dir / "status.json"
    try:
        status = json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return
    if isinstance(status, dict) and status.get("status") == "planned":
        del status["status"]
        path.write_text(json.dumps(status, indent=2))


async def _wait_for_monitor(agent_service: Any, task_id: str, proc: Any) -> None:
    """Wait until the process monitor is done with ``proc``.

    The planner works in a worktree. The monitor copies its files into the spec
    dir and then writes the task's end state, after ``proc.wait()`` returns.
    """
    for _ in range(int(MONITOR_TIMEOUT_SECONDS / 0.1)):
        if agent_service.running_tasks.get(task_id) is not proc:
            return
        await asyncio.sleep(0.1)


def _planner_failure(
    spec_dir: Path, proc: Any, timed_out: bool
) -> tuple[str, str] | None:
    """``(reason, detail)`` unless this run produced a plan.

    The exit code is not enough: ``run.py`` exits 0 when the planner session
    fails or emits no subtasks. ``status.json`` says which.
    """
    if timed_out:
        return f"the planner did not finish within {PLANNER_TIMEOUT_SECONDS} s", ""
    if proc.returncode != 0:
        return f"the planner process exited with code {proc.returncode}", ""
    try:
        status = json.loads((spec_dir / "status.json").read_text())
        state = status.get("status")
        # A services project ends before the model runs, with verify_skip_reason.
        error = status.get("planner_error") or status.get("verify_skip_reason") or ""
    except (OSError, ValueError, AttributeError):
        state, error = None, ""
    if state == "planned":
        return None
    if state == "planned_empty":
        return "the planner produced an empty plan", ""
    return "the planner did not produce a plan", str(error)


async def _record_failure(
    project_path: Path,
    project_id: str,
    spec_id: str,
    reason: str,
    detail: str,
) -> None:
    """Say on the task why it was not delegated."""
    # Lazy, as in run_delegation: agent_service would be an import cycle.
    from server.services.agent_service import (  # noqa: PLC0415
        TaskLogWriter,
        TaskPhase,
        get_agent_service,
    )
    from server.websockets.events import emit_task_status  # noqa: PLC0415

    task_id = f"{project_id}:{spec_id}"
    logger.warning(
        "[delegation_runner] not delegated task=%s: %s",
        sanitize_log(task_id),
        sanitize_log(reason),
    )
    writer = TaskLogWriter(
        project_path / ".tfactory" / "specs" / spec_id, project_id=project_id
    )
    # The plan comment is already on the issue when the assignment is refused.
    refused = reason == ASSIGNMENT_REFUSED
    done = "Nobody was assigned." if refused else "Nothing was posted or assigned."
    note = f"Not delegated: {reason}. {done}"
    writer.add_entry(spec_id, TaskPhase.PLANNING, "error", f"{note}\n{detail}".strip())
    writer.set_phase_status(spec_id, TaskPhase.PLANNING, "failed")
    await get_agent_service()._update_plan_status(
        project_path, spec_id, "failed", task_id, emit_events=False
    )
    await emit_task_status(task_id, "human_review", "errors")


async def _existing_enrichment_comment(provider: Any, issue_number: int) -> int | None:
    """Return the comment ID of any prior TFactory enrichment comment
    on this issue, or None.

    Reads the thread through the provider protocol's ``fetch_comments``
    (Factory#3771), so it works for every provider rather than only GitHub.
    """
    try:
        comments = await provider.fetch_comments(str(issue_number))
    except Exception as e:
        logger.debug(
            "[delegation_runner] could not list comments on issue=%s: %s",
            sanitize_log(issue_number),
            sanitize_log(e),
        )
        return None
    for c in comments:
        if ENRICHMENT_MARKER in c.body and c.id.isdigit():
            return int(c.id)
    return None
