"""A stop sent while an ingested spec's planner runs cancels it (#1785).

The real ``run_planner`` runs; only its agent session is replaced, so the
status writes and the "no later stage" guarantee are the production ones.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

_ROOT = Path(__file__).parent.parent
for _p in (_ROOT / "apps" / "backend", _ROOT / "apps" / "web-server"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from agents import planner  # noqa: E402
from agents.handback.rerun import PlannerBusyError, rerun_pipeline  # noqa: E402
from agents.tools_pkg.tools.task_control import (  # noqa: E402
    create_spec_ingest_workspace,
)
from fastapi import HTTPException  # noqa: E402
from server.routes import execution  # noqa: E402

_SPEC = "# Checkout\n\n## Acceptance Criteria\n- AC1: the cart total is shown\n"
_REQUEST: Any = SimpleNamespace(state=SimpleNamespace(user=None))
Session = Callable[..., Awaitable[tuple[bool, object | None]]]


async def _sleeping_session(*_a: object, **_k: object) -> tuple[bool, object | None]:
    await asyncio.sleep(3600)
    return False, None


def _status(spec_dir: Path) -> dict[str, Any]:
    parsed: dict[str, Any] = json.loads((spec_dir / "status.json").read_text())
    return parsed


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Path]:
    """Make ingested workspaces under tmp_path; planners are cancelled at exit."""
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "1")
    monkeypatch.setattr(
        "prompts_pkg.prompts.get_tfactory_planner_prompt", lambda *_a, **_k: "prompt"
    )
    project = tmp_path / "sut"
    project.mkdir()
    (project / "app.py").write_text("x = 1\n")

    def _make(spec_id: str = "spec1") -> Path:
        result = create_spec_ingest_workspace(
            project_id="proj",
            spec_id=spec_id,
            spec_text=_SPEC,
            project_root=str(project),
            root=tmp_path,
            schedule=False,
        )
        return Path(result["spec_dir"])

    return _make


async def _start(
    monkeypatch: pytest.MonkeyPatch, spec_dir: Path, session: Session
) -> asyncio.Task[Any]:
    """Schedule the real planner and wait until it is inside its session."""
    monkeypatch.setattr(planner, "_run_session_with_retry", session)
    task = planner.schedule_planner(spec_dir, spec_dir.parents[3] / "sut")
    assert task is not None
    for _ in range(200):
        if task.done() or _status(spec_dir).get("status") == "planning":
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0)
    return task


async def _end(task: asyncio.Task[Any]) -> None:
    task.cancel()
    await asyncio.wait({task}, timeout=5)


@pytest.mark.asyncio
async def test_stop_during_planning_cancels_the_planner(
    workspace: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    advanced: list[object] = []
    monkeypatch.setattr(
        "agents.gen_functional.schedule_gen_functional",
        lambda *a, **_k: advanced.append(a),
    )
    spec_dir = workspace()
    task = await _start(monkeypatch, spec_dir, _sleeping_session)
    try:
        answer = await execution.stop_task("proj:spec1", _REQUEST)
        assert answer == {
            "success": True,
            "task_id": "proj:spec1",
            "message": "Planner stopped",
        }
        assert task.cancelled()
        status = _status(spec_dir)
        assert status["status"] == "planner_failed"
        assert status["phase"] == "stopped"
        assert status["planner_error"] == "stopped by request"
        assert status["stopped_at"]
        assert not status.get("stop_state")
        assert advanced == []
    finally:
        await _end(task)


@pytest.mark.asyncio
async def test_stop_resolves_a_bare_task_id(
    workspace: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _visible(*_a: object, **_k: object) -> set[str]:
        return {"proj"}

    monkeypatch.setattr(execution, "visible_project_ids", _visible)
    monkeypatch.setattr(
        execution, "resolve_task_project", lambda _t, _a: ("proj", "spec1")
    )
    spec_dir = workspace()
    task = await _start(monkeypatch, spec_dir, _sleeping_session)
    try:
        answer = await execution.stop_task("spec1", _REQUEST)
        assert answer["message"] == "Planner stopped"
        assert task.cancelled()
    finally:
        await _end(task)


@pytest.mark.asyncio
async def test_stop_without_a_planner_is_404(workspace: Callable[..., Path]) -> None:
    spec_dir = workspace()
    before = _status(spec_dir)
    with pytest.raises(HTTPException) as exc:
        await execution.stop_task("proj:spec1", _REQUEST)
    assert exc.value.status_code == 404
    assert _status(spec_dir) == before


@pytest.mark.asyncio
async def test_planner_that_finished_first_is_not_stopped(
    workspace: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _done(*_a: object, **_k: object) -> tuple[bool, object | None]:
        return False, None

    spec_dir = workspace()
    task = await _start(monkeypatch, spec_dir, _done)
    await asyncio.wait({task}, timeout=5)
    before = _status(spec_dir)
    assert await planner.stop_planner(spec_dir) is None
    assert _status(spec_dir) == before


@pytest.mark.asyncio
async def test_planner_that_swallows_the_cancel_is_stopped(
    workspace: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _swallow(*_a: object, **_k: object) -> tuple[bool, object | None]:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            pass  # swallowing the cancel is the case under test
        return False, None

    spec_dir = workspace()
    task = await _start(monkeypatch, spec_dir, _swallow)
    try:
        # The planner ended without a plan because of the stop: it is stopped.
        assert await planner.stop_planner(spec_dir) == "stopped"
        assert task.done() and not task.cancelled()
        assert _status(spec_dir)["phase"] == "stopped"
    finally:
        await _end(task)


@pytest.mark.asyncio
async def test_cancel_that_surfaces_as_another_error_is_still_a_stop(
    workspace: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # The SDK's cleanup can turn the cancel into a different exception.
    async def _raises(*_a: object, **_k: object) -> tuple[bool, object | None]:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            raise RuntimeError("cleanup failed") from None
        return False, None

    spec_dir = workspace()
    task = await _start(monkeypatch, spec_dir, _raises)
    answer = await execution.stop_task("proj:spec1", _REQUEST)
    assert answer["message"] == "Planner stopped"
    assert task.done() and not task.cancelled()
    status = _status(spec_dir)
    assert (status["status"], status["phase"]) == ("planner_failed", "stopped")


@pytest.mark.asyncio
async def test_planner_that_finished_its_plan_despite_the_cancel_is_not_stopped(
    workspace: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _plans(spec_dir: Path, *_a: object, **_k: object) -> tuple[bool, object]:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            planner._write_status_patch(spec_dir, status="planned", phase="done")
        return False, None

    spec_dir = workspace()
    task = await _start(monkeypatch, spec_dir, _plans)
    assert await planner.stop_planner(spec_dir) is None
    assert task.done()
    assert _status(spec_dir)["status"] == "planned"


@pytest.mark.asyncio
async def test_pending_mark_is_kept_when_the_status_moved_on(
    workspace: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _stubborn(*_a: object, **_k: object) -> tuple[bool, object | None]:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await asyncio.sleep(3600)
        return False, None

    monkeypatch.setattr(planner, "_STOP_TIMEOUT_S", 0.05)
    spec_dir = workspace()
    task = await _start(monkeypatch, spec_dir, _stubborn)
    await planner.stop_planner(spec_dir)
    planner._write_status_patch(spec_dir, status="planning", phase="rerun")
    await _end(task)
    await asyncio.sleep(0)
    # Not this stop's status any more: the callback leaves it alone.
    assert _status(spec_dir)["stop_state"] == "cancel_pending"


@pytest.mark.asyncio
async def test_planner_that_ignores_the_cancel_gets_202(
    workspace: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _stubborn(*_a: object, **_k: object) -> tuple[bool, object | None]:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await asyncio.sleep(3600)  # only a second cancel ends it
        return False, None

    monkeypatch.setattr(planner, "_STOP_TIMEOUT_S", 0.05)
    spec_dir = workspace()
    task = await _start(monkeypatch, spec_dir, _stubborn)
    try:
        answer = await execution.stop_task("proj:spec1", _REQUEST)
        assert answer.status_code == 202
        assert json.loads(answer.body) == {
            "success": True,
            "task_id": "proj:spec1",
            "status": "stopping",
        }
        assert not task.done()
        status = _status(spec_dir)
        assert status["status"] == "planner_failed"
        assert status["phase"] == "stopped"
        assert status["stop_state"] == "cancel_pending"
        await _end(task)
        await asyncio.sleep(0)
        assert task.cancelled()
        assert not _status(spec_dir).get("stop_state")
    finally:
        await _end(task)


@pytest.mark.asyncio
async def test_late_cleanup_error_after_202_keeps_the_stop_and_blocks_rerun(
    workspace: Callable[..., Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = asyncio.Event()

    async def _slow_cleanup(*_a: object, **_k: object) -> tuple[bool, object | None]:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await release.wait()
            raise RuntimeError("cleanup failed") from None
        return False, None

    monkeypatch.setattr(planner, "_STOP_TIMEOUT_S", 0.05)
    spec_dir = workspace()
    task = await _start(monkeypatch, spec_dir, _slow_cleanup)
    try:
        assert await planner.stop_planner(spec_dir) == "stopping"
        with pytest.raises(PlannerBusyError):
            rerun_pipeline("proj", "spec1", root=tmp_path)
        release.set()
        await asyncio.wait({task})
        await asyncio.sleep(0)
        status = _status(spec_dir)
        assert status["status"] == "planner_failed"
        assert status["phase"] == "stopped"
        assert status["planner_error"] == "stopped by request"
        assert not status.get("stop_state")
    finally:
        await _end(task)


@pytest.mark.asyncio
@pytest.mark.parametrize(("subtasks", "follow_up"), [(1, "rerun"), (0, "reingest")])
async def test_plan_that_arrives_after_an_accepted_stop_is_discarded(
    workspace: Callable[..., Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    subtasks: int,
    follow_up: str,
) -> None:
    release = asyncio.Event()
    scheduled: list[str] = []
    monkeypatch.setattr(
        "agents.gen_functional.schedule_gen_functional",
        lambda *_a, **_k: scheduled.append("generate"),
    )
    monkeypatch.setattr(
        "agents.gen_functional._advance_to_evaluator",
        lambda *_a: scheduled.append("verify"),
    )

    async def _outlives(
        spec_dir: Path, *_a: object, **_k: object
    ) -> tuple[bool, object]:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            await release.wait()
        # What a retry and the replan's verify path do before the plan is in.
        planner._write_status_patch(spec_dir, status="planning", phase="retry")
        await planner._advance_to_evaluator(spec_dir, spec_dir)
        (spec_dir / "test_plan.json").write_text("late plan")
        return True, object()

    monkeypatch.setattr(planner, "_STOP_TIMEOUT_S", 0.05)
    monkeypatch.setattr(planner, "_apply_auth_and_truncate", lambda *_a: ([], subtasks))
    spec_dir = workspace()
    task = await _start(monkeypatch, spec_dir, _outlives)
    try:
        assert await planner.stop_planner(spec_dir) == "stopping"
        release.set()
        await asyncio.wait({task}, timeout=5)
        await asyncio.sleep(0)
        assert task.done() and task.result() is True
        status = _status(spec_dir)
        assert (status["status"], status["phase"]) == ("planner_failed", "stopped")
        assert status["planner_error"] == "stopped by request"
        assert not status.get("stop_state")
        assert scheduled == []

        if follow_up == "reingest":
            assert _status(workspace())["status"] == "pending"
        else:
            monkeypatch.setenv("TFACTORY_AUTO_PLAN", "0")
            (tmp_path / "projects.json").write_text(
                json.dumps({"proj": {"name": "proj", "path": str(tmp_path / "sut")}})
            )
            assert rerun_pipeline("proj", "spec1", root=tmp_path)["status"] == "pending"
            # The new planner must write its own: the discarded one cannot pass.
            assert not (spec_dir / "test_plan.json").exists()
            assert (spec_dir / "test_plan.stopped.json").read_text() == "late plan"
    finally:
        await _end(task)


@pytest.mark.asyncio
async def test_stop_without_a_planner_module_is_404(
    workspace: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace()
    monkeypatch.setitem(sys.modules, "agents.planner", None)
    with pytest.raises(HTTPException) as refused:
        await execution.stop_task("proj:spec1", _REQUEST)
    assert refused.value.status_code == 404


@pytest.mark.asyncio
async def test_stop_leaves_another_specs_planner_alone(
    workspace: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await _start(monkeypatch, workspace("spec1"), _sleeping_session)
    second = await _start(monkeypatch, workspace("spec2"), _sleeping_session)
    try:
        await execution.stop_task("proj:spec1", _REQUEST)
        assert first.cancelled()
        assert not second.done()
    finally:
        await _end(first)
        await _end(second)


@pytest.mark.asyncio
@pytest.mark.parametrize("stopped_in", [1, 2])
async def test_a_stopped_planner_pays_for_no_further_session(
    workspace: Callable[..., Path], monkeypatch: pytest.MonkeyPatch, stopped_in: int
) -> None:
    """The session swallows the cancel and leaves no plan (#1995)."""
    spec_dir = workspace()
    paid: list[int] = []

    async def _invoke(*_a: object, **_k: object) -> tuple[str, str, dict[str, Any]]:
        paid.append(len(paid) + 1)
        if paid[-1] == stopped_in:
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(3600)
        return "complete", "", {}

    async def _client(*_a: object, **_k: object) -> object:
        return object()

    monkeypatch.setattr(planner, "_invoke_session", _invoke)
    monkeypatch.setattr(planner, "_resolve_planner_client", _client)
    monkeypatch.setattr(planner, "_planning_reached_a_model", lambda _d: True)
    task = planner.schedule_planner(spec_dir, spec_dir.parent)
    assert task is not None
    try:
        for _ in range(200):
            if len(paid) == stopped_in:
                break
            await asyncio.sleep(0.005)
        answer = await execution.stop_task("proj:spec1", _REQUEST)
        assert answer["message"] == "Planner stopped"
        assert task.cancelled()
        assert len(paid) == stopped_in
        assert _status(spec_dir)["phase"] == "stopped"
    finally:
        await _end(task)
