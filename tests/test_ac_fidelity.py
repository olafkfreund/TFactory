"""AC fidelity: per-criterion verified/unverified honesty (the trust lever)."""

from __future__ import annotations

import json
from types import SimpleNamespace

from agents.ac_fidelity import build_ac_ledger, render_markdown
from agents.traceability import build_traceability
from agents.triager import _write_ac_fidelity

_PLAN = {
    "phases": [
        {
            "phase": 1,
            "name": "AC#1: GET / returns 200 HTML",
            "subtasks": [{"id": "root-200-unit"}, {"id": "root-200-browser"}],
        },
        {"phase": 2, "name": "AC#2: h1 says Hello", "subtasks": [{"id": "h1-browser"}]},
        {
            "phase": 3,
            "name": "AC#3: ping button updates result",
            "subtasks": [{"id": "ping-browser"}],
        },
        {
            "phase": 4,
            "name": "AC#4: health returns ok",
            "subtasks": [{"id": "health-unit"}],
        },
        {"phase": 5, "name": "replan-1", "subtasks": [{"id": "root-200-unit-r1"}]},
    ]
}
_VERDICTS = [
    {
        "test_id": "root-200-unit",
        "test_file": "tests/unit/root.py",
        "verdict": "accept",
    },
    {"test_id": "h1-browser", "test_file": "tests/e2e/h1.spec.ts", "verdict": "flag"},
    {
        "test_id": "ping-browser",
        "test_file": "tests/e2e/ping.spec.ts",
        "verdict": "reject",
    },
    # AC#4 has NO verdict -> unverified
]


def test_ledger_grades_each_ac_honestly():
    led = build_ac_ledger(_PLAN, _VERDICTS)
    by = {a["ac_id"]: a for a in led["acceptance"]}
    assert by["AC#1"]["status"] == "verified"  # has an accept
    assert by["AC#2"]["status"] == "flagged_only"  # only a flag
    assert by["AC#3"]["status"] == "unverified"  # only a reject
    assert by["AC#4"]["status"] == "unverified"  # no test at all
    assert "replan" not in {a["ac_id"] for a in led["acceptance"]}  # replan skipped


def test_summary_is_honest_fraction():
    led = build_ac_ledger(_PLAN, _VERDICTS)
    s = led["summary"]
    assert s["total"] == 4 and s["verified"] == 1
    assert s["verified_fraction"] == "1/4"
    assert s["all_acs_verified"] is False  # must NOT claim a full pass


def test_all_verified_true_only_when_every_ac_accepted():
    led = build_ac_ledger(_PLAN, _ALL_ACCEPTED)
    assert led["summary"]["all_acs_verified"] is True
    assert led["summary"]["verified_fraction"] == "4/4"


# ── the summary must not read as "the spec is verified" (#855) ─────────

_ALL_ACCEPTED = [
    {"test_id": t, "test_file": "f", "verdict": "accept"}
    for t in ("root-200-unit", "h1-browser", "ping-browser", "health-unit")
]

_SPEC_MD = """\
# Slug service

## Acceptance Criteria

- **AC#1:** GET /healthz returns 200

> Ingested from a markdown source by TFactory.

## Spec source (verbatim, as ingested)

```markdown
## Slug rules

- truncate to 200 characters BEFORE slugging

## Acceptance Criteria

- AC#1: GET /healthz returns 200

## Out of scope

- authentication
```
"""


def test_summary_never_claims_the_whole_spec_is_verified():
    """#855: 'all_verified' read as 'the spec is satisfied'; it never meant that."""
    s = build_ac_ledger(_PLAN, _ALL_ACCEPTED)["summary"]
    assert "all_verified" not in s, "the misreadable key must be gone, not aliased"
    assert s["all_acs_verified"] is True
    assert s["scope"] == "acceptance_criteria"


def test_summary_names_spec_sections_that_were_never_acceptance_criteria():
    s = build_ac_ledger(_PLAN, _ALL_ACCEPTED, spec_markdown=_SPEC_MD)["summary"]
    assert s["spec_sections_unverified"] == ["Slug rules", "Out of scope"]


def test_markdown_carries_the_caveat_on_a_green_run():
    led = build_ac_ledger(_PLAN, _ALL_ACCEPTED, spec_markdown=_SPEC_MD)
    md = render_markdown(led)
    assert (
        "2 sections of the spec body were not represented as acceptance criteria" in md
    )
    assert "Slug rules" in md and "Out of scope" in md


def test_triager_hands_the_ingested_spec_to_the_ledger(tmp_path):
    """The wiring: without it the caveat is computable but never computed (#855)."""
    spec_dir = tmp_path / "spec"
    (spec_dir / "context").mkdir(parents=True)
    (spec_dir / "context" / "aifactory_spec.md").write_text(_SPEC_MD)
    (spec_dir / "test_plan.json").write_text(json.dumps(_PLAN))

    summary = _write_ac_fidelity(
        spec_dir,
        [SimpleNamespace(test_id=v["test_id"], test_file="f") for v in _ALL_ACCEPTED],
        [],
        [],
    )
    assert summary["all_acs_verified"] is True
    assert summary["spec_sections_unverified"] == ["Slug rules", "Out of scope"]
    md = (spec_dir / "findings" / "ac_fidelity.md").read_text()
    assert "were not represented as acceptance criteria and were not verified" in md


def test_replan_suffix_matches_base_ac():
    plan = {
        "phases": [
            {"phase": 1, "name": "AC#1: x", "subtasks": [{"id": "root-200-unit-r1"}]}
        ]
    }
    led = build_ac_ledger(plan, [{"test_id": "root-200-unit", "verdict": "accept"}])
    assert led["acceptance"][0]["status"] == "verified"  # -r1 matched its base verdict


# --- #1707: a regenerated replacement answers for its original subtask -------


def _one_ac_plan(*ids):
    return {
        "phases": [
            {"phase": n, "name": f"AC#{n}: x", "subtasks": [{"id": i}]}
            for n, i in enumerate(ids, 1)
        ]
    }


def _regen(origin, verdict="accept"):
    return {
        "test_id": f"{origin}-regen1",
        "test_file": f"tests/{origin}_regen1.py",
        "regenerated_from": origin,
        "verdict": verdict,
    }


def test_regenerated_replacement_verifies_its_original_criterion():
    led = build_ac_ledger(_one_ac_plan("a"), [_regen("a")])
    ac = led["acceptance"][0]
    assert ac["status"] == "verified"
    assert ac["tests"][0]["test_id"] == "a-regen1"
    assert ac["tests"][0]["test_file"] == "tests/a_regen1.py"
    assert "Verified 1/1" in render_markdown(led)
    row = build_traceability(
        led, {"target_level": "VAL-2", "achieved_level": "VAL-2", "levels": []}
    )[0]
    assert row["status"] == "passed"
    assert "tests/a_regen1.py::a-regen1" in row["tests"]


def test_fully_regenerated_run_reports_every_criterion_verified():
    s = build_ac_ledger(_one_ac_plan("a", "b"), [_regen("a"), _regen("b")])["summary"]
    assert s["total"] == 2
    assert s["verified"] == 2
    assert s["verified_fraction"] == "2/2"
    assert s["all_acs_verified"] is True


def test_regen_suffix_without_the_link_stays_unmatched():
    led = build_ac_ledger(
        _one_ac_plan("a"), [{"test_id": "a-regen1", "verdict": "accept"}]
    )
    assert led["acceptance"][0]["status"] == "unverified"


def test_triager_carries_the_regeneration_link_into_ac_fidelity(tmp_path):
    spec_dir = tmp_path / "spec"
    spec_dir.mkdir()
    (spec_dir / "test_plan.json").write_text(json.dumps(_one_ac_plan("a")))

    summary = _write_ac_fidelity(
        spec_dir,
        [
            SimpleNamespace(
                test_id="a-regen1", test_file="f", verdict={"regenerated_from": "a"}
            )
        ],
        [],
        [],
    )
    assert summary["all_acs_verified"] is True
    written = json.loads((spec_dir / "findings" / "ac_fidelity.json").read_text())
    assert written["acceptance"][0]["tests"][0]["test_id"] == "a-regen1"


def test_regenerated_flag_grades_flagged_only():
    led = build_ac_ledger(_one_ac_plan("a"), [_regen("a", "flag")])
    assert led["acceptance"][0]["status"] == "flagged_only"


def test_regeneration_link_never_replaces_an_exact_match():
    led = build_ac_ledger(
        _one_ac_plan("a", "b"),
        [
            {"test_id": "b", "regenerated_from": "a", "verdict": "accept"},
            {"test_id": "a", "verdict": "reject"},
        ],
    )
    ac1, ac2 = led["acceptance"]
    assert ac1["status"] == "unverified"
    assert ac1["tests"][0]["test_id"] == "a"
    assert ac2["status"] == "verified"


def test_replan_match_keeps_priority_over_the_regeneration_link():
    led = build_ac_ledger(
        _one_ac_plan("a"),
        [
            {"test_id": "a-r1", "verdict": "reject"},
            {"test_id": "b", "regenerated_from": "a", "verdict": "accept"},
        ],
    )
    ac = led["acceptance"][0]
    assert ac["status"] == "unverified"
    assert ac["tests"][0]["test_id"] == "a-r1"


def test_origin_named_by_two_rows_is_dropped_in_either_order():
    rows = [
        {"test_id": "b", "regenerated_from": "a", "verdict": "reject"},
        _regen("a"),
    ]
    for ordered in (rows, rows[::-1]):
        ac = build_ac_ledger(_one_ac_plan("a"), ordered)["acceptance"][0]
        assert ac["status"] == "unverified"
        assert ac["tests"] == []


def test_replan_variants_of_one_origin_are_dropped_in_either_order():
    rows = [_regen("a-r2", "flag"), _regen("a-r1")]
    for ordered in (rows, rows[::-1]):
        ac = build_ac_ledger(_one_ac_plan("a"), ordered)["acceptance"][0]
        assert ac["status"] == "unverified"
        assert ac["tests"] == []
    # A doubly named variant still counts as a competitor of the other one.
    rows = [_regen("a-r1"), dict(_regen("a-r1"), test_id="b"), _regen("a-r2")]
    for ordered in (rows, rows[::-1]):
        ac = build_ac_ledger(_one_ac_plan("a"), ordered)["acceptance"][0]
        assert ac["tests"] == []
    # A single replan-variant link still resolves, as the plain lookup does.
    led = build_ac_ledger(_one_ac_plan("a-r1"), [_regen("a")])
    assert led["acceptance"][0]["status"] == "verified"


def test_markdown_flags_incomplete_run():
    md = render_markdown(build_ac_ledger(_PLAN, _VERDICTS))
    assert "Verified 1/4" in md
    assert "not a full pass" in md
    assert "AC#3 [UNVERIFIED]" in md
    assert "no test covers this criterion" in md  # AC#4


if __name__ == "__main__":
    for n, f in sorted(globals().items()):
        if n.startswith("test_") and callable(f):
            f()
            print("ok:", n)
    print("ac_fidelity tests: passed")


def test_red_proof_reaches_ledger_entry_only_when_stamped():
    rp = {"label": "fails_before", "base": "failed", "candidate": "passed"}
    verdicts = [dict(_VERDICTS[0], red_proof=rp), _VERDICTS[1]]
    ledger = build_ac_ledger(_PLAN, verdicts)
    by_ac = {a["ac_id"]: a for a in ledger["acceptance"]}
    assert by_ac["AC#1"]["tests"][0]["red_proof"] == rp
    assert "red_proof" not in by_ac["AC#2"]["tests"][0]
