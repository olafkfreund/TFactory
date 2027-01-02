"""Numeric confidence scoring for Evaluator verdicts (#238, epic #232).

The Evaluator emits *categorical* verdicts (accept / reject / flag) plus a
``signals_summary`` per test. That's authoritative but un-thresholdable: a
consumer can't say "only commit tests above 0.8" or rank by trust. This module
derives a deterministic ``confidence`` in [0.0, 1.0] from the same five signals
the verdict was based on, so the number *explains* the category rather than
competing with it.

Design notes:
  - Pure / side-effect-free — mirrors the other Evaluator primitives
    (coverage_delta.py, stability_runner.py …) so it's unit-testable without
    Docker or an LLM.
  - Each signal maps to a sub-score in [0,1]; confidence is their weighted mean,
    **renormalised over the signals actually present**. A browser-lane test with
    coverage "N/A" is therefore not penalised for missing coverage — its weight
    is dropped and the rest are rescaled.
  - The categorical verdict is NOT used as an input (no circular "accept → high
    score"). Rejects score low naturally because a reject is driven by a 0.0
    signal (survived mutant, flaky run, low semantic relevance).

Confidence does not replace the verdict; the Triager still ranks by category
first. It's additive metadata for thresholding, badges (#241) and the Backstage
scorecard (#240).
"""

from __future__ import annotations

import re
from typing import Any

_PYTEST_COLLECTION_ERROR = 2  # pytest exit code: collection error, test never ran

# ─── Weights ────────────────────────────────────────────────────────────
# Sum to 1.0. Mutation is weighted highest because a SURVIVED mutant is the
# strongest evidence an assertion is tautological; semantic/coverage are
# softer. Tunable here in one place.
WEIGHTS = {
    "mutation": 0.30,
    "stability": 0.25,
    "semantic": 0.20,
    "coverage": 0.15,
    "lint": 0.10,
}

# Commit-readiness thresholds over the accepted-tests mean confidence.
READINESS_HIGH = 0.80
READINESS_MEDIUM = 0.60


def _norm(value: object) -> str:
    return str(value).strip().lower() if value is not None else ""


def _mutation_subscore(value: object) -> float | None:
    """killed → kept the mutant out (good); survived → tautological (bad)."""
    v = _norm(value)
    if v in ("killed",):
        return 1.0
    if v in ("survived",):
        return 0.0
    if v in ("no_mutation", "no mutation", "no_mutant"):
        return 0.5  # nothing to mutate — neutral, not evidence either way
    if v == "not_run":
        return None
    if v in ("error", "syntax_error", "timeout"):
        return 0.5
    return None  # missing / unknown → drop from the average


def _stability_subscore(value: object) -> float | None:
    v = _norm(value)
    if v == "stable":
        return 1.0
    if v in ("flaky", "consistent_fail"):
        return 0.0
    if v == "error":
        return 0.4
    return None


def _semantic_subscore(value: object) -> float | None:
    v = _norm(value)
    if v == "high":
        return 1.0
    if v == "medium":
        return 0.5
    if v == "low":
        return 0.0
    return None


def _coverage_subscore(summary: dict) -> float | None:
    """Exercises new lines → 1.0; exercises none → 0.0; N/A (browser) → drop.

    Prefers the explicit ``coverage_new_lines`` count; falls back to the
    ``coverage_delta_pct`` sign when only the percentage is present.
    """
    new_lines = summary.get("coverage_new_lines")
    if isinstance(new_lines, (int, float)) and not isinstance(new_lines, bool):
        return 1.0 if new_lines > 0 else 0.0
    pct = summary.get("coverage_delta_pct")
    if isinstance(pct, (int, float)) and not isinstance(pct, bool):
        return 1.0 if pct > 0 else 0.0
    return None  # "N/A (browser lane)" / missing → drop


def _lint_subscore(value: object) -> float | None:
    """Clean lint → 1.0; promoted/high findings → 0.0; otherwise neutral."""
    if value is None:
        return None
    v = _norm(value)
    if v == "":
        return None
    if any(tok in v for tok in ("no finding", "clean", "none", "no issues")):
        return 1.0
    if any(tok in v for tok in ("reject", "promoted", "high")):
        return 0.0
    return 0.7  # present but benign mediums — slight discount


def compute_confidence(verdict: dict) -> float:
    """Return a deterministic confidence in [0.0, 1.0] for one verdict dict.

    Reads ``signals_summary`` (coverage_new_lines / coverage_delta_pct,
    stability, mutation, lint_promotion) and top-level ``semantic_relevance``.
    Weighted mean over present signals, rounded to 2 dp.
    """
    summary = verdict.get("signals_summary") or {}
    subs = {
        "mutation": _mutation_subscore(summary.get("mutation")),
        "stability": _stability_subscore(summary.get("stability")),
        "semantic": _semantic_subscore(verdict.get("semantic_relevance")),
        "coverage": _coverage_subscore(summary),
        "lint": _lint_subscore(summary.get("lint_promotion")),
    }
    num = 0.0
    den = 0.0
    for key, sub in subs.items():
        if sub is None:
            continue
        w = WEIGHTS[key]
        num += w * sub
        den += w
    if den == 0.0:
        # No usable signals — fall back to a verdict-shaped neutral so the
        # field is always populated.
        base = {"accept": 0.6, "flag": 0.4, "reject": 0.1}.get(
            _norm(verdict.get("verdict")), 0.5
        )
    else:
        base = num / den
    return round(base * _flaky_penalty(summary), 2)


# ─── Flaky-history wiring (#239) ─────────────────────────────────────────
# Cross-run flip-rate is a distinct kind of evidence from the single-run
# signals: a test can pass all 5 this run yet have flipped pass/fail across
# history. Rather than fold it into the weighted mean (which would re-base
# every C1 number), it applies as a *multiplicative penalty* — no history or a
# STABLE classification leaves confidence unchanged; a FLAKY test is discounted
# in proportion to its flip-rate.

# Floor so even a coin-flip test keeps a small, non-zero confidence.
FLAKY_PENALTY_FLOOR = 0.3


def _flaky_penalty(summary: dict) -> float:
    """Return a multiplier in [FLAKY_PENALTY_FLOOR, 1.0] from ``summary.flaky``.

    Only a ``classification == "flaky"`` entry penalises; NEW/STABLE/missing
    return 1.0 (no effect — keeps C1 behaviour intact).
    """
    flaky = summary.get("flaky")
    if not isinstance(flaky, dict):
        return 1.0
    if _norm(flaky.get("classification")) != "flaky":
        return 1.0
    flip = flaky.get("flip_rate")
    flip = (
        float(flip)
        if isinstance(flip, (int, float)) and not isinstance(flip, bool)
        else 0.5
    )
    return max(FLAKY_PENALTY_FLOOR, 1.0 - flip)


# ─── reason provenance (#1195) ───────────────────────────────────────────
# ``reasons`` mixes the judge LLM's prose with lines deterministic code adds or
# substitutes below. Hand-back and triage renderers must show which is which —
# the hand-back printed all of it as "Observed:" and AIFactory's QA Fixer acts
# on it. ``reasons_source`` is index-aligned with ``reasons``; every
# deterministic writer goes through these helpers (enforced by
# tests/test_reason_provenance.py), so an untagged line is the model's.


def add_system_reason(verdict: dict[str, Any], text: str) -> None:
    """Append a deterministic (measured, not model-written) reason line.

    Builds a NEW list rather than appending in place: a verdict is often a
    shallow copy of a judge's entry (the #649 vote merge), and mutating the
    shared list would rewrite that judge's own record too.
    """
    reasons = verdict.get("reasons")
    source = [s for _, s in reason_lines(verdict)]
    verdict["reasons"] = [*(reasons if isinstance(reasons, list) else []), text]
    verdict["reasons_source"] = [*source, "system"]


def set_system_reasons(verdict: dict[str, Any], texts: list[str]) -> None:
    """Replace every reason with deterministic lines (e.g. the #629 classifier)."""
    verdict["reasons"] = list(texts)
    verdict["reasons_source"] = ["system"] * len(texts)


def reason_lines(verdict: dict[str, Any]) -> list[tuple[str, str]]:
    """``(text, "model" | "system")`` per reason line.

    A line with no recorded source is the model's: older runs predate
    ``reasons_source``, and an opinion shown as a fact is the failure this
    exists to prevent — a fact shown as an opinion is the cheaper mistake.
    """
    reasons = verdict.get("reasons")
    if not isinstance(reasons, list):
        return []
    tags = verdict.get("reasons_source")
    tags = tags if isinstance(tags, list) else []
    return [
        (str(r), "system" if i < len(tags) and tags[i] == "system" else "model")
        for i, r in enumerate(reasons)
    ]


def apply_flaky_override(verdict: dict) -> bool:
    """Deterministically demote an ``accept`` of a FLAKY test to ``flag``.

    Cross-run flakiness is authoritative regardless of the LLM's call: a test
    that flips across runs must never silently land. Never upgrades a verdict.
    Returns True if the verdict label was changed.
    """
    summary = verdict.get("signals_summary")
    if not isinstance(summary, dict):
        return False
    flaky = summary.get("flaky")
    if not isinstance(flaky, dict):
        return False
    if _norm(flaky.get("classification")) != "flaky":
        return False
    if _norm(verdict.get("verdict")) != "accept":
        return False
    verdict["verdict"] = "flag"
    add_system_reason(
        verdict,
        f"flaky-history: flip_rate={flaky.get('flip_rate')} over "
        f"{flaky.get('runs')} runs — demoted accept→flag (#239)",
    )
    return True


# ─── consistent_fail reason accuracy (#629) ──────────────────────────────
# The Evaluator's judge LLM produces `reasons` prose per test with no
# deterministic signal telling an import/collection error apart from a
# genuine assertion failure — so for a CONSISTENT_FAIL it sometimes guesses
# "the subject module is not resolvable/importable", even when the test
# actually ran and failed a real assertion. That sends a human chasing a
# phantom import/co-mount bug. ``stability_runner.StabilityResult.failure_kind``
# (#629) classifies the captured pytest output deterministically; this
# applies that classification to the verdict's `reasons`, same pattern as
# ``apply_flaky_override`` above. Never changes the verdict category — a
# consistent_fail stays a reject/flag — only the reason text.


def apply_consistent_fail_reason(
    verdict: dict[str, Any], failure_info: dict[str, Any] | None
) -> bool:
    """Replace ``reasons`` with an accurate, classifier-derived string for a
    ``consistent_fail`` verdict (#629).

    Args:
        verdict: One verdict dict from ``verdicts.json``.
        failure_info: ``{"failure_kind": "import" | "assertion" | "unknown",
        "ran_and_failed": bool, "rerun_count": int}`` derived from the test's
        ``StabilityResult``, or
        ``None`` when stability wasn't computed for this test.

    Returns True if ``reasons`` was replaced. No-ops (returns False) when the
    verdict's stability signal isn't ``consistent_fail``, when there's no
    failure_info, or when the classifier couldn't tell (``"unknown"``) — in
    that last case the LLM's own reason is left alone rather than replaced
    with a non-answer.
    """
    summary = verdict.get("signals_summary")
    if (
        not isinstance(summary, dict)
        or _norm(summary.get("stability")) != "consistent_fail"
    ):
        return False
    if not isinstance(failure_info, dict):
        return False
    if failure_info.get("ran_and_failed"):
        summary["ran_and_failed"] = True  # the AC ledger grades on this (#2004)
    kind = failure_info.get("failure_kind")
    runs = failure_info.get("rerun_count", 3)
    if kind == "assertion":
        reason = (
            f"consistent test failure across {runs} runs — the test executed "
            "and its assertions failed (subject behaviour is wrong), not an "
            "import/collection error"
        )
    elif kind == "test_setup":
        reason = (
            f"consistent test failure across {runs} runs — pytest could not run "
            "the test (missing plugin or fixture): a fault of the test, not of "
            "the app"
        )
    elif kind == "import":
        reason = (
            f"consistent test failure across {runs} runs — the test never "
            "executed: collection failed in the sandbox (import/collection "
            "error)"
        )
    else:
        return False
    # #892: name the actual exception when we captured it. "import/collection
    # error" alone sent every diagnosis to a pod exec to find out WHICH module
    # was missing; the module name turns that into a one-line read.
    detail = failure_info.get("failure_detail")
    if isinstance(detail, str) and detail.strip():
        reason += f" — {detail.strip()}"
    set_system_reasons(verdict, [reason])
    return True


def apply_app_not_healthy_override(
    verdict: dict[str, Any], failure_info: dict[str, Any] | None
) -> bool:
    """Reclassify a reject/flag whose cause is an app-boot failure to ``not_run``.

    A ``failure_kind == "app_not_healthy"`` means the api lane's self-served
    app-under-test never came up in the verify Job, so the endpoint test never
    actually executed against a running app. That's infra, not a wrong subject:
    record it as ``not_run`` so the never-overclaim gate downgrades the level
    honestly (VAL-2 stays not_run) instead of logging a false AC rejection.

    Never touches a genuine ``accept`` (an app that's down can't pass a real
    endpoint test, but stay defensive). Returns True if the label was changed.
    """
    if not isinstance(failure_info, dict):
        return False
    if failure_info.get("failure_kind") != "app_not_healthy":
        return False
    if _norm(verdict.get("verdict")) == "accept":
        return False
    verdict["verdict"] = "not_run"
    add_system_reason(
        verdict,
        "app-under-test never became healthy in the verify sandbox — the "
        "endpoint lane did not execute against a running app (infra not_run, "
        "not an acceptance failure)",
    )
    return True


def apply_environment_override(
    verdict: dict[str, Any], failure_info: dict[str, Any] | None
) -> bool:
    """Reclassify a reject/flag whose cause is an unusable lane environment to
    ``not_run`` (#1344).

    A ``failure_kind == "environment"`` means the test never reached the
    subject because its environment was unusable. Record it as ``not_run`` so
    it never re-enters a hand-back as "the code under test is wrong".

    Never touches a genuine ``accept`` (an unreached test can't be one, but
    stay defensive). Returns True if the label was changed.
    """
    if not isinstance(failure_info, dict):
        return False
    if failure_info.get("failure_kind") != "environment":
        return False
    if _norm(verdict.get("verdict")) == "accept":
        return False
    verdict["verdict"] = "not_run"
    add_system_reason(
        verdict,
        "the lane's environment was unusable — the test never ran "
        "(infra not_run, not an acceptance failure)",
    )
    return True


def apply_harness_import_override(
    verdict: dict[str, Any], failure_info: dict[str, Any] | None
) -> bool:
    """Mark missing test harness libraries as infrastructure failures."""
    if (
        not isinstance(failure_info, dict)
        or failure_info.get("failure_kind") != "import"
    ):
        return False
    detail = failure_info.get("failure_detail")
    if not isinstance(detail, str) or _norm(verdict.get("verdict")) == "accept":
        return False
    match = re.search(
        r"No module named '(requests|httpx|pytest|pytest_cov|pytest_asyncio|coverage)(\.|')",
        detail,
    )
    if not match:
        return False
    verdict["verdict"] = "not_run"
    add_system_reason(
        verdict,
        f"the lane's test harness library '{match.group(1)}' is missing in the "
        "sandbox — the test never executed (infra not_run, not an acceptance failure)",
    )
    return True


def aggregate_confidence(verdicts: list[dict]) -> dict:
    """Run-level rollup over per-verdict confidences.

    Returns ``{count, mean, accepted_count, accepted_mean, commit_readiness}``.
    ``commit_readiness`` is bucketed off the accepted-tests mean (the tests that
    would actually land), falling back to the overall mean when nothing is
    accepted.
    """
    confs = [
        v["signals_summary"]["confidence"]
        for v in verdicts
        if isinstance(v.get("signals_summary"), dict)
        and isinstance(v["signals_summary"].get("confidence"), (int, float))
    ]
    accepted = [
        v["signals_summary"]["confidence"]
        for v in verdicts
        if _norm(v.get("verdict")) == "accept"
        and isinstance(v.get("signals_summary"), dict)
        and isinstance(v["signals_summary"].get("confidence"), (int, float))
    ]
    mean = round(sum(confs) / len(confs), 2) if confs else 0.0
    accepted_mean = round(sum(accepted) / len(accepted), 2) if accepted else 0.0
    basis = accepted_mean if accepted else mean
    if basis >= READINESS_HIGH:
        readiness = "high"
    elif basis >= READINESS_MEDIUM:
        readiness = "medium"
    else:
        readiness = "low"
    return {
        "count": len(confs),
        "mean": mean,
        "accepted_count": len(accepted),
        "accepted_mean": accepted_mean,
        "commit_readiness": readiness,
    }


def enrich_verdicts(
    doc: dict[str, Any],
    flaky_by_test_id: dict[str, Any] | None = None,
    failure_kind_by_test_id: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Mutate ``doc`` in place: stamp flaky history, confidence + run rollup.

    For each verdict, in order:
      1. stamp ``signals_summary.flaky`` from ``flaky_by_test_id`` (#239),
      2. apply the deterministic flaky override (accept→flag for FLAKY tests),
      3. fix the ``reasons`` narrative for a consistent_fail using the
         classifier-derived ``failure_kind_by_test_id`` (#629),
      4. compute ``signals_summary.confidence`` (now flaky-penalised).
    Then add the top-level ``confidence_summary``. Safe on an empty doc and when
    ``flaky_by_test_id`` / ``failure_kind_by_test_id`` are None (then behaves
    exactly like C1). Returns ``doc``.
    """
    flaky_by_test_id = flaky_by_test_id or {}
    failure_kind_by_test_id = failure_kind_by_test_id or {}
    verdicts = doc.get("verdicts")
    if not isinstance(verdicts, list):
        return doc
    for v in verdicts:
        if not isinstance(v, dict):
            continue
        summary = v.get("signals_summary")
        if not isinstance(summary, dict):
            summary = {}
            v["signals_summary"] = summary
        test_id = v.get("test_id")
        test_id = test_id if isinstance(test_id, str) else None
        flaky = flaky_by_test_id.get(test_id) if test_id is not None else None
        if isinstance(flaky, dict):
            summary["flaky"] = flaky
        apply_flaky_override(v)
        failure_info = (
            failure_kind_by_test_id.get(test_id) if test_id is not None else None
        )
        # Only pytest exit 2 (collection error) proves the test never executed;
        # an exit-1 ImportError was raised while a test ran.
        if (
            isinstance(failure_info, dict)
            and failure_info.get("failure_kind") == "import"
            and failure_info.get("returncode") == _PYTEST_COLLECTION_ERROR
        ):
            summary["failure_kind"] = "import"
        apply_consistent_fail_reason(v, failure_info)
        # Infra override (app never booted) wins over the categorical verdict:
        # reject/flag -> not_run so the gate treats it as lane-not-run, not a
        # false AC failure. Applied after the reason fix so its note survives.
        apply_app_not_healthy_override(v, failure_info)
        # Same reasoning, different cause: a missing lane env var (#1344) also
        # means the test never contacted the subject — infra not_run, not a
        # false AC failure. Applied after the two above for the same reason.
        apply_environment_override(v, failure_info)
        apply_harness_import_override(v, failure_info)
        summary["confidence"] = compute_confidence(v)
    doc["confidence_summary"] = aggregate_confidence(verdicts)
    return doc
