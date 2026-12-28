"""#1948 — one Auto-Fix poll starts a limited number of runs, oldest first, none twice."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

_WEB_SERVER = Path(__file__).parent.parent / "apps" / "web-server"
if str(_WEB_SERVER) not in sys.path:
    sys.path.insert(0, str(_WEB_SERVER))


def _issue(n: int | str) -> SimpleNamespace:
    return SimpleNamespace(
        number=str(n), title="x", body="b", state="open", labels=[], url="u"
    )


@pytest.fixture
def board(tmp_path, monkeypatch):
    """Five open issues listed newest first, and an agent service that records starts."""
    from server.services import auto_fix_service

    projects = {
        "p1": {
            "path": str(tmp_path),
            "settings": {"gitProvider": "github", "autoFix": {"enabled": True}},
        }
    }
    started: list[str] = []

    async def fetch_issue(n):
        await asyncio.sleep(0.01)  # a provider call: polls can overlap here
        return _issue(n)

    provider = MagicMock()
    provider.newest_first = [5, 4, 3, 2, 1]
    provider.fetch_issues = AsyncMock(
        side_effect=lambda f: [_issue(n) for n in provider.newest_first[: f.limit]]
    )
    provider.fetch_issue = fetch_issue

    async def start(**kwargs):
        started.append(kwargs["spec_id"].split("-")[1])

    svc = MagicMock()
    svc.is_running.return_value = svc.is_starting.return_value = False
    svc.start_task_execution = start

    async def delegate(**kwargs):  # every start delegates (#1960)
        await svc.start_task_execution(**kwargs)
        return {"delegatedAt": "2026-01-01T00:00:00+00:00"}

    projects["p1"]["settings"]["delegateByDefault"] = True
    monkeypatch.setattr("server.services.delegation_runner.run_delegation", delegate)
    monkeypatch.setattr("server.routes.projects.load_projects", lambda: projects)
    monkeypatch.setattr("server.routes.projects.save_projects", lambda _p: None)
    monkeypatch.setattr("server.services.agent_service.get_agent_service", lambda: svc)
    monkeypatch.setattr("server.websockets.events.broadcast_event", AsyncMock())
    monkeypatch.setattr(auto_fix_service, "_provider_for", lambda _p: provider)
    return auto_fix_service, started, provider


@pytest.mark.asyncio
async def test_rounds_take_the_oldest_three_until_none_wait(board, caplog):
    service, started, _ = board
    caplog.set_level("INFO", logger=service.logger.name)
    first = await service.check_new_and_start_all("p1")
    assert "2 new issue(s) wait" in caplog.text
    assert started == ["gh1", "gh2", "gh3"]
    assert first["waiting"] == 2
    second = await service.check_new_and_start_all("p1")
    assert started == ["gh1", "gh2", "gh3", "gh4", "gh5"]
    assert second["waiting"] == 0


@pytest.mark.asyncio
async def test_oldest_means_the_lowest_number_not_the_lowest_string(board):
    service, started, provider = board
    provider.newest_first = [11, 10, 9, 2]
    await service.check_new_and_start_all("p1")
    assert started == ["gh2", "gh9", "gh10"]


@pytest.mark.asyncio
async def test_overlapping_polls_start_one_round_and_no_issue_twice(board):
    service, started, _ = board
    results = await asyncio.gather(
        service.check_new_and_start_all("p1"),
        service.check_new_and_start_all("p1"),
    )
    assert started == ["gh1", "gh2", "gh3"]
    assert [r.get("busy", False) for r in results] == [False, True]


@pytest.mark.asyncio
@pytest.mark.parametrize(("limit", "expected"), [(1, ["gh1"]), (0, [])])
async def test_the_limit_can_be_changed(board, monkeypatch, limit, expected):
    from server.config import get_settings

    service, started, _ = board
    monkeypatch.setattr(
        get_settings(), "AUTO_FIX_MAX_STARTS_PER_ROUND", limit, raising=False
    )
    result = await service.check_new_and_start_all("p1")
    assert started == expected
    assert result["waiting"] == 5 - len(expected)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "requirements",
    ['{"metadata": {"githubIssueNumber": 1}}', '{"githubIssue": {"number": 1}}'],
)
async def test_an_issue_built_as_a_task_is_not_started_again(
    board, tmp_path, requirements
):
    service, started, _ = board
    spec = tmp_path / ".tfactory" / "specs" / "001-fix-the-login"  # POST /tasks
    spec.mkdir(parents=True)
    (spec / "requirements.json").write_text(requirements)
    await service.check_new_and_start_all("p1")
    assert started == ["gh2", "gh3", "gh4"]


@pytest.mark.asyncio
async def test_a_bad_requirements_file_hides_no_issue(board, tmp_path):
    service, started, _ = board
    for name, text in (
        ("001-a", '{"metadata": {"githubIssueNumber": true}}'),  # int(True) is 1
        ("002-b", '{"metadata": []}'),
        ("003-c", "[]"),
        ("004-d", "not json"),
    ):
        spec = tmp_path / ".tfactory" / "specs" / name
        spec.mkdir(parents=True)
        (spec / "requirements.json").write_text(text)
    await service.check_new_and_start_all("p1")
    assert started == ["gh1", "gh2", "gh3"]


@pytest.mark.asyncio
async def test_a_marker_inside_a_slug_is_not_the_issue(board, tmp_path):
    from server.routes import projects as project_routes

    service, _, _ = board
    project_routes.load_projects()["p1"]["settings"]["gitProvider"] = "gitlab"
    for name in ("001-mr5-gh2-actions", "002-mr4-like-mr1-crash", "003-mr2fa-login"):
        (tmp_path / ".tfactory" / "specs" / name).mkdir(parents=True)
    # GitLab has no delegateByDefault (#1960), so read the list, not the starts.
    new = await service.check_new_issues("p1")
    assert sorted(i["number"] for i in new) == ["1", "2", "3"]


@pytest.mark.asyncio
async def test_an_issue_listed_twice_is_started_once(board):
    service, started, provider = board
    # One issue opened between two pages pushes the last one onto the next page.
    provider.newest_first = [5, 4, 3, 2, 1, 1]
    result = await service.check_new_and_start_all("p1")
    assert started == ["gh1", "gh2", "gh3"]
    assert (result["checked"], result["waiting"]) == (5, 2)


@pytest.mark.asyncio
async def test_delegated_issues_are_limited_too(board, monkeypatch):
    """Delegation is the path that costs money: a planner run and Copilot per issue."""
    from server.routes import projects as project_routes

    service, _, _ = board
    project_routes.load_projects()["p1"]["settings"]["delegateByDefault"] = True
    delegate = AsyncMock(return_value={"delegatedAt": "2026-01-01T00:00:00+00:00"})
    monkeypatch.setattr("server.services.delegation_runner.run_delegation", delegate)
    await service.check_new_and_start_all("p1")
    assert [c.kwargs["issue_number"] for c in delegate.call_args_list] == [1, 2, 3]


@pytest.mark.asyncio
async def test_a_failed_start_uses_one_of_the_slots(board, monkeypatch):
    """A start can fail after the planner was paid for, so attempts count."""
    service, _, _ = board
    start = AsyncMock(side_effect=RuntimeError("assign failed"))
    monkeypatch.setattr(service, "start_auto_fix", start)
    result = await service.check_new_and_start_all("p1")
    assert start.await_count == 3
    assert (len(result["errors"]), result["waiting"]) == (3, 2)


@pytest.mark.asyncio
async def test_a_broken_lock_fails_the_poll(board, monkeypatch):
    service, started, _ = board
    monkeypatch.setattr(
        service.fcntl, "flock", MagicMock(side_effect=OSError("no locks"))
    )
    with pytest.raises(OSError, match="no locks"):
        await service.check_new_and_start_all("p1")
    assert started == []


@pytest.mark.asyncio
@pytest.mark.parametrize("never_set", [False, True])
async def test_a_poll_with_auto_fix_off_starts_none(board, monkeypatch, never_set):
    from server.routes import projects as project_registry

    service, started, provider = board
    settings = project_registry.load_projects()["p1"]["settings"]
    if never_set:
        del settings["autoFix"]
    else:
        settings["autoFix"]["enabled"] = False
    scan, pull = AsyncMock(return_value={}), AsyncMock()
    monkeypatch.setattr("server.services.auto_fix_service._pull_clone_if_any", pull)
    monkeypatch.setattr("server.services.delegation_tracker.scan_delegated_tasks", scan)
    result = await service.check_new_and_start_all("p1")
    assert started == []
    assert (result["checked"], result["waiting"]) == (0, 0)
    provider.fetch_issues.assert_not_called()
    scan.assert_awaited_once_with("p1")  # runs already handed over still advance
    pull.assert_awaited_once_with("p1")


@pytest.mark.asyncio
async def test_switching_auto_fix_off_stops_the_rest_of_a_round(board):
    from server.routes import projects as project_registry
    from server.services.agent_service import get_agent_service

    service, started, _ = board
    svc = get_agent_service()
    start = svc.start_task_execution

    async def start_then_switch_off(**kwargs):
        await start(**kwargs)
        project_registry.load_projects()["p1"]["settings"]["autoFix"]["enabled"] = False

    svc.start_task_execution = start_then_switch_off
    result = await service.check_new_and_start_all("p1")
    assert started == ["gh1"]
    assert result["waiting"] == 4
