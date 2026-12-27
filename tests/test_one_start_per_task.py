"""One task has at most one starting or running planner (#1958)."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

_WEB_SERVER = Path(__file__).parent.parent / "apps" / "web-server"
if str(_WEB_SERVER) not in sys.path:
    sys.path.insert(0, str(_WEB_SERVER))
sys.path.insert(0, str(Path(__file__).parent))  # the #1956 fixtures

from server.routes import auto_fix as auto_fix_routes  # noqa: E402
from server.routes import execution  # noqa: E402
from server.services import auto_fix_service, delegation_runner  # noqa: E402
from server.services import job_state_store as jss  # noqa: E402
from server.services.agent_service import AgentService  # noqa: E402
from test_job_state_held_places import _row, db  # noqa: E402, F401 - db is a fixture

TASK = "proj:001-x"
BUSY = "already running or starting"


def _parked_spawn(monkeypatch):
    """Spawns are counted and fail only once ``release`` is set."""
    calls, release = [], asyncio.Event()

    async def spawn(*_a, **_k):
        calls.append(1)
        await release.wait()
        raise OSError("no spawn")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    return calls, release


def _spec(tmp_path):
    spec_dir = tmp_path / ".tfactory" / "specs" / "001-x"
    spec_dir.mkdir(parents=True)
    return spec_dir


async def _until(done):
    async with asyncio.timeout(5):
        while not done():
            await asyncio.sleep(0.01)


@pytest.mark.parametrize("start", ["start_task_execution", "start_spec_creation"])
async def test_two_starts_make_one_planner(db, tmp_path, monkeypatch, start):
    _spec(tmp_path)
    calls, release = _parked_spawn(monkeypatch)
    service = AgentService()
    args = (TASK, tmp_path, "001-x")
    if start == "start_spec_creation":
        args = (TASK, tmp_path, "title", "description")
    both = [asyncio.create_task(getattr(service, start)(*args)) for _ in range(2)]
    await _until(lambda: calls)
    await asyncio.sleep(0.2)
    release.set()
    first, second = await asyncio.gather(*both, return_exceptions=True)
    assert len(calls) == 1
    assert isinstance(first, OSError)
    assert isinstance(second, ValueError) and BUSY in str(second)

    # The failed start left no mark: the task can be started again.
    with pytest.raises(OSError):
        await getattr(service, start)(*args)
    assert len(calls) == 2


async def test_a_cancelled_start_leaves_no_mark(db, tmp_path, monkeypatch):
    _spec(tmp_path)
    monkeypatch.setattr(AgentService, "_ADMISSION_POLL_SECONDS", 60)
    assert await jss.try_admit_verify("proj:000-other", service_status="running")
    service = AgentService()
    start = asyncio.create_task(service.start_task_execution(TASK, tmp_path, "001-x"))
    await _until(lambda: service.is_queued(TASK))
    # Cancel in the poll's sleep: a cancel inside a query drops the in-memory db.
    await asyncio.sleep(0.2)
    with pytest.raises(ValueError, match=BUSY):
        async with asyncio.timeout(5):
            await service.start_task_execution(TASK, tmp_path, "001-x")
    start.cancel()
    with pytest.raises(asyncio.CancelledError):
        await start

    assert not service._starting and not service._claims
    assert not service.is_queued(TASK)
    assert (await _row(db, TASK))["lifecycle_state"] == "stuck"

    calls, release = _parked_spawn(monkeypatch)
    release.set()
    await jss.release_run("proj:000-other")
    with pytest.raises(OSError):
        async with asyncio.timeout(5):
            await service.start_task_execution(TASK, tmp_path, "001-x")
    assert len(calls) == 1


async def test_a_second_delegation_is_refused_without_a_mark(db, tmp_path, monkeypatch):
    spec_dir = _spec(tmp_path)
    calls, release = _parked_spawn(monkeypatch)
    service = AgentService()
    first = asyncio.create_task(service.start_task_execution(TASK, tmp_path, "001-x"))
    await _until(lambda: calls)
    # An earlier run's mark: a refused delegation must not forget it.
    (spec_dir / "status.json").write_text('{"status": "planned"}')
    before = sorted(p.name for p in spec_dir.iterdir())
    with (
        patch("server.services.agent_service.get_agent_service", return_value=service),
        patch("server.websockets.events.emit_task_status", AsyncMock()),
        patch.object(delegation_runner, "_record_failure", AsyncMock()) as failed,
        pytest.raises(ValueError, match=BUSY),
    ):
        async with asyncio.timeout(5):
            await delegation_runner.run_delegation(
                project_id="proj",
                project_path=tmp_path,
                spec_id="001-x",
                issue_number=42,
                provider=MagicMock(),
            )
    release.set()
    with pytest.raises(OSError):
        await first

    failed.assert_not_called()
    assert sorted(p.name for p in spec_dir.iterdir()) == before
    assert (spec_dir / "status.json").read_text() == '{"status": "planned"}'
    assert len(calls) == 1


def _busy_error():
    from server.services.agent_service import TaskBusyError

    return TaskBusyError("Task proj:001-x is already running or starting")


@pytest.mark.parametrize("path", ["spec_creation", "delegation", "normal"])
async def test_start_task_answers_409_while_starting(tmp_path, path):
    spec_dir = _spec(tmp_path)
    if path == "spec_creation":
        (spec_dir / "requirements.json").write_text('{"task_description": "x"}')
    else:
        (spec_dir / "test_plan.json").write_text(
            json.dumps({"phases": [{"subtasks": [{"id": "1", "status": "pending"}]}]})
        )
    if path == "delegation":
        (spec_dir / "task_metadata.json").write_text(
            json.dumps({"enableDelegation": True, "githubIssueNumber": 42})
        )
    agent = MagicMock()
    agent.is_running.return_value = False
    agent.is_starting.return_value = False
    agent.start_task_execution = AsyncMock(side_effect=_busy_error())
    agent.start_spec_creation = AsyncMock(side_effect=_busy_error())
    projects = {"proj": {"path": str(tmp_path)}}

    with (
        patch.object(execution, "load_projects", return_value=projects),
        patch.object(execution, "get_agent_service", return_value=agent),
        patch.object(
            delegation_runner, "run_delegation", AsyncMock(side_effect=_busy_error())
        ) as delegation,
        patch.object(auto_fix_service, "_provider_for", return_value=MagicMock()),
        pytest.raises(HTTPException) as raised,
    ):
        await execution.start_task(
            TASK, execution.StartTaskRequest(), MagicMock(state=MagicMock(user=None))
        )

    assert raised.value.status_code == 409
    assert raised.value.detail == "Task is already starting or running"
    # The branch under test is the one that answered.
    assert agent.start_spec_creation.await_count == (path == "spec_creation")
    assert delegation.await_count == (path == "delegation")
    assert agent.start_task_execution.await_count == (path == "normal")


async def test_delegating_auto_fix_start_answers_409_while_starting(
    tmp_path, monkeypatch
):
    """Through the real ``start_auto_fix`` and ``run_delegation``."""
    calls, release = _parked_spawn(monkeypatch)
    release.set()  # never a real planner, also on code without the fix
    spec_dir = tmp_path / ".tfactory" / "specs" / "001-gh42-x"
    spec_dir.mkdir(parents=True)
    (spec_dir / "task_metadata.json").write_text('{"enableDelegation": true}')
    service = AgentService()
    service._starting.add("proj:001-gh42-x")
    projects = {"proj": {"path": str(tmp_path), "settings": {}}}

    with (
        patch("server.routes.projects.load_projects", return_value=projects),
        patch("server.services.agent_service.get_agent_service", return_value=service),
        patch("server.websockets.events.emit_task_status", AsyncMock()),
        patch.object(auto_fix_service, "_provider_for", return_value=MagicMock()),
        patch.object(auto_fix_service, "_upsert_queue_item", MagicMock()),
        pytest.raises(HTTPException) as raised,
    ):
        await auto_fix_routes.start_auto_fix_one("proj", 42)

    assert raised.value.status_code == 409
    assert raised.value.detail == "Task is already starting"
    assert not calls


async def test_plain_auto_fix_start_answers_started_while_starting(
    tmp_path, monkeypatch
):
    """``start_auto_fix`` swallows the refusal by its words: "already running"."""
    calls, release = _parked_spawn(monkeypatch)
    release.set()  # never a real planner
    (tmp_path / ".tfactory" / "specs" / "001-gh42-x").mkdir(parents=True)
    service = AgentService()
    service._starting.add("proj:001-gh42-x")
    projects = {"proj": {"path": str(tmp_path), "settings": {}}}

    with (
        patch("server.routes.projects.load_projects", return_value=projects),
        patch("server.services.agent_service.get_agent_service", return_value=service),
        patch.object(auto_fix_service, "_provider_for", return_value=MagicMock()),
        patch.object(auto_fix_service, "_upsert_queue_item", MagicMock()),
    ):
        answer = await auto_fix_routes.start_auto_fix_one("proj", 42)

    assert answer["status"] == "started"
    assert not calls


@pytest.mark.parametrize("start", ["start_task_execution", "start_spec_creation"])
async def test_a_running_task_is_refused(tmp_path, monkeypatch, start):
    calls, _ = _parked_spawn(monkeypatch)
    service = AgentService()
    service.running_tasks[TASK] = MagicMock()
    args = (TASK, tmp_path, "001-x")
    if start == "start_spec_creation":
        args = (TASK, tmp_path, "title", "description")
    with pytest.raises(ValueError, match=BUSY):
        async with asyncio.timeout(5):
            await getattr(service, start)(*args)
    assert not calls


async def test_a_successful_start_drops_its_claim(tmp_path, monkeypatch):
    """A kept claim would make the monitor's start after spec creation fail."""
    service = AgentService()
    held: list[bool] = []

    async def spawn(*_args: object, **_kwargs: object) -> MagicMock:
        held.append(TASK in service._starting)
        return MagicMock(pid=1)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(service, "_monitor_process", AsyncMock())
    await service.start_spec_creation(TASK, tmp_path, "title", "description")
    assert held == [True]
    assert TASK in service.running_tasks
    assert TASK not in service._starting
    assert not service._claims


async def test_a_late_end_keeps_a_newer_claim(db, tmp_path, monkeypatch):
    """The first start fails and is still releasing its place when the second claims."""
    _spec(tmp_path)
    calls, gates = [], [asyncio.Event(), asyncio.Event()]

    async def spawn(*_a, **_k):
        gate = gates[len(calls)]
        calls.append(1)
        await gate.wait()
        raise OSError("no spawn")

    releasing, released = asyncio.Event(), asyncio.Event()
    real_release = jss.release_run

    async def release(*a, **k):
        if not releasing.is_set():
            releasing.set()
            await released.wait()
        return await real_release(*a, **k)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(jss, "release_run", release)
    service = AgentService()
    args = (TASK, tmp_path, "001-x")
    first = asyncio.create_task(service.start_task_execution(*args))
    await _until(lambda: calls)
    gates[0].set()
    await _until(releasing.is_set)
    second = asyncio.create_task(service.start_task_execution(*args))
    await _until(lambda: len(calls) == 2)
    released.set()
    with pytest.raises(OSError):
        await first

    with pytest.raises(ValueError, match=BUSY):
        async with asyncio.timeout(5):
            await service.start_task_execution(*args)
    gates[1].set()
    with pytest.raises(OSError):
        await second
    assert len(calls) == 2
    assert not service._starting and not service._claims


def _files(spec_dir):
    return {p.name: p.read_text() for p in spec_dir.iterdir()}


@pytest.mark.parametrize("state", ["starting", "running"])
@pytest.mark.parametrize("path", ["simple", "review", "override"])
async def test_a_refused_start_changes_no_file(tmp_path, path, state):
    spec_dir = _spec(tmp_path)
    if path == "simple":
        (spec_dir / "requirements.json").write_text('{"title": "x"}')
    else:
        (spec_dir / "test_plan.json").write_text(
            json.dumps({"phases": [{"subtasks": [{"id": "1", "status": "pending"}]}]})
        )
    if path == "review":
        (spec_dir / "task_metadata.json").write_text(
            '{"requireReviewBeforeCoding": true}'
        )
    service = AgentService()
    if state == "starting":
        service._starting.add(TASK)
    else:
        service.running_tasks[TASK] = MagicMock()
    before = _files(spec_dir)
    request = execution.StartTaskRequest(model="opus", complexity="simple")

    with (
        patch.object(
            execution, "load_projects", return_value={"proj": {"path": str(tmp_path)}}
        ),
        patch.object(execution, "get_agent_service", return_value=service),
        patch.object(execution, "emit_task_status", AsyncMock()) as emitted,
        pytest.raises(HTTPException) as raised,
    ):
        await execution.start_task(TASK, request, MagicMock(state=MagicMock(user=None)))

    assert raised.value.status_code == 409
    assert raised.value.detail == "Task is already starting or running"
    assert _files(spec_dir) == before
    emitted.assert_not_called()
