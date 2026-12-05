"""Tests for the inbound AIFactory completion webhook (epic #182).

POST /api/handback/aifactory-complete — AIFactory's "fix done" signal that
auto-re-tests a TFactory task, bounded by the existing loop guard. The async
handler is called directly (house pattern: no live AIFactory, no network).

Skipped automatically in venvs without FastAPI (see tests/conftest.py).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
from pathlib import Path

import pytest

# Make apps/web-server importable for `server.routes.handback`.
_WEB_SERVER = Path(__file__).parent.parent / "apps" / "web-server"
if str(_WEB_SERVER) not in sys.path:
    sys.path.insert(0, str(_WEB_SERVER))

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
    return sd


@pytest.fixture(autouse=True)
def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "0")  # never fire the real Planner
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
    env = json.loads((sd / "findings" / "COMPLETED.json").read_text())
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
    import subprocess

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
    from agents.handback import test_change_guard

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

    monkeypatch.setattr(test_change_guard, "check_correction", guard)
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
