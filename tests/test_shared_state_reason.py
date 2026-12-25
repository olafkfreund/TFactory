"""TFactory#1632: name shared state when a test passes once and then fails."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from agents import evaluator, regeneration
from agents.confidence import reason_lines
from agents.evaluator import _enrich_evaluator_verdicts
from agents.stability_runner import (
    StabilityRun,
    StabilityVerdict,
    classify_stability_runs,
)
from framework_registry.loader import load_registry

PREFIX = "passed run 1 and failed a later run"


FAILED = "1 failed in 0.10s"


def _reasons(
    tmp_path: Path, lane: str, codes: list[int], output: str = FAILED
) -> list[str]:
    plan = {"phases": [{"subtasks": [{"id": "t1", "lane": lane}]}]}
    (tmp_path / "test_plan.json").write_text(json.dumps(plan))
    stability = classify_stability_runs(
        [StabilityRun(returncode=c, stdout_tail=output if c else "") for c in codes],
        seed=1,
        rerun_count=len(codes),
    )
    bundle = SimpleNamespace(
        test_id="t1", test_file=Path("tests/t1_test.py"), stability=stability
    )
    doc = {"verdicts": [{"test_id": "t1", "verdict": "reject", "reasons": ["m"]}]}
    _enrich_evaluator_verdicts(tmp_path, doc, [bundle])
    assert doc["verdicts"][0]["verdict"] == "reject"
    system = [x for x in reason_lines(doc["verdicts"][0]) if x[1] == "system"]
    assert len(system) == len([r for r in doc["verdicts"][0]["reasons"] if r != "m"])
    return [r for r in doc["verdicts"][0]["reasons"] if r.startswith(PREFIX)]


@pytest.mark.parametrize("codes", [[0, 1, 1], [0, 0, 1]])
def test_api_pass_then_fail_names_shared_state(
    tmp_path: Path, codes: list[int]
) -> None:
    (reason,) = _reasons(tmp_path, "api", codes)
    assert "shared state" in reason
    assert "product fault" in reason


@pytest.mark.parametrize(
    "error",
    [
        "httpx.ConnectError: [Errno 111] Connection refused",
        "requests.exceptions.ReadTimeout: Read timed out.",
        "requests.exceptions.ConnectionError: ('Connection aborted.', RemoteDisconnected())",
        "httpx.RemoteProtocolError: Server disconnected",
    ],
)
def test_lost_connection_is_not_blamed_on_shared_state(
    tmp_path: Path, error: str
) -> None:
    assert _reasons(tmp_path, "api", [0, 1, 1], f"E   {error}\n{FAILED}") == []


def test_a_setup_error_counts_as_a_failed_run(tmp_path: Path) -> None:
    assert _reasons(tmp_path, "api", [0, 1, 1], "=== 1 error in 0.2s ===") != []


def test_a_runner_error_is_not_blamed_on_shared_state() -> None:
    runs = tuple(StabilityRun(returncode=c, stdout_tail=FAILED) for c in (0, 1))
    stopped = SimpleNamespace(verdict=StabilityVerdict.ERROR, runs=runs)
    assert evaluator._passed_then_failed(stopped) is False


def test_cut_off_run_is_not_blamed_on_shared_state(tmp_path: Path) -> None:
    assert _reasons(tmp_path, "api", [0, 1, 1], "collected 1 item") == []


def test_reason_reaches_the_regeneration_brief(tmp_path: Path) -> None:
    (reason,) = _reasons(tmp_path, "api", [0, 1, 1])
    source = tmp_path / "tests/t1_test.py"
    source.parent.mkdir()
    source.write_text("assert True")
    subtask = {"files_to_create": ["tests/t1_test.py"], "rationale": "AC"}
    candidate = regeneration.Candidate("t1", regeneration.REASON_TEST_QUALITY)
    row = {"test_id": "t1", "verdict": "reject", "reasons": [reason]}
    _, brief = evaluator._prepare_replacement(tmp_path, subtask, candidate, row)
    assert PREFIX in brief


@pytest.mark.parametrize(
    ("lane", "codes"),
    [
        ("unit", [0, 1, 1]),  # no running service to share
        ("api", [1, 0, 0]),  # failed first: not left-over state
        ("api", [1, 1, 1]),
        ("api", [0, 0, 0]),
        ("api", [0, 1, 0]),  # recovered: left-over data does not go away
        ("api", [0, 137, 137]),  # killed run, not a failed assertion
    ],
)
def test_other_patterns_get_no_shared_state_reason(
    tmp_path: Path, lane: str, codes: list[int]
) -> None:
    assert _reasons(tmp_path, lane, codes) == []


def test_every_api_lane_framework_prompt_covers_shared_state() -> None:
    root = Path(__file__).resolve().parents[1] / "frameworks"
    api = {n: d for n, d in load_registry(root).items() if "api" in d.lanes}
    assert api
    missing = [n for n, d in api.items() if "Shared state" not in d.context_block]
    assert missing == []
