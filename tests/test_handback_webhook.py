"""Tests for the inbound AIFactory completion webhook (epic #182).

POST /api/handback/aifactory-complete — AIFactory's "fix done" signal that
auto-re-tests a TFactory task, bounded by the existing loop guard. The async
handler is called directly (house pattern: no live AIFactory, no network).

Skipped automatically in venvs without FastAPI (see tests/conftest.py).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from pydantic import ValidationError

# Make apps/web-server importable for `server.routes.handback`.
_WEB_SERVER = Path(__file__).parent.parent / "apps" / "web-server"
if str(_WEB_SERVER) not in sys.path:
    sys.path.insert(0, str(_WEB_SERVER))

from agents import source_identity, task_lock  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from server.routes import handback as hb  # noqa: E402

SECRET = "s3cret"


class _Settings:
    INBOUND_HANDBACK_ENABLED = True
    INBOUND_HANDBACK_SECRET = SECRET


def _seed(root: Path, *, status="triaged", failures=("t_bad",), source_extra=None):
    """Seed a workspace task: status.json + verdicts.json + source.json."""
    sd = root / "workspaces" / "demo" / "specs" / "001-login"
    (sd / "findings").mkdir(parents=True)
    (sd / "context").mkdir(parents=True)
    (sd / "status.json").write_text(
        json.dumps(
            {
                "status": status,
                "phase": "triager_complete",
                "lane_progress": {"unit": "complete"},
                "rerun_count": 0,
            }
        )
    )
    verdicts = [{"test_id": "t_ok", "verdict": "accept"}]
    verdicts += [{"test_id": t, "verdict": "reject"} for t in failures]
    (sd / "findings" / "verdicts.json").write_text(json.dumps({"verdicts": verdicts}))
    source = {"aifactory": {"project_id": "demo", "spec_id": "001-login"}}
    source.update(source_extra or {})
    (sd / "context" / "source.json").write_text(json.dumps(source))
    source_identity.record(sd, source)
    return sd


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "0")  # never fire the real Planner
    # A rerun needs the project listed with a base clone (#1798).
    (tmp_path / "projects.json").write_text(
        json.dumps({"demo": {"name": "demo", "path": str(tmp_path / "demo")}})
    )
    monkeypatch.delenv("TFACTORY_HANDBACK_MAX_CYCLES", raising=False)  # default 2
    monkeypatch.setattr(hb, "get_settings", lambda: _Settings())
    monkeypatch.setattr(
        hb,
        "load_projects",
        lambda: {"demo": {"name": "demo", "path": str(tmp_path / "demo")}},
    )
    hb._RATE_LIMITER.reset()  # isolate per-task throttle between tests (#242)


def _payload(**kw):
    return hb.AIFactoryCompletePayload(tfactory_task_id="demo:001-login", **kw)


async def _call(token=SECRET, **kw):
    return await hb.aifactory_complete(_payload(**kw), x_tfactory_handback_token=token)


# ── happy path: retest ───────────────────────────────────────────────────


async def test_retest_fires_rerun(tmp_path):
    sd = _seed(tmp_path)  # cycle 0, one failing test, no prior signature
    res = await _call()
    assert res["action"] == "retest"
    assert res["cycle"] == 1
    assert res["planner_scheduled"] is False  # AUTO_PLAN=0
    status = json.loads((sd / "status.json").read_text())
    assert status["status"] == "pending" and status["phase"] == "created"
    # cycle + signature recorded for the next round's no-progress check
    source = json.loads((sd / "context" / "source.json").read_text())
    assert source["correction_cycle"] == 1
    assert source["last_failure_signature"] == ["t_bad"]
    # round 1 frozen as the review scope (#1648); seeded verdicts have no file
    assert source["round1_ledger"] == {
        "failing": ["t_bad"],
        "accepted": ["t_ok"],
        "failing_files": [],
        "accepted_files": [],
    }


# ── bounded: stuck ───────────────────────────────────────────────────────


async def test_stuck_at_cap_does_not_rerun(tmp_path):
    sd = _seed(tmp_path, source_extra={"correction_cycle": 2})  # cap=2 reached
    res = await _call()
    assert res["action"] == "stuck"
    status = json.loads((sd / "status.json").read_text())
    assert status["status"] == "stuck" and "cap" in status["stuck_reason"]


async def test_no_progress_is_stuck(tmp_path):
    sd = _seed(
        tmp_path,
        source_extra={"correction_cycle": 1, "last_failure_signature": ["t_bad"]},
    )
    res = await _call()  # current failures == previous → no progress
    assert res["action"] == "stuck"
    assert "no progress" in res["reason"]
    assert json.loads((sd / "status.json").read_text())["status"] == "stuck"


async def test_passed_when_no_failures(tmp_path):
    _seed(tmp_path, failures=())  # all accept
    res = await _call()
    assert res["action"] == "passed"


@pytest.mark.parametrize(
    "before",
    [
        {"last_failure_signature": ["t_ok"]},
        # The re-run renamed the test; round 1 knows its file.
        {"round1_ledger": {"failing": ["t_old"], "failing_files": ["OrderTest.java"]}},
    ],
)
async def test_failed_test_that_did_not_run_is_not_passed(tmp_path, before):
    """#1929: a reject that turns into a `not run` flag does not close the loop."""
    sd = _seed(tmp_path, failures=(), source_extra={"correction_cycle": 1, **before})
    row = {
        "test_id": "t_ok",
        "test_file": "/w/tests/OrderTest.java",
        "verdict": "flag",
        "reasons": ["not run: no Java sandbox"],
        "reasons_source": ["system"],
    }
    (sd / "findings" / "verdicts.json").write_text(json.dumps({"verdicts": [row]}))
    with pytest.raises(HTTPException) as exc:
        await _call()
    assert exc.value.status_code == 409
    assert "t_ok" in exc.value.detail["reason"]


@pytest.mark.parametrize(
    ("extra", "row"),
    [
        # Never failed: an acceptance criterion or the security lane do not block.
        ({}, {"acceptance_criterion": "AC1", "lane": "security"}),
        # The judge's own text is not a measured "not run".
        ({"last_failure_signature": ["t_ok"]}, {"reasons_source": ["model"]}),
    ],
)
async def test_not_run_that_blocks_nothing_still_passes(tmp_path, extra, row):
    sd = _seed(tmp_path, failures=(), source_extra={"correction_cycle": 1, **extra})
    row = {
        "test_id": "t_ok",
        "verdict": "flag",
        "reasons": ["not run: no Java sandbox"],
        "reasons_source": ["system"],
        **row,
    }
    (sd / "findings" / "verdicts.json").write_text(json.dumps({"verdicts": [row]}))
    assert (await _call())["action"] == "passed"


async def test_already_running_does_not_double_fire(tmp_path):
    _seed(tmp_path, status="planning")  # a run is in flight
    res = await _call()
    assert res["action"] == "already_running"


# ── #348: the bounded handback loop, end-to-end on a failing verdict ─────────


def _settle_with_new_failure(sd: Path, *, failures: tuple[str, ...]) -> None:
    """Simulate AIFactory's re-handoff: write a fresh failing verdict set and
    return the task to a settled (triaged) state, ready for the next webhook."""
    verdicts = [] if "t_ok" in failures else [{"test_id": "t_ok", "verdict": "accept"}]
    verdicts += [{"test_id": t, "verdict": "reject"} for t in failures]
    (sd / "findings" / "verdicts.json").write_text(json.dumps({"verdicts": verdicts}))
    status = json.loads((sd / "status.json").read_text())
    status.update({"status": "triaged", "phase": "triager_complete"})
    (sd / "status.json").write_text(json.dumps(status))


async def test_failing_verdict_drives_bounded_loop_to_needs_human(
    tmp_path, monkeypatch
):
    """End-to-end (#348): a verdict that keeps failing drives retest →
    retest → terminal needs_human at the cap (2), emitting the RFC-0001
    completion event. The outbound apply-correction POST is covered by
    test_handback_283; this exercises the inbound bounded re-test loop that
    was previously only tested branch-by-branch, never as a progression."""
    monkeypatch.setenv("TFACTORY_COMPLETION_SENTINEL", "1")
    monkeypatch.delenv("TFACTORY_COMPLETION_WEBHOOK", raising=False)
    sd = _seed(tmp_path, failures=("t1",))  # cycle 0

    # Cycle 1: first failing verdict → retest, cycle recorded as 1.
    r1 = await _call()
    assert r1["action"] == "retest" and r1["cycle"] == 1

    # AIFactory "fixes" t1 but breaks a test round 1 accepted (category b:
    # a blocker, and a different failing set, so progress, not stuck).
    _settle_with_new_failure(sd, failures=("t_ok",))
    r2 = await _call()
    assert r2["action"] == "retest" and r2["cycle"] == 2

    # The round-1 failure is back after the 2nd correction (category a) → cap
    # reached → terminal needs_human.
    _settle_with_new_failure(sd, failures=("t1",))
    r3 = await _call()
    assert r3["action"] == "stuck" and "cap" in r3["reason"]

    status = json.loads((sd / "status.json").read_text())
    assert status["status"] == "stuck" and status["needs_human"] is True
    # RFC-0001 terminal completion event fired with the needs_human phase.
    sentinel = sd / "findings" / "COMPLETED.json"
    for _ in range(100):  # sent off the event loop (#1366)
        if sentinel.exists():
            break
        await asyncio.sleep(0.05)
    env = json.loads(sentinel.read_text())
    assert env["service"] == "tfactory" and env["phase"] == "needs_human"


async def test_no_progress_failing_verdict_is_stuck_before_cap(tmp_path, monkeypatch):
    """The SAME tests failing after a correction is 'no progress' → needs_human
    even before the cycle cap, so a thrashing fixer can't burn both cycles."""
    monkeypatch.setenv("TFACTORY_COMPLETION_SENTINEL", "1")
    sd = _seed(tmp_path, failures=("t1",))
    r1 = await _call()
    assert r1["action"] == "retest" and r1["cycle"] == 1
    # AIFactory's "fix" leaves the SAME test failing → no progress.
    _settle_with_new_failure(sd, failures=("t1",))
    r2 = await _call()
    assert r2["action"] == "stuck" and "no progress" in r2["reason"]
    assert json.loads((sd / "status.json").read_text())["needs_human"] is True


async def test_new_reject_after_round1_is_a_note_and_passes(tmp_path):
    """#1648: a reject nobody raised in round 1 does not keep the loop going."""
    sd = _seed(tmp_path, failures=("t1",))
    r1 = await _call()
    assert r1["action"] == "retest"
    _settle_with_new_failure(sd, failures=("t_new",))
    r2 = await _call()
    assert r2["action"] == "passed"
    assert r2["reason"] == "no blocking failures remain"
    source = json.loads((sd / "context" / "source.json").read_text())
    assert source["round1_ledger"]["failing"] == ["t1"]  # not overwritten


# ── auth + correlation guards ────────────────────────────────────────────


async def test_bad_secret_is_401(tmp_path):
    _seed(tmp_path)
    with pytest.raises(HTTPException) as ei:
        await _call(token="wrong")
    assert ei.value.status_code == 401


async def test_missing_secret_is_401(tmp_path):
    _seed(tmp_path)
    with pytest.raises(HTTPException) as ei:
        await _call(token=None)
    assert ei.value.status_code == 401


async def test_disabled_flag_is_404(tmp_path, monkeypatch):
    _seed(tmp_path)

    class _Off:
        INBOUND_HANDBACK_ENABLED = False
        INBOUND_HANDBACK_SECRET = SECRET

    monkeypatch.setattr(hb, "get_settings", lambda: _Off())
    with pytest.raises(HTTPException) as ei:
        await _call()
    assert ei.value.status_code == 404


async def test_unknown_task_is_404(tmp_path):
    # no workspace seeded
    with pytest.raises(HTTPException) as ei:
        await _call()
    assert ei.value.status_code == 404


async def test_bad_task_id_is_400(tmp_path):
    _seed(tmp_path)
    with pytest.raises(HTTPException) as ei:
        await hb.aifactory_complete(
            hb.AIFactoryCompletePayload(tfactory_task_id="no-colon"),
            x_tfactory_handback_token=SECRET,
        )
    assert ei.value.status_code == 400


# ── #242 hardening: rate limit + constant-time token ──────────────────────


async def test_rate_limit_returns_429(tmp_path):
    _seed(tmp_path, status="planning")  # always returns already_running → simple
    # 10 calls allowed in the window; the 11th is throttled.
    for _ in range(10):
        await _call()
    with pytest.raises(HTTPException) as ei:
        await _call()
    assert ei.value.status_code == 429


async def test_empty_token_is_401(tmp_path):
    _seed(tmp_path)
    with pytest.raises(HTTPException) as ei:
        await _call(token="")
    assert ei.value.status_code == 401


async def test_wrong_token_is_401(tmp_path):
    _seed(tmp_path)
    with pytest.raises(HTTPException) as ei:
        await _call(token="not-the-secret")
    assert ei.value.status_code == 401


# ── test-change guard (#1647) ────────────────────────────────────────────


def _git_sut(path: Path) -> str:
    def g(*a):
        return subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *a],
            cwd=path, check=True, capture_output=True, text=True,
        ).stdout.strip()  # fmt: skip

    path.mkdir()
    g("init", "-q", "-b", "main")
    (path / "tests").mkdir()
    (path / "tests" / "test_x.py").write_text("def test_a():\n    assert 1\n")
    g("add", "-A")
    g("commit", "-q", "-m", "base")
    sha = g("rev-parse", "HEAD")
    (path / "tests" / "test_x.py").write_text("def test_a():\n    assert True\n")
    return sha


def _seed_git(root: Path) -> Path:
    sha = _git_sut(root / "sut")
    sd = _seed(root, source_extra={"source_sha": sha})
    (sd / ".worktree").symlink_to(root / "sut")
    return sd


@pytest.mark.parametrize("extra_test", [None, b"test_\xff.py"])
async def test_undeclared_test_edit_is_rejected(tmp_path, monkeypatch, extra_test):
    sd = _seed_git(tmp_path)
    import agents.handback.rerun as rr

    expected = ["tests/test_x.py"]
    if extra_test is not None:
        (sd / ".worktree" / os.fsdecode(extra_test)).touch()
        expected.insert(0, r"test_\udcff.py")
    fired = []
    monkeypatch.setattr(rr, "rerun_pipeline", lambda *a, **k: fired.append(1))
    res = await _call()
    assert res["action"] == "rejected"
    assert json.loads(JSONResponse(res).body)["undeclared"] == expected
    assert json.loads((sd / "status.json").read_text())["status"] == "stuck"
    assert "correction_cycle" not in json.loads(
        (sd / "context" / "source.json").read_text()
    )
    assert not fired


async def test_declared_test_edit_retests(tmp_path):
    _seed_git(tmp_path)
    res = await _call(
        correction_message="Test changed: tests/test_x.py - simplified assert"
    )
    assert res["action"] == "retest"


async def test_guard_runs_off_loop_and_serializes_same_task(tmp_path, monkeypatch):
    from agents.handback import change_guard

    sd = _seed(tmp_path)
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    started = asyncio.Event()
    release = threading.Event()
    scan_threads = []

    def guard(*_):
        scan_threads.append(threading.get_ident())
        loop.call_soon_threadsafe(started.set)
        if threading.get_ident() != loop_thread:
            assert release.wait(5)
        return {"status": "accepted"}

    monkeypatch.setattr(change_guard, "check_correction", guard)
    first = asyncio.create_task(_call())
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        assert scan_threads[0] != loop_thread
        second = asyncio.create_task(_call())
        await asyncio.sleep(0)
        assert not second.done()
    finally:
        release.set()
        result = await first

    assert result["action"] == "retest"
    assert (await second)["action"] == "already_running"
    assert len(scan_threads) == 1
    assert json.loads((sd / "status.json").read_text())["rerun_count"] == 1


# ── #1767: advance per-spec worktree to fixer commit before rerun ─────────


def _git_env() -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")
    }
    env.update(
        {
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "t@t",
        }
    )
    return env


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        ["git", "-C", str(cwd), *args],  # noqa: S607
        capture_output=True,
        text=True,
        env=_git_env(),
        check=False,
    )


def _seed_git_task(
    tmp_path: Path,
    *,
    with_worktree: bool = True,
    status: str = "triaged",
    branch: str = "aifactory/1767",
) -> tuple[Path, Path, str, str]:
    """Create origin + base_clone (at A, then B pushed to origin), write
    projects.json, seed the demo:001-login workspace and optional .worktree."""
    from agents.tools_pkg.tools.task_control import _add_spec_worktree  # noqa: PLC0415

    origin = tmp_path / "origin"
    origin.mkdir()
    assert _git(origin, "-c", "init.defaultBranch=main", "init", "-q").returncode == 0
    assert _git(origin, "config", "user.email", "t@t").returncode == 0
    assert _git(origin, "config", "user.name", "t").returncode == 0
    (origin / "README.md").write_text("base\n", encoding="utf-8")
    assert _git(origin, "add", ".").returncode == 0
    assert _git(origin, "commit", "-qm", "base").returncode == 0

    assert _git(origin, "checkout", "-qb", branch).returncode == 0
    (origin / "app.txt").write_text("build A\n", encoding="utf-8")
    assert _git(origin, "add", ".").returncode == 0
    assert _git(origin, "commit", "-qm", "initial build A").returncode == 0
    sha_a = _git(origin, "rev-parse", "HEAD").stdout.strip()
    assert _git(origin, "checkout", "-q", "main").returncode == 0

    base_clone = tmp_path / "demo"
    clone = subprocess.run(  # noqa: S603
        ["git", "clone", "-q", str(origin), str(base_clone)],  # noqa: S607
        capture_output=True,
        text=True,
        env=_git_env(),
        check=False,
    )
    assert clone.returncode == 0, clone.stderr

    # Add fixer commit B to origin after base_clone was cloned so the webhook
    # path must fetch it from origin.
    assert _git(origin, "checkout", "-q", branch).returncode == 0
    (origin / "app.txt").write_text("fix B\n", encoding="utf-8")
    assert _git(origin, "add", ".").returncode == 0
    assert _git(origin, "commit", "-qm", "fix commit B").returncode == 0
    sha_b = _git(origin, "rev-parse", "HEAD").stdout.strip()
    assert _git(origin, "checkout", "-q", "main").returncode == 0

    (tmp_path / "projects.json").write_text(
        json.dumps({"projects": [{"id": "demo", "root_path": str(base_clone)}]}),
        encoding="utf-8",
    )

    sd = _seed(
        tmp_path,
        status=status,
        source_extra={"source_sha": sha_a, "source_branch": branch},
    )
    if with_worktree:
        warn, landed = _add_spec_worktree(
            base_clone, sd / ".worktree", branch, sd.name, sha=sha_a
        )
        assert warn is None, warn
        assert landed == sha_a

    return sd, base_clone, sha_a, sha_b


async def test_retest_with_head_sha_advances_worktree_and_schedules_planner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """O1/O2: valid head_sha + source_branch moves .worktree to B, updates
    source.json and status.json fix_shas, and schedules Planner on .worktree."""
    from agents import planner  # noqa: PLC0415

    branch = "aifactory/1767"
    sd, base_clone, sha_a, sha_b = _seed_git_task(tmp_path, branch=branch)
    clone_head_before = _git(base_clone, "rev-parse", "HEAD").stdout.strip()

    recorded: dict[str, object] = {}

    def _fake_schedule_planner(
        spec_dir: Path, project_dir: Path, mode: str = "initial"
    ) -> object:
        recorded["spec_dir"] = spec_dir
        recorded["project_dir"] = project_dir
        recorded["mode"] = mode
        return object()

    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "1")
    monkeypatch.setattr(planner, "schedule_planner", _fake_schedule_planner)

    res = await _call(head_sha=f"  {sha_b.upper()}  ", source_branch=branch)

    assert res["action"] == "retest"
    assert res["cycle"] == 1
    assert res["planner_scheduled"] is True
    assert _git(sd / ".worktree", "rev-parse", "HEAD").stdout.strip() == sha_b
    assert planner._head_sha(sd / ".worktree") == sha_b
    assert planner._checkout_drift(sd, sd / ".worktree") is None
    assert recorded["project_dir"] == sd / ".worktree"

    source = json.loads((sd / "context" / "source.json").read_text(encoding="utf-8"))
    assert source["source_sha"] == sha_b
    assert source["source_branch"] == branch

    status = json.loads((sd / "status.json").read_text(encoding="utf-8"))
    assert status["fix_shas"] == {"from": sha_a, "to": sha_b}
    assert status["status"] == "pending"
    assert _git(base_clone, "rev-parse", "HEAD").stdout.strip() == clone_head_before


async def test_unknown_head_sha_returns_409_and_keeps_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """O3: an unknown 40-hex commit returns 409 checkout_failed without
    recording a cycle, altering status.json, or scheduling the planner."""
    from agents import planner  # noqa: PLC0415
    from agents.handback.loop import read_loop_state  # noqa: PLC0415

    branch = "aifactory/1767"
    sd, _, sha_a, _ = _seed_git_task(tmp_path, branch=branch)
    called: list[Path] = []
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "1")
    monkeypatch.setattr(
        planner,
        "schedule_planner",
        lambda *, project_dir, **_kw: called.append(project_dir),
    )

    with pytest.raises(HTTPException) as ei:
        await _call(head_sha="f" * 40, source_branch=branch)

    assert ei.value.status_code == 409
    assert isinstance(ei.value.detail, dict)
    assert ei.value.detail["action"] == "checkout_failed"
    assert ei.value.detail["task_id"] == "demo:001-login"
    assert ei.value.detail["reason"]
    assert read_loop_state(sd) == (0, None)
    assert (
        json.loads((sd / "status.json").read_text(encoding="utf-8"))["status"]
        == "triaged"
    )
    assert _git(sd / ".worktree", "rev-parse", "HEAD").stdout.strip() == sha_a
    assert called == []


async def test_missing_worktree_is_rebuilt_and_retested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1795: a missing per-spec .worktree (startup GC) is rebuilt on the fix
    commit and the re-test proceeds."""
    from agents import planner  # noqa: PLC0415

    branch = "aifactory/1767"
    sd, base_clone, _, sha_b = _seed_git_task(
        tmp_path, with_worktree=False, branch=branch
    )
    clone_head_before = _git(base_clone, "rev-parse", "HEAD").stdout.strip()
    called: list[Path] = []
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "1")
    monkeypatch.setattr(
        planner,
        "schedule_planner",
        lambda *, project_dir, **_kw: called.append(project_dir),
    )

    res = await _call(head_sha=sha_b, source_branch=branch)

    assert res["action"] == "retest"
    assert _git(sd / ".worktree", "rev-parse", "HEAD").stdout.strip() == sha_b
    assert planner._checkout_drift(sd, sd / ".worktree") is None
    assert called == [sd / ".worktree"]
    status = json.loads((sd / "status.json").read_text(encoding="utf-8"))
    assert status["fix_shas"] == {"from": None, "to": sha_b}
    assert _git(base_clone, "rev-parse", "HEAD").stdout.strip() == clone_head_before


async def test_head_sha_without_source_branch_returns_409_and_keeps_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """O3: head_sha without source_branch returns 409 checkout_failed with
    cycle and status untouched."""
    from agents import planner  # noqa: PLC0415
    from agents.handback.loop import read_loop_state  # noqa: PLC0415

    branch = "aifactory/1767"
    sd, _, sha_a, sha_b = _seed_git_task(tmp_path, branch=branch)
    called: list[Path] = []
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "1")
    monkeypatch.setattr(
        planner,
        "schedule_planner",
        lambda *, project_dir, **_kw: called.append(project_dir),
    )

    with pytest.raises(HTTPException) as ei:
        await _call(head_sha=sha_b)

    assert ei.value.status_code == 409
    assert isinstance(ei.value.detail, dict)
    assert ei.value.detail["action"] == "checkout_failed"
    assert ei.value.detail["reason"] == "head_sha without source_branch"
    assert ei.value.detail["task_id"] == "demo:001-login"
    assert read_loop_state(sd) == (0, None)
    assert (
        json.loads((sd / "status.json").read_text(encoding="utf-8"))["status"]
        == "triaged"
    )
    assert _git(sd / ".worktree", "rev-parse", "HEAD").stdout.strip() == sha_a
    assert called == []


@pytest.mark.parametrize("bad_branch", ["-x", "a..b", "a b", ""])
def test_invalid_source_branch_raises_validation_error(bad_branch: str) -> None:
    """O3: bad source_branch values are rejected at payload validation (422)."""
    with pytest.raises(ValidationError):
        hb.AIFactoryCompletePayload(
            tfactory_task_id="demo:001-login", source_branch=bad_branch
        )


@pytest.mark.parametrize("bad_sha", ["a" * 39, "a" * 41, "g" * 40, "not-a-sha", ""])
def test_invalid_head_sha_raises_validation_error(bad_sha: str) -> None:
    """O3: bad head_sha values are rejected at payload validation (422)."""
    with pytest.raises(ValidationError):
        hb.AIFactoryCompletePayload(tfactory_task_id="demo:001-login", head_sha=bad_sha)


async def test_retest_without_head_sha_leaves_worktree_and_source_unchanged(
    tmp_path: Path,
) -> None:
    """O4: a callback without head_sha behaves as today and does not move .worktree."""
    branch = "aifactory/1767"
    sd, _, sha_a, _ = _seed_git_task(tmp_path, branch=branch)

    res = await _call()

    assert res["action"] == "retest"
    assert _git(sd / ".worktree", "rev-parse", "HEAD").stdout.strip() == sha_a
    source = json.loads((sd / "context" / "source.json").read_text(encoding="utf-8"))
    assert source["source_sha"] == sha_a
    assert source["source_branch"] == branch
    status = json.loads((sd / "status.json").read_text(encoding="utf-8"))
    assert "fix_shas" not in status


async def test_already_running_returns_before_advancing_worktree(
    tmp_path: Path,
) -> None:
    """Route order: already_running returns before advance_to_fix runs."""
    branch = "aifactory/1767"
    sd, _, sha_a, sha_b = _seed_git_task(tmp_path, status="planning", branch=branch)

    res = await _call(head_sha=sha_b, source_branch=branch)

    assert res["action"] == "already_running"
    assert _git(sd / ".worktree", "rev-parse", "HEAD").stdout.strip() == sha_a


async def test_advance_to_fix_runs_via_asyncio_to_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Blocking git work in advance_to_fix is offloaded via asyncio.to_thread."""
    branch = "aifactory/1767"
    sd, _, _, sha_b = _seed_git_task(tmp_path, branch=branch)
    called: list[str] = []
    real_to_thread = hb.asyncio.to_thread

    async def _recording_to_thread(func, *args, **kwargs):
        called.append(getattr(func, "__name__", repr(func)))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(hb.asyncio, "to_thread", _recording_to_thread)

    res = await _call(head_sha=sha_b, source_branch=branch)

    assert res["action"] == "retest"
    assert called == ["advance_to_fix", "check_correction"]
    assert _git(sd / ".worktree", "rev-parse", "HEAD").stdout.strip() == sha_b


# --- #1797: the fix-commit fetch gets the ingest's git auth ------------------

_FAKE_TOKEN = "ghp_fake_1797"  # noqa: S105 - fake token
_GITHUB_URL = "https://github.com/o/r.git"


def _project_with_clone_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    base_clone: Path,
    cloned_from: str | None,
    *,
    managed: bool = True,
) -> None:
    """Register ``demo`` with ``cloned_from``; ``managed`` makes ``base_clone``
    the folder the server clones ``o/r`` into."""
    monkeypatch.setenv("GITHUB_TOKEN", _FAKE_TOKEN)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    workspace = tmp_path / "managed"
    workspace.mkdir()
    monkeypatch.setenv("PROJECT_WORKSPACE_ROOT", str(workspace))
    if managed:
        (workspace / "o-r").symlink_to(base_clone)
    entry = {"name": "demo", "path": str(base_clone)}
    if cloned_from is not None:
        entry["clonedFrom"] = cloned_from
    monkeypatch.setattr(hb, "load_projects", lambda: {"demo": entry})


def _record_advance_env(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """Wrap the real advance_to_fix and record the git_env it is given."""
    from agents.handback import rerun  # noqa: PLC0415 - backend path set at import

    real = rerun.advance_to_fix
    seen: list[dict[str, object]] = []

    def recording(*args: object, **kwargs: object) -> str | None:
        git_env = kwargs["git_env"]
        assert isinstance(git_env, dict)
        askpass = git_env.get("GIT_ASKPASS")
        seen.append(
            {
                "git_env": dict(git_env),
                "askpass_existed": bool(askpass) and Path(askpass).is_file(),
            }
        )
        result: str | None = real(*args, **kwargs)  # type: ignore[arg-type]
        return result

    monkeypatch.setattr(rerun, "advance_to_fix", recording)
    return seen


async def test_head_sha_handback_gives_github_clone_the_pod_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """O1/O4: the server's own github.com clone gets the pod token, bound to
    github.com's prompt, and the askpass helper is gone afterwards."""
    branch = "aifactory/1767"
    sd, base_clone, _, sha_b = _seed_git_task(tmp_path, branch=branch)
    _project_with_clone_url(tmp_path, monkeypatch, base_clone, _GITHUB_URL)
    seen = _record_advance_env(monkeypatch)

    res = await _call(head_sha=sha_b, source_branch=branch)

    assert res["action"] == "retest"
    assert len(seen) == 1
    git_env = seen[0]["git_env"]
    assert isinstance(git_env, dict)
    assert (
        git_env["GIT_PASS_PROMPT"] == "Password for 'https://x-access-token@github.com'"
    )
    assert seen[0]["askpass_existed"] is True
    assert not Path(git_env["GIT_ASKPASS"]).exists()
    assert _git(sd / ".worktree", "rev-parse", "HEAD").stdout.strip() == sha_b


@pytest.mark.parametrize("cloned_from", [None, "https://gitlab.example/o/r.git"])
async def test_head_sha_handback_gives_other_projects_no_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cloned_from: str | None
) -> None:
    """O2: no recorded clone URL, or one that is not github.com: no credential."""
    branch = "aifactory/1767"
    _, base_clone, _, sha_b = _seed_git_task(tmp_path, branch=branch)
    _project_with_clone_url(tmp_path, monkeypatch, base_clone, cloned_from)
    seen = _record_advance_env(monkeypatch)

    await _call(head_sha=sha_b, source_branch=branch)

    assert [call["git_env"] for call in seen] == [{}]


async def test_head_sha_handback_gives_a_repointed_project_no_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """O3: a github.com clonedFrom whose checkout is not the server's clone
    folder for it (an admin re-pointed ``path``) gets no credential."""
    branch = "aifactory/1767"
    _, base_clone, _, sha_b = _seed_git_task(tmp_path, branch=branch)
    _project_with_clone_url(
        tmp_path, monkeypatch, base_clone, _GITHUB_URL, managed=False
    )
    seen = _record_advance_env(monkeypatch)

    await _call(head_sha=sha_b, source_branch=branch)

    assert [call["git_env"] for call in seen] == [{}]


async def test_failed_fetch_does_not_leak_the_pod_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """O4 smoke test: git fails before any password prompt, so this only shows
    the route itself writes the token nowhere. Argv safety is by design."""
    branch = "aifactory/1767"
    sd, base_clone, _, sha_b = _seed_git_task(tmp_path, branch=branch)
    _project_with_clone_url(tmp_path, monkeypatch, base_clone, _GITHUB_URL)
    unreachable = "file:///nonexistent-1797/o/r.git"
    assert _git(base_clone, "remote", "set-url", "origin", unreachable).returncode == 0

    with pytest.raises(HTTPException) as ei:
        await _call(head_sha=sha_b, source_branch=branch)

    assert ei.value.status_code == 409
    assert ei.value.detail["action"] == "checkout_failed"
    written = (
        json.dumps(ei.value.detail)
        + (sd / "status.json").read_text(encoding="utf-8")
        + (sd / "context" / "source.json").read_text(encoding="utf-8")
    )
    assert _FAKE_TOKEN not in written


async def test_webhook_head_sha_uses_handback_sha_baseline(tmp_path: Path) -> None:
    """#1647 + #1767: advancing to a fixer commit checks it against handback_sha."""
    branch = "aifactory/1767"
    sd, _, sha_a, _ = _seed_git_task(tmp_path, branch=branch)
    origin = tmp_path / "origin"
    assert _git(origin, "checkout", "-q", branch).returncode == 0
    (origin / "tests").mkdir(exist_ok=True)
    (origin / "tests" / "test_sneaky.py").write_text("assert True\n", encoding="utf-8")
    assert _git(origin, "add", ".").returncode == 0
    assert (
        _git(origin, "commit", "-qm", "fix with undeclared test edit").returncode == 0
    )
    sha_bad = _git(origin, "rev-parse", "HEAD").stdout.strip()
    assert _git(origin, "checkout", "-q", "main").returncode == 0

    src_path = sd / "context" / "source.json"
    src = json.loads(src_path.read_text(encoding="utf-8"))
    src["handback_sha"] = sha_a
    src_path.write_text(json.dumps(src), encoding="utf-8")

    res = await _call(head_sha=sha_bad, source_branch=branch)
    assert res["action"] == "rejected"
    assert res["undeclared"] == ["tests/test_sneaky.py"]
    guard = json.loads(
        (sd / "findings" / "test_change_guard.json").read_text(encoding="utf-8")
    )
    assert guard["base_kind"] == "handback"
    assert guard["base_sha"] == sha_a


@pytest.mark.parametrize("handback_sha", [None, "not-a-valid-sha"])
async def test_webhook_without_valid_handback_sha_rejects_undeclared_committed_test_edit(
    tmp_path: Path, handback_sha: str | None
) -> None:
    """F1 (#1647): without a valid handback_sha, advance_to_fix overwrites source_sha
    with head_sha; the guard must still compare against the pre-advance baseline,
    and keep that baseline across retries for the same handback."""
    branch = "aifactory/1767"
    sd, _, sha_a, _ = _seed_git_task(tmp_path, branch=branch)
    origin = tmp_path / "origin"
    assert _git(origin, "checkout", "-q", branch).returncode == 0
    (origin / "tests").mkdir(exist_ok=True)
    (origin / "tests" / "test_sneaky.py").write_text("assert True\n", encoding="utf-8")
    assert _git(origin, "add", ".").returncode == 0
    assert (
        _git(origin, "commit", "-qm", "fix with undeclared test edit").returncode == 0
    )
    sha_bad = _git(origin, "rev-parse", "HEAD").stdout.strip()
    assert _git(origin, "checkout", "-q", "main").returncode == 0

    src_path = sd / "context" / "source.json"
    src = json.loads(src_path.read_text(encoding="utf-8"))
    src.pop("handback_sha", None)
    if handback_sha is not None:
        src["handback_sha"] = handback_sha
    src_path.write_text(json.dumps(src), encoding="utf-8")

    res = await _call(head_sha=sha_bad, source_branch=branch)
    assert res["action"] == "rejected"
    assert res["undeclared"] == ["tests/test_sneaky.py"]
    guard = json.loads(
        (sd / "findings" / "test_change_guard.json").read_text(encoding="utf-8")
    )
    assert guard["base_kind"] == "handover"
    assert guard["base_sha"] == sha_a

    # Retry for the same handback must NOT pick up the overwritten source_sha.
    retry = await _call(head_sha=sha_bad, source_branch=branch)
    assert retry["action"] == "rejected"
    assert retry["undeclared"] == ["tests/test_sneaky.py"]
    guard_retry = json.loads(
        (sd / "findings" / "test_change_guard.json").read_text(encoding="utf-8")
    )
    assert guard_retry["base_sha"] == sha_a

    # Retry WITH declaration accepts and transitions to retest.
    accepted = await _call(
        head_sha=sha_bad,
        source_branch=branch,
        correction_message="Test changed: tests/test_sneaky.py - regression test",
    )
    assert accepted["action"] == "retest"


@pytest.mark.parametrize("with_initial_handback_sha", [True, False])
async def test_webhook_reject_then_resend_still_rejects_same_undeclared_test_edit(
    tmp_path: Path, with_initial_handback_sha: bool
) -> None:
    """F1 (#1647 r4): after a rejected callback, resending the handback must not
    overwrite the cycle's baseline with the rejected HEAD."""
    from agents.handback import build_correction_request  # noqa: PLC0415
    from agents.handback.send import send_correction  # noqa: PLC0415

    branch = "aifactory/1767"
    sd, _, sha_a, _ = _seed_git_task(tmp_path, branch=branch)
    origin = tmp_path / "origin"
    assert _git(origin, "checkout", "-q", branch).returncode == 0
    (origin / "tests").mkdir(exist_ok=True)
    (origin / "tests" / "test_sneaky.py").write_text("assert True\n", encoding="utf-8")
    assert _git(origin, "add", ".").returncode == 0
    assert (
        _git(origin, "commit", "-qm", "fix with undeclared test edit").returncode == 0
    )
    sha_bad = _git(origin, "rev-parse", "HEAD").stdout.strip()
    assert _git(origin, "checkout", "-q", "main").returncode == 0

    src_path = sd / "context" / "source.json"
    src = json.loads(src_path.read_text(encoding="utf-8"))
    src["aifactory"] = {
        **src["aifactory"],
        "api_url": "http://localhost:3101",
        "task_id": "demo:001-login",
    }
    if with_initial_handback_sha:
        src["handback_sha"] = sha_a
    else:
        src.pop("handback_sha", None)
    src_path.write_text(json.dumps(src), encoding="utf-8")
    source_identity.record(sd, src)

    # 1. Callback rejects the undeclared test edit (record_cycle does not run).
    first = await _call(head_sha=sha_bad, source_branch=branch)
    assert first["action"] == "rejected"
    assert first["undeclared"] == ["tests/test_sneaky.py"]
    assert _git(sd / ".worktree", "rev-parse", "HEAD").stdout.strip() == sha_bad

    # 2. Resend the handback while .worktree HEAD is at the rejected commit.
    verdicts = json.loads(
        (sd / "findings" / "verdicts.json").read_text(encoding="utf-8")
    )
    current_src = json.loads(src_path.read_text(encoding="utf-8"))
    req = build_correction_request(verdicts, None, current_src)
    resent = send_correction(
        req,
        sd,
        dry_run=False,
        confirm=True,
        sender_fn=lambda _p: {"success": True},
    )
    assert resent.ok and resent.sent

    after_resend = json.loads(src_path.read_text(encoding="utf-8"))
    if with_initial_handback_sha:
        assert after_resend["handback_sha"] == sha_a
    else:
        assert "handback_sha" not in after_resend
        assert after_resend["guard_base_sha"] == sha_a

    # 3. Next callback with the same undeclared test edit must still be rejected.
    second = await _call(head_sha=sha_bad, source_branch=branch)
    assert second["action"] == "rejected"
    assert second["undeclared"] == ["tests/test_sneaky.py"]
    guard = json.loads(
        (sd / "findings" / "test_change_guard.json").read_text(encoding="utf-8")
    )
    assert guard["base_sha"] == sha_a


@pytest.mark.parametrize("status", ["triaged", "planning"])
def test_a_rewritten_file_is_refused_before_every_early_return(tmp_path, status):
    """#1825: not "already_running", "passed" or "stuck" for a forged workspace."""
    sd = _seed(tmp_path, status=status, source_extra={"repo_slug": "acme/widgets"})
    path = sd / "context" / "source.json"
    path.write_text(json.dumps({"repo_slug": "other/repo"}))
    before = (sd / "status.json").read_text()

    with pytest.raises(HTTPException) as caught:
        asyncio.run(_call())

    assert caught.value.status_code == 409
    assert caught.value.detail == "identity_mismatch: repo_slug"
    assert (sd / "status.json").read_text() == before


async def test_callback_is_refused_while_the_task_is_locked(tmp_path):
    sd = _seed(tmp_path)
    before = {p: p.read_bytes() for p in sd.rglob("*.json")}
    with task_lock.task_lock(sd):
        with pytest.raises(HTTPException) as caught:
            await _call()
    assert caught.value.status_code == 409
    assert "being created or changed" in str(caught.value.detail)
    assert {p: p.read_bytes() for p in sd.rglob("*.json")} == before


def _delete_before_lock(monkeypatch, spec_dir) -> None:
    """A web delete finishing just before the writer takes the task lock."""
    real = task_lock.writer_lock

    @contextlib.contextmanager
    def late(path):
        shutil.rmtree(spec_dir)
        with real(path):
            yield

    monkeypatch.setattr(task_lock, "writer_lock", late)


async def test_callback_for_a_task_deleted_meanwhile_is_404(tmp_path, monkeypatch):
    sd = _seed(tmp_path)
    _delete_before_lock(monkeypatch, sd)
    with pytest.raises(HTTPException) as caught:
        await _call()
    assert caught.value.status_code == 404
    assert not sd.exists()


async def test_callback_after_a_partial_delete_is_404(tmp_path, monkeypatch):
    sd = _seed(tmp_path)
    real = task_lock.writer_lock

    @contextlib.contextmanager
    def late(path):
        (sd / "status.json").unlink()
        shutil.rmtree(sd / "findings")
        with real(path):
            yield

    monkeypatch.setattr(task_lock, "writer_lock", late)
    with pytest.raises(HTTPException) as caught:
        await _call()
    assert caught.value.status_code == 404


@pytest.mark.parametrize("fix", [{}, {"head_sha": "b" * 40, "source_branch": "fix"}])
async def test_no_source_revision_is_refused_before_anything_changes(
    tmp_path: Path, fix: dict[str, str]
) -> None:
    # Without a record the planner would be paid for and then refused (#1849).
    sd = _seed(tmp_path)
    (sd / "context" / "aifactory_spec.md").write_text(
        "## Acceptance Criteria\n\n- `pytest tests/test_x.py` passes.\n"
    )
    source_identity.record_path(sd).unlink()
    files = [sd / "status.json", sd / "context" / "source.json"]
    before = [f.read_bytes() for f in files]

    with pytest.raises(HTTPException) as exc:
        await _call(**fix)

    assert exc.value.status_code == 409
    assert "create a new task from the same spec" in exc.value.detail["reason"]
    assert [f.read_bytes() for f in files] == before
