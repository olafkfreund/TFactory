"""A planner that made no plan posts nothing and assigns nobody (#1951)."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "apps" / "web-server"))

from server.services import agent_service as agent_module  # noqa: E402
from server.services import delegation_runner  # noqa: E402
from server.services.agent_service import TaskBusyError

SPEC = "001-gh42-test"
PLAN = {"phases": [{"name": "Impl", "subtasks": [{"description": "do it"}]}]}


def _provider():
    provider = MagicMock()
    provider.fetch_comments = AsyncMock(return_value=[])
    provider.add_comment = AsyncMock(return_value=1)
    provider.assign_to_user = AsyncMock(return_value=None)
    return provider


def _project(tmp_path: Path) -> Path:
    spec_dir = tmp_path / ".tfactory" / "specs" / SPEC
    spec_dir.mkdir(parents=True)
    (spec_dir / "spec.md").write_text("# Title\n\nBody")
    return spec_dir


def _agent(spec_dir: Path, *, code=0, status=None, plan=None, hang=False, start=None):
    """An agent service whose planner leaves ``status`` and ``plan`` behind."""
    proc = MagicMock()
    proc.returncode = None

    async def _wait():
        if hang and proc.returncode is None:
            proc.returncode = -9
            await delegation_runner.asyncio.sleep(60)
        if status:
            (spec_dir / "status.json").write_text(json.dumps(status))
        if plan:
            (spec_dir / "test_plan.json").write_text(json.dumps(plan))
        proc.returncode = code
        return code

    proc.wait = _wait
    agent = MagicMock()
    agent.start_task_execution = AsyncMock(return_value=proc, side_effect=start)
    agent._update_plan_status = AsyncMock()
    agent.running_tasks = {}
    return agent


async def _delegate(tmp_path: Path, agent, provider):
    """Run the delegation; return what it raised (or None) and the status emits."""
    emit = AsyncMock()
    with (
        patch.object(agent_module, "get_agent_service", return_value=agent),
        patch("server.websockets.events.emit_task_status", new=emit),
        patch("server.websockets.events.broadcast_event", new=AsyncMock()),
    ):
        try:
            await delegation_runner.run_delegation(
                project_id="p",
                project_path=tmp_path,
                spec_id=SPEC,
                issue_number=42,
                provider=provider,
            )
        except Exception as exc:  # noqa: BLE001 - the test names the type
            return exc, emit
    return None, emit


FAILURES = {
    "exit-code": ({"code": 1}, "exited with code 1"),
    "session-error": (
        {"status": {"status": "planner_failed", "planner_error": "401 bad token"}},
        "did not produce a plan",
    ),
    "no-status": ({}, "did not produce a plan"),
    "services-declared": (
        {"status": {"status": "generated_empty", "verify_skip_reason": "no runner"}},
        "did not produce a plan",
    ),
    "empty-plan": (
        {"status": {"status": "planned_empty"}, "plan": {"phases": []}},
        "empty plan",
    ),
    "timeout": ({"hang": True}, "did not finish"),
    "start-raises": ({"start": OSError("spawn boom")}, "could not be run"),
}
# Text that belongs in the task log, not in what the caller sees.
DETAILS = {"session-error": "401 bad token", "start-raises": "spawn boom"}
DETAILS["services-declared"] = "no runner"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", FAILURES)
async def test_failed_planner_posts_and_assigns_nothing(tmp_path, monkeypatch, case):
    kwargs, why = FAILURES[case]
    monkeypatch.setattr(delegation_runner, "PLANNER_TIMEOUT_SECONDS", 0.05)
    spec_dir = _project(tmp_path)
    provider = _provider()

    agent = _agent(spec_dir, **kwargs)
    error, emit = await _delegate(tmp_path, agent, provider)

    provider.add_comment.assert_not_awaited()
    provider.assign_to_user.assert_not_awaited()
    assert why in str(error)
    logs = json.loads((spec_dir / "task_logs.json").read_text())
    planning = logs["phases"]["planning"]
    assert planning["status"] == "failed"
    assert why in planning["entries"][-1]["content"]
    detail = DETAILS.get(case, "")
    assert detail in planning["entries"][-1]["content"]
    assert not detail or detail not in str(error)
    assert agent._update_plan_status.await_args.args[2] == "failed"
    if case == "timeout":
        agent.start_task_execution.return_value.kill.assert_called_once()
    assert emit.await_args.args == ("p:" + SPEC, "human_review", "errors")


@pytest.mark.asyncio
async def test_an_old_plan_does_not_cover_a_failed_retry(tmp_path):
    spec_dir = _project(tmp_path)
    (spec_dir / "test_plan.json").write_text(json.dumps(PLAN))
    provider = _provider()
    agent = _agent(spec_dir, status={"status": "planner_failed"})

    await _delegate(tmp_path, agent, provider)

    provider.assign_to_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_old_planned_status_does_not_count(tmp_path):
    """Exit 0 and nothing written: an earlier run's ``planned`` is not proof."""
    spec_dir = _project(tmp_path)
    (spec_dir / "status.json").write_text('{"status": "planned", "issue_number": 7}')
    provider = _provider()

    error, _ = await _delegate(tmp_path, _agent(spec_dir), provider)

    assert "did not produce a plan" in str(error)
    provider.assign_to_user.assert_not_awaited()
    assert json.loads((spec_dir / "status.json").read_text()) == {"issue_number": 7}


def test_an_old_planned_status_in_the_worktree_is_dropped_too(tmp_path):
    spec_dir = _project(tmp_path)
    copy = (
        tmp_path
        / ".tfactory"
        / "worktrees"
        / "tasks"
        / SPEC
        / ".tfactory"
        / "specs"
        / SPEC
    )
    copy.mkdir(parents=True)
    for folder in (spec_dir, copy):
        (folder / "status.json").write_text('{"status": "planned"}')
    agent = _agent(spec_dir)

    asyncio.run(delegation_runner._run_planner(agent, "p:" + SPEC, tmp_path, SPEC))

    assert "planned" not in (spec_dir / "status.json").read_text()
    assert "planned" not in (copy / "status.json").read_text()


@pytest.mark.asyncio
async def test_the_task_can_be_tried_again(tmp_path):
    spec_dir = _project(tmp_path)
    provider = _provider()
    await _delegate(tmp_path, _agent(spec_dir, code=1), provider)

    agent = _agent(spec_dir, status={"status": "planned"}, plan=PLAN)
    error, _ = await _delegate(tmp_path, agent, provider)

    assert error is None
    assert "do it" in provider.add_comment.await_args.args[1]
    provider.assign_to_user.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [-15, 0], ids=["killed", "stopped-with-0"])
async def test_the_monitors_retry_is_the_run_that_counts(tmp_path, code):
    """On a rate limit the monitor kills the planner and starts another one."""
    spec_dir = _project(tmp_path)
    provider = _provider()
    agent = _agent(spec_dir, code=code)
    task_id = "p:" + SPEC
    second = _agent(spec_dir, status={"status": "planned"}, plan=PLAN)
    retry = second.start_task_execution.return_value
    finish_retry, first = retry.wait, agent.start_task_execution.return_value
    kill_first = first.wait

    async def _first():
        agent.running_tasks[task_id] = retry
        return await kill_first()

    async def _retry():
        del agent.running_tasks[task_id]
        return await finish_retry()

    first.wait, retry.wait = _first, _retry

    error, _ = await _delegate(tmp_path, agent, provider)

    assert error is None
    assert "do it" in provider.add_comment.await_args.args[1]
    assert task_id not in agent.running_tasks
    provider.assign_to_user.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_second_click_is_refused_while_the_planner_runs(tmp_path):
    """It arrives after ``planned`` is written, before the monitor lets go."""
    spec_dir = _project(tmp_path)
    provider = _provider()
    task_id = "p:" + SPEC
    agent = _agent(spec_dir, status={"status": "planned"}, plan=PLAN)
    proc = agent.start_task_execution.return_value
    write, written, release = proc.wait, asyncio.Event(), asyncio.Event()

    async def _start(**_kwargs):
        if task_id in agent.running_tasks:  # the real guard
            raise ValueError(f"Task {task_id} is already running")
        agent.running_tasks[task_id] = proc
        return proc

    async def _wait():
        if not written.is_set():
            await write()
            written.set()
        await release.wait()
        agent.running_tasks.pop(task_id, None)
        return 0

    agent.start_task_execution.side_effect = _start
    proc.wait = _wait

    first = asyncio.create_task(_delegate(tmp_path, agent, provider))
    await written.wait()
    # _delegate patches module globals, so the second call runs inside the first's.
    second = asyncio.create_task(
        delegation_runner.run_delegation(
            project_id="p",
            project_path=tmp_path,
            spec_id=SPEC,
            issue_number=42,
            provider=provider,
        )
    )
    await asyncio.sleep(0.05)
    release.set()

    assert (await first)[0] is None
    # Refused at once: assigning twice is paid twice (#1973).
    with pytest.raises(TaskBusyError):
        await second
    agent.start_task_execution.assert_awaited_once()


@pytest.mark.asyncio
async def test_plan_written_in_the_worktree_is_posted(tmp_path, monkeypatch):
    """The real service, monitor and ``run_planner``; only the model is faked.

    The planner works in a worktree; the monitor copies its files back after
    the process exit, so the runner has to wait for the monitor. A real plan
    has pending subtasks, and nothing may overwrite ``status: planned``.
    """
    _project(tmp_path)
    plan = {"phases": [{"subtasks": [{"description": "do it", "status": "pending"}]}]}
    backend = tmp_path / "backend"
    backend.mkdir()
    work = tmp_path / ".tfactory/worktrees/tasks" / SPEC / ".tfactory/specs" / SPEC
    real_backend = Path(__file__).parent.parent / "apps" / "backend"
    (backend / "run.py").write_text(
        f"""import asyncio, json, pathlib, sys, types
sys.path.insert(0, {str(real_backend)!r})
from agents import gen_functional, planner
import prompts_pkg.prompts

work = pathlib.Path({str(work)!r})
work.mkdir(parents=True, exist_ok=True)

async def session(*args, **kwargs):
    (work / "test_plan.json").write_text(json.dumps({plan!r}))
    return True, types.SimpleNamespace()

async def generate(*args, **kwargs):
    await asyncio.sleep(30)

planner._run_session_with_retry = session
planner._apply_auth_and_truncate = lambda *args: ([], 1)
prompts_pkg.prompts.get_tfactory_planner_prompt = lambda *args: "x"
gen_functional._generate_one_subtask = generate
asyncio.run(planner.run_planner(spec_dir=work, project_dir=work))
"""
    )
    service = agent_module.AgentService()
    monkeypatch.setattr(
        agent_module.AgentService, "backend_path", property(lambda _self: backend)
    )
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "test-token")
    monkeypatch.delenv("TFACTORY_AUTO_GENERATE", raising=False)
    provider = _provider()

    error, _ = await _delegate(tmp_path, service, provider)

    assert error is None
    assert "do it" in provider.add_comment.await_args.args[1]
    assert not service.running_tasks  # no build run started after the planner


@pytest.mark.asyncio
async def test_a_killed_planner_is_not_retried(tmp_path, monkeypatch):
    """The real monitor retries a failed non-Claude run; not one we timed out."""
    spec_dir = _project(tmp_path)
    (spec_dir / "task_metadata.json").write_text(json.dumps({"model": "gpt-5"}))
    backend = tmp_path / "backend"
    backend.mkdir()
    (backend / "run.py").write_text("import time\ntime.sleep(30)\n")
    service = agent_module.AgentService()
    monkeypatch.setattr(
        agent_module.AgentService, "backend_path", property(lambda _self: backend)
    )
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "test-token")
    monkeypatch.setattr(delegation_runner, "PLANNER_TIMEOUT_SECONDS", 0.5)
    retry = AsyncMock(return_value=None)
    monkeypatch.setattr(service, "_retry_task_with_fallback_model", retry)

    error, _ = await _delegate(tmp_path, service, _provider())

    assert "did not finish" in str(error)
    retry.assert_not_awaited()
    assert not service.running_tasks


REASON = "the planner produced an empty plan"


def _projects(tmp_path: Path) -> dict:
    return {"p": {"path": str(tmp_path), "settings": {"gitRepo": "acme/widgets"}}}


def _failing_delegation():
    return patch.object(
        delegation_runner,
        "run_delegation",
        new=AsyncMock(
            side_effect=getattr(delegation_runner, "PlannerFailedError", RuntimeError)(
                REASON
            )
        ),
    )


@pytest.mark.asyncio
async def test_auto_fix_queue_item_fails_with_the_reason(tmp_path):
    from server.routes import projects as projects_module
    from server.services import auto_fix_service

    spec_dir = tmp_path / ".tfactory" / "specs" / "001-gh42-test"
    spec_dir.mkdir(parents=True)
    (spec_dir / "requirements.json").write_text(
        json.dumps({"metadata": {"enableDelegation": True}})
    )
    projects = _projects(tmp_path)

    with (
        patch.object(projects_module, "load_projects", return_value=projects),
        patch.object(projects_module, "save_projects"),
        patch.object(auto_fix_service, "_provider_for"),
        _failing_delegation(),
    ):
        with pytest.raises(Exception, match=REASON):
            await auto_fix_service.start_auto_fix("p", 42)
        (item,) = auto_fix_service.get_queue("p")

    assert (item["status"], item.get("error")) == ("failed", REASON)


@pytest.mark.asyncio
async def test_start_task_answers_why(tmp_path):
    from fastapi import HTTPException
    from server.routes import execution
    from server.services import auto_fix_service

    spec_dir = _project(tmp_path)
    (spec_dir / "test_plan.json").write_text(json.dumps(PLAN))
    (spec_dir / "task_metadata.json").write_text(
        json.dumps({"enableDelegation": True, "githubIssueNumber": 42})
    )
    agent = MagicMock()
    agent.is_running.return_value = False
    agent.is_starting.return_value = False

    with (
        patch.object(execution, "load_projects", return_value=_projects(tmp_path)),
        patch.object(execution, "get_agent_service", return_value=agent),
        patch.object(auto_fix_service, "_provider_for"),
        _failing_delegation(),
        pytest.raises(HTTPException) as raised,
    ):
        await execution.start_task(
            "p:" + SPEC,
            execution.StartTaskRequest(),
            MagicMock(state=MagicMock(user=None)),
        )

    assert raised.value.status_code == 502
    assert REASON in raised.value.detail
