"""#1857: a server that dies while starting a verify leaves no task at ``generated``."""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "apps" / "backend"))

from agents import gen_functional as gf  # noqa: E402
from agents import workspace_status as ws  # noqa: E402
from agents.handback.rerun import rerun_pipeline  # noqa: E402
from agents.liveness_sweep import (  # noqa: E402
    beat,
    reconcile_inline_orphans,
)


class Killed(BaseException):
    pass


@pytest.fixture
def spec(tmp_path, monkeypatch):
    monkeypatch.setenv("TFACTORY_VERIFY_EXEC", "kubejob")
    monkeypatch.setenv("TFACTORY_AUTO_EVALUATE", "1")
    monkeypatch.setattr(ws, "_registered", True)
    folder = tmp_path / "workspaces" / "p" / "specs" / "s"
    folder.mkdir(parents=True)
    (folder / "status.json").write_text(json.dumps({"status": "generated"}))
    return folder


def _killed_while_dispatching(spec, monkeypatch) -> None:
    def die(*_args):
        raise Killed

    monkeypatch.setattr(gf, "_dispatch_attempt", die)
    with pytest.raises(Killed):
        asyncio.run(gf._advance_to_evaluator(spec, spec))


def _status(spec) -> dict:
    return json.loads((spec / "status.json").read_text())


def _later() -> datetime:
    return datetime.now(UTC) + timedelta(days=1)


def test_task_killed_while_dispatching_is_failed(tmp_path, spec, monkeypatch):
    _killed_while_dispatching(spec, monkeypatch)

    out = reconcile_inline_orphans(tmp_path, now=_later(), instance_id="new-pod")

    assert out == [(spec, "generated")]
    status = _status(spec)
    assert status["status"] == "failed"
    assert status["phase"] == "control_plane_restart"
    assert "mid-generated" in status["failed_reason"]
    assert status["completion_id"]  # the failure is announced (#1846)


def test_live_owner_is_left_alone(tmp_path, spec, monkeypatch):
    _killed_while_dispatching(spec, monkeypatch)
    beat(tmp_path, ws.INSTANCE_ID)

    out = reconcile_inline_orphans(tmp_path, instance_id="other-pod", legacy_seconds=0)

    assert out == []


def test_unregistered_process_claims_no_owner(tmp_path, spec, monkeypatch):
    monkeypatch.setattr(ws, "_registered", False)
    (spec / "status.json").write_text(
        json.dumps({"status": "generated", "owner_instance": "dead-pod"})
    )
    _killed_while_dispatching(spec, monkeypatch)

    assert _status(spec)["owner_instance"] is None
    # Ownerless: the grace period applies, so a live CLI dispatch is not failed.
    assert reconcile_inline_orphans(tmp_path, instance_id="new-pod") == []
    assert reconcile_inline_orphans(tmp_path, now=_later(), instance_id="new-pod")


def test_resting_generated_is_left_alone(tmp_path, spec, monkeypatch):
    monkeypatch.setenv("TFACTORY_AUTO_EVALUATE", "0")
    (spec / "status.json").write_text(
        json.dumps({"status": "generated", "verify_pending": True})  # earlier run
    )
    asyncio.run(gf._advance_to_evaluator(spec, spec))

    assert _status(spec)["verify_pending"] is False
    assert reconcile_inline_orphans(tmp_path, now=_later(), instance_id="x") == []


def test_running_dispatch_is_not_failed(tmp_path, spec, monkeypatch):
    seen: list = []

    def dispatch(*_args):  # this pod has no heartbeat, so a peer takes it for dead
        seen.append(
            reconcile_inline_orphans(tmp_path, now=_later(), instance_id="peer-pod")
        )
        return True

    monkeypatch.setattr(gf, "_dispatch_verify_as_job_if_enabled", dispatch)
    asyncio.run(gf._advance_to_evaluator(spec, spec))

    assert seen == [[]]
    assert _status(spec)["status"] == "generated"


def test_marker_cleared_during_the_sweep_is_left_alone(tmp_path, spec, monkeypatch):
    _killed_while_dispatching(spec, monkeypatch)

    def cleared(*_args, **_kwargs):
        ws.write_status_patch(spec, "gen_functional", verify_pending=False)
        return False

    monkeypatch.setattr("agents.liveness_sweep.instance_alive", cleared)

    assert reconcile_inline_orphans(tmp_path, instance_id="other-pod") == []
    assert _status(spec)["status"] == "generated"


def test_only_a_generated_task_is_marked(spec, monkeypatch):
    (spec / "status.json").write_text(json.dumps({"status": "triaged"}))

    _killed_while_dispatching(spec, monkeypatch)

    assert "verify_pending" not in _status(spec)
    assert "owner_instance" not in _status(spec)


def test_new_status_drops_the_marker(spec):
    (spec / "status.json").write_text(
        json.dumps({"status": "generated", "verify_pending": True})  # before rollback
    )

    ws.write_status_patch(spec, "gen_functional", status="generated")

    assert "verify_pending" not in _status(spec)


def test_the_failure_is_sent_once(tmp_path, spec, monkeypatch):
    sent: list = []
    monkeypatch.setattr(
        "agents.triager._notify_completion",
        lambda _spec, status: sent.append(status["completion_id"]) or True,
    )
    _killed_while_dispatching(spec, monkeypatch)

    reconcile_inline_orphans(tmp_path, now=_later(), instance_id="new-pod")
    ws.replay_completions(tmp_path)

    assert sent == [_status(spec)["completion_id"]]
    assert _status(spec)["completion_sent"] == sent[0]


def test_a_rerun_drops_the_marker(tmp_path, spec, monkeypatch):
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "0")
    (spec / "status.json").write_text(
        json.dumps({"status": "failed", "verify_pending": True})
    )

    (tmp_path / "projects.json").write_text(  # a rerun needs a base clone (#1798)
        json.dumps({"p": {"name": "p", "path": str(tmp_path / "p")}})
    )

    rerun_pipeline("p", "s", root=tmp_path)

    assert _status(spec)["status"] == "pending"
    assert "verify_pending" not in _status(spec)
