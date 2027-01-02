"""Tests for the Triager report renderer — Task 8 (#9) commit 3.

Pure-compute renderer. The Triager's commit-5 wiring will pass the
dedup + rank output here to produce triage_report.{md,json}.

Covered:
  - TriageReport convenience properties (counts)
  - build_report tuples sequences (immutability)
  - JSON: deterministic key ordering, schema shape, empty buckets
  - Markdown: golden-file snapshot (4-test scenario covering
    accept/flag/reject + dedup collision)
  - Markdown content sanity: section presence, summary table,
    signal-line formatting, missing fields degrade gracefully
  - Empty-report rendering — clean placeholders, no crash
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from agents.triage_dedup import DedupCollision, TriageCandidate
from agents.triage_report import (
    TriageReport,
    build_report,
    render_json,
    render_markdown,
)

GOLDEN_DIR = Path(__file__).parent / "fixtures" / "triage_report"


# ── Helpers ────────────────────────────────────────────────────────────


def _cand(
    *,
    test_id: str,
    verdict: str = "accept",
    cov: float = 0.0,
    mut: str = "killed",
    stab: str = "stable",
    sem: str = "high",
    reasons: list | None = None,
    file_suffix: str | None = None,
) -> TriageCandidate:
    return TriageCandidate(
        test_id=test_id,
        test_file=f"tests/test_{file_suffix or test_id}.py",
        verdict={
            "test_id": test_id,
            "verdict": verdict,
            "reasons": reasons or [],
            "signals_summary": {
                "coverage_delta_pct": cov,
                "stability": stab,
                "mutation": mut,
            },
            "semantic_relevance": sem,
        },
        source="def test_x(): pass\n",
    )


# ── build_report ────────────────────────────────────────────────────────


def test_build_report_tuples_sequences() -> None:
    """build_report converts lists → tuples for immutability."""
    a = _cand(test_id="a")
    report = build_report(
        mode="initial",
        generated_at="2026-05-28T15:30:00+00:00",
        committed=[a],
        flagged=[],
        rejected=[],
        collisions=[],
        dedup_input_count=1,
    )
    assert isinstance(report.committed, tuple)
    assert isinstance(report.flagged, tuple)
    assert isinstance(report.rejected, tuple)
    assert isinstance(report.collisions, tuple)


def test_count_properties() -> None:
    a = _cand(test_id="a", verdict="accept")
    b = _cand(test_id="b", verdict="flag")
    c = _cand(test_id="c", verdict="reject")
    report = build_report(
        mode="initial",
        generated_at="2026-05-28T00:00:00+00:00",
        committed=[a],
        flagged=[b],
        rejected=[c],
        collisions=[],
        dedup_input_count=3,
    )
    assert report.committed_count == 1
    assert report.flagged_count == 1
    assert report.rejected_count == 1


# ── render_json ────────────────────────────────────────────────────────


def test_render_json_is_deterministic() -> None:
    """Same input → byte-identical output (sort_keys=True)."""
    a = _cand(test_id="a", cov=5.0, reasons=["r1"])
    report = build_report(
        mode="initial",
        generated_at="2026-05-28T00:00:00+00:00",
        committed=[a],
        flagged=[],
        rejected=[],
        collisions=[],
        dedup_input_count=1,
    )
    out1 = render_json(report)
    out2 = render_json(report)
    assert out1 == out2


def test_render_json_top_level_shape() -> None:
    a = _cand(test_id="a", cov=5.0)
    b = _cand(test_id="b", verdict="flag")
    c = _cand(test_id="c", verdict="reject")
    coll = DedupCollision(
        kind="byte_identical",
        representative=a,
        dropped=(_cand(test_id="a-dup"),),
    )
    report = build_report(
        mode="initial",
        generated_at="2026-05-28T00:00:00+00:00",
        committed=[a],
        flagged=[b],
        rejected=[c],
        collisions=[coll],
        dedup_input_count=4,
    )
    doc = json.loads(render_json(report))
    assert doc["triager_version"] == "task8-commit3"
    assert doc["mode"] == "initial"
    assert doc["generated_at"] == "2026-05-28T00:00:00+00:00"
    # Task 11: summary now includes skipped_count
    summary = doc["summary"]
    assert summary["dedup_input_count"] == 4
    assert summary["committed_count"] == 1
    assert summary["flagged_count"] == 1
    assert summary["rejected_count"] == 1
    assert summary["dedup_collision_count"] == 1
    assert "skipped_count" in summary
    assert len(doc["committed"]) == 1
    assert doc["committed"][0]["test_id"] == "a"
    assert doc["committed"][0]["test_file"] == "tests/test_a.py"
    assert doc["committed"][0]["verdict"]["verdict"] == "accept"
    assert len(doc["dedup_collisions"]) == 1
    assert doc["dedup_collisions"][0]["kind"] == "byte_identical"
    assert doc["dedup_collisions"][0]["representative"] == "a"
    assert doc["dedup_collisions"][0]["dropped"] == ["a-dup"]
    # Task 11: skipped bucket present (may be empty)
    assert "skipped" in doc


def test_render_json_empty_buckets() -> None:
    """Empty buckets render as empty arrays, not omitted keys."""
    report = build_report(
        mode="initial",
        generated_at="2026-05-28T00:00:00+00:00",
        committed=[],
        flagged=[],
        rejected=[],
        collisions=[],
        dedup_input_count=0,
    )
    doc = json.loads(render_json(report))
    assert doc["committed"] == []
    assert doc["flagged"] == []
    assert doc["rejected"] == []
    assert doc["regenerated"] == []
    assert doc["dedup_collisions"] == []
    assert doc["summary"]["dedup_input_count"] == 0
    assert doc["summary"]["regenerated_count"] == 0


def test_regenerated_tests_in_both_formats() -> None:
    entries = [
        {
            "original": {"test_id": "t1", "verdict": "reject"},
            "reason_kind": "spec_contradiction",
            "quoted_ac": "The user stays signed in",
            "replacement_id": "t1-regen1",
            "outcome": "replaced",
        },
        {
            "original": "t2",
            "reason_kind": "test_quality",
            "replacement_id": None,
            "outcome": "kept_reject",
            "reason": "No replacement generated",
        },
    ]
    report = build_report(
        mode="initial",
        generated_at="2026-05-28T00:00:00+00:00",
        committed=[_cand(test_id="t1-regen1")],
        flagged=[],
        rejected=[_cand(test_id="t2", verdict="reject")],
        collisions=[],
        dedup_input_count=1,
        regenerated=entries,
    )
    assert report.regenerated == tuple(entries)
    doc = json.loads(render_json(report))
    assert doc["regenerated"] == [
        dict(entries[0], original="t1", reason=None, replacement_quote=None),
        dict(entries[1], quoted_ac=None, replacement_quote=None),
    ]
    assert doc["summary"]["regenerated_count"] == 2
    assert doc["summary"]["rejected_count"] == 1
    assert [row["test_id"] for row in doc["rejected"]] == ["t2"]

    md = render_markdown(report)
    assert md.index("## Rejected") < md.index("## Regenerated tests")
    assert (
        "## Regenerated tests\n\n"
        "- `t1` (spec_contradiction) → `t1-regen1` (replaced)\n"
        "- `t2` (test_quality) → `none` (kept_reject) — No replacement generated\n"
        in md
    )


def test_discarded_section_and_json_quote() -> None:
    entry = {
        "original": {"test_id": "wrong-test"},
        "reason_kind": "spec_contradiction",
        "replacement_id": "wrong-test-regen1",
        "replacement_quote": "  Return  items\n in order  " + "x" * 205,
        "outcome": "discarded",
    }
    report = build_report(
        mode="initial",
        generated_at="2026-05-28T00:00:00+00:00",
        committed=[_cand(test_id="passing")],
        flagged=[],
        rejected=[],
        collisions=[],
        dedup_input_count=1,
        regenerated=[entry],
    )
    md = render_markdown(report)
    assert md.index("## Rejected") < md.index("## Discarded (test contradicts spec)")
    assert md.index("## Discarded (test contradicts spec)") < md.index(
        "## Regenerated tests"
    )
    assert '- `wrong-test` — contradicts: "Return items in order ' in md
    assert "x" * 201 not in md.split("## Discarded", 1)[1].split("##", 1)[0]
    assert (
        json.loads(render_json(report))["regenerated"][0]["replacement_quote"]
        == entry["replacement_quote"]
    )
    assert "## Discarded" not in render_markdown(
        build_report(
            mode="initial",
            generated_at="2026-05-28T00:00:00+00:00",
            committed=[],
            flagged=[],
            rejected=[],
            collisions=[],
            dedup_input_count=0,
        )
    )


def test_render_json_trailing_newline() -> None:
    """Output ends with a single \\n so it's git-friendly."""
    report = build_report(
        mode="initial",
        generated_at="2026-05-28T00:00:00+00:00",
        committed=[],
        flagged=[],
        rejected=[],
        collisions=[],
        dedup_input_count=0,
    )
    out = render_json(report)
    assert out.endswith("\n")
    assert not out.endswith("\n\n")


# ── render_markdown: golden-file snapshot ──────────────────────────────


def _build_golden_report() -> TriageReport:
    """Construct the exact 4-test scenario captured in the golden file."""
    accept = _cand(
        test_id="ac1-login-expiry",
        verdict="accept",
        cov=7.5,
        mut="killed",
        stab="stable",
        sem="high",
        reasons=["coverage +7.5%; mutation killed; semantic relevance high"],
    )
    flag = _cand(
        test_id="ac2-store-mut",
        verdict="flag",
        cov=1.2,
        mut="no_mutation",
        stab="stable",
        sem="medium",
        reasons=[
            "mutation probe found nothing to mutate",
            "shallow assertion",
        ],
    )
    reject = _cand(
        test_id="ac3-naive-true",
        verdict="reject",
        cov=0.0,
        mut="survived",
        stab="stable",
        sem="low",
        reasons=["mutation survived — assertion is tautological"],
    )
    duplicate_drop = _cand(
        test_id="ac1-login-expiry-dup",
        verdict="accept",
        cov=7.5,
        mut="killed",
        stab="stable",
        sem="high",
        reasons=["duplicate of ac1-login-expiry"],
    )
    collision = DedupCollision(
        kind="whitespace_normalised",
        representative=accept,
        dropped=(duplicate_drop,),
    )
    return build_report(
        mode="initial",
        generated_at="2026-05-28T15:30:00+00:00",
        committed=[accept],
        flagged=[flag],
        rejected=[reject],
        collisions=[collision],
        dedup_input_count=4,
    )


def test_markdown_matches_golden_file() -> None:
    """Snapshot test: change the renderer → regenerate the golden file."""
    actual = render_markdown(_build_golden_report())
    expected_path = GOLDEN_DIR / "expected.md"
    expected = expected_path.read_text().replace(
        "## Dedup Collisions\n",
        "## Regenerated tests\n\n_(none)_\n\n## Dedup Collisions\n",
    )
    if actual != expected:
        # Provide a diff hint via the assertion message
        import difflib

        diff = "".join(
            difflib.unified_diff(
                expected.splitlines(keepends=True),
                actual.splitlines(keepends=True),
                fromfile=str(expected_path),
                tofile="render_markdown(report)",
            )
        )
        pytest.fail(
            "render_markdown drifted from golden file. "
            "Regenerate the golden via:\n"
            '  python -c "from agents.triage_report import render_markdown; ..."\n'
            f"Diff:\n{diff}"
        )


# ── render_markdown: content sanity ────────────────────────────────────


def test_markdown_has_all_sections() -> None:
    report = _build_golden_report()
    md = render_markdown(report)
    for section in (
        "# Triage Report",
        "## Summary",
        "## Committed",
        "## Flagged",
        "## Skipped",
        "## Rejected",
        "## Regenerated tests",
        "## Dedup Collisions",
    ):
        assert section in md


def test_markdown_summary_table_has_counts() -> None:
    report = _build_golden_report()
    md = render_markdown(report)
    # Counts visible in the summary table
    assert "| Dedup input | 4 |" in md
    assert "| Committed (accept) | 1 |" in md
    assert "| Flagged | 1 |" in md
    assert "| Rejected | 1 |" in md
    assert "| Dedup collisions | 1 |" in md


def test_markdown_signal_line_formatting() -> None:
    a = _cand(test_id="x", cov=5.25, mut="killed", stab="stable", sem="high")
    report = build_report(
        mode="initial",
        generated_at="2026-05-28T00:00:00+00:00",
        committed=[a],
        flagged=[],
        rejected=[],
        collisions=[],
        dedup_input_count=1,
    )
    md = render_markdown(report)
    # coverage formatted with sign + 2 decimals + percent
    assert "coverage +5.25%" in md
    assert "stability=stable" in md
    assert "mutation=killed" in md
    assert "semantic=high" in md


def test_markdown_empty_section_placeholder() -> None:
    """Empty bucket renders the _(none)_ placeholder."""
    report = build_report(
        mode="initial",
        generated_at="2026-05-28T00:00:00+00:00",
        committed=[],
        flagged=[],
        rejected=[],
        collisions=[],
        dedup_input_count=0,
    )
    md = render_markdown(report)
    assert "## Regenerated tests\n\n_(none)_\n" in md
    assert md.count("_(none)_") == 6


def test_markdown_missing_signal_degrades_gracefully() -> None:
    """A verdict dict missing signals_summary doesn't crash."""
    bad = TriageCandidate(
        test_id="bad",
        test_file="tests/test_bad.py",
        verdict={"test_id": "bad", "verdict": "accept"},  # no signals_summary
        source="def t(): pass\n",
    )
    report = build_report(
        mode="initial",
        generated_at="2026-05-28T00:00:00+00:00",
        committed=[bad],
        flagged=[],
        rejected=[],
        collisions=[],
        dedup_input_count=1,
    )
    md = render_markdown(report)
    # Default coverage 0.0%, stability '?', mutation '?'
    assert "coverage +0.00%" in md
    assert "stability=?" in md
    assert "mutation=?" in md
    assert "semantic=?" in md


def test_markdown_mode_in_header() -> None:
    """The mode is surfaced in the report header line."""
    report = build_report(
        mode="rerun",
        generated_at="2026-05-28T00:00:00+00:00",
        committed=[],
        flagged=[],
        rejected=[],
        collisions=[],
        dedup_input_count=0,
    )
    md = render_markdown(report)
    assert "Mode: rerun" in md


def test_markdown_trailing_newline() -> None:
    report = build_report(
        mode="initial",
        generated_at="2026-05-28T00:00:00+00:00",
        committed=[],
        flagged=[],
        rejected=[],
        collisions=[],
        dedup_input_count=0,
    )
    md = render_markdown(report)
    assert md.endswith("\n")


# ── Task 16 follow-up: evidence-link rendering ─────────────────────────


def _make_evidence(
    spec_dir: Path,
    test_id: str,
    *,
    screenshots: int = 0,
    video: bool = False,
    trace: bool = False,
    har: bool = False,
) -> Path:
    """Create a synthetic evidence dir for *test_id* under *spec_dir*."""
    evidence_dir = spec_dir / "findings" / "evidence" / test_id
    if screenshots:
        (evidence_dir / "screenshots").mkdir(parents=True, exist_ok=True)
        for i in range(screenshots):
            (evidence_dir / "screenshots" / f"{i:04d}.png").write_bytes(b"\x89PNG")
    else:
        evidence_dir.mkdir(parents=True, exist_ok=True)
    if video:
        (evidence_dir / "video.webm").write_bytes(b"WEBM")
    if trace:
        (evidence_dir / "trace.zip").write_bytes(b"PK\x03\x04")
    if har:
        (evidence_dir / "network.har").write_text('{"log":{"entries":[]}}')
    return evidence_dir


def test_build_report_without_spec_dir_has_empty_evidence_dict(tmp_path: Path) -> None:
    """v0.1 callers don't pass spec_dir — evidence_urls_by_test_id stays empty."""
    report = build_report(
        mode="initial",
        generated_at="2026-05-28T00:00:00+00:00",
        committed=[_cand(test_id="t1")],
        flagged=[],
        rejected=[],
        collisions=[],
        dedup_input_count=1,
    )
    assert report.evidence_urls_by_test_id == {}
    md = render_markdown(report)
    assert "evidence:" not in md


def test_build_report_with_spec_dir_walks_evidence_for_committed(
    tmp_path: Path,
) -> None:
    """When spec_dir is passed and findings/evidence/<test_id>/ exists,
    its URLs are wired into the report."""
    spec_dir = tmp_path / "spec-abc"
    _make_evidence(spec_dir, "t1", screenshots=3, video=True, trace=True, har=True)
    report = build_report(
        mode="initial",
        generated_at="2026-05-28T00:00:00+00:00",
        committed=[_cand(test_id="t1")],
        flagged=[],
        rejected=[],
        collisions=[],
        dedup_input_count=1,
        spec_dir=spec_dir,
    )
    urls = report.evidence_urls_by_test_id["t1"]
    assert isinstance(urls.get("screenshots"), list)
    assert len(urls["screenshots"]) == 3
    assert urls["video"].endswith("/video.webm")
    assert urls["trace"].endswith("/trace.zip")
    assert urls["network"].endswith("/network.har")
    # URL contains both the spec_id and test_id
    assert "/api/tfactory/tasks/spec-abc/evidence/t1/" in urls["video"]


def test_render_markdown_includes_evidence_bullets(tmp_path: Path) -> None:
    """Accepted candidate with evidence renders evidence bullets in the
    Markdown report so PR reviewers can click through."""
    spec_dir = tmp_path / "spec-xyz"
    _make_evidence(spec_dir, "login-flow", screenshots=2, video=True, har=True)
    report = build_report(
        mode="initial",
        generated_at="2026-05-28T00:00:00+00:00",
        committed=[_cand(test_id="login-flow")],
        flagged=[],
        rejected=[],
        collisions=[],
        dedup_input_count=1,
        spec_dir=spec_dir,
    )
    md = render_markdown(report)
    assert "📸 2 screenshots" in md
    assert "🎥 [video]" in md
    assert "🌐 [network.har]" in md
    # No trace.zip on disk → not rendered
    assert "🔍 [trace.zip]" not in md


def test_render_markdown_omits_evidence_when_dir_absent(tmp_path: Path) -> None:
    """Candidate without an evidence dir gets no evidence bullets — even
    when spec_dir is passed."""
    spec_dir = tmp_path / "spec-xyz"
    spec_dir.mkdir()  # no findings/evidence/ subdir
    report = build_report(
        mode="initial",
        generated_at="2026-05-28T00:00:00+00:00",
        committed=[_cand(test_id="solo")],
        flagged=[],
        rejected=[],
        collisions=[],
        dedup_input_count=1,
        spec_dir=spec_dir,
    )
    md = render_markdown(report)
    assert "evidence:" not in md
    assert report.evidence_urls_by_test_id == {}


def test_evidence_rendered_for_flagged_not_rejected(tmp_path: Path) -> None:
    """Evidence rendering covers accepted + flagged candidates only — rejected
    tests don't ship to the PR and don't need evidence-link surfacing.
    Rejection means the test failed quality gates; the report shows it for
    the audit trail but its evidence (if any) isn't actionable for reviewers."""
    spec_dir = tmp_path / "spec-rej"
    _make_evidence(spec_dir, "flag1", video=True)
    _make_evidence(spec_dir, "rej1", video=True)
    report = build_report(
        mode="initial",
        generated_at="2026-05-28T00:00:00+00:00",
        committed=[],
        flagged=[_cand(test_id="flag1", verdict="flag")],
        rejected=[_cand(test_id="rej1", verdict="reject")],
        collisions=[],
        dedup_input_count=2,
        spec_dir=spec_dir,
    )
    md = render_markdown(report)
    # flagged candidate gets evidence
    flag_section = md.split("## Flagged")[1].split("##")[0]
    assert "🎥 [video]" in flag_section
    # rejected candidate doesn't (the dict is only built for committed + flagged)
    rej_section = md.split("## Rejected")[1].split("##")[0]
    assert "🎥 [video]" not in rej_section


def test_evidence_dict_deterministic_ordering(tmp_path: Path) -> None:
    """Same input → byte-identical evidence section. Screenshots ordered
    by filename; video/trace/network in fixed insertion order."""
    spec_dir = tmp_path / "spec-det"
    _make_evidence(spec_dir, "t1", screenshots=3, video=True, trace=True, har=True)
    report_a = build_report(
        mode="initial",
        generated_at="2026-05-28T00:00:00+00:00",
        committed=[_cand(test_id="t1")],
        flagged=[],
        rejected=[],
        collisions=[],
        dedup_input_count=1,
        spec_dir=spec_dir,
    )
    report_b = build_report(
        mode="initial",
        generated_at="2026-05-28T00:00:00+00:00",
        committed=[_cand(test_id="t1")],
        flagged=[],
        rejected=[],
        collisions=[],
        dedup_input_count=1,
        spec_dir=spec_dir,
    )
    assert render_markdown(report_a) == render_markdown(report_b)


def test_evidence_walks_only_candidates_in_report(tmp_path: Path) -> None:
    """An evidence dir for a test_id not in committed/flagged is ignored —
    we never surface URLs for tests the Triager didn't see."""
    spec_dir = tmp_path / "spec-ghost"
    _make_evidence(spec_dir, "ghost", video=True)
    report = build_report(
        mode="initial",
        generated_at="2026-05-28T00:00:00+00:00",
        committed=[_cand(test_id="real")],
        flagged=[],
        rejected=[],
        collisions=[],
        dedup_input_count=1,
        spec_dir=spec_dir,
    )
    assert "ghost" not in report.evidence_urls_by_test_id
    assert "real" not in report.evidence_urls_by_test_id  # no evidence dir
    md = render_markdown(report)
    assert "ghost" not in md


# ── red proof + test changes (#1647) ───────────────────────────────────


def _rp_report(label="passes_on_nothing", *, test_changes=(), reason=None):
    c = _cand(test_id="t1")
    rp = {"label": label, "base": "passed", "candidate": "passed"}
    if reason:
        rp["reason"] = reason
    c.verdict["red_proof"] = rp
    return build_report(
        mode="initial",
        generated_at="2026-05-28T00:00:00+00:00",
        committed=[c],
        flagged=[],
        rejected=[],
        collisions=[],
        dedup_input_count=1,
        test_changes=test_changes,
    )


def test_signals_line_carries_red_proof_label():
    md = render_markdown(_rp_report())
    assert (
        "red_proof=passes_on_nothing (base passed, candidate passed) PROVES NOTHING"
        in md
    )
    md = render_markdown(_rp_report("could_not_compare", reason="skipped"))
    assert "red_proof=could_not_compare" in md and ": skipped" in md
    assert "PROVES NOTHING" not in md


def test_test_changes_section_only_when_present_and_sanitised():
    assert "Tests changed by the correction" not in render_markdown(_rp_report())
    assert "test_changes" not in json.loads(render_json(_rp_report()))
    changes = [{"file": "tests/a.py", "why": "x`y\nz" + "w" * 300}]
    report = _rp_report(test_changes=changes)
    md = render_markdown(report)
    section = md.split("## Tests changed by the correction")[1].split("##")[0]
    assert "`tests/a.py` — x y z" in section and "`" not in section.replace(
        "`tests/a.py`", ""
    )
    assert max(len(line) for line in section.splitlines()) < 260
    assert json.loads(render_json(report))["test_changes"] == changes


# ── The app's own environment (Factory#4091) ────────────────────────────


def _with_record(tmp_path: Path, image: str, *, committed: bool = True) -> Path:
    context = tmp_path / "context"
    context.mkdir()
    provisioning = {"method": "nix", "committed": committed}
    (context / "task_contract.json").write_text(
        json.dumps(
            {"contract_version": "2", "environment": {"provisioning": provisioning}}
        )
    )
    record = {
        "commit": "a" * 40,
        "language": "python",
        "folder": "api",
        "files": {
            "flake.nix": "1" * 64,
            "flake.lock": "2" * 64,
            "api/uv.lock": "3" * 64,
        },
        "not_locked": ["web/package.json"],
        "image": image,
    }
    (context / "committed_env.json").write_text(json.dumps(record))
    return tmp_path


def _written(spec_dir: Path, *, empty: bool) -> tuple[dict, str]:
    from types import SimpleNamespace

    from agents import triager

    if empty:
        triager._write_empty_report(spec_dir, "initial")
    else:
        found = SimpleNamespace(collisions=[])
        triager._render_and_write_report(
            spec_dir, "initial", [_cand(test_id="a")], [], [], [], found, [1], None
        )
    findings = spec_dir / "findings"
    return (
        json.loads((findings / "triage_report.json").read_text()),
        (findings / "triage_report.md").read_text(),
    )


@pytest.mark.parametrize("empty", [False, True])
def test_the_report_names_the_commit_the_locks_and_the_image(tmp_path, empty) -> None:
    digest = "sha256:" + "d" * 64
    spec = _with_record(tmp_path, f"ghcr.io/x/runner:1.2@{digest}")
    doc, text = _written(spec, empty=empty)
    assert doc["environment"] == {
        "commit": "a" * 40,
        "files": {
            "flake.nix": "1" * 64,
            "flake.lock": "2" * 64,
            "api/uv.lock": "3" * 64,
        },
        "image": f"ghcr.io/x/runner:1.2@{digest}",
        "image_digest": digest,
        "not_locked": ["web/package.json"],
    }
    assert "## Environment" in text
    for said in ("a" * 40, "3" * 64, "api/uv.lock", digest, "web/package.json"):
        assert said in text


@pytest.mark.parametrize("image", ["ghcr.io/x/runner:1.2", ""])
def test_an_image_without_a_digest_says_so(tmp_path, image) -> None:
    doc, text = _written(_with_record(tmp_path, image), empty=True)
    assert doc["environment"]["image_digest"] == "no digest"
    assert "no digest" in text


@pytest.mark.parametrize("empty", [False, True])
def test_without_the_switch_the_report_has_no_environment(tmp_path, empty) -> None:
    """Not even when a record of an earlier contract is still there."""
    doc, text = _written(_with_record(tmp_path, "x", committed=False), empty=empty)
    assert "environment" not in doc
    assert "## Environment" not in text


# ── A required deploy without a result (#2094) ──────────────────────────


def _deploy_spec(tmp_path: Path, risk: str, result: dict | None) -> Path:
    for folder in ("context", "findings"):
        (tmp_path / folder).mkdir()
    (tmp_path / "context" / "task_contract.json").write_text(
        json.dumps({"contract_version": "2", "deployment": {"risk_class": risk}})
    )
    if result is not None:
        (tmp_path / "findings" / "deploy_verification.json").write_text(
            json.dumps(result)
        )
    return tmp_path


@pytest.mark.parametrize("empty", [False, True])
def test_the_report_says_why_a_required_deploy_has_no_result(tmp_path, empty) -> None:
    spec = _deploy_spec(tmp_path, "high", {"reason": "the lane broke"})
    doc, text = _written(spec, empty=empty)
    assert doc["deploy_not_proven"].endswith("the lane broke")
    assert "## Deploy not proven" in text
    assert "the lane broke" in text


def test_a_required_deploy_without_any_file_is_reported_too(tmp_path) -> None:
    doc, _text = _written(_deploy_spec(tmp_path, "medium", None), empty=True)
    assert "risk_class=medium" in doc["deploy_not_proven"]


@pytest.mark.parametrize(
    ("risk", "result"),
    [
        ("low", None),
        ("high", {"achieved_level": "VAL-2", "levels": [{"level": "VAL-2"}]}),
    ],
)
def test_the_report_has_no_deploy_section_otherwise(tmp_path, risk, result) -> None:
    doc, text = _written(_deploy_spec(tmp_path, risk, result), empty=True)
    assert "deploy_not_proven" not in doc
    assert "## Deploy" not in text
