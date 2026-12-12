"""Tests for the bounded closed-loop decision (P6 / #187)."""

from __future__ import annotations

import json

from agents.handback.loop import (
    decide_loop,
    failure_signature,
    max_cycles,
    read_loop_state,
    read_round1_ledger,
    record_cycle,
)

# ── failure_signature ────────────────────────────────────────────────────


def test_failure_signature_is_reject_ids_only() -> None:
    verdicts = {
        "verdicts": [
            {"test_id": "a", "verdict": "accept"},
            {"test_id": "b", "verdict": "reject"},
            {"test_id": "c", "verdict": "flag"},
            {"test_id": "d", "verdict": "reject"},
        ]
    }
    assert failure_signature(verdicts) == {"b", "d"}


# ── decide_loop ──────────────────────────────────────────────────────────


def test_passed_when_no_failures() -> None:
    d = decide_loop(cycle=1, current_failures=set(), previous_failures={"x"}, cap=2)
    assert d.action == "passed"


def test_retest_when_failing_under_cap_and_progressing() -> None:
    d = decide_loop(cycle=0, current_failures={"a"}, previous_failures=None, cap=2)
    assert d.action == "retest"
    assert "1 failing" in d.reason


def test_stuck_at_cap() -> None:
    d = decide_loop(cycle=2, current_failures={"a"}, previous_failures={"b"}, cap=2)
    assert d.action == "stuck"
    assert "cap" in d.reason


def test_stuck_on_no_progress_same_failures() -> None:
    d = decide_loop(
        cycle=1, current_failures={"a", "b"}, previous_failures={"a", "b"}, cap=3
    )
    assert d.action == "stuck"
    assert "no progress" in d.reason


def test_progress_with_different_failures_is_retest() -> None:
    # fixed 'a' but uncovered 'c' — different set → still making progress.
    d = decide_loop(
        cycle=1, current_failures={"b", "c"}, previous_failures={"a", "b"}, cap=3
    )
    assert d.action == "retest"


def test_cap_takes_precedence_over_no_progress() -> None:
    d = decide_loop(cycle=2, current_failures={"a"}, previous_failures={"a"}, cap=2)
    assert d.action == "stuck"


# ── max_cycles env ───────────────────────────────────────────────────────


def test_max_cycles_default_and_override(monkeypatch) -> None:
    monkeypatch.delenv("TFACTORY_HANDBACK_MAX_CYCLES", raising=False)
    assert max_cycles() == 2
    monkeypatch.setenv("TFACTORY_HANDBACK_MAX_CYCLES", "5")
    assert max_cycles() == 5
    monkeypatch.setenv("TFACTORY_HANDBACK_MAX_CYCLES", "garbage")
    assert max_cycles() == 2  # falls back
    monkeypatch.setenv("TFACTORY_HANDBACK_MAX_CYCLES", "0")
    assert max_cycles() == 2  # non-positive ignored


# ── state persistence ────────────────────────────────────────────────────


def _seed_source(tmp_path, **extra):
    ctx = tmp_path / "context"
    ctx.mkdir(parents=True)
    (ctx / "source.json").write_text(
        json.dumps({"project_id": "demo", "correction_cycle": 0, **extra})
    )


def test_read_loop_state_seed(tmp_path) -> None:
    _seed_source(tmp_path)
    cycle, sig = read_loop_state(tmp_path)
    assert cycle == 0 and sig is None


def test_record_then_read_round_trip(tmp_path) -> None:
    _seed_source(tmp_path)
    record_cycle(tmp_path, cycle=1, failure_signature={"b", "a"})
    cycle, sig = read_loop_state(tmp_path)
    assert cycle == 1
    assert sig == {"a", "b"}
    # Existing keys preserved + signature stored sorted.
    data = json.loads((tmp_path / "context" / "source.json").read_text())
    assert data["project_id"] == "demo"
    assert data["last_failure_signature"] == ["a", "b"]


def test_read_loop_state_missing_source_is_safe(tmp_path) -> None:
    assert read_loop_state(tmp_path) == (0, None)


# ── #1648: round-1 ledger + blocker-only fingerprint ─────────────────────

ROUND1 = {
    "verdicts": [
        {"test_id": "t_bad", "verdict": "reject", "test_file": "tests/b.py"},
        {"test_id": "t_also", "verdict": "reject", "test_file": "tests/a.py"},
        {"test_id": "t_ok", "verdict": "accept", "file": "tests/ok.py"},
        {"test_id": "t_flag", "verdict": "flag"},
    ]
}
OTHER = {"verdicts": [{"test_id": "t_new", "verdict": "reject"}]}
ROUND1_LEDGER = {
    "failing": ["t_also", "t_bad"],
    "accepted": ["t_ok"],
    "failing_files": ["tests/a.py", "tests/b.py"],
    "accepted_files": ["tests/ok.py"],
}


def _source(tmp_path) -> dict:
    return json.loads((tmp_path / "context" / "source.json").read_text())


def test_record_cycle_writes_ledger_once(tmp_path) -> None:
    _seed_source(tmp_path)
    record_cycle(tmp_path, cycle=1, failure_signature={"t_bad"}, verdicts=ROUND1)
    assert _source(tmp_path)["round1_ledger"] == ROUND1_LEDGER
    assert read_round1_ledger(tmp_path) == ROUND1_LEDGER
    # Never overwritten: not by a second cycle-1 write, not by round 2.
    record_cycle(tmp_path, cycle=1, failure_signature={"t_new"}, verdicts=OTHER)
    record_cycle(tmp_path, cycle=2, failure_signature={"t_new"}, verdicts=OTHER)
    assert _source(tmp_path)["round1_ledger"] == ROUND1_LEDGER


def test_record_cycle_writes_no_ledger_after_round1_or_without_verdicts(
    tmp_path,
) -> None:
    _seed_source(tmp_path)  # legacy: no ledger
    record_cycle(tmp_path, cycle=2, failure_signature={"t_bad"}, verdicts=ROUND1)
    record_cycle(tmp_path, cycle=1, failure_signature={"t_bad"})
    assert "round1_ledger" not in _source(tmp_path)


def test_read_round1_ledger_absent_or_malformed_is_none(tmp_path) -> None:
    assert read_round1_ledger(tmp_path) is None  # missing file
    _seed_source(tmp_path)
    assert read_round1_ledger(tmp_path) is None  # missing key
    _seed_source(tmp_path / "bad", round1_ledger=["t_bad"])
    assert read_round1_ledger(tmp_path / "bad") is None  # not a dict


def test_failure_signature_with_ledger_counts_blockers_only() -> None:
    verdicts = {
        "verdicts": [
            {"test_id": "t_bad", "verdict": "reject"},  # category a
            {"test_id": "t_new", "verdict": "reject"},  # note
        ]
    }
    assert failure_signature(verdicts, ROUND1_LEDGER) == {"t_bad"}
    assert failure_signature(verdicts) == {"t_bad", "t_new"}  # unchanged
    assert failure_signature(OTHER, ROUND1_LEDGER) == set()
    d = decide_loop(cycle=1, current_failures=set(), previous_failures={"x"}, cap=2)
    assert d.action == "passed" and d.reason == "no blocking failures remain"


def test_record_cycle_mixed_numeric_and_string_ids(tmp_path) -> None:
    _seed_source(tmp_path)
    verdicts = {
        "verdicts": [
            {"test_id": 123, "verdict": "reject"},
            {"test_id": "t_bad", "verdict": "reject"},
        ]
    }
    record_cycle(tmp_path, cycle=1, failure_signature={123, "t_bad"}, verdicts=verdicts)
    data = _source(tmp_path)
    assert data["last_failure_signature"] == [123, "t_bad"]
    assert data["round1_ledger"]["failing"] == ["123", "t_bad"]


def test_record_cycle_clears_handback_and_guard_base_sha(tmp_path) -> None:
    """F2 (#1647 r4): advancing a cycle clears both handback_sha and guard_base_sha."""
    sha_a = "a" * 40
    sha_b = "b" * 40
    _seed_source(
        tmp_path,
        source_sha=sha_b,
        handback_sha=sha_a,
        guard_base_sha=sha_a,
    )
    record_cycle(tmp_path, cycle=1, failure_signature={"t_bad"})
    data = _source(tmp_path)
    assert data["source_sha"] == sha_b
    assert "handback_sha" not in data
    assert "guard_base_sha" not in data
