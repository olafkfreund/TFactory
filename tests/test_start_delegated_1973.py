"""#1973: Start leaves a handed-over task alone; planning is not completing."""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

_WEB_SERVER = Path(__file__).parent.parent / "apps" / "web-server"
if str(_WEB_SERVER) not in sys.path:
    sys.path.insert(0, str(_WEB_SERVER))

from server.routes import execution  # noqa: E402
from server.services import (  # noqa: E402
    agent_service,
    auto_fix_service,
    delegation_runner,
    delegation_tracker,
)

SPEC = "001-gh42-test"
PLAN = json.dumps({"phases": [{"subtasks": [{"id": "1", "status": "pending"}]}]})


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A spec as Auto-Fix writes it: delegation flags in requirements.json only."""
    spec_dir = tmp_path / ".tfactory" / "specs" / SPEC
    spec_dir.mkdir(parents=True)
    (spec_dir / "spec.md").write_text("# Title\n\nBody")
    metadata = {"enableDelegation": True, "githubIssueNumber": 42}
    (spec_dir / "requirements.json").write_text(
        json.dumps({"title": "Title", "metadata": metadata})
    )

    provider = MagicMock()
    provider.add_comment = AsyncMock(return_value=1)
    provider.fetch_comments = AsyncMock(return_value=[])
    provider.assign_to_user = AsyncMock(return_value=True)

    async def planner(*_a: object) -> tuple[SimpleNamespace, bool]:
        (spec_dir / "test_plan.json").write_text(PLAN)
        (spec_dir / "status.json").write_text('{"status": "planned"}')
        return SimpleNamespace(returncode=0), False

    agents = MagicMock()
    agents.is_running.return_value = agents.is_starting.return_value = False
    agents._update_plan_status = AsyncMock()
    agents.start_task_execution = AsyncMock()
    agents.start_spec_creation = AsyncMock()
    settings: dict[str, Any] = {"gitProvider": "github", "autoFix": {"queue": []}}
    projects = {"proj": {"path": str(tmp_path), "settings": settings}}

    monkeypatch.setattr(delegation_runner, "_run_planner", planner)
    monkeypatch.setattr(agent_service, "get_agent_service", lambda: agents)
    monkeypatch.setattr(execution, "get_agent_service", lambda: agents)
    monkeypatch.setattr(execution, "load_projects", lambda: projects)
    monkeypatch.setattr("server.routes.projects.load_projects", lambda: projects)
    monkeypatch.setattr("server.routes.projects.save_projects", lambda _p: None)
    monkeypatch.setattr("server.websockets.events.emit_task_status", AsyncMock())
    monkeypatch.setattr("server.websockets.events.broadcast_event", AsyncMock())
    monkeypatch.setattr(auto_fix_service, "_provider_for", lambda _p: provider)
    return SimpleNamespace(
        path=tmp_path,
        spec=spec_dir,
        provider=provider,
        agents=agents,
        settings=settings,
    )


async def _start() -> dict[str, Any]:
    request: Any = SimpleNamespace(state=SimpleNamespace(user=None))
    body = execution.StartTaskRequest.model_validate({})
    answer: dict[str, Any] = await execution.start_task(f"proj:{SPEC}", body, request)
    return answer


async def _refused(world: SimpleNamespace) -> None:
    before = {p.name: p.read_bytes() for p in world.spec.iterdir()}
    with pytest.raises(HTTPException) as caught:
        await _start()
    assert caught.value.status_code == 409
    assert caught.value.detail == auto_fix_service.HANDED_OVER
    assert {p.name: p.read_bytes() for p in world.spec.iterdir()} == before
    world.agents.start_task_execution.assert_not_awaited()
    world.agents.start_spec_creation.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["start", "auto-fix-before-this-change"])
async def test_start_refuses_a_handed_over_task(
    world: SimpleNamespace, how: str
) -> None:
    if how == "start":
        assert (await _start())["status"] == "delegated"
    else:
        (world.spec / "test_plan.json").write_text(PLAN)
        world.settings["autoFix"]["queue"] = [
            {"issueNumber": 42, "specId": SPEC, "status": "delegated"}
        ]
    paid = world.provider.assign_to_user.await_count

    await _refused(world)

    assert world.provider.assign_to_user.await_count == paid


@pytest.mark.asyncio
async def test_an_unconfirmed_hand_over_is_not_repeated(
    world: SimpleNamespace,
) -> None:
    world.provider.assign_to_user = AsyncMock(side_effect=TimeoutError("secret"))
    with pytest.raises(HTTPException) as caught:
        await _start()
    assert "secret" not in caught.value.detail
    # In progress with no process is what makes the page offer Recover.
    assert world.agents._update_plan_status.await_args.args[2] == "in_progress"
    log = (world.spec / "task_logs.json").read_text()
    assert "could not be confirmed" in log
    assert "check the issue first, then use Recover" in log.lower().replace(
        "recover", "Recover"
    )
    assert "secret" not in log

    await _refused(world)
    with pytest.raises(auto_fix_service.AlreadyStartedError):
        await auto_fix_service.start_auto_fix("proj", 42)

    assert world.provider.assign_to_user.await_count == 1


@pytest.mark.asyncio
async def test_a_second_hand_over_is_refused(world: SimpleNamespace) -> None:
    async def delegate() -> dict[str, Any]:
        return await delegation_runner.run_delegation(
            project_id="proj",
            project_path=world.path,
            spec_id=SPEC,
            issue_number=42,
            provider=world.provider,
        )

    async def slow_comment(*_a: object) -> int:
        await asyncio.sleep(0.01)
        return 1

    world.provider.add_comment = slow_comment

    results = await asyncio.gather(delegate(), delegate(), return_exceptions=True)

    assert [type(r) for r in results].count(agent_service.TaskBusyError) == 1
    assert world.provider.assign_to_user.await_count == 1


@pytest.mark.asyncio
async def test_start_delegates_again_after_a_failure(
    world: SimpleNamespace,
) -> None:
    world.provider.assign_to_user = AsyncMock(side_effect=[False, True])
    with pytest.raises(HTTPException) as caught:
        await _start()
    assert caught.value.status_code == 502

    assert (await _start())["status"] == "delegated"

    assert world.agents._update_plan_status.await_args.args[2] == "in_progress"
    world.agents.start_task_execution.assert_not_awaited()
    world.agents.start_spec_creation.assert_not_awaited()


def _count_planners(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> list[Any]:
    """A planner that takes a while, so that two calls really overlap."""
    real = delegation_runner._run_planner
    runs: list[Any] = []

    async def slow(*args: Any) -> Any:
        runs.append(args)
        (world.spec / "status.json").write_text('{"status": "planning"}')
        await asyncio.sleep(0.05)
        return await real(*args)

    monkeypatch.setattr(delegation_runner, "_run_planner", slow)
    return runs


@pytest.mark.asyncio
@pytest.mark.parametrize("approved", [False, True], ids=["new", "approved-plan"])
async def test_two_clicks_at_once_pay_once(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, approved: bool
) -> None:
    runs = _count_planners(world, monkeypatch)
    if approved:
        (world.spec / "review_state.json").write_text('{"approved": true}')
    world.agents.stop_task = AsyncMock()

    first = asyncio.create_task(_start())
    await asyncio.sleep(0.01)
    # The second click: the planner of the first one is running.
    world.agents.is_running.return_value = approved
    before = {p.name: p.read_bytes() for p in world.spec.iterdir()}
    with pytest.raises(HTTPException) as caught:
        await _start()
    assert caught.value.status_code == 409
    assert {p.name: p.read_bytes() for p in world.spec.iterdir()} == before

    assert (await first)["status"] == "delegated"
    assert len(runs) == 1
    world.agents.stop_task.assert_not_awaited()
    assert world.provider.assign_to_user.await_count == 1


def _queue(world: SimpleNamespace, status: str, **more: Any) -> None:
    world.settings["autoFix"]["queue"] = [
        {"issueNumber": 42, "repo": "", "specId": SPEC, "status": status, **more}
    ]


def _item(world: SimpleNamespace) -> dict[str, Any]:
    item: dict[str, Any]
    [item] = world.settings["autoFix"]["queue"]
    return item


@pytest.mark.asyncio
async def test_start_and_auto_fix_at_once_leave_the_winner_in_the_queue(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    runs = _count_planners(world, monkeypatch)
    _queue(world, "failed", error="old")

    first = asyncio.create_task(_start())
    await asyncio.sleep(0.01)
    with pytest.raises(auto_fix_service.AlreadyStartedError):
        await auto_fix_service.start_auto_fix("proj", 42)
    await first

    assert len(runs) == 1
    assert _item(world)["status"] == "delegated"
    assert _item(world)["delegatedAt"]
    assert "error" not in _item(world)


@pytest.mark.asyncio
async def test_a_lost_race_does_not_mark_the_item_failed(
    world: SimpleNamespace,
) -> None:
    """Another replica holds the claim."""
    _queue(world, "failed", error="old")
    before = dict(_item(world))
    claim = delegation_runner._hand_over_claim(world.path, SPEC)
    with claim, pytest.raises(auto_fix_service.AlreadyStartedError):
        await auto_fix_service.start_auto_fix("proj", 42)
    assert _item(world) == before


@pytest.mark.asyncio
async def test_a_lost_race_keeps_the_winners_whole_item(
    world: SimpleNamespace,
) -> None:
    """Another replica finishes while Auto-Fix is between looking and writing."""
    _queue(world, "failed", error="old")
    winner = {
        "issueNumber": 42,
        "repo": "",
        "specId": SPEC,
        "status": "delegated",
        "delegatedAt": "2026-01-01T00:00:00+00:00",
    }

    def finish(_task_id: str) -> bool:
        delegation_runner._write_marker(world.spec, 42, "assigned")
        world.settings["autoFix"]["queue"] = [dict(winner)]
        return False

    world.agents.is_starting.side_effect = finish
    with pytest.raises(auto_fix_service.AlreadyStartedError):
        await auto_fix_service.start_auto_fix("proj", 42)

    assert _item(world) == winner
    world.provider.assign_to_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failed_start_says_so_in_the_queue(world: SimpleNamespace) -> None:
    _queue(world, "failed")
    world.provider.assign_to_user = AsyncMock(return_value=False)
    with pytest.raises(HTTPException):
        await _start()
    assert _item(world)["status"] == "failed"
    assert _item(world)["error"] == delegation_runner.ASSIGNMENT_REFUSED


async def _delegate_then_wait_a_day(world: SimpleNamespace) -> None:
    _queue(world, "failed")
    await _start()
    _item(world)["delegatedAt"] = "2026-01-01T00:00:00+00:00"
    world.provider.provider_type = "github"
    world.provider.fetch_prs = AsyncMock(return_value=[])


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["start", "auto-fix"])
async def test_a_declined_task_starts_again(world: SimpleNamespace, how: str) -> None:
    await _delegate_then_wait_a_day(world)
    await delegation_tracker.scan_delegated_tasks("proj")
    assert _item(world)["status"] == "declined"
    assert not (world.spec / "delegation.json").exists()

    if how == "start":
        await _start()
    else:
        await auto_fix_service.start_auto_fix("proj", 42)

    assert world.provider.assign_to_user.await_count == 2
    assert _item(world)["status"] == "delegated"
    await _refused(world)


@pytest.mark.asyncio
async def test_the_tracker_waits_for_the_claim(world: SimpleNamespace) -> None:
    await _delegate_then_wait_a_day(world)
    before = dict(_item(world))

    with delegation_runner._hand_over_claim(world.path, SPEC):
        result = await delegation_tracker.scan_delegated_tasks("proj")

    assert result["declined"] == []
    assert _item(world) == before
    assert (world.spec / "delegation.json").exists()


def test_the_marker_is_replaced_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    delegation_runner._write_marker(tmp_path, 42, "claimed")
    before = (tmp_path / "delegation.json").read_bytes()
    monkeypatch.setattr("os.replace", MagicMock(side_effect=OSError("stopped")))

    with pytest.raises(OSError):
        delegation_runner._write_marker(tmp_path, 42, "assigned")

    assert (tmp_path / "delegation.json").read_bytes() == before


async def _recover() -> dict[str, Any]:
    body = execution.RecoverTaskRequest.model_validate({"autoRestart": True})
    answer: dict[str, Any] = await execution._recover_planner_task(f"proj:{SPEC}", body)
    return answer


@pytest.fixture
def recoverable(world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch) -> Any:
    world.agents.running_tasks = {}
    for name in ("sync_worktree_to_main_spec", "close_active_phases"):
        monkeypatch.setattr(execution, name, MagicMock())
    monkeypatch.setattr(execution, "get_worktree_spec_dir", lambda *_a: None)
    monkeypatch.setattr(execution, "emit_task_status", AsyncMock())
    return world


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["raised", "server-stopped"])
async def test_recover_releases_an_unconfirmed_hand_over(
    recoverable: SimpleNamespace, how: str
) -> None:
    world = recoverable
    stopped = asyncio.CancelledError() if how == "server-stopped" else TimeoutError()
    world.provider.assign_to_user = AsyncMock(side_effect=[stopped, True])
    with pytest.raises((HTTPException, asyncio.CancelledError)):
        await _start()
    assert world.agents._update_plan_status.await_args.args[2] == "in_progress"
    assert "then use Recover" in (world.spec / "task_logs.json").read_text()
    await _refused(world)

    result = await _recover()

    assert result["data"]["newStatus"] == "backlog"
    world.agents.start_task_execution.assert_not_awaited()
    assert (await _start())["status"] == "delegated"


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["accepted", "queue-only", "being-handed-over"])
async def test_recover_does_not_release_a_hand_over(
    recoverable: SimpleNamespace, how: str
) -> None:
    world = recoverable
    claim = contextlib.nullcontext()
    if how == "accepted":
        await _start()
    elif how == "queue-only":
        _queue(world, "in_review")
    else:
        claim = delegation_runner._hand_over_claim(world.path, SPEC)
    before = {p.name: p.read_bytes() for p in world.spec.iterdir()}

    with claim, pytest.raises(HTTPException) as caught:
        await _recover()

    assert caught.value.status_code == 409
    assert {p.name: p.read_bytes() for p in world.spec.iterdir()} == before
    world.agents.start_task_execution.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ['{"state": "assi', "[]", "{}"])
async def test_recover_does_not_release_an_unreadable_marker(
    recoverable: SimpleNamespace, content: str
) -> None:
    world = recoverable
    (world.spec / "delegation.json").write_text(content)

    with pytest.raises(HTTPException) as caught:
        await _recover()

    assert caught.value.status_code == 409
    assert (world.spec / "delegation.json").read_text() == content


@pytest.mark.asyncio
async def test_recover_holds_the_claim_while_it_releases(
    recoverable: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start on another replica cannot begin between the check and the release."""
    world = recoverable
    real = execution.release_unconfirmed_hand_over
    held: list[bool] = []

    def release(*args: Any) -> None:
        held.append(delegation_runner.hand_over_running(world.path, SPEC))
        real(*args)

    monkeypatch.setattr(execution, "release_unconfirmed_hand_over", release)
    await _recover()

    assert held == [True]


@pytest.mark.asyncio
async def test_a_dead_claim_before_the_assignment_is_released(
    world: SimpleNamespace,
) -> None:
    """The owner process is killed: the kernel drops the lock, no marker is left."""
    code = (
        "import os, sys; sys.path[:0] = sys.argv[3:]\n"
        "from pathlib import Path\n"
        "from server.services.delegation_runner import _hand_over_claim\n"
        "with _hand_over_claim(Path(sys.argv[1]), sys.argv[2]):\n"
        "    print('held', flush=True); sys.stdin.read()\n"
    )
    backend = _WEB_SERVER.parent / "backend"
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        code,
        str(world.path),
        SPEC,
        str(_WEB_SERVER),
        str(backend),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    assert child.stdout is not None
    assert (await asyncio.wait_for(child.stdout.readline(), 30)).strip() == b"held"
    with pytest.raises(HTTPException) as caught:
        await _start()
    assert caught.value.status_code == 409

    child.kill()
    await child.wait()

    assert (await _start())["status"] == "delegated"


class _Exited:
    """A finished process with no output."""

    stdout = stderr = None
    pid = 1

    def __init__(self, code: int) -> None:
        self.returncode = code

    async def wait(self) -> int:
        return self.returncode


@pytest.mark.asyncio
@pytest.mark.parametrize(("code", "written"), [(0, None), (1, "failed")])
@pytest.mark.parametrize("retried", [None, "profile", "model"])
async def test_a_planner_only_run_is_not_completed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    written: str | None,
    retried: str | None,
) -> None:
    spec_dir = tmp_path / ".tfactory" / "specs" / SPEC
    spec_dir.mkdir(parents=True)
    plan = spec_dir / "test_plan.json"
    plan.write_text(PLAN)
    for name in ("record_terminal", "release_run"):
        monkeypatch.setattr(f"server.services.job_state_store.{name}", AsyncMock())
    monkeypatch.setattr("server.rmux.integration.reap_if_enabled", AsyncMock())
    service = agent_service.AgentService()
    monkeypatch.setattr(service, "_sync_worktree_files", AsyncMock())
    emitted = AsyncMock()
    monkeypatch.setattr(service, "_emit_progress", emitted)
    proc: Any = _Exited(code)
    task_id = f"proj:{SPEC}"
    service.running_tasks[task_id] = proc
    service._task_profiles[task_id] = {"attempt": 2}

    cmd = ["run.py", "--stop-after-planning"]
    if retried:
        # The first run fails early, and the retried run is the one judged here.
        first: Any = _Exited(1)
        service.running_tasks[task_id] = first
        model = "gemini" if retried == "model" else "sonnet"
        service._task_profiles[task_id] = {
            "attempt": 1,
            "profileId": "p",
            "model": model,
        }
        monkeypatch.setattr(service, "_is_early_failure", lambda *_a: True)
        monkeypatch.setattr(service, "_should_retry_with_failover", lambda: True)
        for name in ("_retry_task_with_profile", "_retry_task_with_fallback_model"):
            monkeypatch.setattr(service, name, AsyncMock(return_value=proc))
        monkeypatch.setattr(service, "_process_output", AsyncMock())
        proc_started, env = first, {"A": "1"}
    else:
        proc_started, env = proc, {}

    await asyncio.wait_for(
        service._monitor_process(
            task_id, proc_started, tmp_path, SPEC, cmd=cmd, env=env
        ),
        timeout=1,
    )
    # The retried run has its own monitor task.
    others = asyncio.all_tasks() - {asyncio.current_task()}
    await asyncio.wait_for(asyncio.gather(*others), timeout=2)

    assert json.loads(plan.read_text()).get("reviewReason") != "completed"
    assert ("status" in json.loads(plan.read_text())) is (written is not None)
    phases = [c.args[0].phase for c in emitted.await_args_list]
    assert agent_service.TaskPhase.COMPLETED not in phases
    assert (agent_service.TaskPhase.FAILED in phases) is (code != 0)
    assert task_id not in service.running_tasks
