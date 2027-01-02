"""AC fidelity — does each acceptance criterion actually have a verifying test?

The point of TFactory is a trustworthy verdict, not a plausible-looking one. A run
can generate + commit tests and still leave an acceptance criterion UNVERIFIED
(its tests all rejected, or none generated). Reporting that as "done" is exactly
the dishonesty the pipeline exists to prevent.

This builds a per-AC ledger from the plan (which groups subtasks under a phase
named ``AC#N: <text>``) and the evaluator verdicts (keyed by ``test_id`` == the
subtask id). Each AC is graded:

  - verified      — at least one test for it was ACCEPTED (a real, kept verifier)
                    and none ran and failed in every run (#2004);
  - flagged_only  — tests exist but only flagged (need human review) — NOT verified;
  - unverified    — a test ran and failed, every test rejected, or no test at all;
  - unverifiable  — the criterion contradicts another, so NO test could satisfy
                    it (#896). This is a property of the SPEC, not of the run.

``unverified`` and ``unverifiable`` are deliberately separate. Reporting a
contradictory criterion as ``unverified`` reads identically to "the generator
failed" and says nothing about why, so the spec stays wrong and the next
implementer inherits the same trap. ``unverifiable`` can never be ``verified``
(an accepted test against an unsatisfiable criterion proves the test wrong, not
the criterion right) and is capped exactly as a failure is — see
``agents.traceability``.

The honest headline is "verified X / Y acceptance criteria"; uncovered ACs are
named, never hidden. What it does NOT measure is the spec — only the criteria
derived from it — so the sections of the spec body that were never criteria are
named too, and the summary key says ``all_acs_verified``, not ``all_verified``
(#855). Pure + unit-tested; the triager writes it to findings and the completion
envelope.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

_AC_PREFIX = re.compile(r"^\s*(AC#?\s*\d+)\s*[:\-]\s*(.*)$", re.IGNORECASE)

# Every grade the ledger can emit. Counted from this rather than a literal dict
# so a future grade cannot KeyError the summary.
_GRADES: tuple[str, ...] = ("verified", "flagged_only", "unverified", "unverifiable")


def _split_ac(phase_name: str, phase_num) -> tuple[str, str]:
    m = _AC_PREFIX.match(phase_name or "")
    if m:
        return m.group(1).replace(" ", ""), m.group(2).strip()
    return (f"phase-{phase_num}", (phase_name or "").strip())


def _ac_status(tests: list[dict], *, unverifiable: bool = False) -> str:
    # A provably unsatisfiable criterion outranks any verdict (#896). An
    # accepted test against a criterion that contradicts another proves the
    # TEST wrong, not the criterion right — so this must never report verified.
    if unverifiable:
        return "unverifiable"
    if any(t.get("ran_and_failed") for t in tests):
        return "unverified"  # one accept does not outweigh a failing test (#2004)
    verdicts = {t.get("verdict") for t in tests}
    if "accept" in verdicts:
        return "verified"
    if "flag" in verdicts:
        return "flagged_only"
    return "unverified"  # only rejects, or no test


def _base_id(subtask_id: str) -> str:
    """The subtask id without its replan suffixes (-r1)."""
    return re.sub(r"(-r\d+)+$", "", subtask_id)


def _find_verdict(vby: dict, subtask_id: str) -> dict | None:
    """Match a subtask to its verdict by id, tolerating replan suffixes (-r1)."""
    if subtask_id in vby:
        return vby[subtask_id]
    base = _base_id(subtask_id)
    for tid, v in vby.items():
        if tid == base or _base_id(tid) == base:
            return v
    return None


def _regen_lookup(verdicts: list[dict[str, Any]]) -> dict[str, dict[str, Any] | None]:
    """Origin id -> its regenerated replacement, for subtasks nothing else matches (#1707)."""
    regen: dict[str, dict[str, Any] | None] = {}
    for v in verdicts:
        origin = v.get("regenerated_from")
        if not (v.get("test_id") and isinstance(origin, str) and origin):
            continue
        # Named twice -> None: no winner by row order, and it still competes below.
        regen[origin] = None if origin in regen else v
    return regen


def _find_regen(
    regen: dict[str, dict[str, Any] | None], subtask_id: str
) -> dict[str, Any] | None:
    """Like ``_find_verdict``, but two replan variants of one origin match nothing."""
    if subtask_id in regen:
        return regen[subtask_id]
    base = re.sub(r"(-r\d+)+$", "", subtask_id)
    hits = [v for o, v in regen.items() if re.sub(r"(-r\d+)+$", "", o) == base]
    # One hit only: taking the first would let row order pick the verdict.
    return hits[0] if len(hits) == 1 else None


def _unrepresented_sections(spec_markdown: str | None) -> list[str]:
    """Spec-body sections that never became acceptance criteria (#855).

    Best-effort: no spec text, or an older spec written before the body was
    carried through ingestion, yields an empty list — silence, not a claim.
    """
    if not spec_markdown:
        return []
    try:
        from spec_sources import unrepresented_sections  # noqa: PLC0415 - lazy

        sections: list[str] = unrepresented_sections(spec_markdown)
        return sections
    except Exception:  # noqa: BLE001 - the caveat must never break the ledger
        return []


def _lost_tests(
    test_plan: dict[str, Any],
    vby: dict[Any, dict[str, Any]],
    regen: dict[str, Any],
) -> dict[str, list[dict[str, str]]]:
    """Planned tests that were never generated, by base id."""
    # #1911: a failed subtask with no verdict under its base id is a planned
    # test that never existed. Replan phases count: they retry an AC's subtask.
    lost: dict[str, list[dict[str, str]]] = {}
    for ph in test_plan.get("phases", []) or []:
        for s in ph.get("subtasks", []) or []:
            sid = s.get("id", "")
            if s.get("status") == "failed" and not (
                _find_verdict(vby, sid) or _find_regen(regen, sid)
            ):
                lost.setdefault(_base_id(sid), []).append(
                    {"test_id": sid, "reason": s.get("actual_output") or ""}
                )
    return lost


def build_ac_ledger(
    test_plan: dict[str, Any],
    verdicts: list[dict[str, Any]],
    *,
    spec_markdown: str | None = None,
    conflicts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Per-AC coverage ledger from the plan phases + the evaluator verdicts.

    ``spec_markdown`` is the ingested spec (``context/aifactory_spec.md``). It
    is what lets the summary say which parts of the spec this run did NOT look
    at: the ledger only ever measures the acceptance criteria, and reporting
    that as though it measured the spec is the failure this argument fixes.

    ``conflicts`` is ``agents.criterion_conflict``'s finding records (#896). Any
    AC named on either side of a conflict is graded ``unverifiable`` — reported
    as what it is rather than folded into ``unverified``, where it would be
    indistinguishable from a generator failure. Omitted/empty leaves every grade
    exactly as before.
    """
    unverifiable_ids: set[str] = set()
    if conflicts:
        try:
            from agents.criterion_conflict import (  # noqa: PLC0415 - lazy by design
                conflicted_ac_ids,
            )

            unverifiable_ids = conflicted_ac_ids(conflicts)
        except Exception:  # noqa: BLE001 - the ledger must never break on this
            unverifiable_ids = set()

    vby = {v.get("test_id"): v for v in (verdicts or []) if v.get("test_id")}
    regen = _regen_lookup(verdicts or [])
    lost = _lost_tests(test_plan, vby, regen)
    acs: list[dict] = []
    # Counted from the grades actually produced, so adding a grade can never
    # KeyError the ledger the way a fixed-key dict would.
    counts = dict.fromkeys(_GRADES, 0)
    for ph in test_plan.get("phases", []) or []:
        name = ph.get("name") or ""
        if name.lower().startswith("replan"):
            continue  # replan phases are retries of an existing AC, not new ACs
        ac_id, text = _split_ac(name, ph.get("phase"))
        tests: list[dict] = []
        for s in ph.get("subtasks", []) or []:
            sid = s.get("id", "")
            v = _find_verdict(vby, sid) or _find_regen(regen, sid)
            if v:
                test = {
                    "test_id": v.get("test_id"),
                    "test_file": v.get("test_file"),
                    "verdict": v.get("verdict"),
                }
                if isinstance(v.get("red_proof"), dict):
                    test["red_proof"] = v["red_proof"]
                signals = v.get("signals_summary")
                if isinstance(signals, dict) and signals.get("ran_and_failed"):
                    test["ran_and_failed"] = True
                tests.append(test)
        status = _ac_status(tests, unverifiable=ac_id in unverifiable_ids)
        ac_lost = [
            entry
            # once per base id, even if the retry sits in the same phase
            for base in dict.fromkeys(
                _base_id(s.get("id", "")) for s in ph.get("subtasks", []) or []
            )
            for entry in lost.get(base, [])
        ]
        not_run = any(t.get("verdict") == "not_run" for t in tests)
        if (ac_lost or not_run) and status in ("verified", "flagged_only"):
            status = "unverified"  # part of the planned coverage never ran
        counts[status] = counts.get(status, 0) + 1
        entry = {"ac_id": ac_id, "text": text, "status": status, "tests": tests}
        if ac_lost:
            entry["lost_tests"] = ac_lost
        # once per test, even if its retry sits in the same phase
        failing = list(
            dict.fromkeys(t["test_id"] for t in tests if t.get("ran_and_failed"))
        )
        if failing:
            entry["failing_tests"] = failing
        if status == "unverifiable":
            entry["conflicts"] = [
                c
                for c in conflicts or []
                if isinstance(c, dict)
                and ac_id in (c.get("ac_id"), c.get("conflicting_ac_id"))
            ]
        acs.append(entry)
    total = len(acs)
    # planned tests, not attempts: an original and its -r1 retry are one
    lost_count = len(
        {_base_id(t["test_id"]) for ac in acs for t in ac.get("lost_tests", [])}
    )
    failing_count = sum(len(ac.get("failing_tests", [])) for ac in acs)
    return {
        "acceptance": acs,
        "summary": {
            **counts,
            **({"lost_tests": lost_count} if lost_count else {}),
            **({"failing_tests": failing_count} if failing_count else {}),
            "total": total,
            "verified_fraction": f"{counts['verified']}/{total}",
            # Named for what it measures. The old name, ``all_verified``, read
            # as "the spec is satisfied" and meant "every AC we kept has a
            # passing test" — so a requirement nobody restated as an AC made a
            # run green by being absent (#855).
            "scope": "acceptance_criteria",
            "all_acs_verified": total > 0 and counts["verified"] == total,
            "spec_sections_unverified": _unrepresented_sections(spec_markdown),
        },
    }


def attach_screenshots(ledger: dict, findings_dir: Path | str) -> dict:
    """Link any collected screenshots to the AC whose test produced them.

    Browser-lane screenshots land in ``findings/screenshots`` named after the spec
    (playwright writes ``<spec-stem>-...png``). Match by the test file stem so a
    stakeholder sees AC -> test -> screenshot. Best-effort; mutates + returns.
    """
    shots_dir = Path(findings_dir) / "screenshots"
    if not shots_dir.is_dir():
        return ledger
    pngs = [p for p in sorted(shots_dir.iterdir()) if p.suffix.lower() == ".png"]
    for ac in ledger.get("acceptance", []):
        for t in ac.get("tests", []):
            stem = Path(t.get("test_file") or "").stem.replace(".spec", "")
            if not stem:
                continue
            matched = [p.name for p in pngs if stem and stem in p.name]
            if matched:
                t["screenshots"] = matched
    return ledger


def render_markdown(ledger: dict) -> str:
    """Human-readable AC-fidelity report (no emojis)."""
    s = ledger.get("summary", {})
    unverifiable = s.get("unverifiable", 0)
    headline = (
        f"Verified {s.get('verified_fraction', '0/0')} acceptance criteria "
        f"(flagged-only: {s.get('flagged_only', 0)}, "
        f"unverified: {s.get('unverified', 0)}"
    )
    headline += f", unverifiable: {unverifiable}).\n" if unverifiable else ").\n"
    lines = [
        "# Acceptance-criteria fidelity",
        "",
        headline.rstrip("\n"),
        "",
        "Scope: the acceptance criteria listed below, NOT the full spec text.",
        "",
    ]
    if unverifiable:
        # Named first: a contradictory criterion is a defect in the SPEC, and it
        # blocks the run regardless of how good the tests are. Burying it under
        # the coverage note is how it stayed invisible.
        lines.append(
            f"NOTE: {unverifiable} acceptance criterion/criteria are UNVERIFIABLE - "
            "they contradict another criterion, so no test can satisfy them. This "
            "is a defect in the specification, not in the tests, and it must be "
            "corrected before this run can pass. Each is named below with the "
            "criterion it conflicts with.\n"
        )
    if not s.get("all_acs_verified", False) and s.get("total", 0):
        lines.append(
            "NOTE: not every acceptance criterion is verified by an accepted test "
            "- see UNVERIFIED / flagged-only below. This run is not a full pass.\n"
        )
    unrepresented = s.get("spec_sections_unverified") or []
    if unrepresented:
        lines.append(
            f"NOTE: {len(unrepresented)} sections of the spec body were not "
            "represented as acceptance criteria and were not verified: "
            + ", ".join(unrepresented)
            + ". A green result above says nothing about them.\n"
        )
    for ac in ledger.get("acceptance", []):
        lines.append(f"## {ac['ac_id']} [{ac['status'].upper()}]")
        lines.append(f"{ac['text']}")
        for conflict in ac.get("conflicts") or []:
            if not isinstance(conflict, dict):
                continue
            other = (
                conflict.get("conflicting_ac_id")
                if conflict.get("ac_id") == ac["ac_id"]
                else conflict.get("ac_id")
            )
            lines.append(
                f"  - CONFLICTS WITH {other}: {conflict.get('contradiction') or ''}"
            )
        if ac["tests"]:
            for t in ac["tests"]:
                shots = (
                    f" - screenshots: {', '.join(t['screenshots'])}"
                    if t.get("screenshots")
                    else ""
                )
                lines.append(f"  - {t['verdict']}: `{t['test_id']}`{shots}")
        elif not ac.get("lost_tests"):
            lines.append("  - (no test covers this criterion)")
        for test_id in ac.get("failing_tests") or []:
            lines.append(f"  - ran and failed in every run: `{test_id}`")
        for t in ac.get("lost_tests") or []:
            lines.append(f"  - never generated: `{t['test_id']}` - {t['reason']}")
        lines.append("")
    return "\n".join(lines)
