"""The jUnit upload sweep skips a spec's worktree side paths (#1788)."""

from __future__ import annotations

from pathlib import Path

from agents.verify_artifacts import _junit_reports


def test_junit_reports_skip_worktree_side_paths(tmp_path: Path) -> None:
    wanted = [
        tmp_path / ".worktree" / ".tf-gotest" / "junit.xml",
        tmp_path / "findings" / "junit.xml",
    ]
    skipped = [
        tmp_path / ".worktree.next" / "pom.xml",
        tmp_path / ".worktree.stale" / "pom.xml",
    ]
    for report in wanted + skipped:
        report.parent.mkdir(parents=True)
        report.write_text("<x/>", encoding="utf-8")

    assert _junit_reports(tmp_path) == wanted
