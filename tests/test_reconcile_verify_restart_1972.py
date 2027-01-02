"""#1972: a restart during evaluation or triage must not leave the task stuck."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

_WEB_SERVER = Path(__file__).parent.parent / "apps" / "web-server"
if str(_WEB_SERVER) not in sys.path:
    sys.path.insert(0, str(_WEB_SERVER))

from agents import (  # noqa: E402
    evaluator,
    planner,
    workspace_status,
)
from agents import (
    verify_dispatch as vd,
)
from agents.gen_functional import _advance_to_evaluator  # noqa: E402
from agents.handback import trigger  # noqa: E402
from agents.liveness_sweep import (  # noqa: E402
    beat,
    gc_terminal_worktrees,
    reconcile_inline_orphans,
)
from server.routes.tfactory_tasks import rerun_spec  # noqa: E402

_OLD = "old-pod-aaaaaaaa"
_NEW = "new-pod-bbbbbbbb"
_STAGES = ["evaluating", "triaging"]


@pytest.fixture(autouse=True)
def paid_runs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[str]:
    """Stand-ins for the paid runs; the list says which were started."""
    started: list[str] = []
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.delenv("TFACTORY_VERIFY_EXEC", raising=False)
    monkeypatch.delenv("TFACTORY_AUTO_EVALUATE", raising=False)
    monkeypatch.setattr(
        evaluator, "schedule_evaluator", lambda *_a, **_k: started.append("evaluator")
    )
    monkeypatch.setattr(
        planner, "schedule_planner", lambda **_k: started.append("planner")
    )
    monkeypatch.setattr(
        trigger, "maybe_handback", lambda *_a, **_k: started.append("handback")
    )
    return started


def _run_in_server(
    root: Path, stage: str, monkeypatch: pytest.MonkeyPatch, *, registered: bool = True
) -> Path:
    """The status writes of a server process that gets as far as ``stage``."""
    spec_dir = root / "workspaces" / "p" / "specs" / "s"
    (spec_dir / ".worktree").mkdir(parents=True)
    monkeypatch.setattr(workspace_status, "INSTANCE_ID", _OLD)
    monkeypatch.setattr(workspace_status, "_registered", registered)
    workspace_status.write_status_patch(spec_dir, "gen_functional", status="generated")
    asyncio.run(_advance_to_evaluator(spec_dir, spec_dir / ".worktree"))
    workspace_status.write_status_patch(spec_dir, "evaluator", status=stage)
    return spec_dir


def _status(spec_dir: Path) -> dict[str, object]:
    status: dict[str, object] = json.loads((spec_dir / "status.json").read_text())
    return status


@pytest.mark.parametrize("stage", _STAGES)
def test_an_interrupted_verify_fails_and_can_run_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    paid_runs: list[str],
    stage: str,
) -> None:
    spec_dir = _run_in_server(tmp_path, stage, monkeypatch)
    paid_runs.clear()
    notices: list[str] = []
    monkeypatch.setattr(
        workspace_status,
        "_send_completion",
        lambda _dir, status: notices.append(status["status"]),
    )

    assert reconcile_inline_orphans(tmp_path, instance_id=_NEW) == [(spec_dir, stage)]

    status = _status(spec_dir)
    assert status["status"] == "failed"
    assert status["orphaned_from"] == stage
    assert f"restarted mid-{stage}" in str(status["failed_reason"])
    assert paid_runs == []  # nothing starts by itself
    assert notices == ["failed"]  # the board is told, once

    # The same boot reclaims finished worktrees; the rerun needs this one.
    assert gc_terminal_worktrees(tmp_path) == []
    assert (spec_dir / ".worktree").is_dir()
    asyncio.run(rerun_spec(spec_dir))  # raised "Task is already active" before

    assert paid_runs == ["planner"]


@pytest.mark.parametrize("stage", _STAGES)
def test_a_live_owner_keeps_its_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    spec_dir = _run_in_server(tmp_path, stage, monkeypatch)
    beat(tmp_path, _OLD)

    assert reconcile_inline_orphans(tmp_path, instance_id=_NEW) == []
    assert _status(spec_dir)["status"] == stage


@pytest.mark.parametrize("stage", _STAGES)
def test_a_verify_job_is_left_to_its_own_reaper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    spec_dir = _run_in_server(tmp_path, stage, monkeypatch)
    vd._record_spec_worker_ref(spec_dir, {"kind": "k8s-job", "job_name": "v-1"})

    assert reconcile_inline_orphans(tmp_path, instance_id=_NEW) == []
    assert _status(spec_dir)["status"] == stage


def test_an_unreadable_job_reference_fails_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec_dir = _run_in_server(tmp_path, "evaluating", monkeypatch)
    (spec_dir / vd.SPEC_WORKER_REF_FILE).write_text("{")

    assert reconcile_inline_orphans(tmp_path, instance_id=_NEW) == []


def test_a_run_outside_the_server_is_not_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A CLI or MCP run stamps no owner and may be quiet for a long time."""
    spec_dir = _run_in_server(tmp_path, "evaluating", monkeypatch, registered=False)

    assert reconcile_inline_orphans(tmp_path, instance_id=_NEW, legacy_seconds=0) == []
    assert _status(spec_dir)["status"] == "evaluating"
