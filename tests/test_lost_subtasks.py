"""#1911: subtasks lost to session errors, and tests committed by earlier passes."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from agents.ac_fidelity import build_ac_ledger, render_markdown
from agents.gen_functional import run_gen_functional
from agents.handback.rerun import rerun_pipeline
from agents.traceability import build_traceability
from agents.triager import _triaged_empty_warnings

from tests.test_gen_functional import (  # noqa: F401 - fixtures
    _disable_planner_auto_replan,
    _make_plan,
    _valid_test_source,
    mock_sdk,
    project_dir,
    spec_dir,
)
from tests.test_handback_rerun import _register, _seed


def _earlier_pass(spec_dir: Path, done: int) -> None:
    """Mark the first `done` subtasks completed, with their files on disk."""
    plan = json.loads((spec_dir / "test_plan.json").read_text())
    for st in plan["phases"][0]["subtasks"][:done]:
        st["status"] = "completed"
        path = spec_dir / st["files_to_create"][0]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_valid_test_source())
    (spec_dir / "test_plan.json").write_text(json.dumps(plan))


def _json(path: Path) -> dict:
    return json.loads(path.read_text())


@pytest.mark.asyncio
async def test_clean_run_adds_no_warnings_and_no_lost_tests(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    _make_plan(spec_dir, subtask_count=2)
    mock_sdk(source_for=lambda sid: _valid_test_source())

    assert await run_gen_functional(spec_dir, project_dir) is True

    status = _json(spec_dir / "status.json")
    assert status["phase"] == "gen_functional_complete"
    assert "gen_functional_warnings" not in status
    ledger = build_ac_ledger(
        _json(spec_dir / "test_plan.json"),
        [{"test_id": i, "verdict": "accept"} for i in ("s0", "s1")],
    )
    assert "lost_tests" not in ledger["summary"]
    assert all("lost_tests" not in ac for ac in ledger["acceptance"])


@pytest.mark.asyncio
async def test_drift_rejection_names_the_lost_subtask(
    spec_dir: Path, project_dir: Path, mock_sdk, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_plan(spec_dir, subtask_count=3)
    _earlier_pass(spec_dir, 1)
    mock_sdk(
        source_for=lambda sid: _valid_test_source() if sid == "s2" else None,
        status_for=lambda sid: "error" if sid == "s1" else "complete",
    )
    drift = SimpleNamespace(ok=False, violations=[], to_dict=dict)
    monkeypatch.setattr(
        "agents.handback.assertion_manifest.check_drift", lambda *a: drift
    )

    assert await run_gen_functional(spec_dir, project_dir) is False

    status = _json(spec_dir / "status.json")
    assert status["phase"] == "assertion_drift_rejected"
    assert status["tests_generated"] == 2
    assert status["gen_functional_warnings"] == [_LINE.replace("s0", "s1")]


@pytest.mark.asyncio
async def test_later_pass_with_only_session_errors_keeps_earlier_tests(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    _make_plan(spec_dir, subtask_count=3)
    _earlier_pass(spec_dir, 2)
    mock_sdk(source_for=lambda sid: None, status_for=lambda sid: "error")

    assert await run_gen_functional(spec_dir, project_dir) is True

    status = _json(spec_dir / "status.json")
    assert status["status"] == "generated"
    assert status["phase"] == "gen_functional_partial_verify"
    assert status["tests_generated"] == 2
    assert status["gen_functional_warnings"] == [
        "subtask s2 produced no test: FAILED: SDK session returned status=error"
    ]


@pytest.mark.asyncio
async def test_later_successful_pass_counts_earlier_tests(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    _make_plan(spec_dir, subtask_count=3)
    _earlier_pass(spec_dir, 2)
    mock_sdk(source_for=lambda sid: _valid_test_source())

    assert await run_gen_functional(spec_dir, project_dir) is True

    status = _json(spec_dir / "status.json")
    assert status["tests_generated"] == 3
    assert status["phase"] == "gen_functional_complete"
    assert "gen_functional_warnings" not in status


@pytest.mark.asyncio
async def test_lost_subtask_is_reported_and_criterion_is_not_verified(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    _make_plan(spec_dir, subtask_count=2)
    mock_sdk(
        source_for=lambda sid: _valid_test_source() if sid == "s1" else None,
        status_for=lambda sid: "error" if sid == "s0" else "complete",
    )
    assert await run_gen_functional(spec_dir, project_dir) is True
    assert "s0" in _json(spec_dir / "status.json")["gen_functional_warnings"][0]

    ledger = build_ac_ledger(
        _json(spec_dir / "test_plan.json"), [{"test_id": "s1", "verdict": "accept"}]
    )
    assert ledger["acceptance"][0]["status"] == "unverified"
    assert ledger["summary"]["all_acs_verified"] is False
    assert ledger["summary"]["lost_tests"] == 1
    assert "never generated: `s0`" in render_markdown(ledger)
    alone = build_ac_ledger(_json(spec_dir / "test_plan.json"), [])
    assert "no test covers" not in render_markdown(alone).split("`s0`")[0]
    assert build_traceability(ledger, {})[0]["status"] == "not_run"


def _plan(*phases: tuple[str, list[tuple[str, str]]]) -> dict:
    return {
        "phases": [
            {"name": name, "subtasks": [{"id": i, "status": s} for i, s in subs]}
            for name, subs in phases
        ]
    }


def test_lost_replan_retry_counts_against_its_criterion() -> None:
    plan = _plan(
        ("AC#1: a", [("x", "pending"), ("y", "completed")]),
        ("replan-1", [("x-r1", "failed")]),
    )
    ledger = build_ac_ledger(plan, [{"test_id": "y", "verdict": "accept"}])
    assert ledger["acceptance"][0]["status"] == "unverified"
    # the original lost as well: still one planned test
    plan["phases"][0]["subtasks"][0]["status"] = "failed"
    ledger = build_ac_ledger(plan, [{"test_id": "y", "verdict": "accept"}])
    assert ledger["summary"]["lost_tests"] == 1
    assert len(ledger["acceptance"][0]["lost_tests"]) == 2


def test_failed_subtask_covered_by_a_replan_verdict_is_not_lost() -> None:
    plan = _plan(("AC#1: a", [("x", "failed")]), ("replan-1", [("x-r1", "completed")]))
    ledger = build_ac_ledger(plan, [{"test_id": "x-r1", "verdict": "accept"}])
    assert ledger["acceptance"][0]["status"] == "verified"
    assert "lost_tests" not in ledger["summary"]


_SUITE = {
    "id": "suite",
    "description": "checked-in suite",
    "status": "completed",
    "source_suite": {"path": "tests/test_x.py"},
}
_LINE = "subtask s0 produced no test: FAILED: SDK session returned status=error"


def _add_suite(spec_dir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plan = _json(spec_dir / "test_plan.json")
    plan["phases"][0]["subtasks"].append(_SUITE)
    (spec_dir / "test_plan.json").write_text(json.dumps(plan))
    monkeypatch.setattr(
        "agents.gen_functional.validate_suite_plan", lambda *a: [_SUITE["source_suite"]]
    )


@pytest.mark.asyncio
async def test_suite_does_not_hide_that_nothing_was_generated(
    spec_dir: Path, project_dir: Path, mock_sdk, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_plan(spec_dir, subtask_count=2)
    _add_suite(spec_dir, monkeypatch)
    mock_sdk(source_for=lambda sid: None, status_for=lambda sid: "error")

    assert await run_gen_functional(spec_dir, project_dir) is False
    status = _json(spec_dir / "status.json")
    assert status["status"] == "gen_functional_failed"
    assert status["gen_functional_warnings"] == [_LINE, _LINE.replace("s0", "s1")]


@pytest.mark.asyncio
async def test_no_pending_pass_names_the_lost_subtask(
    spec_dir: Path, project_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_plan(spec_dir, subtask_count=1)
    plan = _json(spec_dir / "test_plan.json")
    plan["phases"][0]["subtasks"][0]["status"] = "failed"
    (spec_dir / "test_plan.json").write_text(json.dumps(plan))
    _add_suite(spec_dir, monkeypatch)
    status = _json(spec_dir / "status.json")
    status["gen_functional_warnings"] = ["earlier line"]
    (spec_dir / "status.json").write_text(json.dumps(status))

    assert await run_gen_functional(spec_dir, project_dir) is True

    status = _json(spec_dir / "status.json")
    assert status["phase"] == "gen_functional_partial_verify"
    # nothing is stuck here, so no "stuck (see replan_reasons)" line
    earlier, line = status["gen_functional_warnings"]
    assert earlier == "earlier line"
    assert line.startswith("subtask s0 produced")


@pytest.mark.asyncio
async def test_an_empty_pass_names_the_lost_subtask(
    spec_dir: Path, project_dir: Path
) -> None:
    _make_plan(spec_dir, subtask_count=1)
    plan = _json(spec_dir / "test_plan.json")
    plan["phases"][0]["subtasks"][0]["status"] = "failed"
    (spec_dir / "test_plan.json").write_text(json.dumps(plan))

    assert await run_gen_functional(spec_dir, project_dir) is True

    status = _json(spec_dir / "status.json")
    assert status["status"] == "generated_empty"
    own, line = status["gen_functional_warnings"]
    assert own == "no pending subtasks to generate"
    assert line.startswith("subtask s0 produced")


@pytest.mark.asyncio
async def test_rejection_names_the_lost_subtask_and_keeps_earlier_lines(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    # The replan budget can end on this rejection: no later pass would name s0.
    _make_plan(spec_dir, subtask_count=2)
    status = _json(spec_dir / "status.json")
    status["gen_functional_warnings"] = ["earlier line"]
    (spec_dir / "status.json").write_text(json.dumps(status))
    mock_sdk(
        source_for=lambda sid: None,
        status_for=lambda sid: "error" if sid == "s0" else "complete",
    )

    assert await run_gen_functional(spec_dir, project_dir) is False

    status = _json(spec_dir / "status.json")
    assert status["status"] == "replan_needed"
    assert status["gen_functional_warnings"] == ["earlier line", _LINE]


def test_rerun_drops_the_previous_runs_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "0")
    _register(tmp_path)
    sd = _seed(tmp_path)
    status = _json(sd / "status.json")
    status["gen_functional_warnings"] = [_LINE]
    (sd / "status.json").write_text(json.dumps(status))

    rerun_pipeline("proj", "001-x", lane="unit", root=tmp_path)

    assert "gen_functional_warnings" not in _json(sd / "status.json")


@pytest.mark.parametrize(
    ("verdicts", "unverifiable", "expected"),
    [
        (["accept", "reject"], False, "not_run"),  # passed without the loss
        (["reject"], False, "failed"),
        (["accept"], True, "failed"),  # the unverifiable cap stays
    ],
)
def test_traceability_of_a_criterion_with_a_lost_test(
    verdicts: list[str], unverifiable: bool, expected: str
) -> None:
    ac = {
        "ac_id": "AC#1",
        "status": "unverifiable" if unverifiable else "unverified",
        "tests": [{"test_id": str(i), "verdict": v} for i, v in enumerate(verdicts)],
        "lost_tests": [{"test_id": "x", "reason": ""}],
    }
    assert build_traceability({"acceptance": [ac]}, {})[0]["status"] == expected


def test_zero_verified_warning_stays_when_tests_were_lost() -> None:
    summary = {"total": 3, "verified": 0, "lost_tests": 1}
    assert _triaged_empty_warnings("triaged", 1, 0, 1, summary) == [
        "0/3 acceptance criteria verified; 1 planned test(s) were never generated."
    ]


@pytest.mark.asyncio
async def test_a_replaced_rejection_is_not_lost(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """#1910: the replacement answers for the test a replan retired."""
    _make_plan(spec_dir, subtask_count=2)
    path = spec_dir / "test_plan.json"
    plan = _json(path)
    first, second = plan["phases"][0]["subtasks"]
    first["status"] = "failed"
    first["actual_output"] = "FAILED: rejected, not generated again: weak"
    second["id"] = "s0-r1"
    path.write_text(json.dumps(plan))
    mock_sdk(source_for=lambda sid: _valid_test_source())

    assert await run_gen_functional(spec_dir, project_dir) is True

    status = _json(spec_dir / "status.json")
    assert status["phase"] == "gen_functional_complete"
    assert "gen_functional_warnings" not in status


@pytest.mark.asyncio
async def test_a_rejection_nothing_replaced_is_lost(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    _make_plan(spec_dir, subtask_count=2)
    path = spec_dir / "test_plan.json"
    plan = _json(path)
    first = plan["phases"][0]["subtasks"][0]
    first["status"] = "failed"
    first["actual_output"] = "FAILED: rejected, not generated again: weak"
    path.write_text(json.dumps(plan))
    mock_sdk(source_for=lambda sid: _valid_test_source())

    assert await run_gen_functional(spec_dir, project_dir) is True

    [line] = _json(spec_dir / "status.json")["gen_functional_warnings"]
    assert line.startswith("subtask s0 produced no test: FAILED: rejected")
