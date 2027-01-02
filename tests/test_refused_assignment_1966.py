"""#1966: a refused Copilot or Duo assignment is not a delegation."""

from __future__ import annotations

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
)

SPEC = "001-gh42-test"
WHY = "did not accept the assignment"
REFUSALS: list[Any] = [False, NotImplementedError("internal detail")]
IDS = ["false", "no-agent"]


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A delegated task whose planner succeeds, and a thread that keeps comments."""
    spec_dir = tmp_path / ".tfactory" / "specs" / SPEC
    spec_dir.mkdir(parents=True)
    (spec_dir / "spec.md").write_text("# Title\n\nBody")
    plan = json.dumps({"phases": [{"subtasks": [{"id": "1", "status": "pending"}]}]})
    (spec_dir / "test_plan.json").write_text(plan)
    (spec_dir / "task_metadata.json").write_text(
        json.dumps({"enableDelegation": True, "githubIssueNumber": 42})
    )

    comments: list[SimpleNamespace] = []

    async def add_comment(_number: str, body: str) -> int:
        comments.append(SimpleNamespace(id=str(len(comments) + 1), body=body))
        return len(comments)

    async def fetch_comments(_number: str) -> list[SimpleNamespace]:
        return comments

    provider = MagicMock()
    provider.add_comment = add_comment
    provider.fetch_comments = fetch_comments
    provider.assign_to_user = AsyncMock(return_value=True)

    async def planner(*_a: object) -> tuple[SimpleNamespace, bool]:
        (spec_dir / "test_plan.json").write_text(plan)
        (spec_dir / "status.json").write_text('{"status": "planned"}')
        return SimpleNamespace(returncode=0), False

    agents = MagicMock()
    agents.is_running.return_value = agents.is_starting.return_value = False
    agents._update_plan_status = AsyncMock()
    emit, broadcast = AsyncMock(), AsyncMock()
    settings: dict[str, Any] = {"gitProvider": "github", "autoFix": {"queue": []}}
    projects = {"proj": {"path": str(tmp_path), "settings": settings}}

    monkeypatch.setattr(delegation_runner, "_run_planner", planner)
    monkeypatch.setattr(agent_service, "get_agent_service", lambda: agents)
    monkeypatch.setattr(execution, "get_agent_service", lambda: agents)
    monkeypatch.setattr(execution, "load_projects", lambda: projects)
    monkeypatch.setattr("server.routes.projects.load_projects", lambda: projects)
    monkeypatch.setattr("server.routes.projects.save_projects", lambda _p: None)
    monkeypatch.setattr("server.websockets.events.emit_task_status", emit)
    monkeypatch.setattr("server.websockets.events.broadcast_event", broadcast)
    monkeypatch.setattr(auto_fix_service, "_provider_for", lambda _p: provider)
    return SimpleNamespace(
        path=tmp_path,
        spec=spec_dir,
        provider=provider,
        comments=comments,
        agents=agents,
        emit=emit,
        broadcast=broadcast,
    )


async def _delegate(world: SimpleNamespace) -> dict[str, Any]:
    return await delegation_runner.run_delegation(
        project_id="proj",
        project_path=world.path,
        spec_id=SPEC,
        issue_number=42,
        provider=world.provider,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", REFUSALS, ids=IDS)
async def test_a_refusal_is_not_a_delegation(
    world: SimpleNamespace, refusal: object
) -> None:
    world.provider.assign_to_user = AsyncMock(side_effect=[refusal])

    with pytest.raises(delegation_runner.PlannerFailedError) as caught:
        await _delegate(world)

    assert WHY in caught.value.reason
    statuses = [c.args[1] for c in world.emit.await_args_list]
    assert "delegated" not in statuses
    assert statuses[-1] == "human_review"
    assert world.agents._update_plan_status.await_args.args[2] == "failed"
    events = [c.args[0] for c in world.broadcast.await_args_list]
    assert "auto_fix:delegated" not in events
    log = (world.spec / "task_logs.json").read_text()
    assert WHY in log
    assert "Nobody was assigned" in log
    assert "internal detail" not in caught.value.reason + log


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [True, None])
async def test_an_unknown_answer_counts(
    world: SimpleNamespace, answer: bool | None
) -> None:
    world.provider.assign_to_user = AsyncMock(return_value=answer)

    assert (await _delegate(world))["status"] == "delegated"


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", REFUSALS, ids=IDS)
async def test_auto_fix_marks_it_failed_and_can_start_again(
    world: SimpleNamespace, refusal: object
) -> None:
    world.provider.assign_to_user = AsyncMock(side_effect=[refusal, True])

    with pytest.raises(delegation_runner.PlannerFailedError):
        await auto_fix_service.start_auto_fix("proj", 42)
    (item,) = auto_fix_service.get_queue("proj")
    assert item["status"] == "failed"
    assert WHY in item["error"]

    await auto_fix_service.start_auto_fix("proj", 42)
    (item,) = auto_fix_service.get_queue("proj")
    assert item["status"] == "delegated"
    assert len(world.comments) == 1


@pytest.mark.asyncio
async def test_start_answers_502_and_can_start_again(world: SimpleNamespace) -> None:
    world.provider.assign_to_user = AsyncMock(side_effect=[False, True])

    async def start() -> dict[str, Any]:
        return await execution.start_task(
            f"proj:{SPEC}",
            execution.StartTaskRequest(),
            MagicMock(state=MagicMock(user=None)),
        )

    with pytest.raises(HTTPException) as caught:
        await start()
    assert caught.value.status_code == 502
    assert WHY in caught.value.detail

    assert (await start())["status"] == "delegated"
    assert len(world.comments) == 1
    world.agents.start_task_execution.assert_not_called()
