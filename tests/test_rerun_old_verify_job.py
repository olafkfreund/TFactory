"""#1853: a rerun must not run beside an earlier attempt's verify Job."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_WEB_SERVER = Path(__file__).parent.parent / "apps" / "web-server"
if str(_WEB_SERVER) not in sys.path:
    sys.path.insert(0, str(_WEB_SERVER))

from agents import task_lock  # noqa: E402
from agents import verify_dispatch as vd  # noqa: E402
from agents.handback import rerun  # noqa: E402
from agents.tools_pkg.tools import task_control  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from server.routes import handback as hb  # noqa: E402
from server.routes import tfactory_tasks as routes  # noqa: E402

from tests import test_verify_dispatch as dispatch_tests  # noqa: E402
from tests.test_handback_webhook import _call, _env, _seed  # noqa: E402, F401
from tests.test_verify_workspace import (  # noqa: E402, F401
    _SPEC_REL,
    _job_runs,
    _pack,
    _restore,
    data_root,
    fake_s3,
)

_FakeSandbox = dispatch_tests._FakeSandbox
_RecordingApply = dispatch_tests._RecordingApply
spec_dir = dispatch_tests.spec_dir  # fixture
store = dispatch_tests.store  # fixture


class _ApiError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(str(status))
        self.status = status


def _cluster(
    monkeypatch: pytest.MonkeyPatch, job: str, sd: Path | None = None
) -> list[bool]:
    """``job`` is running | done | gone | unreadable | hanging. With ``sd``, the
    returned list says for each probe whether the task lock was held."""
    held: list[bool] = []

    class _Batch:
        async def read_namespaced_job(self, name: str, namespace: str) -> object:
            if sd is not None:
                # Recorded, not asserted: _probe_job swallows exceptions.
                try:
                    with task_lock.task_lock(sd):
                        held.append(False)
                except task_lock.TaskBusyError:
                    held.append(True)
            if job == "hanging":
                await asyncio.sleep(3600)
            if job in ("gone", "unreadable"):
                raise _ApiError(404 if job == "gone" else 500)
            done = [SimpleNamespace(type="Complete", status="True")]
            return SimpleNamespace(
                metadata=SimpleNamespace(annotations={}),
                status=SimpleNamespace(
                    succeeded=0, conditions=done if job == "done" else []
                ),
            )

    class _Api:
        async def close(self) -> None:
            return None

    async def _k8s_batch() -> tuple[object, object]:
        return _Api(), _Batch()

    monkeypatch.setattr(vd, "_k8s_batch", _k8s_batch)
    return held


def _ref(sd: Path, **extra: object) -> None:
    ref = {"kind": "k8s-job", "namespace": "factory", "job_name": "j", **extra}
    (sd / "worker_ref.json").write_text(json.dumps(ref))


def _task(root: Path) -> Path:
    sd = _seed(root, status="failed")
    _ref(sd)
    return sd


def _snapshot(sd: Path) -> dict[str, bytes]:
    return {
        str(p.relative_to(sd)): p.read_bytes()
        for p in sorted(sd.rglob("*"))
        if p.is_file() and not p.name.endswith(".lock")
    }


async def _web(sd: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _ok(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(routes, "_authorize_spec_request", _ok)
    await routes._rerun_route("001-login", None)


async def _mcp() -> dict:
    tool = next(
        t for t in task_control.create_task_control_tools() if t.name == "task_rerun"
    )
    return await tool.handler({"task_id": "001-login"})


@pytest.mark.parametrize("job", ["running", "unreadable", "hanging", "corrupt"])
async def test_every_entry_refuses_and_writes_nothing(tmp_path, monkeypatch, job):
    sd = _task(tmp_path)
    held = _cluster(monkeypatch, job, sd)
    if job == "corrupt":
        (sd / "worker_ref.json").write_text("{not json")
    monkeypatch.setattr(rerun, "_JOB_PROBE_SECONDS", 0.05, raising=False)
    advanced: list[object] = []

    async def _advance(*args: object) -> None:
        advanced.append(args)

    monkeypatch.setattr(hb, "_advance_worktree_for_fix", _advance)
    before = _snapshot(sd)

    with pytest.raises(HTTPException) as web:
        await _web(sd, monkeypatch)
    assert web.value.status_code == 409
    assert "verify Job" in web.value.detail

    with pytest.raises(HTTPException) as back:
        await _call()
    assert back.value.status_code == 409
    assert back.value.detail["action"] == "verify_job_running"

    answer = await _mcp()
    assert answer.get("isError") and "verify Job" in json.dumps(answer)
    assert _snapshot(sd) == before
    assert advanced == []
    assert held == ([] if job == "corrupt" else [True] * 3)


@pytest.mark.parametrize("entry", ["web", "handback", "mcp"])
@pytest.mark.parametrize("job", ["done", "gone"])
async def test_an_ended_job_does_not_block_a_rerun(tmp_path, monkeypatch, job, entry):
    # One entry per task: after a rerun the handback answers already_running
    # before it reaches the probe.
    sd = _task(tmp_path)
    held = _cluster(monkeypatch, job, sd)
    if entry == "web":
        await _web(sd, monkeypatch)
    elif entry == "handback":
        assert (await _call())["action"] == "retest"
    else:
        assert not (await _mcp()).get("isError")
    assert json.loads((sd / "status.json").read_text())["rerun_count"] == 1
    assert held == [True]


async def test_an_unanswered_create_blocks_a_rerun(tmp_path, monkeypatch):
    sd = _task(tmp_path)
    _ref(sd, create_pending_until=4_000_000_000)
    _cluster(monkeypatch, "gone")
    with pytest.raises(HTTPException) as web:
        await _web(sd, monkeypatch)
    assert web.value.status_code == 409


async def test_dispatch_records_the_attempt_number(monkeypatch, store, spec_dir):
    monkeypatch.setenv("TFACTORY_IMAGE", "img")
    monkeypatch.setattr(vd, "_pack_workspace_for", lambda **_kw: "s3://b/w")
    (spec_dir / "status.json").write_text('{"status": "pending", "rerun_count": 2}')
    result = await vd.dispatch_verify_job(
        job_id="proj:046",
        spec_dir=spec_dir,
        project_dir=spec_dir.parent,
        sandbox=_FakeSandbox(namespace="factory"),
        store=store,
        apply_fn=_RecordingApply(),
    )
    assert result.worker_ref["rerun_count"] == 2


def test_the_reaper_leaves_a_rerun_of_the_old_attempt_alone(tmp_path):
    (tmp_path / "status.json").write_text(
        json.dumps({"status": "pending", "rerun_count": 1})
    )
    ref = {
        "kind": "k8s-job",
        "namespace": "factory",
        "job_name": "j",
        "job_id": "job-1",
        "dispatch_id": "old",
        "spec_dir": str(tmp_path),
        "rerun_count": 0,
    }
    (tmp_path / "worker_ref.json").write_text(json.dumps(ref))
    vd._mark_spec_reaped({"job_id": "job-1", "worker_ref": ref}, "vanished")
    assert json.loads((tmp_path / "status.json").read_text())["status"] == "pending"


def test_an_old_archive_is_not_restored_over_a_rerun(fake_s3, data_root, tmp_path):
    uri = _pack(data_root)
    _job_runs(tmp_path, uri)
    status = data_root / _SPEC_REL / "status.json"
    status.write_text('{"status": "pending", "rerun_count": 1}')

    assert _restore(data_root, uri) is False
    assert json.loads(status.read_text())["status"] == "pending"
