"""#1979: the server follows delegated tasks itself, with no page and Auto-Fix off."""

from __future__ import annotations

import asyncio
import contextlib
import sys
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi import FastAPI

_WEB_SERVER = Path(__file__).parent.parent / "apps" / "web-server"
if str(_WEB_SERVER) not in sys.path:
    sys.path.insert(0, str(_WEB_SERVER))

from runners.github.gh_client import GHCommandError  # noqa: E402
from runners.github.providers.github_provider import GitHubProvider  # noqa: E402
from runners.github.providers.gitlab_provider import GitLabProvider  # noqa: E402
from runners.github.providers.http_github_provider import (  # noqa: E402
    HttpGitHubProvider,
)
from server import main  # noqa: E402
from server.config import get_settings  # noqa: E402
from server.services import auto_fix_service, delegation_tracker  # noqa: E402
from server.services.delegation_runner import _hand_over_claim  # noqa: E402

_DAY_OLD = timedelta(hours=25)


def _project(path: Path, status: str = "delegated") -> dict[str, Any]:
    spec_id = "001-gh1-x"
    spec_dir = path / ".tfactory" / "specs" / spec_id
    spec_dir.mkdir(parents=True)
    (spec_dir / "delegation.json").write_text('{"state": "assigned"}')
    item = {
        "issueNumber": 1,
        "specId": spec_id,
        "status": status,
        "delegatedAt": datetime.now(UTC).isoformat(),
    }
    return {
        "path": str(path),
        "settings": {"autoFix": {"enabled": False, "queue": [item]}},
    }


def _pr(**fields: Any) -> SimpleNamespace:
    values: dict[str, Any] = {
        "number": 7,
        "author": "copilot-swe-agent",
        "title": "Fix #1",
        "body": "",
        "url": "u",
        "state": "open",
        "created_at": datetime.now(UTC),
        "updated_at": datetime.now(UTC),
    }
    return SimpleNamespace(**(values | fields))


def _provider() -> MagicMock:
    async def fetch_prs(_filters: object) -> list[SimpleNamespace]:
        await asyncio.sleep(0.01)  # a provider call: two rounds can overlap here
        return [_pr()]

    return MagicMock(provider_type="github", fetch_prs=AsyncMock(side_effect=fetch_prs))


@pytest.fixture
def board(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """One project with a delegated item, one without; the network is a stand-in."""
    projects = {
        "p1": _project(tmp_path / "one"),
        "quiet": _project(tmp_path / "quiet", status="in_review"),
    }
    providers = {pid: _provider() for pid in ("p1", "p2", "quiet")}
    events = AsyncMock()
    monkeypatch.setattr("server.routes.projects.load_projects", lambda: projects)
    monkeypatch.setattr("server.routes.projects.save_projects", lambda _p: None)
    monkeypatch.setattr(auto_fix_service, "_provider_for", providers.__getitem__)
    monkeypatch.setattr("server.websockets.events.broadcast_event", events)
    return SimpleNamespace(projects=projects, providers=providers, events=events)


def _item(board: SimpleNamespace, project_id: str = "p1") -> dict[str, Any]:
    item: dict[str, Any] = board.projects[project_id]["settings"]["autoFix"]["queue"][0]
    return item


def _answer(board: SimpleNamespace, *prs: SimpleNamespace) -> None:
    board.providers["p1"].fetch_prs.side_effect = None
    board.providers["p1"].fetch_prs.return_value = list(prs)


def _overdue(board: SimpleNamespace) -> dict[str, Any]:
    """Make p1's hand-over old enough to be declined."""
    item = _item(board)
    item["delegatedAt"] = (datetime.now(UTC) - _DAY_OLD).isoformat()
    return item


def _marker(board: SimpleNamespace) -> Path:
    path = Path(board.projects["p1"]["path"])
    return path / ".tfactory" / "specs" / "001-gh1-x" / "delegation.json"


async def test_follows_with_auto_fix_off_and_starts_nothing(
    board: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = MagicMock()
    monkeypatch.setattr("server.services.agent_service.get_agent_service", agent)

    await delegation_tracker.follow_delegated_once()

    assert _item(board)["status"] == "in_review"
    board.events.assert_awaited_once_with(
        "task:status", {"taskId": "p1:001-gh1-x", "status": "in_review"}
    )
    board.providers["quiet"].fetch_prs.assert_not_called()
    assert [c[0] for c in board.providers["p1"].method_calls] == ["fetch_prs"]
    agent.assert_not_called()


async def test_two_rounds_ask_and_send_once(board: SimpleNamespace) -> None:
    once = delegation_tracker.follow_delegated_once

    await asyncio.gather(once(), once())
    await once()

    board.providers["p1"].fetch_prs.assert_awaited_once()
    board.events.assert_awaited_once()


async def test_a_project_whose_round_is_held_is_left_alone(
    board: SimpleNamespace,
) -> None:
    """The lock another replica, or the page's Auto-Fix round, holds."""
    with auto_fix_service.round_lock(Path(board.projects["p1"]["path"])) as held:
        assert held
        await delegation_tracker.follow_delegated_once()

    board.providers["p1"].fetch_prs.assert_not_called()
    assert _item(board)["status"] == "delegated"


@pytest.mark.parametrize("broken", ["provider", "entry"])
async def test_a_failing_project_does_not_stop_the_others(
    board: SimpleNamespace, tmp_path: Path, broken: str
) -> None:
    board.projects["p2"] = _project(tmp_path / "two")
    if broken == "provider":
        board.providers["p1"].fetch_prs.side_effect = OSError("down")
    else:
        del board.projects["p1"]["path"]

    await delegation_tracker.follow_delegated_once()

    assert _item(board)["status"] == "delegated"
    assert _item(board, "p2")["status"] == "in_review"


async def test_an_item_changed_during_the_provider_call_is_kept(
    board: SimpleNamespace,
) -> None:
    async def fail_meanwhile(_filters: object) -> list[SimpleNamespace]:
        auto_fix_service.update_queue_item("p1", "001-gh1-x", status="failed")
        return [_pr()]

    board.providers["p1"].fetch_prs.side_effect = fail_meanwhile

    await delegation_tracker.follow_delegated_once()

    assert _item(board)["status"] == "failed"
    board.events.assert_not_awaited()


async def test_an_item_whose_hand_over_is_claimed_is_left_alone(
    board: SimpleNamespace,
) -> None:
    _answer(board, _pr())
    before, marker = dict(_item(board)), _marker(board).read_bytes()

    with _hand_over_claim(Path(board.projects["p1"]["path"]), "001-gh1-x"):
        await delegation_tracker.follow_delegated_once()

    assert _item(board) == before
    assert _marker(board).read_bytes() == marker
    board.events.assert_not_awaited()

    await delegation_tracker.follow_delegated_once()

    assert _item(board)["status"] == "in_review"


async def test_events_are_sent_after_every_write(board: SimpleNamespace) -> None:
    queue = board.projects["p1"]["settings"]["autoFix"]["queue"]
    queue.append({**queue[0], "issueNumber": 2, "specId": "002-gh2-y"})
    _answer(board, _pr(), _pr(number=8, title="Fix #2"))
    seen: list[list[str]] = []

    async def look(*_a: object) -> None:
        items = auto_fix_service.get_queue("p1")
        seen.append([str(i["status"]) for i in items])

    board.events.side_effect = look

    await delegation_tracker.follow_delegated_once()

    assert seen == [["in_review", "in_review"]] * 2


async def test_the_provider_is_built_off_the_event_loop(
    board: SimpleNamespace, monkeypatch: pytest.MonkeyPatch
) -> None:
    threads: list[threading.Thread] = []

    def build(project_id: str) -> MagicMock:
        threads.append(threading.current_thread())  # it may run git
        provider: MagicMock = board.providers[project_id]
        return provider

    monkeypatch.setattr(auto_fix_service, "_provider_for", build)

    await delegation_tracker.follow_delegated_once()

    assert threads and threading.current_thread() not in threads


@pytest.mark.parametrize(
    "answer",
    [
        {"author": "app/copilot-swe-agent"},  # gh
        {"author": "Copilot"},  # REST
        {"author": "app/github-copilot"},
        {"state": "MERGED"},
        {"state": "closed"},
        {"title": "Fix", "body": "Fixes #1."},
        {"created_at": datetime.now(UTC) - _DAY_OLD - timedelta(minutes=50)},
    ],
)
async def test_a_delivered_pull_request_is_never_declined(
    board: SimpleNamespace, answer: dict[str, Any]
) -> None:
    _overdue(board)
    _answer(board, _pr(**answer))

    await delegation_tracker.follow_delegated_once()

    assert _item(board)["status"] == "in_review"
    filters = board.providers["p1"].fetch_prs.call_args.args[0]
    assert filters.state == "all"
    assert filters.since < datetime.now(UTC) - _DAY_OLD


@pytest.mark.parametrize(
    "other",
    [{"title": "Fix #12"}, {"created_at": datetime.now(UTC) - 2 * _DAY_OLD}],
)
async def test_another_issues_or_an_earlier_pull_request_does_not_count(
    board: SimpleNamespace, other: dict[str, Any]
) -> None:
    _overdue(board)
    _answer(board, _pr(**other))

    await delegation_tracker.follow_delegated_once()

    assert _item(board)["status"] == "declined"
    assert not _marker(board).exists()


async def test_an_open_pull_request_wins_over_a_closed_one(
    board: SimpleNamespace,
) -> None:
    _answer(board, _pr(number=9, state="closed"), _pr(number=8))

    await delegation_tracker.follow_delegated_once()

    assert _item(board)["prNumber"] == 8


@pytest.mark.parametrize(
    ("oldest", "status"),
    [(timedelta(0), "delegated"), (3 * _DAY_OLD, "declined")],
)
async def test_nothing_is_declined_on_a_list_that_was_cut_off(
    board: SimpleNamespace, oldest: timedelta, status: str
) -> None:
    """A full list counts as whole only when it reaches back past the hand-over."""
    _overdue(board)
    other = _pr(author="someone")
    last = _pr(author="someone", updated_at=datetime.now(UTC) - oldest)
    _answer(board, *[other] * 199, last)

    await delegation_tracker.follow_delegated_once()

    assert _item(board)["status"] == status


def _rest(status: int, payload: object) -> HttpGitHubProvider:
    transport = httpx.MockTransport(lambda _r: httpx.Response(status, json=payload))
    return HttpGitHubProvider(_repo="o/r", _token="t", _transport=transport)  # noqa: S106


def _gh() -> GitHubProvider:
    provider = GitHubProvider(_repo="o/r")
    error = GHCommandError("gh pr list failed")
    provider._gh_client = MagicMock(pr_list=AsyncMock(side_effect=error))
    return provider


def _gitlab() -> GitLabProvider:
    """The list answers, one merge request in it does not: the provider drops it."""

    def serve(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/merge_requests"):
            return httpx.Response(200, json=[{"iid": 7}])
        return httpx.Response(502, json={})

    provider = GitLabProvider(_repo="o/r", _token="t", _base_url="https://gitlab.test")  # noqa: S106
    provider._client = lambda: httpx.AsyncClient(  # type: ignore[method-assign]
        transport=httpx.MockTransport(serve), base_url="https://gitlab.test"
    )
    return provider


@pytest.mark.parametrize(
    "failing",
    [lambda: _rest(403, {}), lambda: _rest(200, {"message": "odd"}), _gh, _gitlab],
    ids=["rest-status", "rest-not-a-list", "gh", "gitlab-one-mr"],
)
async def test_a_provider_error_keeps_the_items_as_they_are(
    board: SimpleNamespace, failing: Callable[[], Any]
) -> None:
    before = dict(_overdue(board))
    board.providers["p1"] = failing()

    summary = await delegation_tracker.scan_delegated_tasks("p1")

    assert not summary["declined"]
    assert _item(board) == before
    assert _marker(board).exists()
    board.events.assert_not_awaited()


async def test_a_rest_pull_request_is_found(board: SimpleNamespace) -> None:
    """A project with its own token: the real REST provider lists and matches."""
    now = datetime.now(UTC).isoformat()
    row = {
        "number": 5,
        "title": "Fix",
        "body": "Closes #1",
        "state": "closed",
        "merged_at": now,
        "user": {"login": "Copilot"},
        "created_at": now,
        "updated_at": now,
    }
    _overdue(board)
    board.providers["p1"] = _rest(200, [row])

    await delegation_tracker.follow_delegated_once()

    assert (_item(board)["status"], _item(board)["prNumber"]) == ("in_review", 5)


async def test_zero_turns_the_loop_off(monkeypatch: pytest.MonkeyPatch) -> None:
    once = AsyncMock()
    monkeypatch.setattr(delegation_tracker, "follow_delegated_once", once)
    monkeypatch.setattr(get_settings(), "DELEGATION_FOLLOW_INTERVAL_MINUTES", 0)

    await asyncio.wait_for(delegation_tracker.follow_loop(), 0.5)

    once.assert_not_awaited()


async def test_the_loop_survives_a_failed_round(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    again = asyncio.Event()
    rounds: list[int] = []

    async def fail() -> None:
        rounds.append(1)
        if len(rounds) > 1:
            again.set()
        raise OSError("store down")

    monkeypatch.setattr(delegation_tracker, "follow_delegated_once", fail)
    monkeypatch.setattr(get_settings(), "DELEGATION_FOLLOW_INTERVAL_MINUTES", 0.0001)
    task = asyncio.create_task(delegation_tracker.follow_loop())

    await asyncio.wait_for(again.wait(), 0.5)
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def test_the_server_runs_the_follower_and_stops_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real lifespan; what would touch the host or wait is switched off."""
    settings = get_settings().model_copy(
        update={
            "PROJECTS_DATA_DIR": str(tmp_path),
            "BACKEND_PATH": str(tmp_path / "none"),
            "INLINE_ORPHAN_RECONCILE_ENABLED": False,
            "WORKTREE_GC_ENABLED": False,
            "LIVENESS_SWEEP_ENABLED": False,
            "SHUTDOWN_DRAIN_SECONDS": 0,
        }
    )
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr("core.process_hardening.require_non_dumpable", lambda: None)
    monkeypatch.setattr(main, "init_db", AsyncMock())
    monkeypatch.setattr(main, "init_skills_service", lambda: None)
    monkeypatch.setattr(main, "_sweep_scratches_daily", AsyncMock())
    monkeypatch.setattr("agents.liveness_sweep.beat", lambda: None)
    monkeypatch.setattr(
        "agents.liveness_sweep.drain_own_inline_stages", lambda **_k: []
    )
    monkeypatch.setattr(
        "server.background.instance_heartbeat.heartbeat_loop", AsyncMock()
    )
    monkeypatch.setattr(
        "server.background.completion_relay.completion_relay_loop", AsyncMock()
    )
    ran = asyncio.Event()
    stopped = asyncio.Event()

    async def follow() -> None:
        ran.set()
        try:
            await asyncio.sleep(30)
        finally:
            stopped.set()

    monkeypatch.setattr(delegation_tracker, "follow_loop", follow)

    async with main.lifespan(FastAPI()):
        await asyncio.wait_for(ran.wait(), 0.5)
        assert not stopped.is_set()

    assert stopped.is_set()
