"""A run that left no readable verdict is never answered ``passed`` (#1866)."""

import json
from pathlib import Path

import pytest
from agents.evaluator import run_evaluator
from fastapi import HTTPException

from tests.test_handback_webhook import _call, _env, _seed  # noqa: F401 - fixture


def _state(sd: Path) -> list[bytes]:
    """The run status, and the record that counts the correction cycles."""
    return [
        path.read_bytes() if path.exists() else b""
        for path in (sd / "status.json", sd / "context" / "source.json")
    ]


def _refused(res: pytest.ExceptionInfo) -> None:
    assert res.value.status_code == 409
    assert res.value.detail["action"] == "no_verdict"
    assert res.value.detail["reason"]


@pytest.mark.parametrize(
    "content",
    [
        None,  # missing
        b"{not json",
        b"\xff\xfe",
        b"[]",
        b"{}",
        b'{"verdicts": 3}',
        b'{"verdicts": []}',
        b'{"verdicts": [{"test_id": "t"}]}',
        b'{"verdicts": [{"test_id": "t", "verdict": "not_run"}]}',
        b'{"verdicts": [{"test_id": "t", "verdict": []}]}',
        b'{"verdicts": [{"verdict": "accept"}]}',
    ],
)
async def test_no_readable_verdict_is_not_passed(tmp_path, content):
    sd = _seed(tmp_path, failures=())
    path = sd / "findings" / "verdicts.json"
    path.unlink()
    if content is not None:
        path.write_bytes(content)
    before = _state(sd)

    with pytest.raises(HTTPException) as res:
        await _call()

    _refused(res)
    assert _state(sd) == before


@pytest.mark.parametrize(
    "status",
    [
        "planner_failed",
        "evaluator_failed",
        "failed",
        "planned_empty",
        "generated",
        "generated_empty",
        "stalled",
        "stuck",
    ],
)
async def test_unjudged_run_is_not_passed_by_a_leftover_file(tmp_path, status):
    sd = _seed(tmp_path, status=status, failures=())
    before = _state(sd)

    with pytest.raises(HTTPException) as res:
        await _call()

    _refused(res)
    assert _state(sd) == before


async def test_triager_failed_keeps_this_runs_verdict(tmp_path):
    _seed(tmp_path, status="triager_failed", failures=())
    assert (await _call())["action"] == "passed"


@pytest.mark.parametrize(
    ("status", "phase"),
    [
        ("triager_failed", "identity_mismatch"),
        ("triaged_empty", "triager_no_candidates"),
    ],
)
async def test_a_triager_that_judged_nothing_is_not_passed(tmp_path, status, phase):
    sd = _seed(tmp_path, status=status, failures=())
    old = json.loads((sd / "status.json").read_text())
    (sd / "status.json").write_text(json.dumps({**old, "phase": phase}))

    with pytest.raises(HTTPException) as res:
        await _call()

    _refused(res)


async def test_evaluator_removes_an_earlier_runs_verdicts(tmp_path):
    sd = _seed(tmp_path, failures=())
    (sd / "test_plan.json").unlink(missing_ok=True)

    assert await run_evaluator(sd, tmp_path) is False

    assert not (sd / "findings" / "verdicts.json").exists()


async def test_failed_run_with_rejects_still_retests(tmp_path):
    _seed(tmp_path, status="failed")
    assert (await _call())["action"] == "retest"
