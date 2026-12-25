"""#1942: finished hand-back claims go; a running handed-over spec is not deleted."""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from agents import task_lock
from agents import verify_dispatch as vd
from fastapi import HTTPException

_WEB = Path(__file__).resolve().parents[1] / "apps" / "web-server"
if str(_WEB) not in sys.path:
    sys.path.insert(0, str(_WEB))

from server.routes import tasks  # noqa: E402

_WEEK = 7 * 24 * 3600


def _claim(root: Path, name: str, age: float) -> Path:
    path = root / ".handback-claims" / name
    path.parent.mkdir(exist_ok=True)
    path.touch()
    then = time.time() - age
    os.utime(path, (then, then))
    return path


def test_only_old_claims_are_removed(tmp_path: Path) -> None:
    old = _claim(tmp_path, "old", _WEEK + 3600)
    young = _claim(tmp_path, "young", _WEEK - 3600)
    ahead = _claim(tmp_path, "ahead", -3600)  # another replica's faster clock

    vd._prune_handback_claims(tmp_path)

    assert not old.exists()
    assert young.exists()
    assert ahead.exists()


@pytest.mark.parametrize("webhook", ["", "http://hook.invalid"])
def test_the_restore_pass_removes_old_claims(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, webhook: str
) -> None:
    monkeypatch.setenv("TFACTORY_COMPLETION_WEBHOOK", webhook)
    monkeypatch.setattr(vd.completion_outbox, "relay_once", lambda: None)
    monkeypatch.setattr(vd, "_undecided_packed_specs", lambda root: [])
    old = _claim(tmp_path, "old", _WEEK + 3600)

    asyncio.run(
        vd.restore_packed_workspaces_once(
            object(), str(tmp_path), publish_completion=True
        )
    )

    assert not old.exists()


def test_a_link_among_the_claims_stays(tmp_path: Path) -> None:
    victim = tmp_path / "victim"
    victim.touch()
    link = _claim(tmp_path, "old", _WEEK * 2).parent / "link"
    link.symlink_to(victim)
    os.utime(link, (1, 1), follow_symlinks=False)

    vd._prune_handback_claims(tmp_path)

    assert link.is_symlink()
    assert victim.exists()


def test_a_claim_whose_age_cannot_be_read_stays(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = _claim(tmp_path, "unreadable", _WEEK * 2)
    real = os.lstat

    def lstat(path, *args, **kwargs):
        if str(path) == str(kept):
            raise OSError("no")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)
    vd._prune_handback_claims(tmp_path)

    assert kept.exists()


def test_claim_cleanup_does_not_follow_links(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim"
    victim.touch()
    os.utime(victim, (1, 1))
    root = tmp_path / "data"
    root.mkdir()
    (root / ".handback-claims").symlink_to(outside)

    vd._prune_handback_claims(root)

    assert victim.exists()


@pytest.fixture
def spec(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "workspaces" / "p1" / "specs" / "s1"
    path.mkdir(parents=True)
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(tasks, "load_projects", lambda: {})
    return path


def _status(spec: Path, **fields: object) -> None:
    (spec / "status.json").write_text(json.dumps(fields))


async def _refused(spec: Path) -> str:
    with pytest.raises(HTTPException) as exc:
        await tasks.delete_task("s1")
    assert exc.value.status_code == 409
    assert spec.is_dir()
    return str(exc.value.detail)


@pytest.mark.parametrize(
    "status",
    [
        "pending",
        "planning",
        "planned",
        "generating",
        "evaluating",
        "evaluated",
        "triaging",
        "reviewing",
        "queued",
        "running",
        "in_progress",
        "planned_empty",
        "replan_needed",
    ],
)
async def test_a_running_or_queued_spec_is_not_deleted(spec: Path, status: str) -> None:
    _status(spec, status=status)
    assert status in await _refused(spec)


_OLD = "2000-01-01T00:00:00+00:00"


@pytest.mark.parametrize("status", ["evaluating", "triaging", "reviewing"])
async def test_a_stage_lost_in_a_restart_says_how_to_delete_it(
    spec: Path, status: str
) -> None:
    _status(spec, status=status, updated_at=_OLD)  # age alone proves nothing
    assert "set status to failed in status.json" in await _refused(spec)
    _status(spec, status="failed", updated_at=_OLD)
    await tasks.delete_task("s1")
    assert not spec.exists()


@pytest.mark.parametrize(
    "status", ["pending", "planned", "planned_empty", "replan_needed", "evaluated"]
)
async def test_a_hand_off_nothing_picked_up_is_deleted(spec: Path, status: str) -> None:
    _status(spec, status=status, updated_at=_OLD)
    await tasks.delete_task("s1")
    assert not spec.exists()


async def test_a_fresh_hand_off_is_not_deleted(spec: Path) -> None:
    _status(spec, status="pending", updated_at=datetime.now(UTC).isoformat())
    assert "next stage" in await _refused(spec)


async def test_a_running_review_is_not_deleted(spec: Path) -> None:
    now = datetime.now(UTC).isoformat()
    _status(spec, status="triaged", review_status="reviewing", updated_at=now)
    assert "review" in await _refused(spec)


async def test_a_spec_with_a_live_planner_is_not_deleted(
    spec: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agents.handback import rerun  # noqa: PLC0415

    monkeypatch.setattr(rerun, "planner_running", lambda spec_dir: True)
    _status(spec, status="stalled")
    assert "planner" in await _refused(spec)


async def test_the_check_runs_under_the_task_lock(
    spec: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agents.handback import rerun  # noqa: PLC0415

    seen = []

    async def check(spec_dir: Path) -> None:
        with pytest.raises(task_lock.TaskBusyError), task_lock.task_lock(spec_dir):
            pass
        seen.append(spec_dir)

    monkeypatch.setattr(rerun, "refuse_while_verify_job_runs", check)
    await tasks.delete_task("s1")
    assert seen == [spec]


async def test_the_workspace_copy_wins_over_the_project_copy(
    spec: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    copy = tmp_path / "repo" / ".tfactory" / "specs" / "s1"
    copy.mkdir(parents=True)
    projects = {"p1": {"path": str(tmp_path / "repo")}}
    monkeypatch.setattr(tasks, "load_projects", lambda: projects)
    _status(spec, status="planning")
    with pytest.raises(HTTPException) as exc:
        await tasks.delete_task("p1:s1")
    assert exc.value.status_code == 409
    assert spec.is_dir() and copy.is_dir()


async def test_a_running_project_copy_is_not_deleted(
    spec: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec.rmdir()
    copy = tmp_path / "repo" / ".tfactory" / "specs" / "s1"
    copy.mkdir(parents=True)
    projects = {"p1": {"path": str(tmp_path / "repo")}}
    monkeypatch.setattr(tasks, "load_projects", lambda: projects)
    _status(copy, status="planning")
    with pytest.raises(HTTPException) as exc:
        await tasks.delete_task("p1:s1")
    assert exc.value.status_code == 409
    assert copy.is_dir()


async def test_a_spec_under_a_linked_folder_is_not_deleted(
    spec: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    spec.parent.rename(outside)
    spec.parent.symlink_to(outside)
    with pytest.raises(HTTPException) as exc:
        await tasks.delete_task("s1")
    assert exc.value.status_code == 409
    assert (outside / "s1").is_dir()


async def test_a_spec_being_started_is_not_deleted(spec: Path) -> None:
    _status(spec, status="generated", verify_pending=True)
    await _refused(spec)


async def test_a_spec_waiting_for_its_job_is_not_deleted(
    spec: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def active(namespace: str, name: str):
        return True, True, False

    monkeypatch.setattr(vd, "_probe_job", active)
    _status(spec, status="stalled")
    (spec / vd.SPEC_WORKER_REF_FILE).write_text(
        json.dumps({"kind": "k8s-job", "job_name": "j"})
    )
    assert "verify Job" in await _refused(spec)


async def test_a_spec_with_an_unreadable_status_is_not_deleted(spec: Path) -> None:
    for text in ("{", "[]"):
        (spec / "status.json").write_text(text)
        await _refused(spec)


async def test_a_linked_spec_folder_is_not_deleted(spec: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").touch()
    spec.rmdir()
    spec.symlink_to(outside)
    with pytest.raises(HTTPException) as exc:
        await tasks.delete_task("s1")
    assert exc.value.status_code == 409
    assert (outside / "keep").exists()


@pytest.mark.parametrize(
    "fields",
    [
        None,
        {"status": "triaged"},
        {"status": "failed"},
        {"status": "generated"},
        {"status": "stalled"},
    ],
)
async def test_a_spec_at_rest_is_deleted(spec: Path, fields: dict | None) -> None:
    if fields:
        _status(spec, **fields)
    await tasks.delete_task("s1")
    assert not spec.exists()


async def test_a_linked_folder_under_the_project_copy_is_refused(
    spec: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec.rmdir()
    outside = tmp_path / "outside"
    (outside / "s1").mkdir(parents=True)
    repo = tmp_path / "repo"
    (repo / ".tfactory").mkdir(parents=True)
    (repo / ".tfactory" / "specs").symlink_to(outside)
    monkeypatch.setattr(tasks, "load_projects", lambda: {"p1": {"path": str(repo)}})
    with pytest.raises(HTTPException) as exc:
        await tasks.delete_task("p1:s1")
    assert exc.value.status_code == 409
    assert (outside / "s1").is_dir()


async def test_work_started_during_the_job_probe_is_seen(
    spec: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agents.handback import rerun  # noqa: PLC0415

    async def start_meanwhile(spec_dir: Path) -> None:
        _status(spec_dir, status="triaging")

    monkeypatch.setattr(rerun, "refuse_while_verify_job_runs", start_meanwhile)
    _status(spec, status="stalled")
    assert "triaging" in await _refused(spec)


def _agent_service():
    from server.services.agent_service import get_agent_service  # noqa: PLC0415

    return get_agent_service()


async def test_a_spec_with_a_running_agent_is_not_deleted(
    spec: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(_agent_service().running_tasks, "p1:s1", object())
    assert "on this server" in await _refused(spec)


async def test_a_run_waiting_for_a_slot_is_not_deleted(
    spec: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.services import job_state_store  # noqa: PLC0415

    seen = []

    async def admit(task_id: str, **kwargs: object) -> bool:
        seen.append(await _refused(spec))
        return True

    monkeypatch.setattr(job_state_store, "try_admit_verify", admit)
    await _agent_service()._await_verify_admission("p1:s1")
    assert "on this server" in seen[0]
    await tasks.delete_task("s1")
    assert not spec.exists()


def _packed_ref(spec: Path) -> Path:
    path = spec / vd.SPEC_WORKER_REF_FILE
    path.write_text(json.dumps({"job_id": "j1", "workspace_uri": "file:///x"}))
    return path


async def test_a_spec_waiting_for_its_result_is_not_deleted(spec: Path) -> None:
    _status(spec, status="stuck")
    _packed_ref(spec)
    assert "result" in await _refused(spec)


async def test_a_spec_with_a_result_that_never_came_is_deleted(spec: Path) -> None:
    then = time.time() - _WEEK - 3600
    os.utime(_packed_ref(spec), (then, then))
    await tasks.delete_task("s1")
    assert not spec.exists()


async def test_a_spec_with_a_restored_result_is_deleted(spec: Path) -> None:
    from agents import verify_workspace as vw  # noqa: PLC0415

    _packed_ref(spec)
    (spec / vw.RESTORED_SENTINEL).write_text(
        json.dumps({"job_id": "j1", "restored": False})
    )
    await tasks.delete_task("s1")
    assert not spec.exists()


@pytest.mark.parametrize("stamp", [{}, {"updated_at": "not a date"}])
async def test_a_hand_off_without_a_stamp_goes_by_the_file_age(
    spec: Path, stamp: dict
) -> None:
    """The pfactory pickup writes ``pending`` with no ``updated_at``."""
    _status(spec, status="pending", **stamp)
    assert "next stage" in await _refused(spec)
    os.utime(spec / "status.json", (1, 1))
    await tasks.delete_task("s1")
    assert not spec.exists()


@pytest.mark.parametrize("task_id", ["p1:s1", "s1"])
async def test_a_running_project_copy_is_refused_under_either_id(
    spec: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, task_id: str
) -> None:
    spec.rmdir()
    copy = tmp_path / "repo" / ".tfactory" / "specs" / "s1"
    copy.mkdir(parents=True)
    projects = {"p1": {"path": str(tmp_path / "repo")}}
    monkeypatch.setattr(tasks, "load_projects", lambda: projects)
    monkeypatch.setitem(_agent_service().running_tasks, "p1:s1", object())
    with pytest.raises(HTTPException) as exc:
        await tasks.delete_task(task_id)
    assert exc.value.status_code == 409
    assert copy.is_dir()
