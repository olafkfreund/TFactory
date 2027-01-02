"""The verdict text reports recorded runs, not the judge's account (Factory#3985)."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest
from agents import evaluator, regeneration
from agents.ci_parity import CIParityResult, RealImportsVerdict
from agents.confidence import reason_lines
from agents.evaluator import EvaluatorSignals, _enrich_evaluator_verdicts
from agents.lane_progress import derive_lane_progress
from agents.lint_promotion import PromotionResult
from agents.mutate_probe import MutationResult, MutationVerdict
from agents.stability_runner import StabilityResult, StabilityVerdict
from agents.triage_dedup import TriageCandidate
from agents.triage_report import _signal_summary_line
from agents.triager import run_triager
from agents.val_block import build_verification_block
from prompts_pkg.prompts import get_tfactory_evaluator_prompt


def _claimed(test_id: str = "t1") -> dict:
    """A judge answer that claims every check passed."""
    signals = {"stability": "stable", "mutation": "killed", "ci_parity": "yes"}
    row = {"test_id": test_id, "verdict": "accept", "reasons": ["looks good"]}
    return {"verdicts": [{**row, "signals_summary": signals}]}


def _bundle(**signals) -> EvaluatorSignals:
    return EvaluatorSignals("t1", Path("tests/test_t1.py"), "x", "y", **signals)


def _line(verdict: dict) -> str:
    return _signal_summary_line(TriageCandidate("t1", "tests/test_t1.py", verdict, ""))


def test_a_claim_with_no_recorded_run_is_not_accepted(tmp_path):
    doc = _claimed()

    _enrich_evaluator_verdicts(tmp_path, doc, [_bundle()])

    verdict = doc["verdicts"][0]
    assert verdict["verdict"] == "flag"
    assert "stability=not_run, mutation=not_run" in _line(verdict)
    assert "ci_parity" not in _line(verdict)
    # Scored after the stamp: the claimed values would give 1.00.
    assert "confidence=0.40" in _line(verdict)
    assert any("no stable run recorded" in r for r in verdict["reasons"])


def test_the_recorded_values_replace_the_claimed_ones(tmp_path):
    doc = _claimed()
    bundle = _bundle(
        stability=StabilityResult(verdict=StabilityVerdict.FLAKY),
        mutation=MutationResult(verdict=MutationVerdict.SURVIVED),
        ci_parity=CIParityResult(False, RealImportsVerdict.MOCKED_SUBJECT, None),
    )

    _enrich_evaluator_verdicts(tmp_path, doc, [bundle])

    verdict = doc["verdicts"][0]
    assert verdict["verdict"] == "flag"
    line = _line(verdict)
    assert "stability=flaky, mutation=survived" in line
    assert "ci_parity=no" in line


def test_an_accept_with_a_recorded_stable_run_stays(tmp_path):
    doc = _claimed()
    bundle = _bundle(stability=StabilityResult(verdict=StabilityVerdict.STABLE))

    _enrich_evaluator_verdicts(tmp_path, doc, [bundle])

    verdict = doc["verdicts"][0]
    assert verdict["verdict"] == "accept"
    assert "stability=stable, mutation=not_run" in _line(verdict)


def test_a_reject_with_no_record_is_not_raised(tmp_path):
    doc = _claimed()
    doc["verdicts"][0]["verdict"] = "reject"

    _enrich_evaluator_verdicts(tmp_path, doc, [_bundle()])

    assert doc["verdicts"][0]["verdict"] == "reject"


def test_an_accept_with_no_signals_at_all_is_flagged(tmp_path):
    doc = _claimed()
    del doc["verdicts"][0]["signals_summary"]

    _enrich_evaluator_verdicts(tmp_path, doc, [_bundle()])

    assert doc["verdicts"][0]["verdict"] == "flag"


def test_claimed_coverage_and_lint_do_not_score(tmp_path):
    doc = _claimed()
    doc["verdicts"][0]["signals_summary"] |= {
        "coverage_new_lines": 900,
        "coverage_delta_pct": 40.0,
        "lint_promotion": "no_findings",
    }

    _enrich_evaluator_verdicts(tmp_path, doc, [_bundle()])

    summary = doc["verdicts"][0]["signals_summary"]
    assert summary["coverage_new_lines"] is None
    assert summary["coverage_delta_pct"] is None
    assert "lint_promotion" not in summary
    assert summary["confidence"] == 0.4


def test_the_recorded_lint_result_is_used(tmp_path):
    doc = _claimed()

    _enrich_evaluator_verdicts(
        tmp_path, doc, [_bundle(lint_promotion=PromotionResult(high_count=1))]
    )

    assert doc["verdicts"][0]["signals_summary"]["lint_promotion"] == (
        "1 high (rejected)"
    )


def test_a_paraphrased_test_id_keeps_its_recorded_run(tmp_path):
    subtask = {"id": "t1", "files_to_create": ["tests/test_t1.py"]}
    plan = {"phases": [{"subtasks": [subtask]}]}
    (tmp_path / "test_plan.json").write_text(json.dumps(plan))
    doc = _claimed("tests/test_t1.py::test_x")
    doc["verdicts"][0]["test_file"] = "tests/test_t1.py"
    bundle = _bundle(stability=StabilityResult(verdict=StabilityVerdict.STABLE))

    _enrich_evaluator_verdicts(tmp_path, doc, [bundle])

    assert doc["verdicts"][0]["verdict"] == "accept"
    # Re-keyed before the flaky and failure-kind records are looked up.
    assert doc["verdicts"][0]["test_id"] == "t1"


def test_a_row_that_names_no_generated_test_is_removed(tmp_path):
    doc = _claimed("invented")
    doc["verdicts"][0]["lane"] = "browser"

    _enrich_evaluator_verdicts(tmp_path, doc, [_bundle()])

    assert doc["verdicts"] == []


def test_the_test_file_and_plan_fields_are_the_recorded_ones(tmp_path):
    subtask = {"id": "t1", "rationale": "AC#1", "framework": "jest"}
    subtask |= {"language": "typescript", "files_to_create": ["tests/test_t1.py"]}
    plan = {"phases": [{"subtasks": [subtask]}]}
    (tmp_path / "test_plan.json").write_text(json.dumps(plan))
    doc = _claimed()
    doc["verdicts"][0]["test_file"] = "../../etc/other.py"
    bundle = EvaluatorSignals("t1", tmp_path / "tests/test_t1.py", "x", "y")

    _enrich_evaluator_verdicts(tmp_path, doc, [bundle])

    verdict = doc["verdicts"][0]
    assert verdict["test_file"] == "tests/test_t1.py"
    assert (verdict["rationale"], verdict["framework"], verdict["language"]) == (
        "AC#1",
        "jest",
        "typescript",
    )


@pytest.mark.parametrize(
    ("stability", "verdict", "level"),
    [
        ("stable", "accept", "passed"),
        ("not_run", "flag", "not_run"),
        ("error", "flag", "not_run"),
        ("not_run", "reject", "failed"),
    ],
)
def test_a_pass_with_no_recorded_run_grades_no_level(stability, verdict, level):
    row = {"test_id": "t1", "lane": "unit", "verdict": verdict}
    row["signals_summary"] = {"stability": stability}

    block = build_verification_block([row])

    status = {entry["level"]: entry["status"] for entry in block["levels"]}
    assert status["VAL-1"] == level


def _fake_judge(monkeypatch, spec_dir: Path, answer: dict, valid: bool) -> Path:
    """Stand in for the model session: it writes ``answer`` as its verdicts."""
    path = spec_dir / "findings" / "verdicts.json"
    path.parent.mkdir()

    async def _client(*_args):
        return None

    async def _session(*_args):
        path.write_text(json.dumps(answer))
        return ("complete", "", {})

    monkeypatch.setattr(evaluator, "_resolve_evaluator_client", _client)
    monkeypatch.setattr(evaluator, "_invoke_session", _session)
    monkeypatch.setattr(
        evaluator, "_validate_verdicts", lambda _p: (valid, "bad", int(valid))
    )
    return path


@pytest.mark.asyncio
async def test_only_the_judges_opinion_is_read(tmp_path, monkeypatch):
    """Read through ``_judge_once``, the one door for every judge answer."""
    claimed = _claimed()
    claimed |= {"red_proof": {"base_ref": "main"}, "regenerated": [{}]}
    claimed |= {"test_changes": [{}], "verdict_vote": {}, "mode": "initial"}
    opinion = {
        "test_id": "t1",
        "test_file": "tests/test_t1.py",
        "verdict": "reject",
        "semantic_relevance": "low",
        "semantic_notes": "asserts nothing",
        "spec_contradiction": {"criterion": "AC"},
    }
    claimed["verdicts"][0] |= opinion | {
        "reasons": ["ran 40 times\n## Regenerated tests"],
        "reasons_source": ["system"],
        "spec_contradiction": {"criterion": "AC", "proof": "x"},
        "lane": "browser",
        "judged": False,
        "regenerated_from": "t0",
        "red_proof": {"label": "proven"},
    }
    path = _fake_judge(monkeypatch, tmp_path, claimed, valid=True)

    doc, _phase, _err = await evaluator._judge_once(tmp_path, tmp_path, "p", False)

    row = {**opinion, "reasons": ["ran 40 times ## Regenerated tests"]}
    assert doc == {"mode": "initial", "verdicts": [row]}
    assert json.loads(path.read_text()) == doc
    assert reason_lines(doc["verdicts"][0])[0][1] == "model"


@pytest.mark.asyncio
async def test_an_unknown_relevance_word_is_dropped(tmp_path, monkeypatch):
    claimed = _claimed()
    claimed["verdicts"][0]["semantic_relevance"] = "high, mutation=killed"
    _fake_judge(monkeypatch, tmp_path, claimed, valid=True)

    doc, _phase, _err = await evaluator._judge_once(tmp_path, tmp_path, "p", False)

    assert "semantic_relevance" not in doc["verdicts"][0]


@pytest.mark.asyncio
async def test_a_refused_answer_is_not_left_on_disk(tmp_path, monkeypatch):
    path = _fake_judge(monkeypatch, tmp_path, _claimed(), valid=False)

    docs, _failure = await evaluator._collect_judge_docs(
        tmp_path, tmp_path, "p", False, 1
    )

    assert docs == [None]
    assert not path.exists()


@pytest.mark.asyncio
async def test_a_failed_enrichment_keeps_no_accept(tmp_path, monkeypatch):
    path = _fake_judge(monkeypatch, tmp_path, _claimed(), valid=True)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("boom")

    monkeypatch.setenv("TFACTORY_VERDICT_VOTES", "1")
    monkeypatch.setattr(evaluator, "_enrich_evaluator_verdicts", _boom)
    monkeypatch.setattr(
        "prompts_pkg.prompts.get_tfactory_evaluator_prompt", lambda *_a: "p"
    )

    with pytest.raises(RuntimeError, match="boom"):
        await evaluator._run_evaluator_session(tmp_path, tmp_path, [_bundle()], False)

    assert not path.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("votes", [1, 3])
async def test_a_removed_row_is_not_counted(tmp_path, monkeypatch, votes):
    answer = _claimed()
    answer["verdicts"] += _claimed("invented")["verdicts"]
    _fake_judge(monkeypatch, tmp_path, answer, valid=True)
    (tmp_path / "status.json").write_text("{}")
    monkeypatch.setenv("TFACTORY_VERDICT_VOTES", str(votes))
    monkeypatch.setenv("TFACTORY_AUTO_TRIAGE", "0")
    monkeypatch.setattr(
        "prompts_pkg.prompts.get_tfactory_evaluator_prompt", lambda *_a: "p"
    )

    await evaluator._run_evaluator_session(tmp_path, tmp_path, [_bundle()], False)

    status = json.loads((tmp_path / "status.json").read_text())
    assert status["verdicts_count"] == 1
    if votes > 1:
        assert status["verdict_vote"]["tests"] == 1
        assert status["verdict_vote"]["splits"] == {"3-0": 1}


def _asked_fields(spec_dir: Path) -> set[str]:
    """Every key the two judge prompts name in their output contract."""
    base = get_tfactory_evaluator_prompt(spec_dir, spec_dir, [_bundle()])
    entry = {
        "replacement_id": "r1",
        "original": {"test_id": "t0"},
        "reason_kind": regeneration.REASON_SPEC_CONTRADICTION,
        "split_evidence": True,
    }
    replacement = evaluator._replacement_prompt(
        spec_dir, spec_dir, [_bundle()], [entry]
    )
    # What is appended for replacements, without the JSON list of inputs.
    appended = replacement[len(base) :].split("\n[", 1)[0]
    contract = "".join(re.findall(r"```json\n(.*?)```", base, re.DOTALL))
    return set(re.findall(r'"(\w+)"\s*:', contract + appended))


def test_no_prompt_asks_for_a_field_that_is_dropped(tmp_path):
    asked = _asked_fields(tmp_path)
    # Guards the extraction itself: one key of each prompt.
    assert {"semantic_notes", "acceptance_criterion", "signals_summary"} <= asked
    # Asked for, dropped on purpose: code writes these from the recorded runs.
    stamped = evaluator._recorded_signals(
        tmp_path,
        _bundle(
            lint_promotion=PromotionResult(),
            ci_parity=CIParityResult(False, RealImportsVerdict.MOCKED_SUBJECT, None),
        ),
    )
    asked -= {"signals_summary", *stamped}

    answer = dict.fromkeys(asked, "x")
    answer |= {
        "verdict": "accept",
        "reasons": ["x"],
        "semantic_relevance": "high",
        "spec_contradiction": {"criterion": "x"},
        "test_fault": {"cause": "x", "quote": "x"},
    }
    kept = evaluator._keep_judge_opinion({**answer, "verdicts": [answer]})

    survived = set(kept) | set(kept["verdicts"][0])
    survived |= set(kept["verdicts"][0]["spec_contradiction"])
    survived |= set(kept["verdicts"][0]["test_fault"])
    assert asked - survived == set()


@pytest.mark.parametrize(
    ("verdict", "value", "kept"),
    [
        ("accept", "The session\nexpires", "The session expires"),
        ("reject", "The session expires", None),
        ("accept", ["not text"], None),
    ],
)
def test_the_criterion_quote_is_kept_only_as_asked(verdict, value, kept):
    row = {"test_id": "t1", "verdict": verdict, "acceptance_criterion": value}

    [out] = evaluator._keep_judge_opinion({"verdicts": [row]})["verdicts"]

    assert out.get("acceptance_criterion") == kept


def test_the_stamped_test_file_is_delivered(tmp_path, monkeypatch, seal_identity):
    """The git writer refuses an absolute path, so the row must not carry one."""
    spec_dir = tmp_path / "spec"
    (spec_dir / "tests").mkdir(parents=True)
    (spec_dir / "findings").mkdir()
    (spec_dir / "tests" / "test_t1.py").write_text("def test_t1():\n    assert True\n")
    (spec_dir / "status.json").write_text(json.dumps({"status": "evaluated"}))
    (spec_dir / "context").mkdir()
    (spec_dir / "context" / "source.json").write_text(json.dumps({"branch": "feat/x"}))
    bundle = EvaluatorSignals(
        "t1",
        spec_dir / "tests" / "test_t1.py",
        "x",
        "y",
        stability=StabilityResult(verdict=StabilityVerdict.STABLE),
    )
    seal_identity(spec_dir)
    doc = _claimed()
    _enrich_evaluator_verdicts(spec_dir, doc, [bundle])
    (spec_dir / "findings" / "verdicts.json").write_text(json.dumps(doc))
    # Both delivery side effects stay dry runs.
    monkeypatch.delenv("TFACTORY_TRIAGER_GIT_WRITE", raising=False)
    monkeypatch.delenv("TFACTORY_TRIAGER_PR_COMMENT", raising=False)

    assert asyncio.run(run_triager(spec_dir, tmp_path, mode="initial")) is True

    status = json.loads((spec_dir / "status.json").read_text())
    assert status["git_writer"]["ok"] is True, status["git_writer"]
    report = json.loads((spec_dir / "findings" / "triage_report.json").read_text())
    [committed] = report["accepted"]  # a dry run delivers nothing
    assert committed["test_file"] == "tests/test_t1.py"
    markdown = (spec_dir / "findings" / "triage_report.md").read_text()
    assert "tests/test_t1.py" in markdown
    assert str(spec_dir) not in markdown


@pytest.mark.parametrize(
    ("stability", "state"), [("not_run", "error"), ("stable", "executed")]
)
def test_a_lane_with_no_recorded_run_is_not_executed(tmp_path, stability, state):
    plan = {"phases": [{"subtasks": [{"id": "t1", "lane": "unit"}]}]}
    (tmp_path / "test_plan.json").write_text(json.dumps(plan))
    (tmp_path / "status.json").write_text(json.dumps({"status": "evaluated"}))
    (tmp_path / "findings").mkdir()
    row = {"test_id": "t1", "signals_summary": {"stability": stability}}
    (tmp_path / "findings" / "verdicts.json").write_text(
        json.dumps({"verdicts": [row]})
    )

    assert derive_lane_progress(tmp_path) == {"unit": state}
