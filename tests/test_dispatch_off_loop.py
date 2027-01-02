"""Starting a verify Job leaves the server answering, and a stop honest (#1856)."""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from agents import gen_functional as gf
from agents import (
    planner,
    review_lane,
    task_lock,
    verify_dispatch,
    workspace_status,
)
from agents.handback import rerun
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

_WEB = Path(__file__).parent.parent / "apps" / "web-server"
if str(_WEB) not in sys.path:
    sys.path.insert(0, str(_WEB))

from server import main  # noqa: E402
from server.config import get_settings  # noqa: E402
from server.database.engine import get_db  # noqa: E402
from server.database.models import Base  # noqa: E402
from server.routes import (  # noqa: E402
    execution,
    handback,
    project_authz,
    tfactory_tasks,
)
from server.services.job_state_store import get_job_state_store  # noqa: E402

# The package exports an object of the same name.
mcp_router = importlib.import_module("server.mcp_stdio.router")

_JOB_STARTING = "The verify Job is being started; it cannot be stopped"
_REQUEST: Any = SimpleNamespace(state=SimpleNamespace(user=None))


class Task:
    """One task in ``generated``, with a fake dispatch that counts its Jobs."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.dir = root / "workspaces" / "proj" / "specs" / "spec1"
        (self.dir / "findings").mkdir(parents=True)
        self.jobs: list[str] = []
        self.in_pod: list[Any] = []
        self.events: list[Any] = []
        self.seconds = 0.0
        self.locked = threading.Event()  # the dispatch runs, inside the lock
        self.write("generated")

    def write(self, status: str, rerun_count: int = 0, **fields: Any) -> None:
        document = {"status": status, "rerun_count": rerun_count, **fields}
        (self.dir / "status.json").write_text(json.dumps(document))

    def status(self) -> dict[str, Any]:
        parsed: dict[str, Any] = json.loads((self.dir / "status.json").read_text())
        return parsed

    def dispatch(self, spec_dir: Path, _project_dir: Path) -> bool:
        self.locked.set()
        time.sleep(self.seconds)
        self.jobs.append(spec_dir.name)
        return True

    def advance(self) -> Awaitable[None]:
        return gf._advance_to_evaluator(self.dir, self.root)


@pytest.fixture
def task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Task:
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("TFACTORY_VERIFY_EXEC", "kubejob")
    monkeypatch.setenv("TFACTORY_AUTO_EVALUATE", "1")
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "0")
    projects = {"proj": {"name": "proj", "path": str(tmp_path)}}
    (tmp_path / "projects.json").write_text(json.dumps(projects))
    for module in (project_authz, execution, tfactory_tasks, handback):
        for name in ("_load_projects", "load_projects"):
            if hasattr(module, name):
                monkeypatch.setattr(module, name, lambda: projects)
    monkeypatch.setattr(get_settings(), "DISABLE_AUTH", True)
    made = Task(tmp_path)
    monkeypatch.setattr(gf, "_dispatch_verify_as_job_if_enabled", made.dispatch)
    monkeypatch.setattr(
        "agents.evaluator.schedule_evaluator", lambda *a, **_k: made.in_pod.append(a)
    )
    monkeypatch.setattr(
        workspace_status,
        "_send_completion",
        lambda _dir, status: made.events.append(status["phase"]),
    )
    return made


@pytest.fixture
async def client(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[httpx.AsyncClient]:
    async def no_db() -> SimpleNamespace:
        return SimpleNamespace()

    monkeypatch.setitem(main.app.dependency_overrides, get_db, no_db)
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as http:
        yield http


async def _started(task: Task) -> None:
    async with asyncio.timeout(5):
        while task.dir not in gf.DISPATCHING:
            await asyncio.sleep(0.01)


def _run_normal(task: Task, monkeypatch: pytest.MonkeyPatch) -> asyncio.Task[Any]:
    async def run(spec_dir: Path, project_dir: Path, **_kwargs: Any) -> None:
        await gf._advance_to_evaluator(spec_dir, project_dir)

    monkeypatch.setattr(gf, "run_gen_functional", run)
    gf.schedule_gen_functional(task.dir, task.root, mode="initial")
    [running] = gf._BG_GEN_FUNCTIONAL_TASKS
    return running


def _run_replan(task: Task, _monkeypatch: pytest.MonkeyPatch) -> asyncio.Task[Any]:
    return _planner(planner._advance_to_evaluator(task.dir, task.root), task)


def _planner(body: Any, task: Task) -> asyncio.Task[Any]:
    running = asyncio.create_task(body, name=f"planner:{task.dir}")
    planner._BG_PLANNER_TASKS.add(running)
    running.add_done_callback(planner._BG_PLANNER_TASKS.discard)
    return running


async def _ignores_the_cancel(task: Task) -> None:
    try:
        await asyncio.sleep(60)
    except asyncio.CancelledError:
        await planner._advance_to_evaluator(task.dir, task.root)


# ── O1: the server keeps answering ───────────────────────────────────────────


async def test_health_answers_while_a_job_is_created(
    task: Task, client: httpx.AsyncClient
) -> None:
    await client.get("/api/health")  # its first call imports modules
    task.seconds = 3.0
    gaps = []

    async def tick() -> None:
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.02)
            gaps.append(time.monotonic() - last)
            last = time.monotonic()

    ticker = asyncio.create_task(tick())
    running = asyncio.ensure_future(task.advance())
    await asyncio.sleep(0.1)
    begin = time.monotonic()
    answer = await client.get("/api/health")
    took = time.monotonic() - begin
    assert not running.done()
    await running
    await asyncio.sleep(0.05)
    ticker.cancel()
    assert answer.status_code == 200
    assert took < 1
    assert max(gaps) < 1
    assert task.jobs == ["spec1"]


# ── O2, O4: a stop is refused during the dispatch, and works before it ───────


async def test_a_stop_before_the_dispatch_makes_no_job(task: Task) -> None:
    task.write("planning")
    running = _planner(asyncio.sleep(60), task)
    await asyncio.sleep(0)
    answer = await execution.stop_task("proj:spec1", _REQUEST)
    assert answer["message"] == "Planner stopped"
    assert running.cancelled()
    assert task.status()["phase"] == "stopped"
    assert task.jobs == []


@pytest.mark.parametrize("run", [_run_normal, _run_replan], ids=["normal", "replan"])
async def test_a_stop_during_the_dispatch_is_refused(
    task: Task,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    run: Callable[[Task, pytest.MonkeyPatch], asyncio.Task[Any]],
) -> None:
    task.seconds = 1.0
    running = run(task, monkeypatch)
    await _started(task)
    before = task.status()  # after the dispatch's own marker (#1857)
    answer = await client.post("/api/tasks/proj:spec1/stop")
    assert (answer.status_code, answer.json()["detail"]) == (409, _JOB_STARTING)
    assert task.status() == before
    await running
    assert task.jobs == ["spec1"]
    assert not gf.DISPATCHING


async def test_the_mcp_stop_passes_the_refusal_on(
    task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    audited = []

    async def audit(*args: Any) -> None:
        audited.append(args)

    monkeypatch.setattr(mcp_router, "acw_principal", lambda _key: None)
    monkeypatch.setattr(mcp_router, "_audit_mcp_write", audit)
    task.seconds = 0.5
    running = asyncio.ensure_future(task.advance())
    await _started(task)
    with pytest.raises(HTTPException) as refused:
        await mcp_router.proxy_stop_task("proj:spec1", _REQUEST, key=None)
    assert (refused.value.status_code, refused.value.detail) == (409, _JOB_STARTING)
    assert audited == []
    await running


async def test_a_planner_that_ignores_the_cancel_and_dispatches(
    task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(planner, "_STOP_TIMEOUT_S", 0.3)
    task.seconds = 1.0
    running = _planner(_ignores_the_cancel(task), task)
    await asyncio.sleep(0.05)
    assert await planner.stop_planner(task.dir) == "dispatching"
    await running
    assert task.status()["status"] == "generated"
    assert task.jobs == ["spec1"]


async def test_a_dispatch_that_failed_keeps_its_status(
    task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(spec_dir: Path, _project_dir: Path) -> bool:
        workspace_status.write_status_patch(
            spec_dir, "x", status="failed", phase="verify_dispatch_failed"
        )
        return True

    monkeypatch.setattr(gf, "_dispatch_verify_as_job_if_enabled", fail)
    _planner(_ignores_the_cancel(task), task)
    await asyncio.sleep(0.05)
    assert await planner.stop_planner(task.dir) is None
    assert task.status()["phase"] == "verify_dispatch_failed"
    assert task.events == ["verify_dispatch_failed"]


# ── O3: a rerun is refused, or takes over ────────────────────────────────────


async def test_reruns_are_busy_during_the_dispatch(
    task: Task, client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = SimpleNamespace(
        INBOUND_HANDBACK_ENABLED=True, INBOUND_HANDBACK_SECRET="s"
    )
    monkeypatch.setattr(handback, "get_settings", lambda: settings)
    handback._RATE_LIMITER.reset()
    task.seconds = 2.0
    running = asyncio.ensure_future(task.advance())
    assert await asyncio.to_thread(task.locked.wait, 5)
    with pytest.raises(task_lock.TaskBusyError) as busy:
        rerun.rerun_pipeline("proj", "spec1", root=task.root)
    route = await client.post(
        "/api/tfactory/tasks/spec1/rerun", params={"project_id": "proj"}
    )
    assert (route.status_code, route.json()["detail"]) == (409, busy.value.detail)
    payload = handback.AIFactoryCompletePayload(tfactory_task_id="proj:spec1")
    with pytest.raises(HTTPException) as refused:
        await handback.aifactory_complete(payload, x_tfactory_handback_token="s")
    assert (refused.value.status_code, refused.value.detail) == (409, busy.value.detail)
    assert not running.done()
    await running
    assert task.jobs == ["spec1"]
    assert task.status()["rerun_count"] == 0


async def test_a_rerun_that_wins_the_gap_leaves_no_job(task: Task) -> None:
    attempt = gf._attempt(task.status())
    task.write("generated", rerun_count=1)
    assert await gf._dispatch_when_free(task.dir, task.root, attempt)
    assert task.jobs == []


async def test_a_rerun_during_the_wait_for_the_lock_takes_over(task: Task) -> None:
    with task_lock.writer_lock(task.dir):
        running = asyncio.ensure_future(task.advance())
        await _started(task)
        await asyncio.sleep(0.1)
        assert task.jobs == []
        task.write("pending", rerun_count=1)
    await running
    assert (task.jobs, task.in_pod) == ([], [])
    assert task.status() == {"status": "pending", "rerun_count": 1}


async def test_a_rerun_that_dispatches_during_the_wait_gets_its_job(task: Task) -> None:
    with task_lock.writer_lock(task.dir):
        old = asyncio.ensure_future(task.advance())
        await _started(task)
        await asyncio.sleep(0.1)
        task.write("generated", rerun_count=1)
        new = asyncio.ensure_future(task.advance())
        await asyncio.sleep(0.1)
    await asyncio.gather(old, new)
    assert (task.jobs, task.in_pod) == (["spec1"], [])


def test_a_rerun_waits_for_another_status_writer(task: Task) -> None:
    task.write("failed")
    again = threading.Thread(
        target=rerun.rerun_pipeline, args=("proj", "spec1"), kwargs={"root": task.root}
    )
    with workspace_status.worker_ref_lock(task.dir):
        again.start()
        again.join(0.5)
        assert task.status()["status"] == "failed"
    again.join(10)
    assert (task.status()["status"], task.status()["rerun_count"]) == ("pending", 1)


async def test_a_second_caller_makes_no_second_job(task: Task) -> None:
    task.seconds = 0.5
    first = asyncio.ensure_future(task.advance())
    await _started(task)
    await task.advance()
    await first
    assert (task.jobs, task.in_pod) == (["spec1"], [])
    assert not gf.DISPATCHING


# ── O5: no status goes back ──────────────────────────────────────────────────


def test_an_overlapping_review_write_keeps_evaluating(
    task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    read = review_lane._read_status
    has_read = threading.Event()

    def slow_read(spec_dir: Path) -> dict[str, Any]:
        status = read(spec_dir)
        has_read.set()
        time.sleep(0.5)  # the other writer comes between this read and the write
        return status

    monkeypatch.setattr(review_lane, "_read_status", slow_read)
    review = threading.Thread(
        target=review_lane._write_status_patch,
        args=(task.dir,),
        kwargs={"review_status": "reviewing"},
    )
    review.start()
    assert has_read.wait(5)
    workspace_status.write_status_patch(task.dir, "x", status="evaluating")
    review.join()
    status = task.status()
    assert (status["status"], status["review_status"]) == ("evaluating", "reviewing")


# ── O6: the lock, the in-pod answer and the server exit ──────────────────────


async def test_a_lock_that_gets_free_is_waited_for(task: Task) -> None:
    with task_lock.writer_lock(task.dir):
        running = asyncio.ensure_future(task.advance())
        await _started(task)
        await asyncio.sleep(0.1)
        assert task.jobs == []
    await running
    assert task.jobs == ["spec1"]


async def test_a_lock_that_stays_busy_fails_once(
    task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gf, "_LOCK_WAIT_SECONDS", 1)
    begin = time.monotonic()
    with task_lock.writer_lock(task.dir):
        await task.advance()
    assert time.monotonic() - begin < 1.8  # no sleep after the last try
    assert (task.jobs, task.in_pod) == ([], [])
    assert task.status()["status"] == "failed"
    assert task.events == ["verify_dispatch_failed"]


async def test_a_task_deleted_during_the_wait_is_left_alone(
    task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gf, "_LOCK_WAIT_SECONDS", 1)
    with task_lock.writer_lock(task.dir):
        running = asyncio.ensure_future(task.advance())
        await _started(task)
        task.dir.rename(task.root / "gone")
        await running
    assert not task.dir.exists()
    assert (task.jobs, task.in_pod, task.events) == ([], [], [])


async def test_the_thread_keeps_the_lock_when_the_loop_goes_down(task: Task) -> None:
    task.seconds = 1.0
    running = asyncio.ensure_future(task.advance())
    assert await asyncio.to_thread(task.locked.wait, 5)
    gf.DISPATCHING[task.dir][1].cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert task.jobs == []
    with pytest.raises(task_lock.TaskBusyError), task_lock.writer_lock(task.dir):
        pass
    await asyncio.sleep(1.2)
    assert task.jobs == ["spec1"]
    with task_lock.writer_lock(task.dir):
        pass


async def test_the_in_pod_answer_is_kept(
    task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gf, "_dispatch_verify_as_job_if_enabled", lambda *_a: False)
    await task.advance()
    assert len(task.in_pod) == 1


@asynccontextmanager
async def _server(
    task: Task, monkeypatch: pytest.MonkeyPatch, drain: float
) -> AsyncIterator[None]:
    """The real start and exit of the server, without its database and loops."""

    async def no_db() -> None:
        return None

    settings = get_settings()
    for name, value in {
        "BACKEND_PATH": str(task.root / "none"),
        "PROJECTS_DATA_DIR": str(task.root),
        "INLINE_ORPHAN_RECONCILE_ENABLED": False,
        "WORKTREE_GC_ENABLED": False,
        "SHUTDOWN_DRAIN_SECONDS": drain,
    }.items():
        monkeypatch.setattr(settings, name, value)
    monkeypatch.setattr(main, "init_db", no_db)
    monkeypatch.setattr("core.process_hardening.require_non_dumpable", lambda: None)
    monkeypatch.setenv("TFACTORY_VERIFY_EXEC", "inpod")  # no reconcile loop
    async with main.lifespan(main.app):
        monkeypatch.setenv("TFACTORY_VERIFY_EXEC", "kubejob")
        yield


async def test_the_server_exit_waits_for_a_dispatch(
    task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _server(task, monkeypatch, drain=20):
        task.seconds = 1.0
        running = asyncio.ensure_future(task.advance())
        await _started(task)
        running.cancel()  # the caller goes, the dispatch stays
    assert task.jobs == ["spec1"]


async def test_the_server_exit_waits_for_a_dispatch_a_stage_starts(
    task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def stage() -> None:
        await asyncio.sleep(0.5)  # ends while the exit waits for the stages
        task.write("generated")
        await task.advance()

    async with _server(task, monkeypatch, drain=20):
        task.seconds = 3.0  # longer than one poll of the stage wait
        task.write("generating", owner_instance=workspace_status.INSTANCE_ID)
        running = asyncio.create_task(stage())
    assert task.jobs == ["spec1"]
    await running


async def test_the_server_exit_does_not_wait_for_a_busy_executor(
    task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.get_running_loop()
    async with _server(task, monkeypatch, drain=0.5):
        loop.set_default_executor(ThreadPoolExecutor(1))
        busy = loop.run_in_executor(None, time.sleep, 3)
        begin = time.monotonic()
    assert time.monotonic() - begin < 2.5
    await busy


async def test_the_server_exit_has_one_deadline(
    task: Task, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _server(task, monkeypatch, drain=0.5):
        task.seconds = 3.0
        running = asyncio.ensure_future(task.advance())
        await _started(task)
        begin = time.monotonic()
    assert time.monotonic() - begin < 2.5
    assert task.jobs == []
    await running


# ── the real dispatch ────────────────────────────────────────────────────────


async def test_the_real_dispatch_runs_under_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_verify_dispatch import _FakeSandbox  # noqa: PLC0415

    monkeypatch.setenv("TFACTORY_VERIFY_EXEC", "kubejob")
    monkeypatch.setenv("TFACTORY_AUTO_EVALUATE", "1")
    task = Task(tmp_path)
    url = f"sqlite+aiosqlite:///{tmp_path}/db"
    engine = create_async_engine(url, poolclass=NullPool)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    await engine.dispose()

    @asynccontextmanager
    async def store_for(_store: Any) -> AsyncIterator[Any]:
        own = create_async_engine(url, poolclass=NullPool)
        async with async_sessionmaker(own, expire_on_commit=False)() as session:
            yield get_job_state_store(session), True
        await own.dispose()

    applied = []

    async def apply(_namespace: str, manifest: Any) -> None:
        await asyncio.sleep(0.5)
        applied.append(manifest)

    monkeypatch.setattr(verify_dispatch, "_store_for", store_for)
    monkeypatch.setattr(
        verify_dispatch, "_pack_workspace_for", lambda **_k: "s3://b/w.tar.gz"
    )
    monkeypatch.setattr(
        verify_dispatch, "_control_plane_data_root", lambda: str(tmp_path)
    )
    monkeypatch.setattr(
        verify_dispatch,
        "dispatch_verify_job",
        partial(
            verify_dispatch.dispatch_verify_job,
            sandbox=_FakeSandbox(data_root=str(tmp_path)),
            apply_fn=apply,
        ),
    )
    running = asyncio.ensure_future(task.advance())
    await _started(task)
    assert await planner.stop_planner(task.dir) == "dispatching"
    await running
    assert len(applied) == 1
    assert task.status()["status"] == "evaluating"
