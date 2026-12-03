"""Every terminal verify status reaches CFactory exactly once (#1366).

``notify_terminal`` lazily reads ``agents.triager._notify_completion`` at call
time, so one recorder patched there observes every writer.
"""

from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from agents.workspace_status import (
    TERMINAL_STATUSES,
    anchor_stage_task,
    notify_terminal,
    write_status_patch,
)


@pytest.fixture
def calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []
    monkeypatch.setattr(
        "agents.triager._notify_completion",
        lambda _spec_dir, status: seen.append(status["status"]),
    )
    return seen


async def _settled(calls: list[str], n: int = 1) -> list[str]:
    # On a running loop the send goes to the default executor (#1366).
    for _ in range(200):
        if len(calls) >= n:
            break
        await asyncio.sleep(0.01)
    return calls


def _spec(tmp_path: Path, status: str) -> Path:
    spec_dir = tmp_path / "workspaces" / "p1" / "specs" / "s1"
    spec_dir.mkdir(parents=True)
    (spec_dir / "status.json").write_text(
        json.dumps({"status": status, "updated_at": "2020-01-01T00:00:00+00:00"})
    )
    return spec_dir


@pytest.mark.parametrize("status", sorted(TERMINAL_STATUSES))
def test_terminal_write_notifies_once(
    tmp_path: Path, calls: list[str], status: str
) -> None:
    write_status_patch(_spec(tmp_path, "generating"), "x", status=status)
    assert calls == [status]


@pytest.mark.parametrize("status", ["evaluator_failed", "generating"])
def test_non_terminal_write_does_not_notify(
    tmp_path: Path, calls: list[str], status: str
) -> None:
    write_status_patch(_spec(tmp_path, "planning"), "x", status=status)
    assert calls == []


@pytest.mark.asyncio
async def test_anchor_crash_notifies_evaluator_failed(
    tmp_path: Path, calls: list[str]
) -> None:
    spec_dir = _spec(tmp_path, "generated")

    async def boom() -> None:
        raise RuntimeError("boom")

    task = asyncio.create_task(boom())
    anchor_stage_task(
        task,
        set(),
        spec_dir=spec_dir,
        stage="evaluator",
        failed_status="evaluator_failed",
    )
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0)
    assert await _settled(calls) == ["evaluator_failed"]


@pytest.mark.asyncio
async def test_schedule_evaluator_notifies_on_failure(
    tmp_path: Path, calls: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import agents.evaluator as ev

    spec_dir = _spec(tmp_path, "generated")

    async def fake_run(sd: Path, pd: Path, mode: str = "initial") -> bool:
        write_status_patch(sd, "evaluator", status="evaluator_failed")
        return False

    monkeypatch.setattr(ev, "run_evaluator", fake_run)
    monkeypatch.delenv("TFACTORY_AUTO_EVALUATE", raising=False)
    task = ev.schedule_evaluator(spec_dir, tmp_path)
    assert task is not None
    await task
    assert await _settled(calls) == ["evaluator_failed"]


def test_reaper_notifies_failed(tmp_path: Path, calls: list[str], monkeypatch) -> None:
    import fcntl

    from agents import workspace_status
    from agents.verify_dispatch import _mark_spec_reaped, _record_spec_worker_ref

    spec_dir = _spec(tmp_path, "evaluating")
    ref = {
        "kind": "k8s-job",
        "job_id": "j",
        "namespace": "factory",
        "job_name": "v",
        "spec_dir": str(spec_dir),
    }
    _record_spec_worker_ref(spec_dir, ref)
    notify = workspace_status.notify_terminal

    def after_commit(spec, status):
        with (spec / ".worker_ref.lock").open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            (spec / "status.json").write_text('{"status":"evaluating"}')
        notify(spec, status)

    monkeypatch.setattr(workspace_status, "notify_terminal", after_commit)
    _mark_spec_reaped({"job_id": "j", "worker_ref": ref}, "gone")
    assert calls == ["failed"]


@pytest.mark.parametrize("verdict", ["triaged", "triager_failed"])
def test_worker_publishes_before_reaper_workspace_write(
    tmp_path: Path, calls: list[str], monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    from agents import verify_dispatch as vd

    fcntl = pytest.importorskip("fcntl")
    spec = _spec(tmp_path, "evaluating")
    ref = {
        "kind": "k8s-job",
        "job_id": "j1742",
        "job_name": "verify-j1742",
        "namespace": "factory",
        "spec_dir": str(spec),
        "workspace_uri": "s3://offline/j1742/workspace.tar.gz",
    }
    vd._record_spec_worker_ref(spec, ref)
    path = spec / "status.json"
    monkeypatch.setattr("agents.stage_events.emit_stage_event", lambda *a, **kw: None)

    async def publish_crash():
        async def crash():
            raise RuntimeError("triager crashed")

        task = anchor_stage_task(
            asyncio.create_task(crash()),
            set(),
            spec_dir=spec,
            stage="triager",
            failed_status="triager_failed",
        )
        with pytest.raises(RuntimeError, match="triager crashed"):
            await task

    def worker():
        if verdict == "triaged":
            write_status_patch(spec, "triager", status=verdict, val_level=2)
        else:
            asyncio.run(publish_crash())
        return json.loads(path.read_text())

    # Give the worker the last write before the reaper's decision. On the old
    # path the reaper already holds a stale snapshot. With locking, the worker
    # wins just before the reaper takes the workspace lock and rereads.
    worker_snapshot = None
    read_text = Path.read_text
    flock = fcntl.flock
    with monkeypatch.context() as hooks, ThreadPoolExecutor(max_workers=1) as pool:

        def publish():
            nonlocal worker_snapshot
            hooks.undo()
            worker_snapshot = pool.submit(worker).result(timeout=5)

        def after_read(self, *args, **kwargs):
            snapshot = read_text(self, *args, **kwargs)
            if self == path:
                publish()
            return snapshot

        def before_lock(fd, operation):
            if operation & fcntl.LOCK_EX:
                publish()
            return flock(fd, operation)

        hooks.setattr(Path, "read_text", after_read)
        hooks.setattr(fcntl, "flock", before_lock)
        vd._mark_spec_reaped({"job_id": "j1742", "worker_ref": ref}, "vanished")

    assert worker_snapshot is not None and worker_snapshot["status"] == verdict
    assert (json.loads(path.read_text()), calls) == (worker_snapshot, [verdict])


@pytest.mark.parametrize(
    "status", ["triager_failed", "triaged_empty", "planner_failed"]
)
def test_reaper_leaves_a_notified_verdict_alone(
    tmp_path: Path, calls: list[str], status: str
) -> None:
    from agents.verify_dispatch import _mark_spec_reaped, _record_spec_worker_ref

    spec_dir = _spec(tmp_path, status)
    ref = {
        "kind": "k8s-job",
        "job_id": "j",
        "namespace": "factory",
        "job_name": "v",
        "spec_dir": str(spec_dir),
    }
    _record_spec_worker_ref(spec_dir, ref)
    _mark_spec_reaped({"job_id": "j", "worker_ref": ref}, "gone")
    assert calls == []
    assert json.loads((spec_dir / "status.json").read_text())["status"] == status


def test_orphan_reconcile_notifies_failed(tmp_path: Path, calls: list[str]) -> None:
    from agents.liveness_sweep import reconcile_inline_orphans

    _spec(tmp_path, "planning")
    reconcile_inline_orphans(tmp_path)
    assert calls == ["failed"]


def test_notify_terminal_never_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def raiser(*_a: object) -> None:
        raise RuntimeError("down")

    monkeypatch.setattr("agents.triager._notify_completion", raiser)
    notify_terminal(_spec(tmp_path, "failed"))


def test_inline_stall_failure_notifies(tmp_path: Path, calls: list[str]) -> None:
    from datetime import UTC, datetime

    from agents.liveness import StallVerdict, mark_stalled

    spec_dir = _spec(tmp_path, "generating")
    verdict = StallVerdict(True, "generating", None, 900.0, "idle")
    assert mark_stalled(spec_dir, verdict, now=datetime.now(UTC))
    assert calls == ["failed"]


def test_job_stage_stall_does_not_notify(tmp_path: Path, calls: list[str]) -> None:
    from datetime import UTC, datetime

    from agents.liveness import StallVerdict, mark_stalled

    spec_dir = _spec(tmp_path, "evaluating")
    verdict = StallVerdict(True, "evaluating", None, 900.0, "idle")
    assert mark_stalled(spec_dir, verdict, now=datetime.now(UTC))
    assert calls == []


@pytest.mark.asyncio
async def test_notify_runs_off_the_event_loop_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    seen: list[str] = []
    threads: list[threading.Thread] = []

    def record(_spec_dir: Path, status: dict) -> None:
        threads.append(threading.current_thread())
        seen.append(status["status"])

    monkeypatch.setattr("agents.triager._notify_completion", record)
    write_status_patch(_spec(tmp_path, "planning"), "planner", status="planner_failed")
    assert await _settled(seen) == ["planner_failed"]
    assert threads[0] is not threading.current_thread()
