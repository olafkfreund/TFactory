"""#2018: the report names a test that did not run, and never calls it failed or passed."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from agents.traceability import build_traceability
from agents.triage_dedup import TriageCandidate
from agents.triage_report import build_report, render_json, render_markdown
from agents.triager import _write_ac_fidelity

REASON = "no start command was found for the app"


def _candidate(test_id, verdict):
    return TriageCandidate(
        test_id=test_id,
        test_file=f"tests/{test_id}.py",
        verdict={"test_id": test_id, "verdict": verdict, "reasons": [REASON]},
        source="x",
    )


def _report(**kw):
    empty = dict.fromkeys(("committed", "flagged", "rejected", "collisions"), ())
    return build_report(
        mode="initial", generated_at="t", dedup_input_count=0, **{**empty, **kw}
    )


def test_the_report_names_it_with_the_reason():
    report = _report(not_run=[_candidate("health", "not_run")])
    text, doc = render_markdown(report), json.loads(render_json(report))
    section = text.split("## Did not run")[1]
    assert "health" in section
    assert REASON in section
    assert "| Did not run | 1 |" in text
    assert [t["test_id"] for t in doc["not_run"]] == ["health"]
    assert "Did not run" not in render_markdown(_report())


@pytest.mark.parametrize(
    ("others", "grade", "status"),
    [
        ({}, "unverified", "not_run"),
        ({"unit": "accept"}, "unverified", "not_run"),
        ({"unit": "flag"}, "unverified", "not_run"),
        ({"unit": "reject"}, "unverified", "not_run"),
    ],
)
def test_its_criterion_is_not_run(tmp_path, others, grade, status):
    subtasks = [{"id": i} for i in ("health", *others)]
    (tmp_path / "test_plan.json").write_text(
        json.dumps({"phases": [{"phase": 1, "name": "AC#1: x", "subtasks": subtasks}]})
    )
    by = {
        v: [
            SimpleNamespace(test_id=t, test_file="f")
            for t, o in others.items()
            if o == v
        ]
        for v in ("accept", "flag", "reject")
    }
    _write_ac_fidelity(
        tmp_path,
        by["accept"],
        by["flag"],
        by["reject"],
        (),
        [SimpleNamespace(test_id="health", test_file="f")],
    )
    ledger = json.loads((tmp_path / "findings" / "ac_fidelity.json").read_text())
    assert ledger["acceptance"][0]["status"] == grade
    (row,) = build_traceability(ledger, {"achieved_level": "VAL-2"})
    assert (row["status"], row["val_level"]) == (status, "VAL-0")


def test_a_test_that_ran_and_failed_still_fails_the_criterion(tmp_path):
    (tmp_path / "test_plan.json").write_text(
        json.dumps(
            {
                "phases": [
                    {
                        "phase": 1,
                        "name": "AC#1: x",
                        "subtasks": [{"id": "health"}, {"id": "unit"}],
                    }
                ]
            }
        )
    )
    failed = SimpleNamespace(
        test_id="unit",
        test_file="f",
        verdict={"signals_summary": {"ran_and_failed": True}},
    )
    _write_ac_fidelity(
        tmp_path,
        [],
        [],
        [failed],
        (),
        [SimpleNamespace(test_id="health", test_file="f")],
    )
    ledger = json.loads((tmp_path / "findings" / "ac_fidelity.json").read_text())
    (row,) = build_traceability(ledger, None)
    assert row["status"] == "failed"
