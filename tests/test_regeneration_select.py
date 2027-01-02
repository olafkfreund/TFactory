"""Fail-closed selection and judge evidence for regeneration (#1701)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from agents.evaluator_verdicts import _validate_verdicts
from agents.regeneration import (
    MIN_QUOTE_CHARS,
    REASON_SPEC_CONTRADICTION,
    REASON_TEST_QUALITY,
    Candidate,
    check_merge_invariant,
    confirmed_contradiction,
    eligible_candidates,
    load_ac_texts,
    load_vote_docs,
    normalize_quote,
    select_candidates,
)
from agents.stability_runner import StabilityVerdict

REJECT = {"test_id": "test-a", "verdict": "reject"}
AC = "Return an empty list when no matches exist, preserving the input."
QUOTE = "when no matches exist"
OTHER_AC = "Return a validation error when the input is malformed."


def _bundle(
    verdict: object = StabilityVerdict.CONSISTENT_FAIL,
    failure_kind: str | None = "assertion",
    test_id: str = "test-a",
) -> SimpleNamespace:
    return SimpleNamespace(
        test_id=test_id,
        stability=SimpleNamespace(verdict=verdict, failure_kind=failure_kind),
    )


def _vote(**fields: Any) -> dict[str, Any]:
    return {"verdicts": [{**REJECT, **fields}]}


def _quoted_vote(quote: object = QUOTE) -> dict[str, Any]:
    return _vote(spec_contradiction={"criterion": quote})


@pytest.mark.parametrize("verdict", [StabilityVerdict.STABLE, "flaky"])
def test_test_quality_candidates(verdict: object) -> None:
    assert select_candidates([REJECT], [_bundle(verdict)], [], []) == [
        Candidate("test-a", REASON_TEST_QUALITY)
    ]


@pytest.mark.parametrize("calls", [2, 3])
def test_unanimous_votes_match_one_criterion(calls: int) -> None:
    first_quote = " \tRETURN an\nEMPTY LIST  "
    docs = [_quoted_vote(first_quote), _quoted_vote()] + [_quoted_vote()] * (calls - 2)
    assert select_candidates([REJECT], [_bundle()], docs, [OTHER_AC, AC]) == [
        Candidate("test-a", REASON_SPEC_CONTRADICTION, first_quote, AC)
    ]
    assert normalize_quote(first_quote) == "return an empty list"
    assert normalize_quote(123) == ""


def test_confirmed_contradiction_returns_matching_ac() -> None:
    assert confirmed_contradiction("test-a", [_quoted_vote()] * 3, [OTHER_AC, AC]) == AC


@pytest.mark.parametrize(
    "docs",
    [
        [_quoted_vote(), None],
        [_quoted_vote(), _vote()],
        [_quoted_vote(), _quoted_vote("Unrelated criterion text")],
        [_quoted_vote()],
        [
            _quoted_vote(),
            _vote(verdict="accept", spec_contradiction={"criterion": QUOTE}),
        ],
        [_quoted_vote(), _vote(judged=False, spec_contradiction={"criterion": QUOTE})],
        [_quoted_vote(), _quoted_vote("short")],
        [_quoted_vote(), {"verdicts": [_quoted_vote()["verdicts"][0]] * 2}],
    ],
)
def test_confirmed_contradiction_requires_every_valid_vote(
    docs: list[dict[str, Any] | None],
) -> None:
    assert confirmed_contradiction("test-a", docs, [AC]) is None


def test_merge_invariant_accepts_discard() -> None:
    original = {**REJECT, "spec_contradiction": {"criterion": QUOTE}}
    passing = {"test_id": "test-b", "verdict": "accept"}
    entry = {
        "outcome": "discarded",
        "reason_kind": REASON_SPEC_CONTRADICTION,
        "original": original,
        "replacement_id": "replacement-a",
        "replacement_quote": AC,
    }
    assert check_merge_invariant([original, passing], [passing], [entry]) is None


@pytest.mark.parametrize(
    "change",
    [
        {"original": REJECT},
        {"reason_kind": REASON_TEST_QUALITY},
        {"replacement_id": ""},
        {"replacement_quote": ""},
    ],
)
def test_merge_invariant_rejects_invalid_discard(change: dict[str, Any]) -> None:
    original = {**REJECT, "spec_contradiction": {"criterion": QUOTE}}
    entry = {
        "outcome": "discarded",
        "reason_kind": REASON_SPEC_CONTRADICTION,
        "original": original,
        "replacement_id": "replacement-a",
        "replacement_quote": AC,
        **change,
    }
    assert check_merge_invariant([original], [], [entry]) is not None


@pytest.mark.parametrize(
    "remaining", [[REJECT], [{"test_id": "replacement-a", "verdict": "reject"}]]
)
def test_merge_invariant_rejects_discarded_rows_still_present(
    remaining: list[dict[str, Any]],
) -> None:
    original = {**REJECT, "spec_contradiction": {"criterion": QUOTE}}
    entry = {
        "outcome": "discarded",
        "reason_kind": REASON_SPEC_CONTRADICTION,
        "original": original,
        "replacement_id": "replacement-a",
        "replacement_quote": AC,
    }
    assert check_merge_invariant([original], remaining, [entry]) is not None


def test_merge_invariant_rejects_double_consumption_and_cap() -> None:
    originals = [
        {
            "test_id": str(i),
            "verdict": "reject",
            "spec_contradiction": {"criterion": QUOTE},
        }
        for i in range(4)
    ]
    entries = [
        {
            "outcome": "discarded",
            "reason_kind": REASON_SPEC_CONTRADICTION,
            "original": row,
            "replacement_id": f"replacement-{i}",
            "replacement_quote": AC,
        }
        for i, row in enumerate(originals)
    ]
    assert check_merge_invariant(originals[:1], [], entries[:1] * 2) is not None
    assert check_merge_invariant(originals[:1] * 2, [], entries[:1] * 2) is not None
    entries[0]["outcome"] = "replaced"
    assert (
        check_merge_invariant(originals, [], entries)
        == "replacement count exceeds the regeneration cap"
    )


@pytest.mark.parametrize(
    "last_vote",
    [
        _vote(test_id="other-test"),
        _quoted_vote("This quote appears in neither acceptance criterion."),
        _quoted_vote(OTHER_AC),
        _quoted_vote(AC[: MIN_QUOTE_CHARS - 1]),
        _quoted_vote(""),
        _quoted_vote(" \t\n"),
        _quoted_vote(42),
        _vote(spec_contradiction=QUOTE),
        _vote(spec_contradiction={}),
        {"verdicts": "invalid"},
        {"verdicts": [None]},
        None,
    ],
)
def test_nonunanimous_or_invalid_evidence_keeps_reject(
    last_vote: dict[str, Any] | None,
) -> None:
    docs = [_quoted_vote(), _quoted_vote(), last_vote]
    assert select_candidates([REJECT], [_bundle()], docs, [AC, OTHER_AC]) == []


@pytest.mark.parametrize(
    "dissent",
    [
        _quoted_vote(),
        _vote(verdict="flag", spec_contradiction={"criterion": QUOTE}),
    ],
)
def test_grounded_dissent_qualifies_without_unanimous_discard_evidence(dissent) -> None:
    docs = [_vote(), _vote(), dissent]
    assert select_candidates([REJECT], [_bundle()], docs, [AC, OTHER_AC]) == [
        Candidate("test-a", REASON_SPEC_CONTRADICTION, QUOTE, AC, split_evidence=True)
    ]
    assert confirmed_contradiction("test-a", docs, [AC, OTHER_AC]) is None
    assert (
        select_candidates([REJECT], [_bundle()], docs, [AC, f"Also return [] {QUOTE}."])
        == []
    )


def test_split_quote_cannot_select_a_conflicting_criterion() -> None:
    first = "Return exactly 0 items for missing input."
    duplicate = "Return exactly 1 items for missing input."
    docs = [_vote(), _vote(), _quoted_vote(first)]
    assert select_candidates([REJECT], [_bundle()], docs, [first, duplicate]) == []


@pytest.mark.parametrize("calls", [0, 1])
def test_too_few_vote_calls(calls: int) -> None:
    docs = [_quoted_vote()] * calls
    assert select_candidates([REJECT], [_bundle()], docs, [AC]) == []


@pytest.mark.parametrize(
    "bundle",
    [
        _bundle(StabilityVerdict.ERROR),
        _bundle("unknown"),
        _bundle([]),
        _bundle(failure_kind="import"),
        _bundle(failure_kind="environment"),
        _bundle(failure_kind="app_not_healthy"),
        _bundle(failure_kind=None),
        SimpleNamespace(test_id="test-a", stability=None),
        _bundle("stable", test_id="other-test"),
        None,
    ],
)
def test_ineligible_or_missing_stability(bundle: SimpleNamespace | None) -> None:
    bundles = [] if bundle is None else [bundle]
    assert select_candidates([REJECT], bundles, [_quoted_vote()] * 2, [AC]) == []


@pytest.mark.parametrize(
    "row",
    [
        {**REJECT, "verdict": "not_run"},
        {**REJECT, "verdict": "accept"},
        {**REJECT, "verdict": "flag"},
        {**REJECT, "judged": False},
        {"verdict": "reject"},
        {**REJECT, "test_id": ["test-a"]},
        "test-a",
        None,
    ],
)
def test_ineligible_or_malformed_final_row(row: Any) -> None:
    assert select_candidates([row], [_bundle("stable")], [], []) == []


def test_unreadable_stability_keeps_reject() -> None:
    class BrokenStability:
        @property
        def verdict(self) -> str:
            raise ValueError("invalid evidence")

    bundle = SimpleNamespace(test_id="test-a", stability=BrokenStability())
    assert select_candidates([REJECT], [bundle], [], []) == []


def test_candidates_are_sorted_deduplicated_and_only_selection_is_capped() -> None:
    ids = ["e", "b", "d", "a", "c", "a"]
    rows = [{**REJECT, "test_id": test_id} for test_id in ids]
    bundles = [_bundle("stable", test_id=test_id) for test_id in set(ids)]
    assert [c.test_id for c in eligible_candidates(rows, bundles, [], [])] == list(
        "abcde"
    )
    assert [c.test_id for c in select_candidates(rows, bundles, [], [])] == list("abc")


def test_load_vote_docs_keeps_call_positions(tmp_path: Path) -> None:
    doc = _quoted_vote()
    (tmp_path / "verdicts.vote1.json").write_text("invalid JSON")
    (tmp_path / "verdicts.vote2.json").write_text(json.dumps(doc))
    (tmp_path / "verdicts.vote3.json").write_text("[]")
    (tmp_path / "verdicts.vote4.json").mkdir()
    (tmp_path / "verdicts.vote5.json").write_bytes(b"\xff")
    assert load_vote_docs(tmp_path, 6) == [None, None, doc, None, None, None]


def test_load_ac_texts_from_plan_and_contract(tmp_path: Path) -> None:
    plan = {
        "phases": [{"name": f"AC#1: {AC}"}, {"name": "Replan AC#1"}, None],
        "final_acceptance": ["Plan criterion", 123],
    }
    (tmp_path / "test_plan.json").write_text(json.dumps(plan))
    context = tmp_path / "context"
    context.mkdir()
    (context / "task_contract.json").write_text(
        json.dumps({"contract_version": "2.0", "final_acceptance": [OTHER_AC]})
    )
    assert load_ac_texts(tmp_path) == [AC, "Plan criterion", OTHER_AC]
    (context / "task_contract.json").write_bytes(b"\xff")
    assert load_ac_texts(tmp_path) == [AC, "Plan criterion"]


def test_load_ac_texts_missing_or_unreadable_plan(tmp_path: Path) -> None:
    assert load_ac_texts(tmp_path) == []
    (tmp_path / "test_plan.json").write_bytes(b"\xff")
    assert load_ac_texts(tmp_path) == []


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"spec_contradiction": None},
        {"spec_contradiction": {"criterion": "x" * 500}},
    ],
)
def test_verdict_validator_accepts_optional_contradiction(
    tmp_path: Path, fields: dict[str, Any]
) -> None:
    path = tmp_path / "verdicts.json"
    path.write_text(json.dumps(_vote(**fields)))
    assert _validate_verdicts(path) == (True, "", 1)


@pytest.mark.parametrize(
    "value", [QUOTE, {}, {"criterion": ""}, {"criterion": 42}, {"criterion": "x" * 501}]
)
def test_verdict_validator_rejects_invalid_contradiction(
    tmp_path: Path, value: Any
) -> None:
    path = tmp_path / "verdicts.json"
    path.write_text(json.dumps(_vote(spec_contradiction=value)))
    ok, error, count = _validate_verdicts(path)
    assert not ok
    assert "spec_contradiction" in error
    assert count == 0


@pytest.mark.parametrize(
    "replacement",
    [
        {"verdict": "flag", "acceptance_criterion": AC},
        {"verdict": "accept", "acceptance_criterion": OTHER_AC},
        {"verdict": "accept"},
        {"verdict": "accept", "acceptance_criterion": AC, "judged": False},
    ],
)
def test_split_replacement_requires_current_accepts_on_the_same_criterion(replacement):
    from agents.regeneration import split_replacement_quote

    matched = _vote(verdict="accept", acceptance_criterion=AC)
    docs = [matched, _vote(**replacement), _vote()]
    assert split_replacement_quote("test-a", docs, [AC, OTHER_AC], {AC}) is None
    assert (
        split_replacement_quote(
            "test-a", [matched, matched, _vote()], [AC, OTHER_AC], {AC}
        )
        == AC
    )


def test_split_replacement_may_prove_the_criterion_its_test_was_planned_for():
    """#2100: the test for one criterion often contradicts another one."""
    from agents.regeneration import split_replacement_quote

    contradicted = _vote(verdict="accept", acceptance_criterion=AC)
    planned = _vote(verdict="accept", acceptance_criterion=OTHER_AC)
    acs, both = [AC, OTHER_AC], {AC, OTHER_AC}
    assert split_replacement_quote("test-a", [planned] * 3, acs, both) == OTHER_AC
    assert split_replacement_quote("test-a", [planned] * 3, acs, {AC, None}) is None
    mixed = [planned, planned, contradicted]
    assert split_replacement_quote("test-a", mixed, acs, both) is None


INTAKE = f"- **AC#1:** {AC}\n- **AC#2:** {OTHER_AC}\n"


@pytest.mark.parametrize(
    ("rationale", "intake", "expected"),
    [
        ("AC#2: the model's own words", INTAKE, OTHER_AC),
        ("AC 2 - other words", f"- AC2: {OTHER_AC}\n", OTHER_AC),
        # the position in the approved list says nothing
        ("AC#7: x", f"- AC7: {AC}\n", AC),
        ("AC#2: x", f"- {AC}\n- {OTHER_AC}\n", None),
        # one label for two approved criteria
        ("AC#2: x", INTAKE + f"- AC2: {AC}\n", None),
        ("AC#9: unknown", INTAKE, None),
        ("AC#9: x", INTAKE + f"```\n- AC9: {AC}\n```\n", None),
        (OTHER_AC, INTAKE, None),
        (None, INTAKE, None),
    ],
)
def test_planned_criterion_comes_from_the_intakes_own_label(
    rationale, intake, expected
):
    from agents.regeneration import planned_criterion

    subtask = {"id": "test-a", "rationale": rationale}
    assert planned_criterion(subtask, intake, [AC, OTHER_AC]) == expected


def test_a_label_used_again_under_verification_is_ambiguous():
    from agents.regeneration import planned_criterion

    again = f"AC2: {AC}"
    intake = f"- AC2: {OTHER_AC}\n\n## Verification\n- {again}\n"
    subtask = {"id": "test-a", "rationale": "AC#2: x"}
    assert planned_criterion(subtask, intake, [OTHER_AC]) == OTHER_AC
    assert planned_criterion(subtask, intake, [OTHER_AC, again]) is None
