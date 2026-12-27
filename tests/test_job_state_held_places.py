"""A run that has ended gives its admission place back (#1956)."""

from __future__ import annotations

import asyncio
import json
import os
import pty
import sys
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

_WEB_SERVER = Path(__file__).parent.parent / "apps" / "web-server"
if str(_WEB_SERVER) not in sys.path:
    sys.path.insert(0, str(_WEB_SERVER))

from server import main  # noqa: E402
from server.config import get_settings  # noqa: E402
from server.database import engine as db_engine  # noqa: E402
from server.database.models import Base  # noqa: E402
from server.services import agent_service as agents  # noqa: E402
from server.services import job_state_store as jss  # noqa: E402
from server.services.agent_service import AgentService  # noqa: E402


@pytest_asyncio.fixture(autouse=True)
async def db(monkeypatch):
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(jss, "async_session_factory", factory)
    monkeypatch.setattr(db_engine, "async_session_factory", factory)
    monkeypatch.setenv("TFACTORY_MAX_CONCURRENT_VERIFIES", "1")
    yield factory
    await engine.dispose()


async def _row(factory, job_id):
    async with factory() as s:
        return await jss.DbJobStateStore(s).get(job_id)


class _Ended:
    """A subprocess that has exited."""

    stdout = stderr = None

    def __init__(self, returncode):
        self.returncode = returncode

    async def wait(self):
        return self.returncode


async def _end_run(tmp_path, native, returncode, *, stopped=False, review=False):
    task_id = "proj:001-x"
    assert await jss.try_admit_verify(task_id, service_status="running")
    spec_dir = tmp_path / ".tfactory" / "specs" / "001-x"
    spec_dir.mkdir(parents=True)
    if native:
        (spec_dir / "status.json").write_text(json.dumps({"status": native}))
    if review:
        (spec_dir / "review_state.json").write_text(json.dumps({"approved": False}))
    service = AgentService()
    proc = _Ended(returncode)
    service.running_tasks[task_id] = proc
    if stopped:
        service._task_stopped.add(task_id)
    await service._monitor_process(task_id, proc, tmp_path, "001-x")
    for _ in range(20):  # let any fire-and-forget write land
        await asyncio.sleep(0.01)


@pytest.mark.parametrize(
    "native,returncode",
    [
        ("planned", 0),
        ("planned_empty", 0),
        ("generated_empty", 0),
        ("planning", -9),
        ("pending", 1),
    ],
)
async def test_ended_run_gives_its_place_back(db, tmp_path, native, returncode):
    await _end_run(tmp_path, native, returncode)
    row = await _row(db, "proj:001-x")
    assert row["lifecycle_state"] == "stuck"  # no verdict, whatever the exit code
    assert row["service_status"] == native
    assert await jss.try_admit_verify("proj:002-y")


@pytest.mark.parametrize("how", ["stopped", "review"])
async def test_early_exit_of_the_monitor_gives_its_place_back(db, tmp_path, how):
    await _end_run(tmp_path, "planned", 1, **{how: True})
    assert await jss.try_admit_verify("proj:002-y")


async def test_a_newer_run_of_the_task_keeps_its_place(db, tmp_path):
    task_id = "proj:001-x"
    assert await jss.try_admit_verify(task_id)
    service = AgentService()
    service.running_tasks[task_id] = _Ended(None)  # the newer run
    service._task_stopped.add(task_id)
    await service._monitor_process(task_id, _Ended(1), tmp_path, "001-x")
    assert (await _row(db, task_id))["lifecycle_state"] == "running"


async def _set_ref(factory, task_id, name):
    async with factory() as s:
        await jss.DbJobStateStore(s).update_status(
            task_id,
            service_status="running",
            worker_ref={"kind": "k8s-job", "dispatch_id": name},
        )


async def test_a_kubernetes_job_row_keeps_its_place(db):
    task_id = "proj:001-x"
    assert await jss.try_admit_verify(task_id)
    await _set_ref(db, task_id, "a")
    await jss.release_run(task_id)
    assert (await _row(db, task_id))["lifecycle_state"] == "running"


async def test_the_job_ref_of_an_earlier_attempt_does_not_hold_the_place(db):
    task_id = "proj:001-x"
    assert await jss.try_admit_verify(task_id)
    await _set_ref(db, task_id, "a")
    async with db() as s:
        await jss.DbJobStateStore(s).mark_stuck(task_id, "job over")

    assert await jss.try_admit_verify(task_id)  # a portal run of the same task
    row = await _row(db, task_id)
    assert (row["result"], row["error"], row["ended_at"]) == (None, None, None)
    assert "stale_ref" not in row["admission"]  # the hub schema closes it
    await jss.release_run(task_id)
    assert (await _row(db, task_id))["lifecycle_state"] == "stuck"

    assert await jss.try_admit_verify(task_id)
    await _set_ref(db, task_id, "b")  # this attempt dispatched its own Job
    await jss.release_run(task_id)
    assert (await _row(db, task_id))["lifecycle_state"] == "running"


@pytest.mark.parametrize("guard", ["process still alive", "waiting for a place"])
async def test_the_monitor_keeps_the_place_of_a_live_or_waiting_run(
    db, tmp_path, guard
):
    task_id = "proj:001-x"
    assert await jss.try_admit_verify(task_id)
    service = AgentService()
    proc = _Ended(None if guard == "process still alive" else 1)
    if guard == "waiting for a place":
        service._starting.add(task_id)
    service._task_stopped.add(task_id)
    await service._monitor_process(task_id, proc, tmp_path, "001-x")
    assert (await _row(db, task_id))["lifecycle_state"] == "running"


async def test_a_spawn_that_fails_gives_its_place_back(db, tmp_path, monkeypatch):
    async def no_spawn(*_a, **_k):
        raise OSError("no spawn")

    fds = []
    real = pty.openpty

    def openpty():
        fds.extend(real())
        return tuple(fds)

    (tmp_path / ".tfactory" / "specs" / "001-x").mkdir(parents=True)
    monkeypatch.setattr(pty, "openpty", openpty)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_spawn)
    closed = []
    close = os.close
    monkeypatch.setattr(os, "close", lambda fd: (closed.append(fd), close(fd)))
    with pytest.raises(OSError, match="no spawn"):
        await AgentService().start_task_execution("proj:001-x", tmp_path, "001-x")
    assert set(fds) <= set(closed)
    assert (await _row(db, "proj:001-x"))["lifecycle_state"] == "stuck"


async def test_a_start_that_waits_for_a_place_gets_one(db, monkeypatch):
    """The wait itself crashed on an undefined name before the fix."""
    answers = [False, False, True]

    async def admit(*_a, **_k):
        return answers.pop(0)

    monkeypatch.setattr(jss, "try_admit_verify", admit)
    monkeypatch.setattr(AgentService, "_ADMISSION_POLL_SECONDS", 0)
    service = AgentService()
    await service._await_verify_admission("proj:001-x")
    assert not answers
    assert not service.is_queued("proj:001-x")


async def test_a_run_inside_its_spawn_keeps_its_place(db, tmp_path, monkeypatch):
    """The previous run's monitor ends before the new process is registered."""
    task_id = "proj:001-x"
    service = AgentService()
    seen = []

    async def spawn(*_a, **_k):
        service._task_stopped.add(task_id)
        await service._monitor_process(task_id, _Ended(1), tmp_path, "001-x")
        seen.append((await _row(db, task_id))["lifecycle_state"])
        raise OSError("no spawn")

    (tmp_path / ".tfactory" / "specs" / "001-x").mkdir(parents=True)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    with pytest.raises(OSError, match="no spawn"):
        await service.start_task_execution(task_id, tmp_path, "001-x")
    assert seen == ["running"]
    assert (await _row(db, task_id))["lifecycle_state"] == "stuck"


async def test_a_run_registered_during_the_release_keeps_its_place(
    db, tmp_path, monkeypatch
):
    task_id = "proj:001-x"
    assert await jss.try_admit_verify(task_id)
    service = AgentService()
    service._task_stopped.add(task_id)
    real = jss.DbJobStateStore.end_run

    async def late_start(self, job_id, **kwargs):
        service.running_tasks[job_id] = _Ended(None)
        return await real(self, job_id, **kwargs)

    monkeypatch.setattr(jss.DbJobStateStore, "end_run", late_start)
    await service._monitor_process(task_id, _Ended(1), tmp_path, "001-x")
    assert (await _row(db, task_id))["lifecycle_state"] == "running"


async def test_the_start_is_recorded_before_the_run_can_end(db, tmp_path, monkeypatch):
    """A late start record would take the place back with no one to free it."""
    done = []

    async def slow_record(*_a, **_k):
        await asyncio.sleep(0.05)
        done.append(1)

    async def spawn(*_a, **_k):
        return _Ended(0)

    async def not_run(*_a, **_k):
        return None

    for reader in ("_process_output", "_monitor_process"):
        monkeypatch.setattr(AgentService, reader, not_run)

    (tmp_path / ".tfactory" / "specs" / "001-x").mkdir(parents=True)
    monkeypatch.setattr(jss, "record_started", slow_record)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    await AgentService().start_task_execution("proj:001-x", tmp_path, "001-x")
    assert done == [1]


async def _held(factory, *job_ids):
    async with factory() as s:
        store = jss.DbJobStateStore(s)
        for job_id in job_ids:
            await store.enqueue(job_id)
            await store.grant_slot(job_id)


async def test_startup_release_frees_only_dead_web_runs(db):
    await _held(db, "proj:held", "proj:job", "proj:mine", "spec-ingest:abc", "bare")
    async with db() as s:
        await jss.DbJobStateStore(s).enqueue("proj:waiting")
    await _set_ref(db, "proj:job", "a")

    keep = {"proj:mine"}.__contains__
    assert await jss.release_dead_runs(keep) == ["proj:held", "proj:waiting"]
    assert await jss.release_dead_runs(keep) == []  # once

    for job_id in ("proj:held", "proj:waiting"):
        assert (await _row(db, job_id))["lifecycle_state"] == "stuck"
    for job_id in ("proj:job", "proj:mine", "spec-ingest:abc", "bare"):
        assert (await _row(db, job_id))["lifecycle_state"] != "stuck"


async def test_startup_release_waits_for_the_old_server_to_go(db, monkeypatch):
    await _held(db, "proj:held", "proj:mine")
    service = agents.get_agent_service()
    monkeypatch.setattr(service, "_admitted_ids", {"proj:mine"})
    seen = []

    def peer_alive():
        seen.append(1)
        return len(seen) < 4

    monkeypatch.setattr(main, "_other_replica_alive", peer_alive)
    await main._release_dead_places(0)
    assert len(seen) == 4
    assert (await _row(db, "proj:held"))["lifecycle_state"] == "stuck"
    assert (await _row(db, "proj:mine"))["lifecycle_state"] == "running"


@pytest.mark.parametrize("enabled", [True, False])
async def test_server_start_releases_unless_switched_off(
    db, tmp_path, monkeypatch, enabled
):
    async def no_db():
        return None

    settings = get_settings()
    for name, value in {
        "BACKEND_PATH": str(tmp_path / "none"),
        "PROJECTS_DATA_DIR": str(tmp_path),
        "INLINE_ORPHAN_RECONCILE_ENABLED": enabled,
        "WORKTREE_GC_ENABLED": False,
    }.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(main, "init_db", no_db)
    monkeypatch.setattr("core.process_hardening.require_non_dumpable", lambda: None)
    monkeypatch.setenv("TFACTORY_VERIFY_EXEC", "inpod")
    monkeypatch.setattr(main, "_other_replica_alive", lambda: False)
    await _held(db, "proj:held")
    async with main.lifespan(main.app):
        for _ in range(20):
            await asyncio.sleep(0.01)
        state = (await _row(db, "proj:held"))["lifecycle_state"]
    assert state == ("stuck" if enabled else "running")
    main.app.state.dead_places_task = None


@pytest.mark.parametrize("stored", ["not json", "null", "[1]"])
def test_an_unreadable_admission_value_does_not_break_the_record(stored):
    row = jss.JobState(admission_json=stored)
    assert jss.row_to_record(row)["admission"] in (None, [1])
