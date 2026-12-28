"""#1981: a ticked delegate box hands the task over, or says why not."""

from __future__ import annotations

import contextlib
import json
import os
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

from server.routes import execution, projects, tasks, tasks_plan  # noqa: E402
from server.services import (  # noqa: E402
    agent_service,
    auto_fix_service,
    delegation_runner,
    delegation_tracker,
)

SPEC = "001-wizard-task"
PLAN = json.dumps({"phases": [{"subtasks": [{"id": "1", "status": "pending"}]}]})


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A task as the wizard writes it, with a linked issue."""
    spec_dir = tmp_path / ".tfactory" / "specs" / SPEC
    spec_dir.mkdir(parents=True)
    (spec_dir / "spec.md").write_text("# Title\n\nBody")

    provider = MagicMock()
    provider.add_comment = AsyncMock(return_value=1)
    provider.fetch_comments = AsyncMock(return_value=[])
    provider.assign_to_user = AsyncMock(return_value=True)

    async def planner(*args: Any) -> tuple[SimpleNamespace, bool]:
        planned = spec_dir.parent / args[3]
        (planned / "test_plan.json").write_text(PLAN)
        (planned / "status.json").write_text('{"status": "planned"}')
        return SimpleNamespace(returncode=0), False

    agents = MagicMock()
    agents.is_running.return_value = agents.is_starting.return_value = False
    agents._update_plan_status = AsyncMock()
    agents.start_task_execution = AsyncMock()
    agents.start_spec_creation = AsyncMock()
    settings: dict[str, Any] = {"gitProvider": "github", "autoFix": {"queue": []}}
    known = {"proj": {"path": str(tmp_path), "settings": settings}}
    emit = AsyncMock()

    monkeypatch.setattr(delegation_runner, "_run_planner", planner)
    monkeypatch.setattr(agent_service, "get_agent_service", lambda: agents)
    monkeypatch.setattr(execution, "get_agent_service", lambda: agents)
    for module in (execution, tasks, tasks_plan, projects):
        monkeypatch.setattr(module, "load_projects", lambda: known)
    monkeypatch.setattr("server.routes.projects.load_projects", lambda: known)
    monkeypatch.setattr("server.routes.projects.save_projects", lambda _p: None)
    monkeypatch.setattr("server.websockets.events.emit_task_status", emit)
    monkeypatch.setattr(execution, "emit_task_status", emit)
    monkeypatch.setattr("server.websockets.events.broadcast_event", AsyncMock())
    monkeypatch.setattr(auto_fix_service, "_provider_for", lambda _p: provider)
    world = SimpleNamespace(
        path=tmp_path,
        spec=spec_dir,
        provider=provider,
        agents=agents,
        settings=settings,
        emit=emit,
    )
    _ticked(world, issue=42)
    return world


def _ticked(world: SimpleNamespace, issue: int | None) -> None:
    metadata: dict[str, Any] = {"enableDelegation": True}
    if issue is not None:
        metadata["githubIssueNumber"] = issue
    (world.spec / "requirements.json").write_text(
        json.dumps({"title": "Title", "metadata": metadata})
    )


def _queue(world: SimpleNamespace) -> list[dict[str, Any]]:
    queue: list[dict[str, Any]] = world.settings["autoFix"]["queue"]
    return queue


async def _start(spec_id: str = SPEC) -> dict[str, Any]:
    request: Any = SimpleNamespace(state=SimpleNamespace(user=None))
    body = execution.StartTaskRequest.model_validate({})
    answer: dict[str, Any] = await execution.start_task(
        f"proj:{spec_id}", body, request
    )
    return answer


def _paid_nothing(world: SimpleNamespace) -> None:
    world.agents.start_task_execution.assert_not_awaited()
    world.agents.start_spec_creation.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_and_update_keep_the_choice(world: SimpleNamespace) -> None:
    body = tasks.TaskCreate.model_validate(
        {
            "title": "New",
            "description": "Body",
            "project_id": "proj",
            "metadata": {"enableDelegation": True, "requireReviewBeforeCoding": True},
        }
    )
    created = await tasks.create_task(body)
    spec_dir = world.spec.parent / created.spec_id
    assert created.metadata is not None
    assert created.metadata.enableDelegation is True
    stored = json.loads((spec_dir / "task_metadata.json").read_text())
    assert stored["enableDelegation"] is True
    assert stored["requireReviewBeforeCoding"] is True

    update = tasks.TaskUpdate.model_validate({"metadata": {"enableDelegation": False}})
    updated = await tasks.update_task(f"proj:{created.spec_id}", update)
    assert updated.metadata is not None
    assert updated.metadata.enableDelegation is False
    assert auto_fix_service._read_task_metadata(spec_dir)["enableDelegation"] is False

    # Not sent: the stored choice stays.
    other = tasks.TaskUpdate.model_validate({"metadata": {"priority": "high"}})
    updated = await tasks.update_task(f"proj:{created.spec_id}", other)
    assert updated.metadata is not None
    assert updated.metadata.enableDelegation is False


@pytest.mark.asyncio
async def test_a_start_hand_over_is_recorded_once_and_followed(
    world: SimpleNamespace,
) -> None:
    assert (await _start())["status"] == "delegated"
    with pytest.raises(HTTPException) as caught:
        await _start()
    assert caught.value.status_code == 409

    [record] = _queue(world)
    assert (record["specId"], record["issueNumber"]) == (SPEC, 42)
    assert record["status"] == "delegated"
    assert record["delegatedAt"]
    assert world.provider.assign_to_user.await_count == 1

    world.provider.provider_type = "github"
    world.provider.fetch_pr = None
    world.provider.fetch_prs = AsyncMock(return_value=[])
    summary = await delegation_tracker.scan_delegated_tasks("proj")
    assert summary["checked"] == 1
    _paid_nothing(world)


@pytest.mark.asyncio
async def test_a_refused_assignment_leaves_no_record(world: SimpleNamespace) -> None:
    world.provider.assign_to_user = AsyncMock(return_value=False)
    with pytest.raises(HTTPException):
        await _start()
    assert _queue(world) == []


@pytest.mark.asyncio
async def test_the_round_does_not_import_the_issue_again(
    world: SimpleNamespace,
) -> None:
    await _start()
    world.provider.fetch_issues = AsyncMock(return_value=[SimpleNamespace(number="42")])
    assert await auto_fix_service.check_new_issues("proj") == []


@pytest.mark.asyncio
async def test_an_issue_another_task_handed_over_is_refused(
    world: SimpleNamespace,
) -> None:
    earlier = {"issueNumber": 42, "specId": "000-other", "status": "delegated"}
    _queue(world).append(earlier)
    with pytest.raises(HTTPException) as caught:
        await _start()
    assert caught.value.status_code == 409
    assert caught.value.detail == auto_fix_service.HANDED_OVER
    assert _queue(world) == [earlier]
    world.provider.assign_to_user.assert_not_awaited()
    _paid_nothing(world)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "issue", "reason"),
    [
        ("github", None, "NO_LINKED_ISSUE"),
        ("azure_devops", 42, "NO_AGENT"),
    ],
)
async def test_a_task_that_cannot_be_handed_over_is_refused(
    world: SimpleNamespace, provider: str, issue: int | None, reason: str
) -> None:
    world.settings["gitProvider"] = provider
    _ticked(world, issue)
    (world.spec / "test_plan.json").write_text('{"status": "human_review"}')

    with pytest.raises(HTTPException) as caught:
        await _start()

    assert caught.value.status_code == 409
    assert caught.value.detail == getattr(execution, reason)
    _paid_nothing(world)
    plan = json.loads((world.spec / "test_plan.json").read_text())
    assert plan == {"status": "human_review"}  # a refusal writes nothing
    world.emit.assert_not_awaited()
    assert "use AIFactory" in caught.value.detail


@pytest.mark.asyncio
async def test_approving_the_plan_of_a_task_to_delegate_runs_nothing(
    world: SimpleNamespace,
) -> None:
    (world.spec / "test_plan.json").write_text(PLAN)
    answer = await tasks_plan.approve_plan(
        f"proj:{SPEC}", tasks.ApprovePlanRequest(auto_restart=True)
    )
    assert answer["autoRestarted"] is False
    _paid_nothing(world)
    plan = json.loads((world.spec / "test_plan.json").read_text())
    assert plan["status"] == "backlog"


@pytest.mark.asyncio
@pytest.mark.parametrize("issue", [True, 0, -1, "0", "x"])
async def test_only_a_positive_number_is_a_linked_issue(
    world: SimpleNamespace, issue: Any
) -> None:
    _ticked(world, issue)
    with pytest.raises(HTTPException) as caught:
        await _start()
    assert caught.value.detail == execution.NO_LINKED_ISSUE
    world.provider.assign_to_user.assert_not_awaited()
    _paid_nothing(world)


@pytest.mark.asyncio
async def test_a_task_without_a_spec_never_reaches_spec_creation(
    world: SimpleNamespace,
) -> None:
    (world.spec / "spec.md").unlink()
    before = sorted(p.name for p in world.spec.iterdir())
    with pytest.raises(HTTPException) as caught:
        await _start()
    assert caught.value.detail == execution.NO_SPEC
    assert sorted(p.name for p in world.spec.iterdir()) == before
    _paid_nothing(world)


@pytest.mark.asyncio
async def test_two_tasks_on_one_issue_at_once_make_one_hand_over(
    world: SimpleNamespace,
) -> None:
    other = delegation_runner._hand_over_claim(world.path, "issue-42")
    with other, pytest.raises(HTTPException) as caught:  # another task is mid-way
        await _start()
    assert caught.value.status_code == 409
    assert _queue(world) == []
    world.provider.assign_to_user.assert_not_awaited()


def _other_marker(world: SimpleNamespace, number: int = 42) -> None:
    other = world.spec.parent / "000-other"
    other.mkdir()
    marker = {"issueNumber": number, "state": "claimed"}
    (other / delegation_runner.HANDOVER_MARKER).write_text(json.dumps(marker))


@pytest.mark.asyncio
async def test_an_unconfirmed_hand_over_of_another_task_blocks_the_issue(
    world: SimpleNamespace,
) -> None:
    _other_marker(world)
    failed = {"issueNumber": 42, "specId": "000-other", "status": "failed"}
    _queue(world).append(failed)
    with pytest.raises(HTTPException) as caught:
        await _start()
    assert caught.value.detail == auto_fix_service.HANDED_OVER
    assert _queue(world) == [failed]
    world.provider.assign_to_user.assert_not_awaited()


@pytest.mark.parametrize(
    ("number", "queued", "blocked"),
    [
        (42, None, True),
        (7, None, False),
        # The same number in the repository this project had before.
        (42, {"issueNumber": 42, "repo": "o/old"}, False),
    ],
)
def test_only_a_marker_of_this_issue_blocks_it(
    world: SimpleNamespace, number: int, queued: dict[str, Any] | None, blocked: bool
) -> None:
    world.settings["gitRepo"] = "o/new"
    _other_marker(world, number)
    if queued:
        _queue(world).append({**queued, "specId": "000-other", "status": "failed"})
    found = auto_fix_service.issue_handed_over_elsewhere("proj", SPEC, 42)
    assert found is blocked


def test_auto_fix_queues_nothing_for_an_issue_another_task_has(
    world: SimpleNamespace,
) -> None:
    item = {"issueNumber": 42, "specId": "002-gh42-x", "status": "planning"}
    with delegation_runner._hand_over_claim(world.path, "issue-42"):
        busy = auto_fix_service._queue_claimed("proj", world.path, item)
    assert busy == auto_fix_service.TASK_BUSY
    winner = {"issueNumber": 42, "specId": SPEC, "status": "delegated"}
    _queue(world).append(winner)
    refused = auto_fix_service._queue_claimed("proj", world.path, item)
    assert refused == auto_fix_service.HANDED_OVER
    assert _queue(world) == [winner]


@pytest.mark.asyncio
async def test_a_review_asked_for_only_in_requirements_is_kept(
    world: SimpleNamespace,
) -> None:
    (world.spec / "test_plan.json").write_text(PLAN)
    path = world.spec / "requirements.json"
    asked = json.loads(path.read_text())
    asked["metadata"]["requireReviewBeforeCoding"] = True
    path.write_text(json.dumps(asked))
    with contextlib.suppress(HTTPException):
        await _start()
    world.provider.assign_to_user.assert_not_awaited()


@pytest.mark.asyncio
async def test_recover_with_restart_builds_nothing(world: SimpleNamespace) -> None:
    (world.spec / "test_plan.json").write_text(PLAN)
    answer = await execution.recover_task(
        f"proj:{SPEC}",
        execution.RecoverTaskRequest.model_validate({"autoRestart": True}),
    )
    assert answer["data"]["autoRestarted"] is False
    assert answer["data"]["autoRestartError"] == execution.PRESS_START
    _paid_nothing(world)


@pytest.mark.asyncio
@pytest.mark.parametrize(("code", "status"), [(0, "completed"), (1, "failed")])
async def test_the_end_of_a_spec_creation_starts_no_second_run(
    world: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, code: int, status: str
) -> None:
    service = agent_service.AgentService()
    start = AsyncMock()
    record = AsyncMock()
    monkeypatch.setattr(service, "start_task_execution", start)
    monkeypatch.setattr(service, "_update_plan_status", record)
    proc: Any = SimpleNamespace(wait=AsyncMock(return_value=code), returncode=code)

    await service._monitor_process(f"proj:{SPEC}", proc, project_path=world.path)

    start.assert_not_awaited()
    record.assert_awaited_once_with(world.path, SPEC, status, f"proj:{SPEC}")


@pytest.mark.asyncio
async def test_create_start_approve_start_hands_over(world: SimpleNamespace) -> None:
    # The wizard's route: the only create that keeps a linked issue.
    body = projects.TaskCreateRequest.model_validate(
        {
            "title": "New",
            "description": "Body",
            "metadata": {
                "enableDelegation": True,
                "githubIssueNumber": 7,
                "requireReviewBeforeCoding": True,
            },
        }
    )
    spec_id = (await projects.create_project_task("proj", body))["specId"]
    spec_dir = world.spec.parent / spec_id
    stored = json.loads((spec_dir / "task_metadata.json").read_text())
    assert stored["requireReviewBeforeCoding"] is True

    with pytest.raises(HTTPException) as caught:
        await _start(spec_id)
    assert caught.value.status_code == 409
    assert caught.value.detail == execution.NOT_APPROVED
    assert not (spec_dir / "review_state.json").exists()

    await tasks_plan.approve_plan(f"proj:{spec_id}", tasks.ApprovePlanRequest())
    assert (await _start(spec_id))["status"] == "delegated"
    assert [record["specId"] for record in _queue(world)] == [spec_id]
    _paid_nothing(world)


@pytest.mark.asyncio
@pytest.mark.parametrize("other_delegates", [True, False])
async def test_the_end_of_a_spec_creation_writes_only_its_own_task(
    world: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    other_delegates: bool,
) -> None:
    (world.spec / "requirements.json").write_text("{}")  # unticked
    other = world.spec.parent / "002-newer"
    other.mkdir()
    (other / "review_state.json").write_text('{"approved": false}')
    if other_delegates:
        (other / "task_metadata.json").write_text('{"enableDelegation": true}')
    os.utime(world.spec, (1, 1))  # the other folder is the newest
    service = agent_service.AgentService()
    start = AsyncMock()
    record = AsyncMock()
    monkeypatch.setattr(service, "start_task_execution", start)
    monkeypatch.setattr(service, "_update_plan_status", record)
    proc: Any = SimpleNamespace(wait=AsyncMock(return_value=0), returncode=0)

    await service._monitor_process(f"proj:{SPEC}", proc, project_path=world.path)

    record.assert_not_awaited()
    assert start.await_args is not None
    assert start.await_args.kwargs["spec_id"] == SPEC
