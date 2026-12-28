"""#1960 — a start without delegation cannot work (#1114): refuse it, leave nothing."""

from __future__ import annotations

import asyncio
import contextlib
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

_WEB_SERVER = Path(__file__).parent.parent / "apps" / "web-server"
if str(_WEB_SERVER) not in sys.path:
    sys.path.insert(0, str(_WEB_SERVER))


@pytest.fixture
def board(tmp_path, monkeypatch):
    from server.services import auto_fix_service

    settings = {"gitProvider": "github", "autoFix": {"enabled": True, "queue": []}}
    projects = {"p1": {"path": str(tmp_path), "settings": settings}}
    issue = SimpleNamespace(
        number="7", title="x", body="b", state="open", labels=[], url="u"
    )
    provider = MagicMock()
    provider.fetch_issues = AsyncMock(return_value=[issue])
    provider.fetch_issue = AsyncMock(return_value=issue)
    agents = MagicMock()
    agents.is_running.return_value = agents.is_starting.return_value = False
    agents.start_task_execution = AsyncMock()

    async def delegated(**kwargs):
        # The real one marks the item inside its claim (#1973).
        at = "2026-01-01T00:00:00+00:00"
        auto_fix_service.update_queue_item(
            "p1", kwargs["spec_id"], status="delegated", delegatedAt=at
        )
        return {"delegatedAt": at}

    run = AsyncMock(side_effect=delegated)
    events = AsyncMock()
    monkeypatch.setattr("server.routes.projects.load_projects", lambda: projects)
    monkeypatch.setattr("server.routes.projects.save_projects", lambda _p: None)
    monkeypatch.setattr(
        "server.services.agent_service.get_agent_service", lambda: agents
    )
    monkeypatch.setattr("server.services.delegation_runner.run_delegation", run)
    monkeypatch.setattr("server.websockets.events.broadcast_event", events)
    monkeypatch.setattr(auto_fix_service, "_provider_for", lambda _p: provider)
    return SimpleNamespace(
        service=auto_fix_service,
        settings=settings,
        specs=tmp_path / ".tfactory" / "specs",
        provider=provider,
        agents=agents,
        run=run,
        events=events,
    )


@pytest.mark.asyncio
async def test_a_refused_start_writes_and_starts_nothing(board):
    with contextlib.suppress(Exception):
        await board.service.start_auto_fix("p1", 7)
    assert not board.specs.exists()
    assert board.service.get_queue("p1") == []
    board.provider.fetch_issue.assert_not_awaited()
    board.agents.start_task_execution.assert_not_awaited()
    board.run.assert_not_awaited()
    event, payload = board.events.await_args.args
    assert event == "auto_fix:error"
    assert "needs delegation" in payload["error"]


@pytest.mark.parametrize(
    ("provider", "default", "flag"),
    [("github", True, "false"), ("azure_devops", False, "true")],
    ids=["spec-says-no", "provider-cannot"],
)
@pytest.mark.asyncio
async def test_a_spec_flag_or_provider_can_refuse(board, provider, default, flag):
    marker = "wi" if provider == "azure_devops" else "gh"
    spec = board.specs / f"001-{marker}7-x"
    spec.mkdir(parents=True)
    (spec / "requirements.json").write_text('{"title": "x"}')
    (spec / "task_metadata.json").write_text(f'{{"enableDelegation": {flag}}}')
    board.settings.update(gitProvider=provider, delegateByDefault=default)
    with pytest.raises(board.service.NoDelegationError):
        await board.service.start_auto_fix("p1", 7)
    board.run.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_poll_reports_why_and_takes_the_issue_again(board):
    for _ in range(2):
        result = await board.service.check_new_and_start_all("p1")
        assert result["started"] == []
        assert "needs delegation" in result["errors"][0]["error"]


@pytest.mark.asyncio
async def test_the_button_gets_409_with_the_reason(board):
    from fastapi import HTTPException
    from server.routes.auto_fix import start_auto_fix_one

    with pytest.raises(HTTPException) as caught:
        await start_auto_fix_one("p1", 7)
    assert caught.value.status_code == 409
    assert "needs delegation" in caught.value.detail


@pytest.mark.asyncio
async def test_an_entry_left_building_is_failed_and_can_be_retried(board):
    spec = board.specs / "001-gh7-x"
    spec.mkdir(parents=True)
    (spec / "requirements.json").write_text('{"title": "x"}')
    board.settings["autoFix"]["queue"] = [
        {"issueNumber": "7", "repo": "", "status": "building", "specId": spec.name}
    ]
    [item] = board.service.get_queue("p1")
    assert (item["issueNumber"], item["status"]) == (7, "failed")

    board.settings["delegateByDefault"] = True
    result = await board.service.start_auto_fix("p1", 7)
    assert result["status"] == "delegated"
    assert [i["status"] for i in board.service.get_queue("p1")] == ["delegated"]
    assert [d.name for d in board.specs.iterdir()] == ["001-gh7-x"]
    board.events.assert_awaited_with(
        "auto_fix:complete", {"projectId": "p1", "issueNumber": 7}
    )


@pytest.mark.asyncio
async def test_any_delegation_failure_leaves_a_failed_entry(board):
    board.settings["delegateByDefault"] = True
    board.run.side_effect = RuntimeError("secret detail")
    with pytest.raises(RuntimeError):
        await board.service.start_auto_fix("p1", 7)
    item = board.service.get_queue("p1")[0]
    assert item["status"] == "failed"
    assert "secret" not in item["error"]
    board.events.assert_awaited_with(
        "auto_fix:error",
        {"projectId": "p1", "issueNumber": 7, "error": item["error"]},
    )


@pytest.mark.asyncio
async def test_a_second_start_during_the_first_is_refused(board):
    board.settings["delegateByDefault"] = True
    release = asyncio.Event()

    async def slow(**_kw):
        await release.wait()
        return {"delegatedAt": "2026-01-01T00:00:00+00:00"}

    board.run.side_effect = slow
    first = asyncio.create_task(board.service.start_auto_fix("p1", 7))
    second = asyncio.create_task(board.service.start_auto_fix("p1", "7"))
    done, _ = await asyncio.wait({second}, timeout=2)
    release.set()
    assert done, "the second start ran beside the first"
    with pytest.raises(board.service.AlreadyStartedError):
        await second
    assert (await first)["status"] == "delegated"
    assert board.run.await_count == 1


@pytest.mark.parametrize("status", ["delegated", "in_review", "completed"])
@pytest.mark.asyncio
async def test_a_handed_over_issue_is_not_started_again(board, status):
    from fastapi import HTTPException
    from server.routes.auto_fix import start_auto_fix_one

    board.settings["delegateByDefault"] = True
    board.settings["autoFix"]["queue"] = [
        {"issueNumber": 7, "repo": "", "status": status}
    ]
    with pytest.raises(HTTPException) as caught:
        await start_auto_fix_one("p1", 7)
    assert caught.value.status_code == 409
    board.run.assert_not_awaited()
    assert not board.specs.exists()
    # The stale page is told to reload, not shown an error.
    board.events.assert_awaited_once_with(
        "auto_fix:complete", {"projectId": "p1", "issueNumber": 7}
    )


@pytest.mark.parametrize("status", ["failed", "planning", "declined"])
@pytest.mark.asyncio
async def test_a_dead_or_failed_run_can_be_started_again(board, status):
    board.settings["delegateByDefault"] = True
    board.settings["autoFix"]["queue"] = [
        {"issueNumber": 7, "repo": "", "status": status}
    ]
    assert (await board.service.start_auto_fix("p1", 7))["status"] == "delegated"


@pytest.mark.parametrize("broken", ["_provider_for", "fetch_issue", "_write_spec_dir"])
@pytest.mark.asyncio
async def test_a_failure_before_the_entry_reaches_the_button(
    board, monkeypatch, broken
):
    board.settings["delegateByDefault"] = True
    boom = RuntimeError("secret detail")
    if broken == "fetch_issue":
        board.provider.fetch_issue.side_effect = boom
    else:
        monkeypatch.setattr(board.service, broken, MagicMock(side_effect=boom))
    with pytest.raises(RuntimeError):
        await board.service.start_auto_fix("p1", 7)
    event, payload = board.events.await_args.args
    assert (event, payload["issueNumber"]) == ("auto_fix:error", 7)
    assert "secret" not in payload["error"]
    assert board.service.get_queue("p1") == []
    board.run.assert_not_awaited()


@pytest.mark.parametrize(("stored", "now"), [("", "o/r"), ("o/r", "")])
@pytest.mark.asyncio
async def test_filling_in_the_repo_does_not_pay_twice(board, stored, now):
    board.settings.update(delegateByDefault=True, gitRepo=now)
    board.settings["autoFix"]["queue"] = [
        {"issueNumber": 7, "repo": stored, "status": "delegated"}
    ]
    with pytest.raises(board.service.AlreadyStartedError):
        await board.service.start_auto_fix("p1", 7)
    board.run.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_retry_after_filling_in_the_repo_replaces_the_entry(board):
    board.settings.update(delegateByDefault=True, gitRepo="o/r")
    board.settings["autoFix"]["queue"] = [
        {"issueNumber": 7, "repo": "", "status": "failed"}
    ]
    await board.service.start_auto_fix("p1", 7)
    [item] = board.service.get_queue("p1")
    assert (item["repo"], item["status"]) == ("o/r", "delegated")


@pytest.mark.asyncio
async def test_another_repository_has_its_own_issue_7(board):
    board.settings.update(delegateByDefault=True, gitRepo="o/new")
    board.settings["autoFix"]["queue"] = [
        {"issueNumber": 7, "repo": "o/old", "status": "delegated"}
    ]
    assert (await board.service.start_auto_fix("p1", 7))["status"] == "delegated"
    assert len(board.service.get_queue("p1")) == 2


@pytest.mark.parametrize(("flag", "delegates"), [(None, False), ("true", True)])
@pytest.mark.asyncio
async def test_gitlab_delegates_only_when_the_spec_says_so(board, flag, delegates):
    board.settings.update(gitProvider="gitlab", delegateByDefault=True)
    if flag:
        spec = board.specs / "001-mr7-x"
        spec.mkdir(parents=True)
        (spec / "requirements.json").write_text('{"title": "x"}')
        (spec / "task_metadata.json").write_text(f'{{"enableDelegation": {flag}}}')
    refused = pytest.raises(board.service.NoDelegationError)
    with contextlib.nullcontext() if delegates else refused:
        await board.service.start_auto_fix("p1", 7)
    assert board.run.await_count == int(delegates)


@pytest.mark.asyncio
async def test_a_poll_during_a_start_lists_it_and_sends_no_event(board):
    board.settings["delegateByDefault"] = True
    release = asyncio.Event()
    fetched = board.provider.fetch_issue.return_value

    async def slow(_number):
        await release.wait()
        return fetched

    board.provider.fetch_issue.side_effect = slow
    first = asyncio.create_task(board.service.start_auto_fix("p1", 7))
    await asyncio.sleep(0)
    result = await asyncio.wait_for(board.service.check_new_and_start_all("p1"), 2)
    board.events.assert_not_awaited()
    release.set()
    await first
    assert [e["error"] for e in result["errors"]] == [board.service.RUNNING]
    assert board.run.await_count == 1
