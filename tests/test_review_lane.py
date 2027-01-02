"""Unit tests for the review lane (agents/review_lane.py).

The LLM session is mocked — we assert the lane's contract: it writes a status
patch, requires findings/review.json as evidence, and reports the finding count.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from agents import review_lane


def _read_status(spec: Path) -> dict:
    return json.loads((spec / "status.json").read_text())


@pytest.fixture()
def dirs(tmp_path: Path):
    spec = tmp_path / "spec"
    spec.mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()
    return spec, proj


@pytest.mark.asyncio
async def test_review_lane_writes_findings_and_marks_reviewed(dirs, monkeypatch):
    spec, proj = dirs
    monkeypatch.setattr(
        "agents.gen_functional._resolve_client", AsyncMock(return_value=object())
    )

    async def fake_session(client, prompt, spec_dir, verbose):
        fp = Path(spec_dir) / "findings"
        fp.mkdir(parents=True, exist_ok=True)
        (fp / "review.json").write_text(
            json.dumps(
                {
                    "reviewer_version": "review-lane-v1",
                    "findings": [
                        {
                            "axis": "correctness",
                            "severity": "high",
                            "file": "a.py",
                            "finding": "x",
                            "suggestion": "y",
                        },
                        {
                            "axis": "security",
                            "severity": "low",
                            "file": "b.py",
                            "finding": "z",
                            "suggestion": "w",
                        },
                    ],
                    "summary": "ok",
                }
            )
        )
        return ("done", "", {})

    monkeypatch.setattr(review_lane, "_invoke_session", fake_session)

    ok = await review_lane.run_review_lane(spec, proj)
    assert ok is True
    status = _read_status(spec)
    # The review lane records its progress under namespaced keys (#464) — it must
    # NOT touch the top-level status/phase (the verdict pipeline owns those).
    assert status["review_status"] == "reviewed"
    assert status["review_findings_count"] == 2
    assert status["review_phase"] == "review_initial_complete"
    assert "status" not in status and "phase" not in status


@pytest.mark.asyncio
async def test_review_lane_does_not_clobber_verdict_status(dirs, monkeypatch):
    """#464: review runs in parallel with the verdict pipeline and must not
    overwrite its terminal status/phase."""
    spec, proj = dirs
    # Pre-seed a verdict-bearing terminal status (as the evaluator would write).
    (spec / "status.json").write_text(
        json.dumps({"status": "evaluated", "phase": "evaluator_complete"})
    )
    monkeypatch.setattr(
        "agents.gen_functional._resolve_client", AsyncMock(return_value=object())
    )

    async def fake_session(client, prompt, spec_dir, verbose):
        fp = Path(spec_dir) / "findings"
        fp.mkdir(parents=True, exist_ok=True)
        (fp / "review.json").write_text(
            json.dumps({"reviewer_version": "v1", "findings": [], "summary": "ok"})
        )
        return ("done", "", {})

    monkeypatch.setattr(review_lane, "_invoke_session", fake_session)

    await review_lane.run_review_lane(spec, proj)
    status = _read_status(spec)
    # the evaluator's terminal verdict status survives
    assert status["status"] == "evaluated"
    assert status["phase"] == "evaluator_complete"
    # and the review outcome is recorded alongside, namespaced
    assert status["review_status"] == "reviewed"


@pytest.mark.asyncio
async def test_review_lane_clean_review_is_valid(dirs, monkeypatch):
    # An empty findings list is a valid clean review (count 0, still reviewed).
    spec, proj = dirs
    monkeypatch.setattr(
        "agents.gen_functional._resolve_client", AsyncMock(return_value=object())
    )

    async def fake_session(client, prompt, spec_dir, verbose):
        fp = Path(spec_dir) / "findings"
        fp.mkdir(parents=True, exist_ok=True)
        (fp / "review.json").write_text(
            json.dumps({"findings": [], "summary": "clean"})
        )
        return ("done", "", {})

    monkeypatch.setattr(review_lane, "_invoke_session", fake_session)
    ok = await review_lane.run_review_lane(spec, proj)
    assert ok is True
    assert _read_status(spec)["review_findings_count"] == 0


@pytest.mark.asyncio
async def test_review_lane_no_findings_file_is_failed(dirs, monkeypatch):
    # The reviewer wrote nothing — no evidence, so the lane fails (not silent pass).
    spec, proj = dirs
    monkeypatch.setattr(
        "agents.gen_functional._resolve_client", AsyncMock(return_value=object())
    )

    async def fake_session(client, prompt, spec_dir, verbose):
        return ("done", "", {})

    monkeypatch.setattr(review_lane, "_invoke_session", fake_session)
    ok = await review_lane.run_review_lane(spec, proj)
    assert ok is False
    status = _read_status(spec)
    assert status["review_status"] == "review_failed"
    assert "no_evidence" in status.get("review_error", "")


@pytest.mark.asyncio
async def test_review_lane_session_error_never_raises(dirs, monkeypatch):
    spec, proj = dirs
    monkeypatch.setattr(
        "agents.gen_functional._resolve_client", AsyncMock(return_value=object())
    )

    async def boom(client, prompt, spec_dir, verbose):
        raise RuntimeError("sdk down")

    monkeypatch.setattr(review_lane, "_invoke_session", boom)
    ok = await review_lane.run_review_lane(spec, proj)
    assert ok is False
    assert _read_status(spec)["review_status"] == "review_failed"


@pytest.mark.asyncio
async def test_schedule_review_is_opt_in_off_by_default(dirs, monkeypatch):
    # Default OFF — the trigger is a no-op unless TFACTORY_REVIEW_LANE=1.
    spec, proj = dirs
    monkeypatch.delenv("TFACTORY_REVIEW_LANE", raising=False)
    assert review_lane.schedule_review(spec, proj) is None


@pytest.mark.asyncio
async def test_schedule_review_runs_when_enabled(dirs, monkeypatch):
    spec, proj = dirs
    monkeypatch.setenv("TFACTORY_REVIEW_LANE", "1")
    called = {}

    async def fake_run(spec_dir, project_dir, mode="initial"):
        called["yes"] = True
        return True

    monkeypatch.setattr(review_lane, "run_review_lane", fake_run)
    task = review_lane.schedule_review(spec, proj)
    assert task is not None
    await task
    assert called.get("yes") is True


def test_prompt_names_the_requirements_a_handed_over_task_has(dirs):
    spec, proj = dirs
    (spec / "context").mkdir()
    for name in ("aifactory_spec.md", "task_contract.json"):
        (spec / "context" / name).write_text("x")
    prompt = review_lane._build_prompt(spec, proj)
    assert f"`{spec}/context/aifactory_spec.md`" in prompt
    assert f"`{spec}/context/task_contract.json`" in prompt
    assert "spec.md`" not in prompt.replace("aifactory_spec.md`", "")


def test_prompt_says_when_there_are_no_requirements(dirs):
    prompt = review_lane._build_prompt(*dirs)
    assert "no requirements file" in prompt
    assert "spec.md" not in prompt
