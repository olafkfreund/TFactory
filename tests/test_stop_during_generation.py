"""A stop sent while an ingested spec's tests are written ends the generator (#1995).

The real planner, generator and stop route run; only the agent sessions and the
later stages are replaced.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_ROOT = Path(__file__).parent.parent
for _p in (_ROOT / "apps" / "backend", _ROOT / "apps" / "web-server"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from agents import gen_functional, planner  # noqa: E402
from agents.handback.rerun import PlannerBusyError, rerun_pipeline  # noqa: E402
from agents.tools_pkg.tools.task_control import (  # noqa: E402
    create_spec_ingest_workspace,
)
from fastapi import HTTPException  # noqa: E402
from server.routes import execution  # noqa: E402

_SPEC = "# Login\n\n## Acceptance Criteria\n- AC1: a user can log in\n"
_PROJECT = Path(__file__).parent / "fixtures" / "planner_smoke" / "project_tree"
_SOURCE = (
    "from app.auth import login_user\n\n\n"
    "def test_login_user_exists():\n    assert callable(login_user)\n"
)
_REQUEST: Any = SimpleNamespace(state=SimpleNamespace(user=None))
Session = Callable[[Path], Awaitable[str]]


def _status(spec_dir: Path) -> dict[str, Any]:
    parsed: dict[str, Any] = json.loads((spec_dir / "status.json").read_text())
    return parsed


def _stopped(spec_dir: Path) -> bool:
    status = _status(spec_dir)
    return (status["status"], status["phase"]) == ("planner_failed", "stopped")


def _write_test(spec_dir: Path, number: int) -> None:
    path = spec_dir / "tests" / f"test_s{number}.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_SOURCE)


def _write_plan(spec_dir: Path) -> None:
    subtasks = [
        {
            "id": f"s{i}",
            "description": "log a user in",
            "status": "pending",
            "lane": "unit",
            "target": "app.auth.login_user",
            "rationale": "no coverage yet",
            "files_to_create": [f"tests/test_s{i}.py"],
        }
        for i in range(2)
    ]
    phase = {"phase": 1, "name": "Unit", "type": "implementation", "depends_on": []}
    plan = {
        "feature": "login",
        "workflow_type": "feature",
        "phases": [{**phase, "subtasks": subtasks}],
    }
    (spec_dir / "test_plan.json").write_text(json.dumps(plan))


class _Client:
    async def __aenter__(self) -> _Client:
        return self

    async def __aexit__(self, *_a: object) -> None:
        return None


@pytest.fixture
def later(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What the generator starts after its own work."""
    started: list[str] = []
    monkeypatch.setattr(
        "agents.evaluator.schedule_evaluator",
        lambda *_a, **_k: started.append("verify"),
    )
    monkeypatch.setattr(
        "agents.planner.schedule_planner", lambda *_a, **_k: started.append("replan")
    )
    return started


@pytest.fixture
def workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[[], Path]]:
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("TFACTORY_AUTO_GENERATE", "1")
    monkeypatch.setenv("TFACTORY_AUTO_EVALUATE", "1")
    monkeypatch.delenv("TFACTORY_VERIFY_EXEC", raising=False)
    project = tmp_path / "sut"
    project.mkdir()
    (project / "app.py").write_text("x = 1\n")

    async def _resolve(*_a: object) -> _Client:
        return _Client()

    monkeypatch.setattr(gen_functional, "_resolve_client", _resolve)

    def _make() -> Path:
        result = create_spec_ingest_workspace(
            project_id="proj",
            spec_id="spec1",
            spec_text=_SPEC,
            project_root=str(project),
            root=tmp_path,
            schedule=False,
        )
        return Path(result["spec_dir"])

    yield _make


def _sessions(monkeypatch: pytest.MonkeyPatch, session: Session) -> list[int]:
    """Replace the paid session; the list grows by one per session."""
    paid: list[int] = []

    async def _invoke(
        _client: object, _prompt: str, spec_dir: Path, _verbose: bool
    ) -> tuple[str, str, dict[str, Any]]:
        paid.append(len(paid))
        return await session(spec_dir), "", {}

    monkeypatch.setattr(gen_functional, "_invoke_session", _invoke)
    return paid


async def _start(spec_dir: Path, paid: list[int]) -> asyncio.Task[Any]:
    """Schedule the real generator and wait until it is inside its session."""
    _write_plan(spec_dir)
    task = gen_functional.schedule_gen_functional(spec_dir, _PROJECT)
    assert task is not None
    for _ in range(100):
        if paid or task.done():
            break
        await asyncio.sleep(0.005)
    return task


async def _end(task: asyncio.Task[Any]) -> None:
    task.cancel()
    await asyncio.wait({task}, timeout=0.5)


async def _sleeps(_spec_dir: Path) -> str:
    await asyncio.sleep(3600)
    return "complete"


async def _swallows_and_writes(spec_dir: Path) -> str:
    try:
        await asyncio.sleep(3600)
    except asyncio.CancelledError:
        _write_test(spec_dir, 0)
    return "complete"


async def _swallows_and_writes_nothing(_spec_dir: Path) -> str:
    try:
        await asyncio.sleep(3600)
    except asyncio.CancelledError:
        pass  # a rejection, and so a replan, would follow
    return "complete"


async def _swallows_as_session_error(_spec_dir: Path) -> str:
    try:
        await asyncio.sleep(3600)
    except asyncio.CancelledError:
        pass
    return "error"


async def _raises_another_error(_spec_dir: Path) -> str:
    try:
        await asyncio.sleep(3600)
    except asyncio.CancelledError:
        raise RuntimeError("cleanup failed") from None
    return "complete"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "session",
    [
        _sleeps,
        _swallows_and_writes,
        _swallows_and_writes_nothing,
        _swallows_as_session_error,
        _raises_another_error,
    ],
)
async def test_stop_ends_the_generator(
    workspace: Callable[[], Path],
    monkeypatch: pytest.MonkeyPatch,
    later: list[str],
    session: Session,
) -> None:
    paid = _sessions(monkeypatch, session)
    spec_dir = workspace()
    task = await _start(spec_dir, paid)
    try:
        answer = await execution.stop_task("proj:spec1", _REQUEST)
        assert answer["message"] == "Planner stopped"
        assert task.done()
        assert _stopped(spec_dir)
        assert not _status(spec_dir).get("stop_state")
        assert paid == [0]
        assert later == []
        # A stopped attempt is replaced by a new ingest.
        assert _status(workspace())["status"] == "pending"
    finally:
        await _end(task)


@pytest.mark.asyncio
async def test_slow_generator_gets_202_and_holds_off_rerun(
    workspace: Callable[[], Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    later: list[str],
) -> None:
    release = asyncio.Event()

    async def _slow(spec_dir: Path) -> str:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            while not release.is_set():  # deaf to a second cancel too
                with contextlib.suppress(asyncio.CancelledError):
                    await release.wait()
        _write_test(spec_dir, 0)
        return "complete"

    monkeypatch.setattr(planner, "_STOP_TIMEOUT_S", 0.05)
    paid = _sessions(monkeypatch, _slow)
    spec_dir = workspace()
    task = await _start(spec_dir, paid)
    try:
        answer = await execution.stop_task("proj:spec1", _REQUEST)
        assert answer.status_code == 202
        assert _stopped(spec_dir)
        assert _status(spec_dir)["stop_state"] == "cancel_pending"
        again = await execution.stop_task("proj:spec1", _REQUEST)
        assert again.status_code == 202
        with pytest.raises(PlannerBusyError):
            rerun_pipeline("proj", "spec1", root=tmp_path)
        with pytest.raises(FileExistsError):
            workspace()

        release.set()
        await asyncio.wait({task}, timeout=0.5)
        await asyncio.sleep(0)
        assert task.cancelled()
        assert _stopped(spec_dir)
        assert not _status(spec_dir).get("stop_state")
        assert paid == [0]
        assert later == []

        monkeypatch.setenv("TFACTORY_AUTO_PLAN", "0")
        (tmp_path / "projects.json").write_text(
            json.dumps({"proj": {"name": "proj", "path": str(tmp_path / "sut")}})
        )
        assert rerun_pipeline("proj", "spec1", root=tmp_path)["status"] == "pending"
        assert (spec_dir / "test_plan.stopped.json").exists()
    finally:
        release.set()
        await _end(task)


@pytest.mark.asyncio
async def test_stop_while_dispatching_is_refused(
    workspace: Callable[[], Path], monkeypatch: pytest.MonkeyPatch, later: list[str]
) -> None:
    paid = _sessions(monkeypatch, _sleeps)
    spec_dir = workspace()
    task = await _start(spec_dir, paid)
    monkeypatch.setitem(
        gen_functional.DISPATCHING,
        spec_dir,
        (("generated", None), asyncio.get_running_loop().create_future()),
    )
    try:
        with pytest.raises(HTTPException) as refused:
            await execution.stop_task("proj:spec1", _REQUEST)
        assert refused.value.status_code == 409
        assert not task.done()
        assert _status(spec_dir)["status"] == "generating"
    finally:
        await _end(task)


@pytest.mark.asyncio
async def test_finished_generator_is_not_overwritten(
    workspace: Callable[[], Path], monkeypatch: pytest.MonkeyPatch, later: list[str]
) -> None:
    async def _writes(spec_dir: Path) -> str:
        _write_test(spec_dir, len(list((spec_dir / "tests").glob("*.py"))))
        return "complete"

    paid = _sessions(monkeypatch, _writes)
    spec_dir = workspace()
    (spec_dir / "tests").mkdir(exist_ok=True)
    task = await _start(spec_dir, paid)
    await asyncio.wait({task}, timeout=0.5)
    before = _status(spec_dir)
    assert before["status"] == "generated"
    assert await planner.stop_planner(spec_dir) is None
    assert _status(spec_dir) == before
    assert later == ["verify"]


@pytest.mark.asyncio
async def test_generator_that_hands_over_is_not_overwritten(
    workspace: Callable[[], Path], monkeypatch: pytest.MonkeyPatch, later: list[str]
) -> None:
    """The verify is dispatched, but the generator's task has not returned yet."""

    async def _writes(spec_dir: Path) -> str:
        _write_test(spec_dir, len(list((spec_dir / "tests").glob("*.py"))))
        return "complete"

    async def _hands_over(*_a: object) -> None:
        later.append("verify")
        await asyncio.sleep(3600)

    monkeypatch.setattr(gen_functional, "_advance_to_evaluator", _hands_over)
    paid = _sessions(monkeypatch, _writes)
    spec_dir = workspace()
    (spec_dir / "tests").mkdir(exist_ok=True)
    task = await _start(spec_dir, paid)
    try:
        for _ in range(100):
            if later:
                break
            await asyncio.sleep(0.005)
        before = _status(spec_dir)
        assert before["status"] == "generated"
        assert await planner.stop_planner(spec_dir) is None
        assert not task.done()
        assert _status(spec_dir) == before
    finally:
        await _end(task)


@pytest.mark.asyncio
@pytest.mark.parametrize("planned", ["planned", "planned_empty"])
async def test_generator_that_has_not_begun_is_stopped(
    workspace: Callable[[], Path],
    monkeypatch: pytest.MonkeyPatch,
    later: list[str],
    planned: str,
) -> None:
    paid = _sessions(monkeypatch, _sleeps)
    spec_dir = workspace()
    _write_plan(spec_dir)
    planner._write_status_patch(spec_dir, status=planned)
    task = gen_functional.schedule_gen_functional(spec_dir, _PROJECT)
    assert task is not None
    assert await planner.stop_planner(spec_dir) == "stopped"
    assert task.done()
    assert _stopped(spec_dir)
    assert paid == []
    assert later == []


@pytest.mark.asyncio
async def test_generator_of_a_planner_that_outran_the_stop_is_stopped(
    workspace: Callable[[], Path], monkeypatch: pytest.MonkeyPatch, later: list[str]
) -> None:
    paid = _sessions(monkeypatch, _sleeps)
    spec_dir = workspace()
    _write_plan(spec_dir)
    started: list[asyncio.Task[Any] | None] = []

    async def _plans() -> None:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            planner._write_status_patch(spec_dir, status="planned", phase="done")
            planner._advance_to_gen_functional(spec_dir, _PROJECT)
            started.extend(gen_functional._BG_GEN_FUNCTIONAL_TASKS)

    task = asyncio.create_task(_plans(), name=f"planner:{spec_dir}")
    planner._BG_PLANNER_TASKS.add(task)
    task.add_done_callback(planner._BG_PLANNER_TASKS.discard)
    await asyncio.sleep(0)
    assert await planner.stop_planner(spec_dir) == "stopped"
    assert started and all(t is not None and t.cancelled() for t in started)
    assert _stopped(spec_dir)
    assert len(paid) <= 1  # it may have opened its first session before the cancel
    assert later == []


@pytest.mark.asyncio
async def test_replan_scheduled_just_before_the_stop_is_stopped_too(
    workspace: Callable[[], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _writes_nothing(_spec_dir: Path) -> str:
        return "complete"

    async def _planning(*_a: object, **_k: object) -> tuple[bool, object | None]:
        await asyncio.sleep(3600)
        return False, None

    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "1")
    monkeypatch.setattr(planner, "_run_session_with_retry", _planning)
    monkeypatch.setattr(
        "prompts_pkg.prompts.get_tfactory_planner_prompt", lambda *_a, **_k: "p"
    )
    paid = _sessions(monkeypatch, _writes_nothing)
    spec_dir = workspace()
    task = await _start(spec_dir, paid)
    await asyncio.wait({task}, timeout=0.5)
    replan = planner.live_planner(spec_dir)
    assert replan is not None
    try:
        answer = await execution.stop_task("proj:spec1", _REQUEST)
        assert answer["message"] == "Planner stopped"
        assert replan.done()
        assert _stopped(spec_dir)
    finally:
        await _end(replan)
