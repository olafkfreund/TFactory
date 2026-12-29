"""Tests for the RFC-0006 VAL block mapper (#74)."""

from __future__ import annotations

from agents.confidence import enrich_verdicts
from agents.val_block import build_verification_block


def _v(lane: str, verdict: str, n: int = 1) -> list[dict]:
    return [
        {"test_id": f"{lane}-{i}", "lane": lane, "verdict": verdict} for i in range(n)
    ]


def test_unit_and_api_pass_reaches_val2_with_val3_gap() -> None:
    block = build_verification_block(_v("unit", "accept", 3) + _v("api", "accept", 2))
    assert block["achieved_level"] == "VAL-2"
    # VAL-3 is honestly surfaced as a gap, never silently "done"
    assert "VAL-3 not_run" in block["claim"]
    assert not block["_gate"]["downgraded"]


def test_unit_only_reaches_val1_with_val2_gap() -> None:
    block = build_verification_block(_v("unit", "accept", 2))
    assert block["achieved_level"] == "VAL-1"
    assert "VAL-2 not_run" in block["claim"]


def test_a_unit_failure_caps_the_ceiling_to_val0() -> None:
    # a rejected unit test (VAL-1 failed) caps achieved below it even if api passed
    block = build_verification_block(_v("unit", "reject", 1) + _v("api", "accept", 2))
    assert block["achieved_level"] == "VAL-0"
    val1 = next(lv for lv in block["levels"] if lv["level"] == "VAL-1")
    assert val1["status"] == "failed"


def test_api_not_run_ac_keeps_val2_not_run_not_failed() -> None:
    # #703 follow-up: the app-under-test never booted, so its endpoint AC is
    # not_run (infra), not a reject. VAL-2 must stay not_run (gate downgrades to
    # VAL-1) WITHOUT recording a false AC failure that would cap the ceiling.
    block = build_verification_block(_v("unit", "accept", 2) + _v("api", "not_run", 1))
    assert block["achieved_level"] == "VAL-1"
    val2 = next(lv for lv in block["levels"] if lv["level"] == "VAL-2")
    assert val2["status"] == "not_run"
    assert "did not execute against a running" in val2["reason"]
    assert "VAL-2 not_run" in block["claim"]
    # not_run is a gap, not a failure — nothing was falsely rejected.
    assert not any("failed" in lv.get("status", "") for lv in block["levels"][:3])


def test_api_not_run_ignored_when_other_api_acs_pass() -> None:
    # A not_run AC alongside real passes doesn't drag VAL-2 down: it's excluded,
    # the remaining passes stand.
    block = build_verification_block(
        _v("unit", "accept", 1) + _v("api", "accept", 1) + _v("api", "not_run", 1)
    )
    assert block["achieved_level"] == "VAL-2"


def test_environment_failure_keeps_val2_not_run_through_enrich_verdicts() -> None:
    """#1344: an api-lane test that never contacted the subject (missing
    TFACTORY_TARGET_URL, classified "environment") must not cap the ceiling
    as a false AC failure. Goes through the real path — enrich_verdicts
    applies apply_environment_override and turns the api verdict into
    not_run — rather than hand-building a not_run verdict, which would test
    the gate but not the wiring that is supposed to produce it."""
    doc = {
        "verdicts": [
            {"test_id": "unit-0", "lane": "unit", "verdict": "accept"},
            {"test_id": "api-0", "lane": "api", "verdict": "reject"},
        ]
    }
    enrich_verdicts(
        doc, failure_kind_by_test_id={"api-0": {"failure_kind": "environment"}}
    )
    assert doc["verdicts"][1]["verdict"] == "not_run"  # the override fired

    block = build_verification_block(doc["verdicts"])
    val2 = next(lv for lv in block["levels"] if lv["level"] == "VAL-2")
    assert val2["status"] == "not_run"  # not "failed" — never a false AC rejection
    assert block["achieved_level"] == "VAL-1"  # capped, not falsely raised to VAL-2
    assert "VAL-2 not_run" in block["claim"]


def test_a_failed_level_carries_a_reason_and_gate_flags_no_missing_reason() -> None:
    # A ran-but-failed level must carry an explanation, else the gate stamps
    # missing_reason:<level> as its own violation (regression guard).
    block = build_verification_block(_v("unit", "reject", 1) + _v("unit", "flag", 3))
    val1 = next(lv for lv in block["levels"] if lv["level"] == "VAL-1")
    assert val1["status"] == "failed"
    assert val1.get("reason"), "failed VAL-1 must carry a reason"
    assert "1/4" in val1["reason"]
    assert not any(v.startswith("missing_reason") for v in block["_gate"]["violations"])


def test_no_verdicts_is_not_verified() -> None:
    block = build_verification_block([])
    assert block["achieved_level"] == "VAL-0"
    assert "NOT VERIFIED" in block["claim"]


def test_browser_lane_counts_as_val2() -> None:
    block = build_verification_block(_v("unit", "accept") + _v("browser", "accept"))
    assert block["achieved_level"] == "VAL-2"


def test_flag_verdict_counts_as_pass() -> None:
    block = build_verification_block(_v("unit", "flag", 2))
    assert block["achieved_level"] == "VAL-1"


def test_val3_always_carries_a_reason_and_never_overclaims() -> None:
    block = build_verification_block(_v("unit", "accept") + _v("api", "accept"))
    val3 = next(lv for lv in block["levels"] if lv["level"] == "VAL-3")
    assert val3["status"] == "not_run" and "#75" in val3["reason"]
    # the gate never lets achieved_level reach VAL-3 without a passed VAL-3
    assert block["achieved_level"] != "VAL-3"


def test_a_verdict_with_no_lane_is_unattributed_not_unit():
    """#1018: a missing lane must not be graded as unit.

    The old `or "unit"` default is what let every api/browser/integration
    verdict be counted as unit while VAL-2 saw none. The evaluator now stamps
    the lane from the plan, so a verdict without one matched no planned
    subtask — the input we know least about, and the last thing that should be
    silently attributed to a lane.
    """
    from agents.val_block import build_verification_block

    block = build_verification_block(
        [{"test_id": "orphan", "verdict": "accept"}], target_level="VAL-1"
    )
    by_lvl = {lvl["level"]: lvl for lvl in block["levels"]}
    assert by_lvl["VAL-1"]["status"] == "not_run", block
    assert by_lvl["VAL-1"]["reason"] == "no unit lane ran in this verify"


def test_an_explicit_unit_lane_still_grades_val1():
    """The fix must not stop a real unit verdict from grading."""
    from agents.val_block import build_verification_block

    block = build_verification_block(
        [{"test_id": "real", "verdict": "accept", "lane": "unit"}],
        target_level="VAL-1",
    )
    by_lvl = {lvl["level"]: lvl for lvl in block["levels"]}
    assert by_lvl["VAL-1"]["status"] == "passed", block


def test_a_flag_carried_pass_says_so_in_the_claim():
    """#1022: 'Verified to VAL-2' must not read as a clean pass when flags carried it.

    `flag` counts as a pass for VAL grading, while ac_fidelity counts a
    criterion covered only by flags as NOT verified. Without this the two
    artifacts from one run can be read to opposite conclusions.
    """
    from agents.val_block import build_verification_block

    block = build_verification_block(
        [
            {"test_id": "a", "verdict": "flag", "lane": "api"},
            {"test_id": "b", "verdict": "accept", "lane": "api"},
        ],
        target_level="VAL-2",
    )
    assert "Verified to VAL-2" in block["claim"], block["claim"]
    assert "1 of 2 graded verdict(s) are flag" in block["claim"], block["claim"]
    # The qualifier must not change the grade itself.
    assert block["achieved_level"] == "VAL-2"
    assert block["_gate"]["violations"] == []


def test_an_all_accept_run_gets_no_flag_qualifier():
    """No flags, no noise — the claim stays exactly as the gate wrote it."""
    from agents.val_block import build_verification_block

    block = build_verification_block(
        [{"test_id": "a", "verdict": "accept", "lane": "unit"}], target_level="VAL-1"
    )
    assert "flag" not in block["claim"], block["claim"]


def _import_flag(lane: str, n: int) -> list[dict]:
    # the #1583 shape: collection error (pytest exit 2) graded `flag`
    return [
        {
            "test_id": f"{lane}-{i}",
            "lane": lane,
            "verdict": "flag",
            "signals_summary": {
                "stability": "consistent_fail",
                "failure_kind": "import",
            },
        }
        for i in range(n)
    ]


def test_zero_executed_import_flags_cannot_claim_a_level() -> None:
    block = build_verification_block(_import_flag("api", 14))
    assert block["achieved_level"] == "VAL-0"
    assert all(lv["status"] != "passed" for lv in block["levels"])
    assert block["verdict_class"] == "infra"
    assert block["claim"].startswith("NOT VERIFIED (infra)")


def test_no_verdicts_is_evaluated_empty() -> None:
    block = build_verification_block([])
    assert block["achieved_level"] == "VAL-0"
    assert block["verdict_class"] == "evaluated_empty"


def test_executed_run_has_no_verdict_class() -> None:
    block = build_verification_block(_v("unit", "accept", 2) + _import_flag("api", 1))
    assert "verdict_class" not in block
    assert block["achieved_level"] == "VAL-1"


def test_a_unit_lane_that_did_not_run_is_named_in_the_claim() -> None:
    """Factory#4082: a level below the reached one is a gap too."""
    block = build_verification_block(
        _v("unit", "not_run") + _v("api", "accept"), target_level="VAL-2"
    )
    assert block["achieved_level"] == "VAL-2"
    assert "NOT verified: VAL-1 not_run (" in block["claim"], block["claim"]


def _unit(verdict, stability="stable", mutation="killed"):
    return {
        "test_id": f"{verdict}-{stability}-{mutation}",
        "lane": "unit",
        "verdict": verdict,
        "signals_summary": {"stability": stability, "mutation": mutation},
    }


def _val1(*verdicts):
    block = build_verification_block(list(verdicts))
    return next(row for row in block["levels"] if row["level"] == "VAL-1")


def test_a_weak_test_does_not_fail_the_level():
    weak = _unit("reject", mutation="survived")
    row = _val1(_unit("accept"), weak)
    assert row["status"] == "passed"
    assert "1 weak test" in row["reason"]


def test_a_level_with_only_weak_tests_is_not_proven():
    block = build_verification_block([_unit("reject", mutation="survived")])
    status = {row["level"]: row["status"] for row in block["levels"]}
    assert status["VAL-0"] == "passed", "it did run"
    assert status["VAL-1"] == "not_run"
    assert block["achieved_level"] == "VAL-0"


def test_a_test_that_failed_still_fails_the_level():
    weak = _unit("reject", mutation="survived")
    for bad in (
        _unit("reject", stability="consistent_fail", mutation="survived"),
        _unit("reject", stability="flaky", mutation="survived"),
        _unit("reject"),
    ):
        row = _val1(_unit("accept"), weak, bad)
        assert row["status"] == "failed"
        assert "1/2" in row["reason"]


def test_a_flag_on_a_failed_run_or_an_unknown_verdict_is_no_pass():
    weak = _unit("reject", mutation="survived")
    row = _val1(weak, _unit("flag", stability="consistent_fail"))
    assert row["status"] == "failed"
    assert "1 weak test(s) not counted" in row["reason"]
    assert _val1(_unit("weak"))["status"] == "failed"
