"""``findings/lane_runs.json`` — post-mortem output for failing runs (#1195).

The judge LLM authors ``verdicts.json``, so per-run stdout has nowhere to live
in it.  Before this file existed, diagnosing a lane failure meant re-running
the whole card at 25-45 minutes a go.
"""

from __future__ import annotations

import json
from pathlib import Path

from agents.confidence import reason_lines
from agents.evaluator import (
    _RUN_TAIL_CHARS,
    _enrich_evaluator_verdicts,
    _persist_run_output,
)
from agents.stability_runner import (
    StabilityResult,
    StabilityRun,
    StabilityVerdict,
    _clip,
)


class _Bundle:
    """Stand-in for EvaluatorSignals — only the fields the writer reads."""

    def __init__(self, test_id: str, stability) -> None:
        self.test_id = test_id
        self.test_file = Path(f"tests/{test_id}.test.ts")
        self.stability = stability


def _result(verdict, runs):
    return StabilityResult(verdict=verdict, runs=tuple(runs))


def test_a_failing_run_lands_its_stdout_on_disk(tmp_path):
    bundle = _Bundle(
        "t1",
        _result(
            StabilityVerdict.CONSISTENT_FAIL,
            [StabilityRun(returncode=127, stdout_tail="jest: command not found")],
        ),
    )

    _persist_run_output(tmp_path, [bundle])

    data = json.loads((tmp_path / "findings" / "lane_runs.json").read_text())
    entry = data["tests"][0]
    assert entry["test_id"] == "t1"
    assert entry["runs"][0]["returncode"] == 127
    assert "jest: command not found" in entry["runs"][0]["stdout_tail"]


def test_a_secret_in_test_output_is_scrubbed(tmp_path):
    leaked = "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY"
    bundle = _Bundle(
        "t2",
        _result(
            StabilityVerdict.CONSISTENT_FAIL,
            [StabilityRun(returncode=1, stdout_tail=f"env dump: {leaked}")],
        ),
    )

    _persist_run_output(tmp_path, [bundle])

    written = (tmp_path / "findings" / "lane_runs.json").read_text()
    assert "wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY" not in written


def test_the_tail_is_bounded(tmp_path):
    bundle = _Bundle(
        "t3",
        _result(
            StabilityVerdict.CONSISTENT_FAIL,
            [StabilityRun(returncode=1, stdout_tail="x" * (_RUN_TAIL_CHARS * 3))],
        ),
    )

    _persist_run_output(tmp_path, [bundle])

    data = json.loads((tmp_path / "findings" / "lane_runs.json").read_text())
    assert len(data["tests"][0]["runs"][0]["stdout_tail"]) == _RUN_TAIL_CHARS


def test_a_passing_test_writes_nothing(tmp_path):
    bundle = _Bundle(
        "t4",
        _result(
            StabilityVerdict.STABLE,
            [StabilityRun(returncode=0, stdout_tail="3 passed")],
        ),
    )

    _persist_run_output(tmp_path, [bundle])

    assert not (tmp_path / "findings" / "lane_runs.json").exists()


# ── failing output beside the judge's rationale (#1610) ─────────────────

PREFIX = "failing run output: "


def _doc(*reasons: str, **extra) -> dict:
    row = {"test_id": "t1", "verdict": "reject", "reasons": list(reasons), **extra}
    return {"verdicts": [row]}


def _failing(
    stdout: str, returncode: int = 1, verdict=StabilityVerdict.CONSISTENT_FAIL
):
    return _Bundle(
        "t1",
        _result(verdict, [StabilityRun(returncode=returncode, stdout_tail=stdout)]),
    )


def _excerpts(verdict: dict) -> list[str]:
    return [r for r in verdict["reasons"] if r.startswith(PREFIX)]


def test_a_failing_run_is_quoted_beside_the_model_reason(tmp_path):
    model = "duplicate declarations in _tfgen1_test.go"
    doc = _doc(model)
    bundle = _failing(
        "=== RUN   TestRunTotal\n    run_total_test.go:12: got 3, want 4\n"
        "--- FAIL: TestRunTotal (0.00s)\nFAIL\n",
        verdict=StabilityVerdict.FLAKY,
    )

    _enrich_evaluator_verdicts(tmp_path, doc, [bundle])

    verdict = doc["verdicts"][0]
    assert verdict["reasons"][0] == model
    (excerpt,) = _excerpts(verdict)
    assert "--- FAIL: TestRunTotal" in excerpt
    assert "run_total_test.go:12: got 3, want 4" in excerpt
    assert "\n" not in excerpt
    assert reason_lines(verdict)[-1][1] == "system"
    assert reason_lines(verdict)[0][1] == "model"
    assert len(verdict["reasons"]) == len(verdict["reasons_source"])


def test_the_excerpt_masks_a_secret_on_a_quoted_line(tmp_path):
    secret = "wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY"
    doc = _doc("m")
    bundle = _failing(
        f"--- FAIL: TestX\nError: AWS_SECRET_ACCESS_KEY={secret} leaked",
        verdict=StabilityVerdict.FLAKY,
    )

    _enrich_evaluator_verdicts(tmp_path, doc, [bundle])

    (excerpt,) = _excerpts(doc["verdicts"][0])
    assert "Error: AWS_SECRET_ACCESS_KEY=" in excerpt
    assert secret not in json.dumps(doc)


def test_a_passing_test_gets_no_excerpt(tmp_path):
    doc = _doc("m")
    bundle = _failing("3 passed", returncode=0, verdict=StabilityVerdict.STABLE)

    _enrich_evaluator_verdicts(tmp_path, doc, [bundle])

    assert doc["verdicts"][0]["reasons"] == ["m"]
    assert not _excerpts(doc["verdicts"][0])


def test_the_excerpt_is_bounded(tmp_path):
    doc = _doc("m")
    bundle = _failing(
        "\n".join(["--- FAIL " + "x" * 500] * 10), verdict=StabilityVerdict.FLAKY
    )

    _enrich_evaluator_verdicts(tmp_path, doc, [bundle])

    (excerpt,) = _excerpts(doc["verdicts"][0])
    assert len(excerpt) <= len(PREFIX) + 402


def test_output_without_markers_falls_back_to_its_last_lines(tmp_path):
    doc = _doc("m")
    bundle = _failing(
        "one\ntwo\nthree\nfour", returncode=127, verdict=StabilityVerdict.FLAKY
    )

    _enrich_evaluator_verdicts(tmp_path, doc, [bundle])

    assert _excerpts(doc["verdicts"][0]) == [PREFIX + "`two | three | four`"]


def test_the_excerpt_survives_the_failure_classifier(tmp_path):
    # enrich_verdicts replaces the reasons of a consistent_fail (#629); an
    # excerpt appended before it would be discarded.
    doc = _doc("model guess", signals_summary={"stability": "consistent_fail"})
    bundle = _failing(
        "E   AssertionError: assert 3 == 4\nFAILED tests/test_x.py::test_total"
    )

    _enrich_evaluator_verdicts(tmp_path, doc, [bundle])

    verdict = doc["verdicts"][0]
    assert "model guess" not in verdict["reasons"]
    assert len(verdict["reasons"]) == 2
    assert verdict["reasons"][0].startswith("consistent test failure")
    assert verdict["reasons"][-1].startswith(PREFIX)
    assert "AssertionError" in verdict["reasons"][-1]
    assert verdict["reasons_source"] == ["system", "system"]


def test_markdown_in_the_output_stays_literal(tmp_path):
    from agents.triage_dedup import TriageCandidate
    from agents.triage_report import _candidate_md_block

    doc = _doc("m")
    bundle = _failing(
        "Error: [x](https://example.com) @someone `tick`",
        verdict=StabilityVerdict.FLAKY,
    )

    _enrich_evaluator_verdicts(tmp_path, doc, [bundle])

    verdict = doc["verdicts"][0]
    expected = PREFIX + "`Error: [x](https://example.com) @someone 'tick'`"
    assert _excerpts(verdict) == [expected]
    candidate = TriageCandidate(
        test_id="t1",
        test_file="tests/test_t1.py",
        verdict=verdict,
        source="def test_x(): pass\n",
    )
    rendered = _candidate_md_block(candidate).splitlines()
    assert "  - measured: " + expected in rendered
    assert "  - model (LLM-authored): m" in rendered


def test_a_row_with_an_unhashable_test_id_does_not_stop_later_rows(tmp_path):
    doc = {
        "verdicts": [
            {"test_id": ["bad"], "verdict": "reject", "reasons": ["m"]},
            {"test_id": "t1", "verdict": "reject", "reasons": ["m"]},
        ]
    }
    bundle = _failing("--- FAIL: TestX", verdict=StabilityVerdict.FLAKY)

    _enrich_evaluator_verdicts(tmp_path, doc, [bundle])

    # The unusable row names no generated test, so it is removed (Factory#3985).
    [verdict] = doc["verdicts"]
    assert len(_excerpts(verdict)) == 1


def test_the_first_failing_run_is_used_stdout_first_three_lines(tmp_path):
    doc = _doc("m")
    bundle = _Bundle(
        "t1",
        _result(
            StabilityVerdict.FLAKY,
            [
                StabilityRun(returncode=0, stdout_tail="--- FAIL: ignored"),
                StabilityRun(
                    returncode=1,
                    stdout_tail="noise\n--- FAIL: A\nFAIL one",
                    stderr_tail="panic: boom\nError: four",
                ),
                StabilityRun(returncode=1, stdout_tail="--- FAIL: later"),
            ],
        ),
    )

    _enrich_evaluator_verdicts(tmp_path, doc, [bundle])

    assert _excerpts(doc["verdicts"][0]) == [
        PREFIX + "`--- FAIL: A | FAIL one | panic: boom`"
    ]


def test_a_secret_cut_by_the_capture_clip_is_not_quoted(tmp_path):
    # _clip keeps both ends: the cut can leave a value without its key name,
    # which the scrubber cannot recognise (#1610 diff review).

    secret = "wJalrXUtnFEMIK7MDENGbPxRfiCYEXAMPLEKEY"
    after = " AssertionError boom\n"
    line = "AWS_SECRET_ACCESS_KEY=" + secret + after
    cut_at_start = "y" * 6000 + "\n" + line + "z" * (2000 - len(after) - 10)
    cut_at_end = "x" * 1990 + " Error: ghp_" + "a" * 36 + "\n" + "y" * 6000 + "\nFAIL\n"
    # The head ends on "KEY=": the scrubber would take the marker as the value.
    key_then_cut = "x" * 1977 + " AWS_SECRET_ACCESS_KEY=" + secret + after + "FAIL\n"
    key_then_cut += "z" * (2000 - len(after) - 15)
    cases = (cut_at_start, cut_at_end, key_then_cut, line + "x\n" * 3000)
    for output in cases:
        clipped = _clip(output, 4000)
        assert clipped != output
        doc = _doc("m")

        _enrich_evaluator_verdicts(
            tmp_path, doc, [_failing(clipped, verdict=StabilityVerdict.FLAKY)]
        )

        assert len(_excerpts(doc["verdicts"][0])) == 1
        dumped = json.dumps(doc)
        assert secret[-10:] not in dumped
        assert "ghp_" not in dumped


def test_a_key_ending_stdout_does_not_redact_the_stderr_failure(tmp_path):
    run = StabilityRun(
        returncode=1,
        stdout_tail="Error: API_TOKEN=",
        stderr_tail="AssertionError: expected 4, got 3",
    )
    doc = _doc("m")
    bundle = _Bundle("t1", _result(StabilityVerdict.FLAKY, [run]))
    _enrich_evaluator_verdicts(tmp_path, doc, [bundle])
    assert "AssertionError: expected 4, got 3" in _excerpts(doc["verdicts"][0])[0]

    # The same across a capture cut inside one stream.
    cut = "Error: API_TOKEN=\n" + "x" * 6000 + "\nAssertionError: expected 4, got 3\n"
    doc = _doc("m")
    run = StabilityRun(returncode=1, stdout_tail=_clip(cut, 4000))
    bundle = _Bundle("t1", _result(StabilityVerdict.FLAKY, [run]))
    _enrich_evaluator_verdicts(tmp_path, doc, [bundle])
    assert "AssertionError: expected 4, got 3" in _excerpts(doc["verdicts"][0])[0]
