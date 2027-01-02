"""An evaluation uses only the findings it made itself (#2095)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

OLD = (
    "criterion_conflict.json",
    "dependency_review.json",
    "val3_outcome.json",
    "verification.json",
    "browser_evidence.json",
    "browser_not_run.txt",
    "deploy_verification.json",
    "ci_lane.json",
    "lane_runs.json",
    "mutants/t1.py",
    "runs/t1/coverage.xml",
    "_run_artifacts/test_a/junit.xml",
)
KEPT = (
    "test_change_guard.json",
    "baseline_coverage.xml",
    "previous_run/verdicts.json",
    "evidence/t1/trace.zip",
    "screenshots/a.png",
)


def write_findings(spec_dir: Path, names: tuple[str, ...], text: str = "{}") -> None:
    for name in names:
        path = spec_dir / "findings" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def left(spec_dir: Path, names: tuple[str, ...]) -> list[str]:
    return [n for n in names if (spec_dir / "findings" / n).exists()]


@pytest.mark.parametrize("stop", ["identity", "services"])
async def test_the_evaluator_starts_clean_however_it_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    from agents import services_gate, source_identity
    from agents.evaluator import run_evaluator

    write_findings(tmp_path, OLD + KEPT)
    monkeypatch.setattr(source_identity, "halt", lambda *_: stop == "identity")
    monkeypatch.setattr(services_gate, "halt_if_services_declared", lambda *_: True)

    assert await run_evaluator(tmp_path, tmp_path) is (stop == "services")

    assert left(tmp_path, OLD) == []
    assert left(tmp_path, KEPT) == list(KEPT)


def test_nothing_is_removed_through_linked_findings(tmp_path: Path) -> None:
    from agents.evaluation_files import clear, drop_missing

    task, other = tmp_path / "task", tmp_path / "other"
    task.mkdir()
    write_findings(other, OLD)
    (task / "findings").symlink_to(other / "findings")

    with pytest.raises(OSError, match="link"):
        clear(task)
    with pytest.raises(OSError, match="link"):
        drop_missing(tmp_path / "empty", task)

    assert left(other, OLD) == list(OLD)


def test_a_linked_folder_is_removed_but_not_what_it_points_to(tmp_path: Path) -> None:
    from agents.evaluation_files import clear

    other = tmp_path / "other"
    write_findings(other, ("mine.txt",))
    (tmp_path / "findings").mkdir()
    (tmp_path / "findings" / "runs").symlink_to(other / "findings")

    clear(tmp_path)

    assert not (tmp_path / "findings" / "runs").is_symlink()
    assert left(other, ("mine.txt",)) == ["mine.txt"]


def test_a_solved_conflict_no_longer_sends_the_run_to_a_person(tmp_path: Path) -> None:
    from agents.evaluation_files import clear
    from agents.triager import gated_outcome, read_gates

    conflict = json.dumps({"status": "fail", "gating": True, "reason": "a and b"})
    write_findings(tmp_path, ("criterion_conflict.json",), conflict)
    assert gated_outcome(read_gates(tmp_path), "success", None)[0] == "human_review"

    clear(tmp_path)

    assert gated_outcome(read_gates(tmp_path), "success", None) == ("success", None)
