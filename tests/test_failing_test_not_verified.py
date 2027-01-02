"""#2004: a test that ran and failed every run takes `verified` away."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agents.ac_fidelity import build_ac_ledger, render_markdown
from agents.confidence import enrich_verdicts
from agents.evaluator import EvaluatorSignals, _enrich_evaluator_verdicts
from agents.stability_runner import (
    StabilityResult,
    StabilityRun,
    classify_stability_runs,
)
from agents.traceability import build_traceability
from agents.triager import _triaged_empty_warnings, _write_ac_fidelity

_PLAN: dict[str, Any] = {
    "phases": [
        {
            "phase": 1,
            "name": "AC#1: the parts of allocate add up",
            "subtasks": [{"id": "negative"}, {"id": "min-long"}],
        }
    ]
}
_PYTEST_FAIL = "E   assert 1 == 2\nFAILED t.py::test_x\n=== 1 failed in 0.1s ==="
_GRADLE_FAIL = "AllocateTest > min() FAILED\n3 tests completed, 1 failed\nBUILD FAILED"
_MAVEN_FAIL = "AssertionError\nTests run: 2, Failures: 0, Errors: 1, Skipped: 0"


def _stability(*outputs: str, code: int = 1) -> StabilityResult:
    runs = [StabilityRun(returncode=code, stdout_tail=o) for o in outputs]
    return classify_stability_runs(runs, seed=1, rerun_count=len(runs))


def _rejected(stability: StabilityResult, test_id: str = "min-long") -> dict[str, Any]:
    """A rejected verdict, enriched the way the evaluator does it."""
    row: dict[str, Any] = {
        "test_id": test_id,
        "test_file": f"tests/{test_id}.py",
        "verdict": "reject",
        "signals_summary": {"stability": stability.verdict.value},
    }
    info = {
        "failure_kind": stability.failure_kind,
        "ran_and_failed": stability.ran_and_failed,
    }
    enrich_verdicts({"verdicts": [row]}, {}, {test_id: info})
    return row


_ACCEPTED: dict[str, Any] = {
    "test_id": "negative",
    "test_file": "tests/negative.py",
    "verdict": "accept",
}


@pytest.mark.parametrize("output", [_PYTEST_FAIL, _GRADLE_FAIL, _MAVEN_FAIL])
def test_a_test_failing_every_run_takes_verified_away(output: str) -> None:
    rows = [_ACCEPTED, _rejected(_stability(output, output, output))]
    ledger = build_ac_ledger(_PLAN, rows)
    entry = ledger["acceptance"][0]
    assert entry["status"] == "unverified"
    assert entry["failing_tests"] == ["min-long"]
    assert ledger["summary"]["all_acs_verified"] is False
    assert ledger["summary"]["failing_tests"] == 1
    assert "ran and failed in every run: `min-long`" in render_markdown(ledger)
    assert build_traceability(ledger, None)[0]["status"] == "failed"


@pytest.mark.parametrize(
    "stability",
    [
        _stability("ImportError: x\n1 failed", "ImportError: x\n1 failed"),
        _stability("ERROR at setup\nassert x\n1 error", "assert x\n1 error"),
        _stability("> Task :compileTestJava FAILED\nBUILD FAILED"),
        _stability(_PYTEST_FAIL, "FAILED: the run was cut off"),
        _stability("", ""),
        classify_stability_runs(
            [
                StabilityRun(returncode=0),
                StabilityRun(returncode=1, stdout_tail=_PYTEST_FAIL),
            ],
            seed=1,
            rerun_count=2,
        ),
    ],
    ids=["import", "setup", "compile", "one-run", "never-ran", "flaky"],
)
def test_other_rejects_change_nothing(stability: StabilityResult) -> None:
    ledger = build_ac_ledger(_PLAN, [_ACCEPTED, _rejected(stability)])
    assert ledger["acceptance"][0]["status"] == "verified"
    assert "failing_tests" not in ledger["summary"]


def test_a_test_without_its_environment_did_not_run() -> None:
    """#2018: it did not fail, and its criterion is not proven without it."""
    row = _rejected(_stability("KeyError: 'TFACTORY_TARGET_URL'\nFAILED\n1 failed"))
    assert row["verdict"] == "not_run"
    ledger = build_ac_ledger(_PLAN, [_ACCEPTED, row])
    assert ledger["acceptance"][0]["status"] == "unverified"
    assert "failing_tests" not in ledger["summary"]
    assert build_traceability(ledger, None)[0]["status"] == "not_run"


def test_a_lint_reject_and_an_accepted_regeneration_change_nothing() -> None:
    lint = {"test_id": "min-long", "verdict": "reject", "signals_summary": {}}
    regenerated = {
        "test_id": "min-long-regen",
        "verdict": "accept",
        "regenerated_from": "min-long",
    }
    for row in (lint, regenerated):
        ledger = build_ac_ledger(_PLAN, [_ACCEPTED, row])
        assert ledger["acceptance"][0]["status"] == "verified"


def test_a_flagged_failing_test_counts_too_and_only_once() -> None:
    plan = json.loads(json.dumps(_PLAN))
    plan["phases"][0]["subtasks"].append({"id": "min-long-r1"})
    row = {**_rejected(_stability(_PYTEST_FAIL)), "verdict": "flag"}
    ledger = build_ac_ledger(plan, [_ACCEPTED, row])
    assert ledger["acceptance"][0]["status"] == "unverified"
    assert ledger["acceptance"][0]["failing_tests"] == ["min-long"]
    assert ledger["summary"]["failing_tests"] == 1


def test_unverifiable_stays_unverifiable() -> None:
    rows = [_ACCEPTED, _rejected(_stability(_PYTEST_FAIL))]
    conflicts = [{"ac_id": "AC#1", "conflicting_ac_id": "AC#2"}]
    ledger = build_ac_ledger(_PLAN, rows, conflicts=conflicts)
    assert ledger["acceptance"][0]["status"] == "unverifiable"


def test_a_lost_test_does_not_hide_the_failure_in_traceability() -> None:
    plan = json.loads(json.dumps(_PLAN))
    plan["phases"][0]["subtasks"].append({"id": "gone", "status": "failed"})
    rows = [_ACCEPTED, _rejected(_stability(_PYTEST_FAIL))]
    ledger = build_ac_ledger(plan, rows)
    assert build_traceability(ledger, None)[0]["status"] == "failed"


def test_triager_table_names_the_test_and_the_warning_is_true(tmp_path: Path) -> None:
    (tmp_path / "test_plan.json").write_text(json.dumps(_PLAN))

    def candidate(row: dict[str, Any]) -> SimpleNamespace:
        return SimpleNamespace(
            test_id=row["test_id"], test_file=row["test_file"], verdict=row
        )

    summary = _write_ac_fidelity(
        tmp_path,
        [candidate(_ACCEPTED)],
        [],
        [candidate(_rejected(_stability(_PYTEST_FAIL)))],
    )
    assert summary["verified"] == 0
    table = (tmp_path / "findings" / "ac_fidelity.md").read_text()
    assert "ran and failed in every run: `min-long`" in table
    warnings = _triaged_empty_warnings("triaged", 1, 0, 1, summary)
    assert any("1 test(s) ran and failed" in w for w in warnings)
    assert not any("no committed test" in w for w in warnings)


def test_the_evaluator_records_the_failure_on_the_verdict(tmp_path: Path) -> None:
    """The real wiring: bundle -> verdict row -> ledger; a judge-written key is dropped."""
    bundles = [
        EvaluatorSignals(
            test_id,
            tmp_path / f"{test_id}.py",
            target="money.py",
            rationale="ac",
            stability=_stability(output, output, output),
        )
        for test_id, output in (("min-long", _PYTEST_FAIL), ("negative", "1 error"))
    ]
    doc: dict[str, Any] = {
        "verdicts": [
            {"test_id": "min-long", "verdict": "reject"},
            {
                "test_id": "negative",
                "verdict": "reject",
                "signals_summary": {"ran_and_failed": True},
            },
        ]
    }
    _enrich_evaluator_verdicts(tmp_path, doc, bundles)
    signals = {v["test_id"]: v["signals_summary"] for v in doc["verdicts"]}
    assert signals["min-long"]["ran_and_failed"] is True
    assert "ran_and_failed" not in signals["negative"]
