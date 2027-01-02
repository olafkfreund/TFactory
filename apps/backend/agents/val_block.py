"""Map a verify run's lane outcomes onto an honest RFC-0006 VAL block (#74).

RFC-0006 grades a completion by *Verification Assurance Level* (VAL-0 static →
VAL-1 unit → VAL-2 ephemeral-integration → VAL-3 real disposable host → VAL-4
prod) and forbids overclaiming. TFactory already runs its lanes in the RFC-0005
Nix sandbox (RFC-0005 #61), so this doesn't re-execute anything — it *attributes*
the lanes that actually ran (from ``findings/verdicts.json``) to VAL levels and
hands the block to the vendored never-overclaim gate, which recomputes
``achieved_level`` from the truth (a failed lower level caps the ceiling; an
absent level is an honest gap, never silently "tested").

VAL-3 (effectful against a real, disposable host) is always ``not_run`` here:
TFactory has no disposable-target provisioner yet (RFC-0006 #75), so a run is
honestly capped at VAL-2 and the gap is surfaced (RFC-0006 #76). This is the
point of the RFC — a VAL-2 result must never look like "done".
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from agents.verification_gate import normalize_verification

_log = logging.getLogger(__name__)

__all__ = [
    "DEFAULT_TARGET_LEVEL",
    "build_verification_block",
    "read_verification_block",
]

DEFAULT_TARGET_LEVEL = "VAL-2"  # the ceiling TFactory can reach without a VAL-3 target

# Which VAL level each test lane proves. unit → VAL-1; api/integration/browser
# exercise the assembled app in an ephemeral env → VAL-2. ``mutation`` grades the
# tests, not the SUT's assurance level, so it doesn't map to a VAL level.
_LANE_LEVEL = {
    "unit": "VAL-1",
    "api": "VAL-2",
    "integration": "VAL-2",
    "browser": "VAL-2",
    # RFC-0010: the differential/equivalence lane runs the new impl against the
    # legacy reference oracle over the golden corpus in an ephemeral env — same
    # assurance tier as integration. Partial parity yields reject verdicts, which
    # fail VAL-2 and cap achieved_level, so equivalence can never overclaim.
    "equivalence": "VAL-2",
}
_PASS_VERDICTS = {"accept", "flag"}  # flag = accepted-with-note (still ran+passed)
_PROVES_NOTHING = ("not_run", "weak")


def _qualify_claim_with_flags(
    block: dict[str, Any], verdicts: list[dict[str, Any]]
) -> dict[str, Any]:
    """Name the flag count in the claim when flags carried a level to passed.

    ``_PASS_VERDICTS`` counts ``flag`` (accepted-with-note) as a pass, so a
    level can report ``passed`` while some of its tests were demoted for human
    review — typically by the deterministic flaky-history rule in
    ``agents.confidence``. The same run's ``findings/ac_fidelity.md`` counts a
    criterion covered only by flags as NOT verified, so the two artifacts could
    be read to opposite conclusions from one run: "Verified to VAL-2" against
    "Verified 2/6 acceptance criteria" (#1022).

    The AC ledger is not available here — the triager writes
    ``findings/ac_fidelity.json`` well after ``verification.json`` — so this
    states what this function can see for itself: how many of the graded
    verdicts were flags. That is enough for a reader to know the level did not
    pass cleanly, and it cannot contradict the ledger because it counts
    verdicts rather than criteria.

    Only ever appends; ``achieved_level``, the level statuses and the gate's
    violations are untouched, so this cannot mask an overclaim.
    """
    flagged = sum(
        1
        for v in verdicts
        if isinstance(v, dict) and str(v.get("verdict") or "").lower() == "flag"
    )
    if not flagged:
        return block
    graded = sum(
        1
        for v in verdicts
        if isinstance(v, dict)
        and str(v.get("verdict") or "").lower() not in ("", "not_run")
    )
    claim = str(block.get("claim") or "")
    block["claim"] = (
        f"{claim} {flagged} of {graded} graded verdict(s) are flag "
        "(accepted-with-note, not a clean pass) — see findings/ac_fidelity.md."
    ).strip()
    return block


def _level_for_verdict(v: dict[str, Any]) -> str | None:
    """The VAL level a verdict's lane proves, or None if it grades no level.

    A verdict with no lane is UNATTRIBUTED, not unit (#1018). This used to
    default to ``"unit"``, and because nothing ever wrote the field, every
    verdict — api, browser, integration — was graded as unit: VAL-2 saw none
    and reported "no api/integration/browser lane ran", capping every run at
    VAL-0. The evaluator now stamps the lane from the plan, so a missing one
    means the verdict matched no planned subtask; counting that as unit would
    re-create the same silent inflation on the input we know least about.

    A lane that is present but maps to no level (``mutation``) is a deliberate
    omission and is not worth logging; a missing lane is a data gap and is.
    """
    lane = str(v.get("lane") or "").lower()
    if not lane:
        _log.warning(
            "verdict %r has no lane; excluded from VAL grouping",
            str(v.get("test_id") or "?"),
        )
    return _LANE_LEVEL.get(lane)


def _never_executed(v: Any) -> bool:
    if not isinstance(v, dict):
        return False
    summary = v.get("signals_summary")
    if not isinstance(summary, dict):
        return False
    if summary.get("failure_kind") == "import":
        return True
    # No recorded run proves no pass (Factory#3985). A reject still fails.
    return (
        str(summary.get("stability") or "").strip().lower() in ("not_run", "error")
        and str(v.get("verdict") or "").lower() in _PASS_VERDICTS
    )


def _only_lint(v: dict[str, Any], signals: dict[str, Any]) -> bool:
    """A promoted lint finding is all that speaks against this test."""
    lint = str(signals.get("lint_promotion") or "")
    return (
        v.get("judged") is not False
        and not v.get("crash_driven")
        and "promoted" in lint
        and "rejected" not in lint  # a high finding
        and v.get("semantic_relevance") != "low"
        and signals.get("ci_parity") in (None, "yes")
        and signals.get("coverage_new_lines") != 0
        and not v.get("spec_contradiction")
    )


def _label(v: dict[str, Any]) -> str:
    """The verdict as its level counts it; ``weak`` proves nothing either way.

    A weak test passed against the app and was rejected only because a mutation
    survived it (#2024) or the flake lint promoted a finding (#2050). That says
    something about the test, not about the app.
    """
    verdict = str(v.get("verdict") or "").lower()
    summary = v.get("signals_summary")
    signals = summary if isinstance(summary, dict) else {}
    stability = signals.get("stability")
    if verdict == "reject" and stability == "stable":
        if signals.get("mutation") == "survived" or _only_lint(v, signals):
            return "weak"
        return verdict
    if verdict in _PASS_VERDICTS and stability == "consistent_fail":
        return "failed"  # it ran and failed each time: a note does not make that a pass
    return "unknown" if verdict == "weak" else verdict


def _level_status(verdicts: list[str]) -> str:
    """passed only if a lane ran and every verdict is a pass; else failed/not_run.

    Conservative: an unknown/non-pass verdict counts as a failure (not silently
    "passed") — honesty over optimism. A ``not_run`` verdict (an AC whose lane
    never executed — e.g. the api app-under-test never booted, #703 follow-up)
    is excluded: it neither passes nor fails the level. A level whose only
    verdicts are ``not_run`` is itself ``not_run``, so the gate downgrades it
    honestly rather than recording a false AC failure.
    """
    ran = [v for v in verdicts if v not in _PROVES_NOTHING]
    if not ran:
        return "not_run"
    return "passed" if all(v in _PASS_VERDICTS for v in ran) else "failed"


def _level_reason(status: str, lane: str, verdicts: list[str]) -> str | None:
    """Why the level has this status; None for a plain pass.

    A failed level MUST carry a reason (the gate flags a gap with no explanation
    as its own violation, missing_reason:<level>).
    """
    weak = verdicts.count("weak")
    if status == "not_run":
        if weak:
            return f"{lane} lane: no test proved the behaviour; {weak} weak test(s) were rejected"
        if verdicts:
            # The lane's tests could not execute against a running app (infra).
            return (
                f"{lane} lane did not execute against a running "
                "app-under-test (infra not_run, not an acceptance failure)"
            )
        return f"no {lane} lane ran in this verify"
    note = f"{weak} weak test(s) not counted" if weak else None
    if status == "failed":
        ran = [v for v in verdicts if v not in _PROVES_NOTHING]
        n_fail = sum(1 for v in ran if v not in _PASS_VERDICTS)
        failed = f"{lane} lane: {n_fail}/{len(ran)} test verdict(s) did not pass"
        return f"{failed}; {note}" if note else failed
    return note


def build_verification_block(
    verdicts: list[dict[str, Any]] | None,
    *,
    target_level: str = DEFAULT_TARGET_LEVEL,
    val3: Any = None,
) -> dict:
    """Build an honest RFC-0006 verification block from a run's verdicts.

    ``verdicts`` is ``findings/verdicts.json``'s ``verdicts`` list (each entry
    carries a ``lane`` and a ``verdict`` of accept/flag/reject). ``val3`` is an
    optional :class:`agents.disposable_target.Val3Outcome` from a real
    disposable-target run (#75): when it ``ran`` VAL-3 reflects the truth
    (passed/failed); otherwise VAL-3 stays ``not_run`` with the honest reason.
    Returns the gate-normalized block: ``{target_level, achieved_level,
    levels[], claim, _gate}`` — ``achieved_level`` is recomputed from what truly
    ran, so it can never overclaim.
    """
    # A test that failed at collection (stamped `failure_kind: import`, #1583) or
    # has no recorded run never executed: even a `flag` proves nothing.
    verdicts = [
        {**v, "verdict": "not_run"} if _never_executed(v) else v
        for v in (verdicts or [])
    ]
    by_level: dict[str, list[str]] = {}
    for v in verdicts:
        if not isinstance(v, dict):
            continue
        level = _level_for_verdict(v)
        if level is None:
            continue
        by_level.setdefault(level, []).append(_label(v))

    levels: list[dict[str, Any]] = []

    # VAL-0 (static): the generated suite executed at all — the toolchain was
    # present and the code was static-sound enough to import/run. Proven when a
    # verdict from something that ACTUALLY RAN was produced; otherwise nothing ran.
    #
    # `bool(verdicts)` was enough until a lane could record a `not_run` verdict
    # for a lane that never executed (#972). A run whose only verdicts are
    # not_run executed nothing, so claiming VAL-0 from their mere presence
    # overclaims on exactly the evidence that says the opposite.
    any_ran = any(
        isinstance(v, dict) and str(v.get("verdict") or "").lower() != "not_run"
        for v in verdicts
    )
    levels.append(
        {
            "level": "VAL-0",
            "status": "passed" if any_ran else "not_run",
            "reason": None
            if any_ran
            else "no tests executed — toolchain/static unproven",
        }
    )

    # VAL-1 / VAL-2 from the lanes that ran.
    for level in ("VAL-1", "VAL-2"):
        lane_verdicts = by_level.get(level, [])
        status = _level_status(lane_verdicts)
        entry: dict[str, Any] = {"level": level, "status": status}
        lane_name = "unit" if level == "VAL-1" else "api/integration/browser"
        if reason := _level_reason(status, lane_name, lane_verdicts):
            entry["reason"] = reason
        levels.append(entry)

    # VAL-3 (effectful against a real disposable host, #75): reflects a genuine
    # disposable-target run when one happened; otherwise an honest not_run.
    if val3 is not None and getattr(val3, "ran", False):
        if getattr(val3, "passed", False):
            levels.append(
                {
                    "level": "VAL-3",
                    "status": "passed",
                    "evidence": "ran against a disposable target (auto-torn-down)",
                }
            )
        else:
            levels.append(
                {
                    "level": "VAL-3",
                    "status": "failed",
                    "reason": getattr(val3, "reason", "VAL-3 commands failed"),
                }
            )
    else:
        levels.append(
            {
                "level": "VAL-3",
                "status": "not_run",
                "reason": (getattr(val3, "reason", "") if val3 is not None else "")
                or "no disposable sandbox target provisioned (RFC-0006 #75); "
                "effectful verification against a real host was not run",
                "risk": "behaviour against a real host/cluster is unverified",
            }
        )

    # When a VAL-3 run was attempted, the run targeted VAL-3 — say so; the gate
    # still recomputes achieved_level from the level statuses (a failed VAL-3
    # caps it back down), so this can't overclaim.
    effective_target = (
        "VAL-3" if (val3 is not None and getattr(val3, "ran", False)) else target_level
    )
    block = {
        "target_level": effective_target,
        # achieved_level is intentionally optimistic here; the gate recomputes the
        # truth from the level statuses below and downgrades any overclaim.
        "achieved_level": effective_target,
        "levels": levels,
    }
    out = _qualify_claim_with_flags(normalize_verification(block), verdicts)
    val3_ran = val3 is not None and getattr(val3, "ran", False)
    return out if any_ran or val3_ran else _fail_closed(out, bool(verdicts))


def _fail_closed(out: dict[str, Any], have_verdicts: bool) -> dict[str, Any]:
    """Zero executed tests is an explicit verdict class, never a level (#1583).

    A genuine VAL-3 run is independent evidence and is left alone by the caller.
    """
    cls = "infra" if have_verdicts else "evaluated_empty"
    out["verdict_class"] = cls
    note = " (collection/environment errors, not code defects)" if have_verdicts else ""
    out["claim"] = (
        f"NOT VERIFIED ({cls}): no test executed{note}. {out.get('claim', '')}".strip()
    )
    return out


def read_verification_block(
    spec_dir: Path | str, *, target_level: str = DEFAULT_TARGET_LEVEL
) -> dict:
    """Build the verification block from a spec's ``findings/verdicts.json``.

    Convenience reader so the completion envelope and the PR-comment report can
    share one source of truth. Best-effort: a missing/unreadable verdicts file
    yields the honest "NOT VERIFIED" block (via the gate). Never raises.
    """
    verdicts: list[dict[str, Any]] | None = None
    try:
        path = Path(spec_dir) / "findings" / "verdicts.json"
        if path.exists():
            doc = json.loads(path.read_text())
            verdicts = doc.get("verdicts") if isinstance(doc, dict) else None
    except (OSError, ValueError):
        verdicts = None
    # A VAL-3 disposable-target run (#75) records its outcome here once (the
    # verify path provisions+runs+tears-down a single time). Reading it keeps
    # this a pure function — no provisioning, no double-run. Absent → not_run.
    val3 = None
    try:
        v3path = Path(spec_dir) / "findings" / "val3_outcome.json"
        if v3path.exists():
            from agents.disposable_target import Val3Outcome

            data = json.loads(v3path.read_text())
            if isinstance(data, dict):
                val3 = Val3Outcome(
                    ran=bool(data.get("ran")),
                    passed=bool(data.get("passed")),
                    reason=str(data.get("reason") or ""),
                )
    except (OSError, ValueError):
        val3 = None
    return build_verification_block(verdicts, target_level=target_level, val3=val3)
