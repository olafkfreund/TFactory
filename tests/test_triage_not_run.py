"""#2018: the report names a test that did not run, and never calls it failed or passed."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from agents.handback.loop import unrun_failures
from agents.quality_gate import GatePolicy, evaluate_gate
from agents.traceability import build_traceability
from agents.triage_dedup import TriageCandidate
from agents.triage_report import build_report, render_json, render_markdown
from agents.triager import (
    _completion_evidence,
    _completion_result_summary,
    _status_verdict,
    _write_ac_fidelity,
)
from emit.docs.render_test_results import render_test_results

NOT_RUN = SimpleNamespace(test_id="health", test_file="f", verdict_label="not_run")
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
        [*by["reject"], NOT_RUN],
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
        [failed, NOT_RUN],
    )
    ledger = json.loads((tmp_path / "findings" / "ac_fidelity.json").read_text())
    (row,) = build_traceability(ledger, None)
    assert row["status"] == "failed"


def test_a_failed_test_that_did_not_run_again_is_no_pass():
    verdicts = {
        "verdicts": [{"test_id": "health", "verdict": "not_run", "reasons": ["x"]}]
    }
    assert unrun_failures(verdicts, {}, {"health"}) == {"health"}
    assert unrun_failures(verdicts, {}, set()) == set(), "it never failed"


def test_the_event_and_the_results_page_count_it():
    assert _completion_result_summary({"not_run_count": 9})["not_run_count"] == 9
    report = _report(
        committed=[_candidate("unit", "accept")],
        not_run=[_candidate("health", "not_run")],
    )
    bundle = render_test_results(
        json.loads(render_json(report)), correlation_key="k", spec_id="s"
    )
    assert "**Did not run:** 1" in bundle.markdown
    assert "**Accept rate:** 50%" in bundle.markdown
    assert "`health`" in bundle.markdown
    assert bundle.registry_entry["not_run"] == 1


@pytest.mark.parametrize("status", ["triaged", "triaged_empty"])
def test_a_run_with_tests_that_did_not_run_is_no_success(status):
    doc = {
        "accepted_count": 1,
        "verdicts_count": 2,
        "source_suites_passed": 1,
        "not_run_count": 1,
    }
    outcome, reason = _status_verdict(status, _completion_evidence(doc), doc)
    assert outcome == "failure"
    assert reason == "not_run: 1 generated tests did not run"


def test_the_gate_counts_what_did_not_run(tmp_path):
    path = tmp_path / "verdicts.json"
    rows = [
        {"test_id": "a", "verdict": "accept"},
        {"test_id": "b", "verdict": "not_run"},
    ]
    path.write_text(json.dumps({"verdicts": rows}))
    gate = evaluate_gate(path, GatePolicy(enabled=True, min_accept_rate=1.0))
    assert not gate.passed
    assert "accept-rate 50%" in gate.reasons[0]
    path.write_text(json.dumps({"verdicts": rows[1:]}))
    policy = GatePolicy(enabled=True, min_accepted=0, min_accept_rate=1.0)
    assert not evaluate_gate(path, policy).passed
