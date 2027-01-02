"""Triager agent — Task 8, issue #9 + Task 11, issue #27.

Final agent in the six-agent TFactory pipeline:

    Planner → Gen-Functional → Executor → Evaluator → Triager

Reads ``findings/verdicts.json`` (written by the Evaluator), wraps
each entry as a TriageCandidate, filters out rejects, dedups + ranks,
renders triage_report.{md,json}, then invokes the git_writer +
pr_comment helpers (both DRY-RUN by default for safety — production
opts in via env flags).

Per CLAUDE.md: "NO automatic pushes to GitHub - user controls when
to push". Real-run defaults are off; the operator flips them per
deployment.

The catalog-aware path (v0.2) reads the tests catalog at Triager start,
derives intent, branches UPDATE vs CREATE (SKIP for operator_locked),
and mutates the catalog on a successful run.
"""

from __future__ import annotations

import asyncio
import json
import logging as _logging
import os
import traceback
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

from agents import committed_env, source_identity

# Single source of truth for the completion-envelope schema version (#360),
# derived from the vendored JSON schema's ``$id`` so the Python literal and the
# published contract can never silently drift. Imported at module scope (unlike
# the other lazy ``agents.*`` imports below) because the value is bound to a
# module-level constant used when building every completion envelope.
from agents.completion_envelope import (
    CompletionEnvelope,
    CompletionEvidence,
)
from agents.confidence import add_system_reason
from agents.deploy_policy import missing_deploy_proof
from agents.handback.rerun import _git_head
from agents.run_guard import ceiling_exceeded
from agents.source_suite import (
    generated_path_conflicts,
    pinned_revision,
    required_suites,
)
from agents.workspace_status import (
    anchor_stage_task,
    now_iso,
    read_status,
    truthy,
    write_status_patch,
)
from repo_ref import is_github, project_of

_triage_log = _logging.getLogger(__name__)


# ─── Task 11: per-candidate catalog decision ───────────────────────────


@dataclass(frozen=True)
class CandidateDecision:
    """Catalog-aware decision for one TriageCandidate (Task 11 / #27).

    Produced by ``_decide_catalog_intent`` after consulting the tests
    catalog via ``lookup_by_ac``.

    Attributes:
        intent: One of ``"create"``, ``"update"``, or ``"skip"``.
        update_target_file: Repo-relative path of the existing test file
            when ``intent == "update"``.  ``None`` otherwise.
        skip_reason: Human-readable reason for ``intent == "skip"``,
            e.g. ``"operator_locked"``.  ``None`` otherwise.
        derived_test_file: For ``intent == "create"``, the framework-
            conventional path for the new test file.  May be ``None``
            when the framework is unknown.
    """

    intent: Literal["create", "update", "skip"] = "create"
    update_target_file: str | None = None
    skip_reason: str | None = None
    derived_test_file: str | None = None


# ─── Task 11: catalog IO helpers ───────────────────────────────────────


def _load_catalog_from_spec(spec_dir: Path):
    """Load tests_catalog from ``spec_dir/context/tests_catalog.json``.

    Returns a ``TestsCatalog`` when the file exists and parses, or
    ``None`` when absent (v0.1-style run — every candidate is CREATE
    with no catalog mutation).

    Logs and returns ``None`` on parse failure rather than raising, to
    keep the Triager's happy path unaffected by a corrupt catalog file.
    """
    catalog_path = spec_dir / "context" / "tests_catalog.json"
    if not catalog_path.exists():
        return None
    try:
        from tests_catalog import TestsCatalog

        raw = json.loads(catalog_path.read_text(encoding="utf-8"))
        return TestsCatalog.from_dict(raw)
    except Exception as exc:  # noqa: BLE001
        _triage_log.warning(
            "triager: could not parse tests_catalog.json — falling back to v0.1 (all CREATE): %s",
            exc,
        )
        return None


# ─── Task 11: lookup_by_ac + intent decision (commit 2) ────────────────


def _extract_candidate_ac(candidate) -> str:
    """Extract the AC string from a TriageCandidate for catalog lookup.

    The rationale field of the verdict dict carries the AC reference
    (e.g. ``"AC#1: login sets 24h expiry"``).  Returns ``""`` when
    the rationale is absent or empty — the caller treats that as a
    no-match, forcing CREATE intent.
    """
    rationale = candidate.verdict.get("rationale") or ""
    if not rationale:
        # Fallback: check the reasons list for an "AC#" prefix
        reasons = candidate.verdict.get("reasons") or []
        for r in reasons:
            if isinstance(r, str) and r.strip().startswith("AC"):
                return r.strip()
    return str(rationale).strip()


def _decide_catalog_intent(candidate, catalog) -> CandidateDecision:
    """Decide CREATE / UPDATE / SKIP for *candidate* against *catalog*.

    Args:
        candidate: A ``TriageCandidate`` (accepted or flagged).
        catalog: A ``TestsCatalog`` or ``None``.  When ``None`` every
            candidate is CREATE (v0.1 backward-compat path).

    Returns:
        A ``CandidateDecision`` with the appropriate intent fields set.

    Policy (from design doc, §"Update-vs-create policy"):
    - ``catalog is None``          → CREATE (no catalog at all)
    - ``len(matches) == 0``        → CREATE (no existing test)
    - ``matches[0].operator_locked`` → SKIP (operator pinned)
    - ``len(matches) == 1``        → UPDATE (clear single match)
    - ``len(matches) > 1``         → UPDATE on most-recent + warn
    """
    if catalog is None:
        return CandidateDecision(intent="create")

    from tests_catalog import lookup_by_ac

    candidate_ac = _extract_candidate_ac(candidate)
    matches = lookup_by_ac(catalog, candidate_ac) if candidate_ac else []

    if not matches:
        return CandidateDecision(intent="create")

    # Operator-locked check comes BEFORE the single/multi split so that
    # a locked entry always wins, even when it's the only match.
    if matches[0].operator_locked:
        return CandidateDecision(
            intent="skip",
            skip_reason="operator_locked",
        )

    if len(matches) > 1:
        _triage_log.warning(
            "triager: catalog ambiguity — %d entries match AC %r for "
            "candidate %r; picking most-recent entry as UPDATE target",
            len(matches),
            candidate_ac,
            candidate.test_id,
        )
        best = max(matches, key=lambda e: e.generated_at)
    else:
        best = matches[0]

    return CandidateDecision(
        intent="update",
        update_target_file=best.test_file,
    )


# ─── Task 11: framework-conventional path derivation (commit 3) ────────

# Fallback extension map when the framework registry cannot be loaded.
_FRAMEWORK_EXTENSION_FALLBACK: dict[str, str] = {
    "playwright": ".spec.ts",
    "jest": ".test.ts",
    "pytest": ".py",
}


def _derive_create_path(test_id: str, framework: str) -> str:
    """Derive the conventional test-file path for a new test.

    Consults the framework registry's ``test_path_conventions`` to pick
    the first pattern, replaces the glob wildcards with the test_id,
    and returns a repo-relative path string.

    Falls back to a sensible default when the framework is unknown or
    the registry is unavailable (e.g. in test environments without the
    ``frameworks/`` directory).

    Args:
        test_id: The test identifier (e.g. ``"ac1-login-flow"``).
        framework: Framework name string (e.g. ``"playwright"``).

    Returns:
        A repo-relative path string like ``"tests/e2e/ac1-login-flow.spec.ts"``.
    """
    try:
        from framework_registry.loader import get_descriptor

        desc = get_descriptor(framework)
        if desc.test_path_conventions:
            # Take the first convention pattern.
            pattern = desc.test_path_conventions[0]
            # Strip glob wildcards to get the directory prefix.
            # e.g. "tests/e2e/**/*.spec.ts" → dir="tests/e2e", ext=".spec.ts"
            # e.g. "tests/**/test_*.py"     → dir="tests",     ext=".py"
            # e.g. "**/*.test.ts"           → dir="",           ext=".test.ts"
            import posixpath

            parts = pattern.replace("\\", "/").split("/")
            dir_parts = [p for p in parts[:-1] if p and p != "**"]
            filename_pattern = parts[-1]
            # Extract extension from the filename glob
            if "." in filename_pattern:
                ext = filename_pattern[filename_pattern.rindex(".") :]
            else:
                ext = _FRAMEWORK_EXTENSION_FALLBACK.get(framework, ".py")
            dir_prefix = "/".join(dir_parts) if dir_parts else "tests"
            return posixpath.join(dir_prefix, f"{test_id}{ext}")
    except Exception as exc:  # noqa: BLE001
        # Registry unavailable (expected in test envs without frameworks/) or
        # a malformed convention pattern — fall back below, but leave a trail.
        _triage_log.debug(
            "could not derive create-path from registry for %r/%r: %s — using extension fallback",
            test_id,
            framework,
            exc,
        )

    # Fallback: derive from known extensions
    ext = _FRAMEWORK_EXTENSION_FALLBACK.get(framework, ".py")
    return f"tests/{test_id}{ext}"


# ─── Task 11: catalog mutation (commit 5) ──────────────────────────────


def _mutate_catalog(
    catalog,
    candidates,
    decisions: dict[str, CandidateDecision],
    generated_by_task: str,
    now_ts: str,
) -> TestsCatalog | None:
    """Apply UPDATE / CREATE decisions to *catalog* and return a new catalog.

    Per the design doc policy:
    - UPDATE: bump generation_version; refresh generated_at + last_verdict
    - CREATE: append a new CatalogEntry
    - SKIP (operator_locked): leave entry untouched
    - REJECT candidates: not in decisions dict → no catalog mutation

    Args:
        catalog: The current ``TestsCatalog`` (may be ``None`` for v0.1
            runs — returns ``None`` in that case so the caller skips
            save_catalog).
        candidates: All TriageCandidates (accept + flag only — rejects
            are already excluded from decisions).
        decisions: Mapping test_id → CandidateDecision from the intent
            derivation step.
        generated_by_task: Spec-ID to record in new catalog entries.
        now_ts: ISO-8601 UTC timestamp string to use for generated_at.

    Returns:
        An updated ``TestsCatalog``, or ``None`` when *catalog* is
        ``None`` (v0.1 flow — no catalog file at all).
    """
    if catalog is None:
        return None

    from tests_catalog import CatalogEntry, TestsCatalog

    # Build a mutable list so we can update in place.
    entries: list = list(catalog.tests)

    # Index existing entries by test_file for O(1) UPDATE lookup.
    file_index: dict[str, int] = {e.test_file: i for i, e in enumerate(entries)}

    for c in candidates:
        decision = decisions.get(c.test_id)
        if decision is None:
            continue  # reject or unprocessed

        if decision.intent == "skip":
            # operator_locked — leave the catalog entry untouched
            continue

        verdict_label = c.verdict_label

        if decision.intent == "update" and decision.update_target_file:
            idx = file_index.get(decision.update_target_file)
            if idx is not None:
                old = entries[idx]
                # Frozen dataclass — replace with new instance
                entries[idx] = CatalogEntry(
                    test_id=old.test_id,
                    test_file=old.test_file,
                    framework=old.framework,
                    lane=old.lane,
                    language=old.language,
                    covers_acs=old.covers_acs,
                    generated_at=now_ts,
                    generated_by_task=old.generated_by_task,
                    last_verdict=verdict_label,
                    browsers_tested=old.browsers_tested,
                    target_ref=old.target_ref,
                    operator_locked=old.operator_locked,
                    generation_version=old.generation_version + 1,
                )

        elif decision.intent == "create":
            test_file = decision.derived_test_file or c.test_file
            # Avoid duplicate entries if the same test appears twice
            if test_file not in file_index:
                verdict_dict = c.verdict
                framework = verdict_dict.get("framework") or "pytest"
                language = verdict_dict.get("language") or "python"
                lane_str = verdict_dict.get("lane") or "unit"
                new_entry = CatalogEntry(
                    test_id=c.test_id,
                    test_file=test_file,
                    framework=framework,
                    lane=lane_str,
                    language=language,
                    covers_acs=tuple(verdict_dict.get("covers_acs") or []),
                    generated_at=now_ts,
                    generated_by_task=generated_by_task,
                    last_verdict=verdict_label,
                    generation_version=1,
                )
                entries.append(new_entry)
                file_index[test_file] = len(entries) - 1

    return TestsCatalog(
        version=catalog.version,
        updated_at=now_ts,
        tests=tuple(entries),
    )


# ─── Workspace helpers ─────────────────────────────────────────────────


# ─── Workspace helpers — shared via agents.workspace_status (#451).
# Thin module-local aliases keep the existing call sites unchanged; _now_iso /
# _read_status delegate straight to the shared implementation. _truthy aliases
# the shared env-truthiness check. _write_status_patch reuses the shared core
# write (which also emits the stage event) and then layers the Triager-specific
# terminal-status completion callbacks on top.
_now_iso = now_iso


def _read_status(spec_dir: Path) -> dict:
    return read_status(spec_dir)


# Terminal statuses the Triager can land on. A completion callback fires once
# the task reaches any of these (the shared write_status_patch notifies).
_TERMINAL_STATUSES = frozenset({"triaged", "triaged_empty", "triager_failed"})


def _triaged_empty_warnings(
    final_status: str,
    accepted_count: int,
    flagged_count: int,
    rejected_count: int,
    ac_summary: object,
) -> list[str]:
    """Loud diagnostics for a hollow verdict (#729).

    A 100% rejection can indicate a systematic failure such as the wrong build
    tree (#742), a collection/import error, or a harness mismatch. Surface
    that and all-unverified AC fidelity in status.json.
    """
    warnings: list[str] = []
    if (
        final_status == "triaged"
        and rejected_count > 0
        and accepted_count == 0
        and flagged_count == 0
    ):
        warnings.append(
            f"100% rejection: all {rejected_count} generated tests were rejected. "
            "Inspect their evaluation output for product failures or systematic "
            "issues such as the wrong build tree, collection/import errors, or "
            "a harness mismatch."
        )
    if (
        isinstance(ac_summary, dict)
        and ac_summary.get("total")
        and not ac_summary.get("verified")
    ):
        lost = ac_summary.get("lost_tests")
        failing = ac_summary.get("failing_tests")
        if failing:
            why = f"; {failing} test(s) ran and failed in every run."
        elif lost:
            why = f"; {lost} planned test(s) were never generated."
        else:
            why = " — no committed test exercises any acceptance criterion."
        warnings.append(
            f"0/{ac_summary.get('total')} acceptance criteria verified{why}"
        )
    return warnings


def _write_status_patch(spec_dir: Path, **fields: object) -> None:
    # Shared core: merge + persist + emit the "triager" stage event (#95).
    write_status_patch(spec_dir, "triager", **fields)
    # Re-read the merged document for the terminal-status callbacks below.
    status = _read_status(spec_dir)
    # Terminal-only hooks (the completion event is sent by write_status_patch).
    if fields.get("status") in _TERMINAL_STATUSES:
        # Best-effort TFactory→AIFactory correction hand-back (#185 / epic #182).
        # Prepares findings/handback_request.{md,json} when the run has failures;
        # sends to AIFactory only with TFACTORY_HANDBACK_SEND=1. Never raises.
        from agents.handback.trigger import maybe_handback

        maybe_handback(spec_dir)
        # Best-effort per-component test-quality fact to Backstage (#240).
        # No-op unless TFACTORY_BACKSTAGE_TECHINSIGHTS_URL is set; never raises.
        try:
            from agents.backstage_integration import maybe_emit_backstage

            maybe_emit_backstage(spec_dir, status)
        except Exception:  # noqa: BLE001 — emitting must never break the run
            _triage_log.debug(
                "triager: best-effort Backstage emit failed (degraded)",
                exc_info=True,
            )
        # Best-effort test-result docs via the vendored docs-emit core (#341).
        # No-op unless TFACTORY_DOCS_EMIT is set; publishes under the plan's
        # correlation_key so the run's results resolve next to the plan it
        # verifies (verify → docs). Never raises.
        try:
            from agents.docs_emit_trigger import maybe_emit_docs

            maybe_emit_docs(spec_dir, status)
        except Exception:  # noqa: BLE001 — emitting must never break the run
            _triage_log.debug(
                "triager: best-effort docs emit failed (degraded)",
                exc_info=True,
            )


# ─── Mode resolution: dry-run vs real ─────────────────────────────────


_truthy = truthy


def _git_writer_dry_run() -> bool:
    """Default ON (dry). Operator sets TFACTORY_TRIAGER_GIT_WRITE=1 to
    actually commit to the AIFactory branch."""
    return not _truthy(os.environ.get("TFACTORY_TRIAGER_GIT_WRITE"))


def _pr_comment_dry_run() -> bool:
    """Default ON (dry). Operator sets TFACTORY_TRIAGER_PR_COMMENT=1 to
    actually post (GitHub comment or GitLab merge request note)."""
    return not _truthy(os.environ.get("TFACTORY_TRIAGER_PR_COMMENT"))


def _pr_status_dry_run() -> bool:
    """Default ON (dry). Operator sets TFACTORY_PR_STATUS=1 to actually publish
    the quality-gate commit status (WS1)."""
    return not _truthy(os.environ.get("TFACTORY_PR_STATUS"))


def _harvest_enabled() -> bool:
    """Default ON. Promote high-confidence accepts into the reusable template
    library. Writing template files into ``<project>/.tfactory/templates/`` is
    low-risk, so this is on by default; set TFACTORY_TRIAGER_HARVEST=0 to skip."""
    env_val = os.environ.get("TFACTORY_TRIAGER_HARVEST")
    return env_val is None or _truthy(env_val)


def _harvest_global() -> bool:
    """Also write harvested templates to the cross-project global library at
    ``~/.tfactory/templates/``. Opt-in via TFACTORY_TRIAGER_HARVEST_GLOBAL=1."""
    return _truthy(os.environ.get("TFACTORY_TRIAGER_HARVEST_GLOBAL"))


# ─── Completion callback (#85) ──────────────────────────────────────────
# When the Triager reaches a terminal status, optionally notify a watcher so
# the /tfactory-watch round-trip needs no polling. Both channels are OFF by
# default (consistent with the "no automatic side-effects" policy) and are
# strictly best-effort — a missing/failing target must never affect the run.


def _completion_webhook_url() -> str | None:
    """Webhook URL POSTed on completion. Opt-in via TFACTORY_COMPLETION_WEBHOOK."""
    url = (os.environ.get("TFACTORY_COMPLETION_WEBHOOK") or "").strip()
    return url or None


def _completion_sentinel_enabled() -> bool:
    """Write findings/COMPLETED.json on completion. Opt-in via
    TFACTORY_COMPLETION_SENTINEL=1 — a same-host watcher can stat it."""
    return _truthy(os.environ.get("TFACTORY_COMPLETION_SENTINEL"))


# ─── Normalized completion-event envelope (#198, Factory PARR-spine) ─────
# v1 of the cross-service completion envelope. AIFactory / PFactory / TFactory
# all emit this shape so a watcher (CFactory) consumes one schema. The spine
# correlation key is the GitHub issue number threaded end-to-end. See
# docs/completion-event-envelope.md for the contract.
# Envelope grew additively in #282 (CloudEvents-core + id + W3C trace context).
# Mirrors AIFactory's #466 upgrade field-for-field so the two producers emit a
# parity envelope the CFactory collector can treat uniformly. The additive
# fields are built in agents/completion_envelope.py (testable in isolation).
# ``_COMPLETION_SCHEMA_VERSION`` is the shared single-source-of-truth constant
# imported at the top of this module from agents/completion_schema.py (#360).


def _int_or_none(value: object) -> int | None:
    """A count, or None when the key was absent/unparseable.

    Deliberately NOT ``int(x or 0)``: absent is not the same measurement as
    zero, and #1253's rule turns on exactly that distinction.
    """
    if isinstance(value, bool) or not isinstance(value, int | str):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _zero_tests_verdict(status: dict[str, Any]) -> tuple[str, str] | None:
    """#1253 — the ``(outcome, halt_reason)`` for a verify that generated 0 tests.

    ``None`` when the rule does not apply.

    A measurement of ZERO must not render as a pass. ``no_evidence`` catches a
    ``triaged`` with no verdicts, but it cannot see the stage before it: a run
    whose GENERATION produced nothing has no verdicts to be missing, and lands
    on a terminal status that reads clean.

    A blanket failure on 0 would be a false-refusal generator — there ARE
    legitimate zeros (a spec with nothing to verify; a lane deliberately not
    run). So the rule keys on whether the run STATED a reason, following the
    ``{"status": "skipped", "reason": ...}`` convention ``dependency_review``
    already uses:

      0 tests + a stated reason -> ``empty``, with the skip named on the wire.
      0 tests + no reason       -> ``failure``. Generation silently produced
                                   nothing. Nothing was tested, and that is not
                                   a pass — the same thing ``copilot-pr-test.yml``
                                   says of a job that skipped.

    Neither is ``success``, and the two are distinguishable from each other. No
    new ``outcome`` token is minted: consumers already read ``empty`` and
    ``failure``, and one they do not know is one more thing rendered as a
    plausible pass.

    A run that never recorded ``tests_generated`` is NOT treated as zero —
    absent is not the same measurement as zero, and ``no_evidence`` covers the
    verdict-free case on its own.
    """
    if (
        status.get("source_suites_passed")
        or _int_or_none(status.get("tests_generated")) != 0
    ):
        return None
    reason = status.get("verify_skip_reason")
    if isinstance(reason, str) and reason.strip():
        halt_reason = "zero_tests: " + f"skipped — {reason.strip()}"
        return "empty", halt_reason
    halt_reason = (
        "zero_tests: verify generated 0 tests and stated no reason; "
        "nothing was tested, which is not a pass"
    )
    return "failure", halt_reason


def _delivery_error(git_writer: object) -> str | None:
    """#1260 — the error from a git write that was ATTEMPTED and FAILED.

    ``None`` when the accepted tests were delivered, when the write was a
    declared dry-run (``ok`` stays true and ``dry_run: true`` is recorded on the
    same summary), or when there was nothing to write.

    This is the single reconciliation point between ``git_writer.ok`` and the
    counts reported three fields away from it. Before it existed, a run whose
    checkout failed still reported ``committed_count: 5`` — a POSITIVE count for
    work that reached no branch, which is the one shape a reader never doubts.
    """
    if not isinstance(git_writer, dict):
        return None
    if git_writer.get("ok") is False:
        return str(git_writer.get("error") or "git write failed")[:300]
    return None


def _delivered_paths(git_writer: dict[str, Any]) -> frozenset[str]:
    """What the writer put on the branch: nothing on a dry run or a skip (#2053)."""
    if git_writer.get("ok") is not True or git_writer.get("dry_run"):
        return frozenset()
    return frozenset(git_writer.get("committed_paths") or ())


def _not_delivered_reason(git_writer: dict[str, Any]) -> str | None:
    """Why no write ran; None when one did, or failed (that is delivery_error)."""
    if git_writer.get("skipped"):
        return str(git_writer.get("reason") or "the write was skipped")[:300]
    return "dry run" if git_writer.get("dry_run") else None


def _delivery_verdict(status: dict[str, Any]) -> tuple[str, str] | None:
    """#1260 — the ``(outcome, halt_reason)`` for a run whose delivery failed.

    ``None`` when the rule does not apply. A verify that accepted tests and then
    failed to commit them did not deliver; its terminal outcome must not read as
    a clean verification. As with #1253 we do NOT rewrite TFactory's internal
    ``status`` (the state machine + handback read it) and we mint no new outcome
    token — consumers already render ``failure``.
    """
    error = _delivery_error(status.get("git_writer"))
    if not error:
        return None
    # committed_count is the fallback for a status.json written before the
    # pair existed, where it still carried the ACCEPT count.
    accepted = (
        _int_or_none(status.get("accepted_count"))
        or _int_or_none(status.get("committed_count"))
        or 0
    )
    # Literal-first concatenation (as `zero_tests` writes it): the #1247
    # gate-honesty registry reads the rule name out of this string by AST, and
    # an f-string would hide the rule from the scan that demands a refusal proof.
    halt_reason = "delivery_failed: " + (
        f"{accepted} accepted test(s) were not committed — {error}"
    )
    return "failure", halt_reason


def _status_verdict(
    status_value: str | None,
    evidence: CompletionEvidence,
    status: dict[str, Any],
) -> tuple[str, str | None]:
    """The normalized ``(outcome, halt_reason)`` from the spec's own status.

    The first applicable rule keeps its reason.

    RFC-0001a evidence gate: a verify may only report a success OUTCOME if it
    produced real verdicts. A "triaged" with zero verdicts evaluated nothing —
    downgrade the normalized ``outcome`` to failure with a ``no_evidence``
    reason so no consumer renders it green. We do NOT rewrite TFactory's
    internal ``status`` (its state machine + handback read it) and we
    deliberately do NOT treat all-flagged as a failure — ``flag`` means "needs
    human attention" by design and drives the handback loop, which is a valid
    non-failure outcome.

    Then #1701 ``product_failed``, for a triaged run whose verdicts were all
    rejects.

    Then #2018 ``not_run``: a run with generated tests that never ran.

    Then #1253 ``zero_tests`` (see :func:`_zero_tests_verdict`), which catches
    the stage before: a run whose GENERATION produced nothing has no verdicts to
    be missing, so ``no_evidence`` cannot see it.

    Then #1260 ``delivery_failed`` (see :func:`_delivery_verdict`), which catches
    the stage AFTER: a run that accepted tests and then failed to commit them has
    verdicts and non-zero counts, so neither rule above can see it.
    """
    if status.get("source_suites_failed"):
        return "failure", "source_suite_failed: required test suite did not pass"
    if status_value == "triaged":
        accepted = evidence["accepted"] - int(status.get("source_suites_passed") or 0)
        flagged = evidence["flagged"]
        rejected = evidence["rejected"]
        if max(evidence["verdicts"], accepted, flagged, rejected) <= 0:
            halt_reason = "no_evidence: verify produced no verdicts"
            return "failure", halt_reason
        if accepted + flagged == 0 and rejected > 0:
            halt_reason = (
                "product_failed: "
                + f"{rejected} generated tests failed against the product"
            )
            return "failure", halt_reason
    not_run = int(status.get("not_run_count") or 0)
    if not_run and status_value in ("triaged", "triaged_empty"):
        # #2018: what the other tests proved does not cover these.
        return "failure", f"not_run: {not_run} generated tests did not run"
    outcome = _outcome_for_status(status_value)
    if outcome == "failure":
        # zero_tests only ever refuses; it never softens a status that already
        # failed on its own.
        return outcome, None
    return _zero_tests_verdict(status) or _delivery_verdict(status) or (outcome, None)


def _outcome_for_status(status_value: str | None) -> str:
    """Map a terminal TFactory status to a normalized coarse outcome."""
    if status_value == "triaged":
        return "success"
    if status_value == "triaged_empty":
        return "empty"
    return "failure"


def _correlation_issue_number(status: dict, source: dict) -> int | str | None:
    """The issue identifier threading the PARR spine end-to-end.

    Read from status.json or source.json (populated by the PFactory pickup
    contract, #193). Returns None until a run carries one.
    """
    for src in (status, source):
        raw = src.get("issue_number")
        if raw is None:
            raw = src.get("correlation_id")
        if raw is None:
            # AIFactory's spec_ingest handoff nests the origin issue under
            # `aifactory.github_issue` (task_control); read it too (#964).
            ai = src.get("aifactory")
            if isinstance(ai, dict):
                raw = ai.get("github_issue")
        if raw is None:
            continue
        # Factory#3774: a decimal id stays an int on the wire (unchanged bytes);
        # a tracker key such as PROJ-123 is carried as the string it is.
        if isinstance(raw, bool):
            return None
        if isinstance(raw, int):
            return raw
        text = str(raw).strip()
        if text.isascii() and text.isdigit():
            return int(text)
        return text or None
    return None


def _contract_correlation_key(spec_dir: Path) -> str | None:
    """The explicit ``correlation_key`` from an RFC-0002 contract, if present (#249).

    This is the cross-factory shared key PFactory minted; preferring it keeps
    the completion event and the hand-back reconciled on one identifier.
    """
    try:
        from agents.task_contract import read_task_contract

        contract = read_task_contract(spec_dir) or {}
        key = contract.get("correlation_key")
        return key.strip() if isinstance(key, str) and key.strip() else None
    except Exception:  # noqa: BLE001 — never break completion on a contract read
        return None


def _source_repo(source: dict[str, Any]) -> str | None:
    """The source repo reference from source.json: ``owner/repo`` for GitHub,
    ``<provider>:<slug>`` otherwise (RFC-0020 §3.5). None when unknown (#1775).

    The PFactory pickup path writes the reference as ``repo`` (no provider
    split), so it is taken as given, as the completion envelope's ``repo`` does.
    """
    slug = source.get("repo_slug")
    if not slug:
        repo = source.get("repo")
        return str(repo) if repo else None
    provider = source.get("provider")
    return f"{provider}:{slug}" if provider and provider != "github" else str(slug)


_MAX_KEY_LEN = 128  # AIFactory/CFactory correlation_key column width


def _synthetic_key(
    spec_dir: Path, spec_id: str, status: dict[str, Any], source: dict[str, Any]
) -> str | None:
    """``tf-<project_id>:<spec_id>`` (#1972, AIFactory#1972).

    Spec ids repeat across projects, so the project id scopes the key. It comes
    from ``status.json`` or ``source.json`` first; only the workspaces layout
    (``workspaces/<project_id>/specs/<spec_id>``) may fall back to the
    directory name. Any other layout (a registered project's
    ``<path>/.tfactory/specs/<id>``, a worktree copy) with no id gives no key,
    never ``tf-.tfactory:<id>``. Also None over the 128-char column: never
    truncate. Logs carry no ids (untrusted text, no sanitizer in the backend).
    """
    project_id = status.get("project_id") or source.get("project_id")
    if not project_id:
        specs = spec_dir.parent
        if specs.name == "specs" and specs.parent.parent.name == "workspaces":
            project_id = specs.parent.name
    if not project_id:
        _triage_log.warning("no project id for a synthetic correlation key; none set")
        return None
    key = f"tf-{project_id}:{spec_id}"
    if len(key) > _MAX_KEY_LEN:
        _triage_log.warning(
            "synthetic correlation key is %d chars (max %d); none set",
            len(key),
            _MAX_KEY_LEN,
        )
        return None
    return key


def _correlation_key(spec_dir: Path, status: dict, source: dict) -> str | None:
    """The RFC-0001 shared correlation key. Precedence (#249):
    RFC-0002 contract ``correlation_key`` → ``<repo>#<issue>`` (only when the
    repo is known; a bare issue number is never emitted, #1467) → synthetic
    ``tf-<project_id>:<spec_id>`` (:func:`_synthetic_key`; None if too long)."""
    contract_key = _contract_correlation_key(spec_dir)
    if contract_key:
        return contract_key
    # A build-only handoff keeps its key in source.json (no task_contract.json).
    handoff_key = source.get("correlation_key")
    if isinstance(handoff_key, str) and handoff_key.strip():
        return handoff_key.strip()
    issue = _correlation_issue_number(status, source)
    repo = _source_repo(source)
    if issue is not None and repo:
        return f"{repo}#{issue}"
    spec_id = status.get("spec_id") or source.get("spec_id") or spec_dir.name
    return _synthetic_key(spec_dir, spec_id, status, source)


def _completion_result_summary(status: dict) -> dict[str, Any]:
    """Service-specific result counts for the envelope (absent keys omitted)."""
    keys = (
        # #1260: `accepted_count` is what triage accepted; `committed_count` is
        # what actually landed. They differ exactly when delivery failed.
        "accepted_count",
        "committed_count",
        "flagged_count",
        "rejected_count",
        "not_run_count",
        "source_suites_passed",
        "source_suites_failed",
        "verdicts_count",
        "dedup_collision_count",
        # Judge majority-vote split summary (#649 calibration hook); present
        # only when the evaluator ran best-of-N (TFACTORY_VERDICT_VOTES > 1).
        "verdict_vote",
    )
    return {k: status[k] for k in keys if k in status}


def _completion_evidence(status: dict[str, Any]) -> CompletionEvidence:
    """The verdict counts `_status_verdict` judges, read from status.json."""
    _verdicts = int(status.get("verdicts_count") or 0)
    return {
        "proof_kind": "tests",
        "verdicts": _verdicts,
        # #1260: the accept count, which is what "did this evaluate anything"
        # asks. `committed_count` now reads 0 when delivery failed, and a
        # delivery failure must not be laundered into `no_evidence`.
        "accepted": int(
            status.get("accepted_count") or status.get("committed_count") or 0
        ),
        "flagged": int(status.get("flagged_count") or 0),
        "rejected": int(status.get("rejected_count") or 0),
    }


def _build_completion_envelope(  # noqa: PLR0915 - one field per line of the event
    spec_dir: Path,
    status: dict,
    *,
    archived: bool = False,
    identity_spec_dir: Path | None = None,
) -> CompletionEnvelope:
    """Build the v1 normalized completion-event envelope (#198).

    The flat #85 fields (``task_id``, ``project_id``, ``status``, ``phase``,
    ``updated_at``) are retained for backward-compat; the normalized header
    (``schema_version``, ``event``, ``service``, ``correlation_id``,
    ``outcome``) plus repo/branch context + a result summary sit on top.
    """
    from agents.completion_envelope import cloudevents_fields
    from usage import usage_block_from_status

    source = _load_source_meta(spec_dir, identity_spec_dir)
    status_value = status.get("status")
    issue_number = _correlation_issue_number(status, source)
    when = status.get("updated_at") or _now_iso()

    # RFC-0001a evidence gate: a verify may only report a success OUTCOME if it
    # produced real verdicts. A "triaged" with zero verdicts evaluated nothing —
    # downgrade the normalized `outcome` to failure with a no_evidence reason so
    # no consumer renders it green. We do NOT rewrite TFactory's internal
    # `status` (its state machine + handback read it) and we deliberately do NOT
    # treat all-flagged as a failure — `flag` means "needs human attention" by
    # design and drives the handback loop, which is a valid non-failure outcome.
    evidence = _completion_evidence(status)
    outcome, halt_reason = _status_verdict(status_value, evidence, status)
    # Token ceiling (#1510): stopped for cost, whatever verdicts it wrote.
    # An archived run's usage baseline died with its Job, so read what it recorded.
    # A replay in another process has none either: the status carries it (#1889).
    from agents.verify_workspace import (  # noqa: PLC0415
        pushed_back_ceiling,
        recorded_ceiling,
        restored_job_failed,
    )

    if archived:
        ceiling = pushed_back_ceiling(spec_dir)
    else:
        ceiling = recorded_ceiling(status) or ceiling_exceeded(spec_dir)
    if ceiling:
        outcome, halt_reason = "failure", ceiling
    # Not for an archived event: its dict was read before the restore cleaned it.
    job_failed = not archived and restored_job_failed(status)
    outcome, halt_reason = (
        failed_job_outcome(outcome, halt_reason)
        if job_failed
        else (outcome, halt_reason)
    )
    # #1825: a rewritten workspace never reports success.
    try:
        source_identity.check(spec_dir, record_of=identity_spec_dir)
    except source_identity.IdentityMismatchError:
        outcome, halt_reason = "failure", "identity_mismatch"

    envelope: CompletionEnvelope = {
        # RFC-0001 core: the six required fields (Factory#4). `correlation_key`
        # is the shared key (issue#, synthetic `tf-<project_id>:<spec_id>`
        # fallback; None only when no scoped key can be built, and then the
        # event is not sent) so CFactory can thread it into a WorkItem.
        "correlation_key": _correlation_key(spec_dir, status, source),
        "service": "tfactory",
        "task_id": status.get("task_id") or spec_dir.name,
        "status": status_value,
        "phase": "needs_human"
        if status.get("needs_human") and status_value == "stuck"
        else status.get("phase") or "test",
        # RFC-0001 §4 optional chain block (upstream/downstream links).
        "correlation": {
            "issue_number": issue_number,
            "spec_id": status.get("spec_id") or source.get("spec_id"),
            "branch": source.get("branch"),
            "pr_number": source.get("pr_number") or None,
        },
        # Additive TFactory detail (RFC §7 — extra fields are allowed). #471
        # cutover: the legacy schema_version/event/correlation_id/updated_at
        # duplicates were dropped — CloudEvents-core (below) is canonical.
        "project_id": status.get("project_id"),
        "spec_id": status.get("spec_id") or source.get("spec_id"),
        "outcome": outcome,
        "repo": source_identity.event_repo(source),
        "branch": source.get("branch"),
        "pr_number": source.get("pr_number") or None,
        "result": _completion_result_summary(status),
        # Factory#1960: who asked, and which agent identity built it (nullable).
        "originator": source.get("originator") or None,
        "agent_identity": source.get("agent_identity") or None,
        "emitted_at": _now_iso(),
        # Additive #282 (parity with AIFactory #466). Per-event idempotency id +
        # CloudEvents-core + W3C trace context, all riding alongside the legacy
        # fields above — nothing removed until the cross-repo cutover (#284).
        # `time` mirrors the envelope timestamp; the #281 outbox keys its
        # Idempotency-Key on `id`, so the id is stable across relay re-delivery.
        **cloudevents_fields(project_id=status.get("project_id"), time_iso=when),
    }
    # Archived receipts distinguish unmeasured usage from measured zeros.
    if not archived or (isinstance(status.get("usage"), dict) and status["usage"]):
        envelope["usage"] = usage_block_from_status(spec_dir)
    # RFC-0001a additive evidence block + the no-evidence reason (when gated).
    envelope["evidence"] = evidence
    if halt_reason is not None:
        envelope["halt_reason"] = halt_reason
    # RFC-0007 (#87): when the contract declared access that couldn't be curated/
    # reached, surface an honest VAL-3 not_run annotation so no consumer renders
    # the credentialed lane as covered. Best-effort — never breaks the envelope.
    try:
        from agents.access_scope import completion_access_annotation
        from agents.task_contract import read_tfactory_profile

        _prof = read_tfactory_profile(spec_dir)
        _acc = completion_access_annotation(_prof.access) if _prof else None
        if _acc:
            envelope["access"] = _acc
    except Exception:  # noqa: BLE001 - the access annotation must never break emit
        _triage_log.debug(
            "triager: access annotation unavailable (degraded)", exc_info=True
        )
    # RFC-0006 (#74): attribute the lanes that actually ran (verdicts.json) to
    # VAL levels and attach the gate-normalized verification block — honest
    # achieved_level + claim, with VAL-3 surfaced as a gap (no disposable target,
    # #75). CFactory renders it (#76) so a VAL-2 result never looks like "done".
    # Best-effort; also persisted to findings/verification.json.
    try:
        from agents.val_block import DEFAULT_TARGET_LEVEL, read_verification_block

        # RFC-0011: a higher autonomy_tier raises the VAL *floor* (target level).
        # Absent/unknown tier => keep the default target (back-compat). The gate
        # still recomputes achieved_level from what truly ran, so raising the
        # floor can never overclaim — it only surfaces a larger honest gap.
        _target = DEFAULT_TARGET_LEVEL
        try:
            from agents.task_contract import read_task_contract
            from agents.tier_floor import tier_from_contract, val_floor_for

            _floor = val_floor_for(tier_from_contract(read_task_contract(spec_dir)))
            if _floor is not None:
                _target = _floor
        except Exception:  # noqa: BLE001 - tier read must never break emit
            _triage_log.debug(
                "triager: VAL floor (tier) read failed; keeping default target",
                exc_info=True,
            )

        _block = read_verification_block(spec_dir, target_level=_target)
        # RFC-0015 §4 D2: surface the requirement->test->VAL traceability matrix
        # the fleet already computes (AC ledger + VAL block) as a first-class
        # verification.traceability[] block (consumed by the CFactory matrix view,
        # #126). Additive + best-effort: an uncovered AC degrades to tests:[] +
        # not_run, and any failure leaves the verification block unchanged.
        _attach_traceability(spec_dir, _block)
        envelope["verification"] = _block
        if not archived:
            _fdir = spec_dir / "findings"
            _fdir.mkdir(parents=True, exist_ok=True)
            (_fdir / "verification.json").write_text(json.dumps(_block, indent=2))
    except Exception:  # noqa: BLE001 - verification block must never break emit
        _triage_log.debug(
            "triager: verification block emit failed (degraded)", exc_info=True
        )
    # RFC-0013 deploy gate (#447) + #650 dependency review — both gate
    # annotations applied by one helper (see _apply_gate_annotations).
    _apply_gate_annotations(spec_dir, envelope)
    return envelope


def failed_job_outcome(outcome: str, halt_reason: str | None) -> tuple[str, str | None]:
    """The outcome of a run whose verify Job failed (#2020).

    A terminal Job can fail after writing its spec verdict (e.g. token ceiling).
    """
    if outcome == "failure":
        return outcome, halt_reason
    halt_reason = "verify_job_failed: Job ended without a valid verdict"
    return "failure", halt_reason


def build_archived_completion(
    spec_dir: Path,
    status: dict[str, Any],
    *,
    event_id: str,
    job_succeeded: bool,
    identity_spec_dir: Path | None = None,
) -> CompletionEnvelope | None:
    payload = _build_completion_envelope(
        spec_dir, status, archived=True, identity_spec_dir=identity_spec_dir
    )
    if not payload.get("correlation_key"):
        _triage_log.warning("completion event has no correlation key; not sent")
        return None
    if not job_succeeded:
        payload["outcome"], halt_reason = failed_job_outcome(
            payload["outcome"], payload.get("halt_reason")
        )
        if halt_reason is not None:
            payload["halt_reason"] = halt_reason
    payload["id"] = event_id
    return payload


def read_gates(spec_dir: Path) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """The run's dependency review and criterion conflicts. An unreadable one counts
    as absent: it must break neither the event nor the task list."""
    from agents.criterion_conflict import (  # noqa: PLC0415
        read_criterion_conflicts,
    )
    from agents.dependency_review import read_dependency_review  # noqa: PLC0415

    found: list[dict[str, Any] | None] = []
    for read in (read_dependency_review, read_criterion_conflicts):
        try:
            found.append(read(spec_dir))
        except Exception:  # noqa: BLE001 - e.g. RecursionError on nested JSON
            found.append(None)
    return found[0], found[1]


def gated_outcome(
    gates: tuple[dict[str, Any] | None, dict[str, Any] | None],
    outcome: str,
    halt_reason: str | None,
) -> tuple[str, str | None]:
    """The run's outcome after the gates that need a person.

    A success becomes ``human_review`` when an agent-added dependency failed its
    review (#650: unpinned, or a HIGH/CRITICAL vulnerability) or the acceptance
    criteria contradict each other (#896: only the spec can fix that). The
    completion event and the task list both use it, so they cannot disagree (#2019).
    """
    dep, conflict = gates
    if outcome != "success":
        return outcome, halt_reason
    if dep and dep.get("status") == "fail":
        why = dep.get("reason") or "agent-added dependency failed the gate"
        halt_reason = "dependency_review: " + str(why)
        return "human_review", halt_reason
    if conflict and conflict.get("gating"):
        why = conflict.get("reason") or "acceptance criteria are mutually unsatisfiable"
        halt_reason = "criterion_conflict: " + str(why)
        return "human_review", halt_reason
    return outcome, halt_reason


def _apply_gate_annotations(spec_dir: Path, envelope: CompletionEnvelope) -> None:
    """Attach the deploy-gate, dependency-review and criterion-conflict verdicts.

    RFC-0013 (#447): when the contract's deployment block marks the change
    high-risk or production, surface the deploy gate verdict so the merge
    policy / handback can hold a change back without a DRY-RUN deploy proof.
    The other two are attached so CFactory can render the findings, and they
    lower the outcome (:func:`gated_outcome`). An absent block changes nothing.
    """
    if (gate := _deploy_gate_annotation(spec_dir)) is not None:
        envelope["deploy_gate"] = gate
    gates = dep, conflict = read_gates(spec_dir)
    if dep is not None:
        envelope["dependency_review"] = dep
    if conflict is not None:
        envelope["criterion_conflict"] = conflict
    outcome, halt_reason = gated_outcome(
        gates, envelope.get("outcome") or "", envelope.get("halt_reason")
    )
    if halt_reason is not None:
        envelope["outcome"], envelope["halt_reason"] = outcome, halt_reason


def _attach_traceability(spec_dir: Path, verification_block: dict[str, Any]) -> None:
    """Attach the RFC-0015 §4 D2 traceability matrix to ``verification_block``.

    Joins the AC->test ledger (the plan's acceptance phases x the evaluator
    verdicts) with the run's VAL block into one row per AC and sets
    ``verification_block["traceability"]`` when any row results. Additive +
    best-effort: a missing plan/verdicts file or any error leaves the block
    unchanged (an uncovered AC degrades to a not_run row inside
    :func:`agents.traceability.build_traceability`).
    """
    try:
        from agents.ac_fidelity import build_ac_ledger  # noqa: PLC0415
        from agents.traceability import (  # noqa: PLC0415
            build_traceability,
        )

        plan_path = spec_dir / "test_plan.json"
        verdicts_path = spec_dir / "findings" / "verdicts.json"
        if not (plan_path.is_file() and verdicts_path.is_file()):
            return
        plan = json.loads(plan_path.read_text())
        vdoc = json.loads(verdicts_path.read_text())
        verdicts = vdoc.get("verdicts") if isinstance(vdoc, dict) else None
        # Same conflicts the fidelity ledger used (#896) — read back from the
        # finding rather than re-detected, so the matrix and the ledger can
        # never disagree about which criteria are unverifiable.
        from agents.criterion_conflict import (  # noqa: PLC0415
            read_criterion_conflicts,
        )

        _conflict = read_criterion_conflicts(spec_dir) or {}
        ledger = build_ac_ledger(
            plan, verdicts or [], conflicts=_conflict.get("conflicts") or None
        )
        trace = build_traceability(ledger, verification_block)
        if trace:
            verification_block["traceability"] = trace
    except Exception:  # noqa: BLE001 - traceability must never break emit
        _triage_log.debug("triager: traceability emit failed (degraded)", exc_info=True)


def _deploy_gate_annotation(spec_dir: Path) -> dict | None:
    """Return the RFC-0013 deploy-gate verdict for the envelope, or None.

    Additive + best-effort — absent a deployment block (or on any error) this is a
    no-op so the envelope is unchanged (back-compat). Only returns a verdict when
    the deploy lane was *required* (high-risk / production); the merge policy /
    handback then enforce it. Production apply stays human-gated.
    """
    try:
        from agents.deploy_policy import (  # noqa: PLC0415
            deploy_gate_for_spec,
        )
        from agents.task_contract import (  # noqa: PLC0415
            read_task_contract,
        )

        gate = deploy_gate_for_spec(read_task_contract(spec_dir), spec_dir)
        return gate if gate.get("required") else None
    except Exception:  # noqa: BLE001 - the deploy gate must never break emit
        return None


def _notify_completion(spec_dir: Path, status: dict) -> bool:
    """Best-effort terminal callback. Writes a local sentinel (opt-in) and
    POSTs an env-gated webhook (opt-in), both carrying the v1 normalized
    completion-event envelope (#198). Every failure is swallowed so the
    pipeline can never break on notification."""
    payload: CompletionEnvelope = _build_completion_envelope(spec_dir, status)
    if status.get("completion_id"):
        payload["id"] = status["completion_id"]
        from agents.completion_outbox import discard_superseded  # noqa: PLC0415

        discard_superseded(payload)  # even when this send goes direct

    if _completion_sentinel_enabled():
        try:
            findings_dir = spec_dir / "findings"
            findings_dir.mkdir(parents=True, exist_ok=True)
            (findings_dir / "COMPLETED.json").write_text(json.dumps(payload, indent=2))
        except OSError:
            _triage_log.debug(
                "triager: completion sentinel write failed (degraded)", exc_info=True
            )

    return _deliver_completion(payload)


def _deliver_completion(payload: CompletionEnvelope) -> bool:
    """POST the completion envelope to the env-gated webhook — the durable outbox
    (at-least-once, #281) when ``TFACTORY_COMPLETION_OUTBOX`` is set, else a direct
    best-effort POST. Shared by the terminal notifier and the running-cost usage
    snapshot. Best-effort: every failure is swallowed."""
    if not payload.get("correlation_key"):
        # CFactory requires the key: sending would retry for a day, then abandon.
        _triage_log.warning("completion event has no correlation key; not sent")
        return True  # never sendable: owe nothing
    url = _completion_webhook_url()
    if not url:
        return False

    # At-least-once path (#281): when TFACTORY_COMPLETION_OUTBOX is set, persist
    # the event to the durable outbox *before* attempting delivery, then drain
    # it. A crash between the terminal write and a successful POST no longer
    # loses the event — the relay replays it on the next pass. Default-off keeps
    # the legacy fire-and-forget behaviour unchanged (non-breaking, epic #284).
    try:
        from agents.completion_outbox import enqueue, outbox_enabled, relay_once

        if outbox_enabled():
            enqueue(payload)
            relay_once()  # best-effort immediate delivery; undelivered persist
            return True
    except Exception:  # noqa: BLE001 - outbox must never break the pipeline
        # Fall through to the legacy direct POST below.
        _triage_log.debug(
            "triager: completion outbox path failed; falling back to direct POST",
            exc_info=True,
        )

    try:
        import urllib.request

        # Lazy, inside the best-effort try: an import failure must not raise.
        from agents.completion_outbox import _auth_headers  # noqa: PLC0415

        timeout = float(os.environ.get("TFACTORY_COMPLETION_WEBHOOK_TIMEOUT", "5"))
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", **_auth_headers(url)},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=timeout).close()  # noqa: S310
        return True
    except Exception as exc:
        # Webhook is best-effort; never surface failures into the pipeline.
        # A rejected body cannot succeed later, so stop owing it.
        code = getattr(exc, "code", None)
        if code in (400, 422):
            _triage_log.warning(
                "completion event rejected with HTTP %s; not resent: %s",
                code,
                payload.get("id"),
            )
            return True
        return False


def emit_usage_snapshot(spec_dir: Path, status: dict[str, object]) -> None:
    """Emit a NON-terminal, usage-bearing completion event so the cockpit reflects
    RUNNING cost for a verify run that spent LLM tokens (planner / gen-functional /
    evaluator) but did NOT reach a terminal triage status — e.g. the run halted at
    a gate or wrote a non-terminal final status.

    Cost accrues continuously, so usage must reach CFactory independent of a
    terminal verdict. The triager's terminal path already carries the full
    ``usage`` block; this fills the gap for runs that never terminally triage.
    Posts the env-gated webhook only (NO ``COMPLETED`` sentinel — the run is not
    done). Best-effort; no-op when there is no usage to report. Never raises."""
    try:
        payload: CompletionEnvelope = _build_completion_envelope(spec_dir, status)
        # The envelope already computed the usage block (usage_block_from_status);
        # read it from there rather than re-importing, so there's no usage to
        # report -> no emit.
        usage = payload.get("usage") or {}
        if int(usage.get("total_tokens", 0) or 0) <= 0:
            return
        _deliver_completion(payload)
    except Exception:  # noqa: BLE001 - usage reporting must never break the pipeline
        _triage_log.debug(
            "triager: usage snapshot emit failed (best-effort)", exc_info=True
        )


# ─── The agent itself ───────────────────────────────────────────────────


def _load_verdicts_or_fail(spec_dir: Path) -> dict[str, Any] | None:
    """Read findings/verdicts.json tolerantly (#96 envelope extractor).

    Returns the verdicts document, or None after writing a
    ``triager_failed`` status when the file is missing or unparseable.
    """
    verdicts_path = spec_dir / "findings" / "verdicts.json"
    if not verdicts_path.exists():
        _write_status_patch(
            spec_dir,
            status="triager_failed",
            phase="triager_no_verdicts",
            triager_error="findings/verdicts.json not found",
        )
        return None
    from agents.output_envelope import OutputEnvelopeError, extract_json

    try:
        verdicts_doc, _ = extract_json(verdicts_path.read_text())
        if not isinstance(verdicts_doc, dict):
            raise OutputEnvelopeError("expected a verdicts object")
    except (OSError, UnicodeError, OutputEnvelopeError) as exc:
        _write_status_patch(
            spec_dir,
            status="triager_failed",
            phase="triager_verdicts_unparseable",
            triager_error=f"verdicts.json invalid: {exc}",
        )
        return None
    return verdicts_doc


def _regenerated_entries(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """Read the optional regeneration audit list without affecting verdicts."""
    entries = doc.get("regenerated")
    if not isinstance(entries, list):
        return []
    for entry in entries:
        if not isinstance(entry, dict):
            return []
        original = entry.get("original")
        if isinstance(original, dict):
            original = original.get("test_id")
        if (
            not isinstance(original, str)
            or not original.strip()
            or entry.get("reason_kind")
            not in ("test_quality", "spec_contradiction", "test_fault")
            or entry.get("outcome") not in ("replaced", "kept_reject", "discarded")
            or "replacement_id" not in entry
            or any(
                entry.get(key) is not None and not isinstance(entry[key], str)
                for key in (
                    "quoted_ac",
                    "replacement_id",
                    "reason",
                    "replacement_quote",
                )
            )
            or (
                entry["outcome"] in ("replaced", "discarded")
                and not (entry["replacement_id"] or "").strip()
            )
            or (
                entry["outcome"] == "discarded"
                and not (entry.get("replacement_quote") or "").strip()
            )
        ):
            return []
    return entries


def _resolve_test_source(spec_dir: Path, test_file: str) -> tuple[str, str]:
    """Read the named test or its spec-root fallback, retaining the real path."""
    for relative_path in (test_file, Path(test_file).name):
        try:
            return (spec_dir / relative_path).read_text(encoding="utf-8"), relative_path
        except (OSError, UnicodeDecodeError):
            continue
    return "", test_file


def _source_suite_evidence(
    spec_dir: Path,
    verdicts: list[dict[str, Any]],
    refs: dict[str, dict[str, str]],
) -> list[dict[str, Any]]:
    if not refs:
        return []
    try:
        sha = pinned_revision(spec_dir)
    except ValueError:
        sha = None
    rows = []
    for tid, ref in refs.items():
        matches = [
            row
            for row in verdicts
            if row.get("test_id") == tid and row.get("test_file") == ref["path"]
        ]
        row = matches[0] if len(matches) == 1 else {}
        evidence = row.get("source_suite")
        if (
            isinstance(evidence, dict)
            and all(evidence.get(key) == value for key, value in ref.items())
            and (
                row.get("verdict") in ("reject", "not_run")
                or (
                    row.get("verdict") == "accept"
                    and sha is not None
                    and evidence.get("source_sha") == sha
                    and evidence.get("returncode") == 0
                    and evidence.get("failed") == 0
                    and type(evidence.get("executed")) is int
                    and evidence["executed"] > 0
                )
            )
        ):
            rows.append(row)
            continue
        missing = {
            "test_id": tid,
            "test_file": ref["path"],
            "lane": "unit",
            "verdict": "reject",
            "source_suite": dict(ref, source_sha=sha),
        }
        add_system_reason(missing, "required test suite evidence is missing or invalid")
        rows.append(missing)
    return rows


def _build_candidates(spec_dir: Path, verdicts: list) -> list:
    """Wrap each well-formed verdict as a TriageCandidate (with its source)."""
    from agents.triage_dedup import TriageCandidate

    candidates = []
    for v in verdicts:
        tid = v.get("test_id")
        test_file = v.get("test_file")
        if not tid or not test_file:
            # Skip malformed entries — the Evaluator's validator should have
            # caught them, but be defensive.
            continue
        source, found_file = _resolve_test_source(spec_dir, test_file)
        verdict = v
        if v.get("verdict") in ("accept", "flag") and not source.strip():
            verdict = {**v, "verdict": "reject"}
            add_system_reason(
                verdict, f"test source not found or empty at {found_file}"
            )
        candidates.append(
            TriageCandidate(
                test_id=tid,
                test_file=found_file,
                verdict=verdict,
                source=source,
            )
        )
    return candidates


def _resolve_catalog_decisions(candidates: list, catalog) -> dict:
    """Decide the catalog intent (create/update/skip) for each accept/flag
    candidate; rejects get no lookup. (Task 11 / #27 commits 2-3.)

    CREATE intents are enriched with a framework-conventional path.
    """
    decisions: dict[str, CandidateDecision] = {}
    for c in candidates:
        if c.verdict_label not in ("accept", "flag"):
            continue
        base_decision = _decide_catalog_intent(c, catalog)
        if base_decision.intent == "create":
            framework = c.verdict.get("framework") or "pytest"
            decisions[c.test_id] = CandidateDecision(
                intent="create",
                derived_test_file=_derive_create_path(c.test_id, framework),
            )
        else:
            decisions[c.test_id] = base_decision
    return decisions


def _bucket_candidates(candidates: list, decisions: dict) -> tuple[list, list, list]:
    """Split candidates into (keepers, skipped, rejects) in a single pass.

    SKIP candidates (operator_locked) are excluded from dedup/rank so they are
    not committed or flagged — they only appear in the report's skip section.
    """
    keepers, skipped, rejects = [], [], []
    for c in candidates:
        if c.verdict_label == "reject":
            rejects.append(c)
        elif c.verdict_label in ("accept", "flag"):
            intent = decisions.get(c.test_id, CandidateDecision()).intent
            (skipped if intent == "skip" else keepers).append(c)
    return keepers, skipped, rejects


def _dedup_and_rank(keepers: list) -> tuple:
    """Dedup the keepers and rank survivors.

    Returns ``(dedup_result, committed, flagged)`` where committed/flagged are
    the ranked survivors re-bucketed by verdict label.
    """
    from agents.triage_dedup import dedup_candidates, rank_candidates

    # Of two equal tests, keep the one that can be committed.
    dedup_result = dedup_candidates(sorted(keepers, key=lambda c: bool(_held_back(c))))
    ranked = rank_candidates(dedup_result.kept)
    committed = tuple(c for c in ranked if c.verdict_label == "accept")
    flagged = tuple(c for c in ranked if c.verdict_label == "flag")
    return dedup_result, committed, flagged


def _render_and_write_report(
    spec_dir,
    mode,
    committed,
    flagged,
    rejects,
    skipped,
    dedup_result,
    keepers,
    decisions,
    delivery_error: str | None = None,
    delivered_paths: frozenset[str] | None = None,
    not_delivered_reason: str | None = None,
    regenerated: Sequence[dict[str, Any]] = (),
    source_suites: Sequence[dict[str, Any]] = (),
    test_changes: Sequence[dict[str, Any]] = (),
    not_run: Sequence[Any] = (),
    not_committed: Sequence[dict[str, str]] = (),
) -> tuple:
    """Build the report and write triage_report.{json,md}; return (report, report_md).

    ``delivery_error`` (#1260) is the git_writer error when the accepted tests
    were not committed; it makes the report say so instead of printing a
    "Committed" table for a write that failed.
    """
    from agents.triage_report import build_report, render_json, render_markdown

    # Resolve the SUT's Backstage entity ref for catalog linkage (#241).
    # Best-effort — a resolution miss just omits the line.
    component_ref = None
    try:
        from agents.backstage_integration import _component_ref

        component_ref = _component_ref(_load_source_meta(spec_dir))
    except Exception:  # noqa: BLE001
        component_ref = None

    report = build_report(
        mode=mode,
        generated_at=_now_iso(),
        committed=committed,
        flagged=flagged,
        rejected=tuple(rejects),
        skipped=tuple(skipped),
        not_run=tuple(not_run),
        not_committed={e["path"]: e["reason"] for e in not_committed},
        collisions=dedup_result.collisions,
        dedup_input_count=len(keepers),
        decisions=decisions,
        spec_dir=spec_dir,
        component_ref=component_ref,
        delivery_error=delivery_error,
        delivered_paths=delivered_paths,
        not_delivered_reason=not_delivered_reason,
        regenerated=regenerated,
        source_suites=source_suites,
        test_changes=test_changes,
        environment=committed_env.report_block(spec_dir),
        deploy_not_proven=missing_deploy_proof(spec_dir),
    )
    findings_dir = spec_dir / "findings"
    findings_dir.mkdir(parents=True, exist_ok=True)
    (findings_dir / "triage_report.json").write_text(render_json(report))
    report_md = render_markdown(report)
    # RFC-0006 (#76): lead the PR comment with the honest assurance-level claim so
    # a reviewer can never read a VAL-2 result as fully "done". Best-effort.
    try:
        from agents.val_block import read_verification_block

        _claim = read_verification_block(spec_dir).get("claim")
        if _claim:
            report_md = f"**Verification:** {_claim}\n\n{report_md}"
    except Exception:  # noqa: BLE001 - the claim header must never break the report
        pass
    # #1649: the CI-native lane's evidence leads the report. Best-effort.
    try:
        from agents.ci_native_lane import report_section  # noqa: PLC0415

        _ci = report_section(spec_dir)
        if _ci:
            report_md = f"{_ci}\n\n{report_md}"
    except Exception:  # noqa: BLE001, S110 - the lane section never breaks the report
        pass
    from agents.format_tests import report_section as unformatted  # noqa: PLC0415

    if section := unformatted(spec_dir, [c.test_file for c in (*committed, *flagged)]):
        report_md = f"{report_md.rstrip()}\n\n{section}\n"
    (findings_dir / "triage_report.md").write_text(report_md)
    return report, report_md


def _detect_criterion_conflicts(
    spec_dir: Path, plan: dict[str, Any]
) -> list[dict[str, Any]]:
    """Detect + persist contradictory acceptance criteria (#896). Never raises.

    Reads the criteria from the same place the ledger does — the plan phases
    named ``AC#N: <text>`` — so detection does not depend on the generator
    having flagged the contradiction during a (stochastic) generation step.
    Returns the finding records, or ``[]``.
    """
    try:
        from agents.ac_fidelity import _split_ac  # noqa: PLC0415
        from agents.criterion_conflict import (  # noqa: PLC0415
            detect_criterion_conflicts,
            write_criterion_conflicts,
        )

        criteria: list[tuple[str, str]] = []
        for ph in plan.get("phases", []) or []:
            name = ph.get("name") or ""
            if name.lower().startswith("replan"):
                continue
            criteria.append(_split_ac(name, ph.get("phase")))
        conflicts = [c.to_dict() for c in detect_criterion_conflicts(criteria)]
        if conflicts:
            write_criterion_conflicts(spec_dir, conflicts)
            _triage_log.error(
                "criterion conflict: %d unsatisfiable acceptance-criterion "
                "pair(s) — the specification must be corrected: %s",
                len(conflicts),
                "; ".join(c["contradiction"] for c in conflicts),
            )
        return conflicts
    except Exception as exc:  # noqa: BLE001 - detection must never break triage
        _triage_log.warning("criterion conflict detection failed: %s", exc)
        return []


def _write_ac_fidelity(spec_dir, committed, flagged, rejects, source_suites=()) -> dict:
    """Build + write the per-AC fidelity ledger (findings/ac_fidelity.{json,md}).

    Maps the triager's own accept/flag/reject decisions back to the plan's
    acceptance criteria so the run reports which ACs are actually VERIFIED (>=1
    accepted test) vs flagged-only vs unverified — the honest headline, never a
    blanket "done". Returns the summary for status.json; never breaks triage.
    """
    try:
        from agents.ac_fidelity import (
            attach_screenshots,
            build_ac_ledger,
        )
        from agents.ac_fidelity import (
            render_markdown as _ac_md,
        )

        plan_path = spec_dir / "test_plan.json"
        if not plan_path.is_file():
            return {}
        plan = json.loads(plan_path.read_text())

        def _row(c: Any, label: str) -> dict[str, Any]:
            row = {"test_id": c.test_id, "test_file": c.test_file, "verdict": label}
            # #1707: keep the link from a regenerated test to the subtask it
            # replaced, or the ledger cannot place it under its criterion.
            origin = (getattr(c, "verdict", None) or {}).get("regenerated_from")
            if isinstance(origin, str) and origin:
                row["regenerated_from"] = origin
            signals = (getattr(c, "verdict", None) or {}).get("signals_summary")
            if isinstance(signals, dict):
                row["signals_summary"] = signals
            return row

        verdicts = (
            [_row(c, "accept") for c in committed]
            + [_row(c, "flag") for c in flagged]
            + [
                _row(
                    c,
                    # #2018: listed with the rejects, but it is not one
                    "not_run"
                    if getattr(c, "verdict_label", "") == "not_run"
                    else "reject",
                )
                for c in rejects
            ]
        )
        verdicts.extend(source_suites)
        # The ingested spec, so the report can name the parts of it that were
        # never acceptance criteria and so were never verified (#855).
        try:
            spec_markdown = (spec_dir / "context" / "aifactory_spec.md").read_text()
        except OSError:
            spec_markdown = None
        # #896: a criterion that contradicts another cannot be satisfied by any
        # test. Detect it, write it as a first-class finding, and grade those
        # ACs UNVERIFIABLE rather than folding them into `unverified`, where
        # they read identically to "the generator failed".
        conflicts = _detect_criterion_conflicts(spec_dir, plan)
        ledger = attach_screenshots(
            build_ac_ledger(
                plan, verdicts, spec_markdown=spec_markdown, conflicts=conflicts
            ),
            spec_dir / "findings",
        )
        fd = spec_dir / "findings"
        fd.mkdir(parents=True, exist_ok=True)
        (fd / "ac_fidelity.json").write_text(json.dumps(ledger, indent=2))
        (fd / "ac_fidelity.md").write_text(_ac_md(ledger))
        return ledger.get("summary", {})
    except Exception as exc:  # noqa: BLE001 - evidence is best-effort, never fatal
        _triage_log.warning("ac_fidelity write failed (non-blocking): %s", exc)
        return {}


def _held_back(candidate: Any) -> str:
    """Why an accepted or flagged test must not reach the branch (#2057), or ""."""
    row = getattr(candidate, "verdict", None) or {}
    if why := row.get("not_committed"):
        return str(why)
    stability = (row.get("signals_summary") or {}).get("stability")
    if stability in (None, "stable", "not_run"):  # a lane that records none
        return ""
    return f"did not pass in every run (stability={stability})"


def _run_git_side_effect(
    project_dir, committed, flagged, source_meta, not_run: Sequence[Any] = ()
) -> dict:
    """Commit accepted+flagged test files to the feature branch (dry-run by default).

    Returns a summary dict for status.json. Skips cleanly when there's nothing
    to commit, no branch in source.json, or no readable sources.
    """
    # Held back by the evaluator, e.g. it does not compile (#2050).
    held = [
        {
            "path": c.test_file,
            "reason": f"did not run: {why.removeprefix('did not run: ')}",
        }
        for c in not_run
        if (why := c.verdict.get("not_committed"))
    ]
    unfit = {c.test_file: why for c in (*committed, *flagged) if (why := _held_back(c))}
    held += [{"path": p, "reason": w} for p, w in unfit.items()]
    kept_back = {"not_committed": held} if held else {}
    if not (committed or flagged):
        return {"skipped": True, "reason": "no side-effect path", **kept_back}
    if source_meta.get("identity_missing"):
        return {
            "skipped": True,
            "reason": "no ingest identity record; nothing is pushed",
            **kept_back,
        }

    from agents.commit_ready import cannot_load, commit_ready  # noqa: PLC0415
    from tools.git_writer import GitWriteRequest, write_tests_to_branch

    # AIFactory's handoff writes the feature branch under `source_branch`
    # (task_control.create_spec_ingest_workspace); accept either key so the
    # accepted tests actually commit back to the PR branch (#964).
    branch = source_meta.get("branch") or source_meta.get("source_branch") or ""
    readable = [
        c
        for c in (*committed, *flagged)
        if c.source.strip() and c.test_file not in unfit
    ]
    # These stay in the report, with the reason, and are not committed (#2050).
    left_out = {
        c.test_file: why
        for c in readable
        if (why := cannot_load(Path(project_dir), c.test_file, c.source))
    }
    not_committed = held + [{"path": p, "reason": w} for p, w in left_out.items()]
    files_to_commit = tuple(
        (c.test_file, commit_ready(Path(project_dir), c.test_file, c.source))
        for c in readable
        if c.test_file not in left_out
    )
    if branch and readable and not files_to_commit:
        return {
            "skipped": True,
            "reason": "the project cannot load any of the tests",
            "not_committed": not_committed,
        }
    if branch and unfit and not files_to_commit:
        return {"skipped": True, "reason": "no test is fit to commit", **kept_back}
    if not (branch and files_to_commit):
        return {
            "skipped": True,
            "reason": (
                "no branch in source.json" if not branch else "no readable test sources"
            ),
            **kept_back,
        }
    request = GitWriteRequest(
        repo_dir=project_dir,
        branch=branch,
        files=files_to_commit,
        commit_msg=(
            "tfactory: add "
            f"{sum(c.test_file in dict(files_to_commit) for c in committed)} accepted + "
            f"{sum(c.test_file in dict(files_to_commit) for c in flagged)} flagged tests"
        ),
        expected_origin=source_meta.get("origin"),
    )
    # push=True (#723): when git-write is live (TFACTORY_TRIAGER_GIT_WRITE=1) the
    # accepted tests are pushed to the PR branch, so they surface on the PR — a
    # scoped, opt-in override of the no-auto-push default. When git-write is off
    # this stays dry-run (the push argv is only recorded, never executed).
    git_write_result = write_tests_to_branch(
        request, dry_run=_git_writer_dry_run(), push=True
    )
    return {
        "skipped": False,
        **({"not_committed": not_committed} if not_committed else {}),
        "dry_run": git_write_result.dry_run,
        "ok": git_write_result.ok,
        "committed_paths": list(git_write_result.committed_paths),
        "commit_sha": git_write_result.commit_sha,
        "error": git_write_result.error,
        "argv_log": [list(a) for a in git_write_result.argv_log],
    }


def _run_pr_side_effect(project_dir, findings_dir, source_meta, report_md) -> dict:
    """Post the report to the PR (dry-run by default), or write the body to disk
    when there's no PR number. Returns a summary dict for status.json."""
    pr_number = int(source_meta.get("pr_number") or 0)
    # RFC-0020 3.5 (Factory#366): this step is gh-CLI-driven (`gh pr comment`),
    # so it only works on GitHub. A GitLab or Azure DevOps tenant's verdict is
    # written to disk instead — the SAME fallback a missing PR number already
    # takes, which is why this costs no new failure path.
    #
    # Written rather than dropped, and dropped rather than attempted: the verify
    # has already run and the report is worth reading, but throwing a GitLab
    # project at `gh` either errors after the fact or, worse, comments on a
    # same-named GitHub repo that happens to exist.
    provider = source_meta.get("provider") or "github"
    if pr_number > 0 and report_md and provider == "gitlab":
        # #1953: same switch as GitHub, posted through the provider layer.
        from tools.mr_comment import post_mr_comment  # noqa: PLC0415

        body_path = findings_dir / "pr_comment_body.md"
        body_path.write_text(report_md)
        summary = asyncio.run(
            post_mr_comment(
                source_meta, pr_number, report_md, dry_run=_pr_comment_dry_run()
            )
        )
        return {**summary, "body_written_to": str(body_path)}
    if pr_number > 0 and report_md and not is_github(provider):
        (findings_dir / "pr_comment_body.md").write_text(report_md)
        return {
            "skipped": True,
            "reason": (
                f"provider {provider!r} is not GitHub; the PR comment is gh-CLI-driven. "
                "The report is on disk — post it on the merge request."
            ),
            "provider": provider,
            "body_written_to": str(findings_dir / "pr_comment_body.md"),
        }
    repo = source_identity.comment_repo(source_meta)
    if pr_number > 0 and report_md:
        if source_meta.get("identity_missing") or not repo:
            # Without -R, gh would take the repository from checkout config.
            (findings_dir / "pr_comment_body.md").write_text(report_md)
            return {
                "skipped": True,
                "reason": "no recorded repository (#1825); the report is on disk",
                "body_written_to": str(findings_dir / "pr_comment_body.md"),
            }
        from tools.pr_comment import PRCommentRequest, post_pr_comment

        request = PRCommentRequest(
            repo_dir=project_dir,
            pr_number=pr_number,
            body=report_md,
            repo_slug=repo,
        )
        pr_comment_result = post_pr_comment(request, dry_run=_pr_comment_dry_run())
        return {
            "skipped": False,
            "dry_run": pr_comment_result.dry_run,
            "ok": pr_comment_result.ok,
            "argv": list(pr_comment_result.argv),
            "body_bytes": pr_comment_result.body_bytes,
            "comment_url": pr_comment_result.comment_url,
            "error": pr_comment_result.error,
        }
    # No PR number — write the comment body to disk for manual posting.
    (findings_dir / "pr_comment_body.md").write_text(report_md)
    return {
        "skipped": True,
        "reason": "no PR number in source.json",
        "body_written_to": str(findings_dir / "pr_comment_body.md"),
    }


def _load_quality_gate_policy(spec_dir: Path):
    """Build the WS1 GatePolicy from the snapshotted ``.tfactory.yml``.

    Reads the ``quality_gate`` block of ``context/quality_gate.json`` (written
    by spec ingest, #1908), else of ``context/tfactory_yml.json`` (written by
    the snapshotter). Returns a default (disabled) policy when the file or block
    is absent or unreadable — the gate must never be the thing that breaks a run.
    """
    from agents.quality_gate import GatePolicy

    cfg_path = spec_dir / "context" / "quality_gate.json"
    if not cfg_path.exists():
        cfg_path = spec_dir / "context" / "tfactory_yml.json"
    if not cfg_path.exists():
        return GatePolicy()
    try:
        cfg = json.loads(cfg_path.read_text())
    except (OSError, json.JSONDecodeError):
        return GatePolicy()
    block = cfg.get("quality_gate") if isinstance(cfg, dict) else None
    return GatePolicy.from_mapping(block)


def _pr_status_target(
    source_meta: dict[str, Any], tree_sha: str
) -> tuple[str, str, str]:
    """``(sha, repo_slug, "")``, or ``("", "", why)`` when no status may be posted."""
    provider = source_meta.get("provider") or "github"
    sha = source_meta.get("source_sha") or ""
    # Only the checkout's origin: ``repo_slug`` and ``repo`` are only named.
    repo_slug = source_identity.event_repo(source_meta) or ""
    named = project_of(source_meta.get("repo_slug") or source_meta.get("repo"))
    reason = ""
    if not is_github(provider):
        reason = f"provider {provider!r} is not GitHub"
    elif not sha or not repo_slug:
        reason = "no sha/repo in source.json"
    elif named and named.casefold() != repo_slug.casefold():
        reason = f"repo {named!r} is not the checked-out repository"
    elif tree_sha != sha:
        # A rerun after a write-back tests a later tree than ``source_sha``.
        reason = "the checkout was not at source_sha"
    return ("", "", reason) if reason else (sha, repo_slug, "")


def _run_pr_status_side_effect(
    project_dir,
    source_meta,
    spec_dir,
    *,
    tree_sha: str,
    written_sha: str = "",
) -> dict:
    """Publish the WS1 quality-gate commit status (dry-run by default).

    No-op unless the ``.tfactory.yml`` ``quality_gate`` block is enabled. Reads
    ``findings/verdicts.json``, evaluates the gate, and posts a GitHub commit
    status to ``source_sha`` in the checked-out GitHub repository, and only when
    ``tree_sha`` (the checkout's HEAD before the write-back) is that commit.
    ``written_sha`` is
    the commit the git write-back pushed, the new PR head: it was not verified,
    so it gets ``pending`` or ``failure``, never ``success``. Best-effort: any
    failure is captured into the returned summary, never raised.
    """
    from agents.quality_gate import evaluate_gate

    policy = _load_quality_gate_policy(spec_dir)
    if not policy.enabled:
        return {"skipped": True, "reason": "quality_gate not enabled"}

    sha, repo_slug, reason = _pr_status_target(source_meta, tree_sha)
    if reason:
        return {"skipped": True, "reason": reason}

    verdicts_path = spec_dir / "findings" / "verdicts.json"
    try:
        gate = evaluate_gate(verdicts_path, policy)
    except ValueError as exc:
        return {"skipped": True, "reason": f"gate not evaluated: {exc}"}

    target_url = ""
    pr_number = int(source_meta.get("pr_number") or 0)
    if pr_number > 0:
        target_url = f"https://github.com/{repo_slug}/pull/{pr_number}"

    from tools.pr_status import PRStatusRequest, post_pr_status

    request = PRStatusRequest(
        repo_dir=project_dir,
        repo_slug=repo_slug,
        sha=sha,
        state=gate.state,
        context=policy.context,
        description=gate.summary,
        target_url=target_url,
    )
    result = post_pr_status(request, dry_run=_pr_status_dry_run())
    written_head = None
    if written_sha and written_sha != sha:
        # The head may also hold commits pushed during the run: claim nothing on it.
        note = "Not verified. " + (
            f"Tests passed on {sha[:7]}"
            if gate.passed
            else f"On {sha[:7]}: {gate.summary}"
        )
        head = post_pr_status(
            replace(
                request,
                sha=written_sha,
                state="pending" if gate.passed else gate.state,
                description=note,
            ),
            dry_run=_pr_status_dry_run(),
        )
        written_head = {
            "sha": written_sha,
            "ok": head.ok,
            "argv": list(head.argv),
            "error": head.error,
        }
    return {
        "skipped": False,
        "passed": gate.passed,
        "state": gate.state,
        "summary": gate.summary,
        "reasons": list(gate.reasons),
        "counts": gate.counts,
        "dry_run": result.dry_run,
        "ok": result.ok,
        "argv": list(result.argv),
        "error": result.error,
        **({"written_head": written_head} if written_head else {}),
    }


def _persist_catalog_mutation(
    spec_dir, catalog, keepers, skipped, decisions, generated_by_task, generated_at
) -> None:
    """Mutate + persist the workspace tests_catalog.json (Task 11 / #27 commit 5).

    Writes to spec_dir/context/tests_catalog.json — the Triager's scratch copy;
    the authoritative AIFactory-repo catalog is updated by git_writer. Non-fatal:
    a write failure degrades to a warning rather than failing the whole Triager.
    """
    all_decided = list(keepers) + list(skipped)
    updated_catalog = _mutate_catalog(
        catalog=catalog,
        candidates=all_decided,
        decisions=decisions,
        generated_by_task=generated_by_task,
        now_ts=generated_at,
    )
    if updated_catalog is None:
        return
    catalog_out = spec_dir / "context" / "tests_catalog.json"
    catalog_out.parent.mkdir(parents=True, exist_ok=True)
    # The snapshotter pins context/ files read-only (0o444), so make the catalog
    # writable before overwriting.
    try:
        if catalog_out.exists():
            catalog_out.chmod(0o644)
        catalog_out.write_text(
            json.dumps(
                updated_catalog.to_dict(),
                indent=2,
                sort_keys=True,
                ensure_ascii=False,
            )
        )
    except OSError as exc:
        _triage_log.warning(
            "triager: could not update workspace tests_catalog.json (non-fatal): %s",
            exc,
        )


def _maybe_harvest(spec_dir, project_dir, keepers) -> None:
    """Harvest high-confidence accepts into the reusable template library.

    Non-fatal: a harvest failure must never fail the Triager.
    """
    if not _harvest_enabled():
        return
    try:
        from agents.template_harvest import harvest_accepted_tests

        harvested = harvest_accepted_tests(
            spec_dir,
            project_dir,
            keepers,
            also_global=_harvest_global(),
        )
        if harvested:
            _triage_log.info(
                "triager: harvested %d accepted test(s) into the reusable template library",
                len(harvested),
            )
    except Exception as exc:  # noqa: BLE001 — non-fatal side-effect
        _triage_log.warning("triager: template harvest failed (non-fatal): %s", exc)


async def run_triager(  # noqa: PLR0915 - preserve the order of verdict and report side effects
    spec_dir: Path,
    project_dir: Path,
    mode: Literal["initial", "rerun"] = "initial",
    verbose: bool = False,
) -> bool:
    """Run the TFactory Triager agent.

    Args:
        spec_dir: TFactory workspace spec directory.
        project_dir: AIFactory project root_path (read; used as the
            git_writer's repo_dir when committing).
        mode: 'initial' on first run; 'rerun' for retriggers. Surfaced
            in the report.
        verbose: forwarded for log-level routing in future commits.

    Returns:
        True on clean completion (including dry-run + empty cases);
        False on hard failure.

    Status transitions:
      evaluated   → triaging          (in-flight)
                  → triaged           (report rendered + side-effects done)
                  → triaged_empty     (no verdicts to act on)
                  → triager_failed    (any hard error)
    """
    del verbose
    if source_identity.halt(spec_dir, "triager"):
        return False
    # git_writer commits the accepted tests back through ``project_dir``; if the
    # linked worktree's absolute gitdir pointer names another mount root, every
    # git command there fails (#868). Repair toward this process's view first.
    from agents.utils import repair_linked_worktree  # noqa: PLC0415

    repair_linked_worktree(project_dir)
    try:
        _write_status_patch(
            spec_dir,
            status="triaging",
            phase=f"triager_{mode}_started",
        )

        # 1. Load verdicts.json and wrap each as a TriageCandidate.
        verdicts_doc = _load_verdicts_or_fail(spec_dir)
        if verdicts_doc is None:
            return False
        verdicts = verdicts_doc.get("verdicts") or []
        regenerated = _regenerated_entries(verdicts_doc)
        raw_changes = verdicts_doc.get("test_changes")
        test_changes = (
            [t for t in raw_changes if isinstance(t, dict)]
            if isinstance(raw_changes, list)
            else []
        )
        # RFC-0006 #75 VAL-3 lane + #650 dependency review (6th verdict
        # signal) — both best-effort side-effects recorded to findings/ before
        # the verification block / completion envelope are read.
        _record_val3_side_effect(spec_dir, project_dir)
        _run_dependency_review_side_effect(spec_dir, project_dir)
        refs = required_suites(spec_dir)
        source_suites = _source_suite_evidence(spec_dir, verdicts, refs)
        reserved = {ref["path"] for ref in refs.values()}
        candidates = _build_candidates(
            spec_dir,
            [
                row
                for row in verdicts
                if row.get("test_id") not in refs
                and not generated_path_conflicts(
                    row.get("test_file") or "",
                    reserved,
                    spec_dir,
                    project_dir,
                )
            ],
        )
        # The steps above ran repository code, after the stage gate (#1825).
        source_identity.check(spec_dir)

        if not (candidates or source_suites):
            # No verdicts at all — empty pass.
            _write_empty_report(spec_dir, mode, regenerated)
            _write_status_patch(
                spec_dir,
                status="triaged_empty",
                phase="triager_no_candidates",
                accepted_count=0,
                committed_count=0,
                rejected_count=0,
                flagged_count=0,
                not_run_count=0,
                dedup_collision_count=0,
            )
            return True

        # 2. Decide catalog intent, then bucket into keepers/skipped/rejects.
        catalog = _load_catalog_from_spec(spec_dir)
        decisions = _resolve_catalog_decisions(candidates, catalog)
        keepers, skipped, rejects = _bucket_candidates(candidates, decisions)
        not_run = [c for c in candidates if c.verdict_label == "not_run"]

        # 3. Dedup + rank the keepers into committed/flagged survivors.
        dedup_result, committed, flagged = _dedup_and_rank(keepers)

        # 4. Commit the survivors, THEN render the report (#1260). The report
        # states what was committed, so it cannot be written before the write
        # that decides it — that ordering is how a failed checkout still printed
        # a "Committed (accept) | 5" table.
        findings_dir = spec_dir / "findings"
        source_meta = _load_source_meta(spec_dir)
        # Read before the write-back moves it (#1908).
        tree_sha = _git_head(project_dir)
        git_result_summary = _run_git_side_effect(
            project_dir, committed, flagged, source_meta, not_run=not_run
        )
        delivery_error = _delivery_error(git_result_summary)
        # With no ingest record nothing was written, so nothing is "committed".
        if committed and source_meta.get("identity_missing"):
            delivery_error = git_result_summary["reason"]
        report, report_md = _render_and_write_report(
            spec_dir,
            mode,
            committed,
            flagged,
            rejects,
            skipped,
            dedup_result,
            keepers,
            decisions,
            delivery_error=delivery_error,
            regenerated=regenerated,
            source_suites=source_suites,
            test_changes=test_changes,
            not_run=not_run,
            not_committed=git_result_summary.get("not_committed", []),
            delivered_paths=_delivered_paths(git_result_summary),
            not_delivered_reason=_not_delivered_reason(git_result_summary),
        )

        # 4b. AC fidelity: which acceptance criteria are actually verified (honest).
        # An accepted test that is not committed verifies nothing (#2057).
        unfit = tuple(c for c in committed if _held_back(c))
        ac_summary = _write_ac_fidelity(
            spec_dir,
            tuple(c for c in committed if c not in unfit),
            (*flagged, *unfit),
            [*rejects, *not_run],
            source_suites,
        )

        # 5-6. Remaining side-effects (dry-run by default per the no-auto-push
        # policy).
        # Off the loop: the GitLab post runs its own.
        pr_comment_summary = await asyncio.to_thread(
            _run_pr_side_effect, project_dir, findings_dir, source_meta, report_md
        )
        # WS1: publish the quality-gate commit status (no-op unless the
        # .tfactory.yml quality_gate block is enabled; dry-run unless
        # TFACTORY_PR_STATUS=1). Best-effort — never breaks the run.
        try:
            pr_status_summary = _run_pr_status_side_effect(
                project_dir,
                source_meta,
                spec_dir,
                tree_sha=tree_sha,
                written_sha=git_result_summary.get("commit_sha") or "",
            )
        except Exception as exc:  # noqa: BLE001 — gate must never break triage
            _triage_log.warning("pr_status side-effect failed: %s", exc)
            pr_status_summary = {"skipped": True, "reason": f"error: {exc}"}

        # 6b-6c. Catalog mutation + template harvest (both non-fatal side-effects).
        generated_by_task = (
            source_meta.get("spec_id") or source_meta.get("task_id") or "unknown"
        )
        in_project = [c for c in keepers if not _held_back(c)]
        _persist_catalog_mutation(
            spec_dir,
            catalog,
            in_project,
            skipped,
            decisions,
            generated_by_task,
            report.generated_at,
        )
        _maybe_harvest(spec_dir, project_dir, in_project)

        # 7. Record summaries in status.json.
        # #1260: two distinct concepts, two distinct names. `accepted_count` is
        # what triage decided; `committed_count` is what landed on the branch.
        # A failed write means nothing landed, whatever was accepted.
        source_passed = sum(row["verdict"] == "accept" for row in source_suites)
        source_failed = len(source_suites) - source_passed
        accepted_count = len(committed) + source_passed
        committed_count = len(report.delivered)
        flagged_count = len(flagged)
        # A suite that never ran blocks the run but is not a rejected test.
        rejected_count = len(rejects) + sum(
            row["verdict"] == "reject" for row in source_suites
        )
        # A verdict is terminal even if no test landed. The completion
        # envelope carries product and delivery failures.
        final_status = (
            "triaged"
            if accepted_count + flagged_count + rejected_count > 0 or source_suites
            else "triaged_empty"
        )
        triager_warnings = _triaged_empty_warnings(
            final_status,
            len(committed),
            flagged_count,
            len(rejects),
            ac_summary if not source_suites else {},
        )
        if delivery_error:
            triager_warnings.append(
                f"delivery failed: {len(committed)} accepted test(s) were NOT "
                f"committed and reached no branch — {delivery_error}"
            )
        for _w in triager_warnings:
            _triage_log.warning("triager: %s", _w)
        _write_status_patch(
            spec_dir,
            status=final_status,
            phase="triager_complete",
            accepted_count=accepted_count,
            committed_count=committed_count,
            rejected_count=rejected_count,
            flagged_count=flagged_count,
            not_run_count=len(not_run),
            **(
                {
                    "source_suites_passed": source_passed,
                    "source_suites_failed": source_failed,
                }
                if source_suites
                else {}
            ),
            ac_fidelity=ac_summary,
            dedup_collision_count=len(dedup_result.collisions),
            git_writer=git_result_summary,
            pr_comment=pr_comment_summary,
            pr_status=pr_status_summary,
            triager_warnings=triager_warnings,
        )
        return True

    except source_identity.IdentityMismatchError as exc:
        # Also a refused push target: no comment or status call follows.
        _triage_log.error("triager stopped: %s", exc)
        source_identity.fail(spec_dir, "triager", exc.fields)
        return False

    except Exception as exc:
        _triage_log.error("triager failed: %s\n%s", exc, traceback.format_exc())
        _write_status_patch(
            spec_dir,
            status="triager_failed",
            phase=f"triager_{mode}_exception",
            triager_error=str(exc)[:500],
        )
        return False


def _record_val3_side_effect(spec_dir: Path, project_dir: Path) -> None:
    """RFC-0006 #75: run the VAL-3 disposable-target lane ONCE (gated — a no-op
    until a contract declares effectful VAL-3 commands AND a target backend is
    configured), recording findings/val3_outcome.json before the verification
    block is read. Mandatory teardown is guaranteed inside. Best-effort: never
    breaks triage; default keeps VAL-3 honestly not_run. Verbatim move out of
    ``run_triager`` (#650)."""
    try:
        from agents.disposable_target import record_val3  # noqa: PLC0415
        from agents.task_contract import read_tfactory_profile  # noqa: PLC0415

        _prof = read_tfactory_profile(spec_dir)
        _src = _load_source_meta(spec_dir)
        _vprofile = (
            _src.get("verification") if isinstance(_src, dict) else None
        ) or None
        record_val3(
            spec_dir,
            _vprofile,
            getattr(_prof, "access", None) if _prof else None,
            project_dir=project_dir,
        )
    except Exception:  # noqa: BLE001 - VAL-3 lane must never break triage
        pass


def _run_dependency_review_side_effect(spec_dir: Path, project_dir: Path) -> None:
    """#650: review the dependency-manifest diff of the checked-out task branch
    (source_branch, #96) vs its base and persist the verdict block to
    findings/dependency_review.json — the artifact the completion envelope
    reads. A no-manifest-change task short-circuits after one git diff.
    Best-effort: the review must never break triage."""
    try:
        from agents.dependency_review import (  # noqa: PLC0415
            run_dependency_review,
        )

        run_dependency_review(spec_dir, project_dir)
    except Exception:  # noqa: BLE001 - dep review must never break triage
        _triage_log.debug("triager: dependency review failed (degraded)", exc_info=True)


def _load_source_meta(spec_dir: Path, record_of: Path | None = None) -> dict:
    """context/source.json with identity from the ingest record (#1825)."""
    return source_identity.load(spec_dir, record_of)


def _write_empty_report(
    spec_dir: Path, mode: str, regenerated: Sequence[dict[str, Any]] = ()
) -> None:
    """Write empty placeholder reports for the no-candidates path."""
    from agents.triage_report import build_report, render_json, render_markdown

    empty_report = build_report(
        mode=mode,
        generated_at=_now_iso(),
        committed=[],
        flagged=[],
        rejected=[],
        collisions=[],
        dedup_input_count=0,
        regenerated=regenerated,
        environment=committed_env.report_block(spec_dir),
        deploy_not_proven=missing_deploy_proof(spec_dir),
    )
    findings_dir = spec_dir / "findings"
    findings_dir.mkdir(parents=True, exist_ok=True)
    (findings_dir / "triage_report.json").write_text(render_json(empty_report))
    (findings_dir / "triage_report.md").write_text(render_markdown(empty_report))


# ─── Auto-fire scheduler ─────────────────────────────────────────────────

_BG_TRIAGER_TASKS: set[asyncio.Task] = set()


def schedule_triager(
    spec_dir: Path,
    project_dir: Path,
    mode: Literal["initial", "rerun"] = "initial",
) -> asyncio.Task | None:
    """Fire-and-forget Triager, gated by ``TFACTORY_AUTO_TRIAGE``.

    Default ON (env var unset or "1"). Test fixtures should set
    ``TFACTORY_AUTO_TRIAGE=0`` to keep evaluator's success path from
    auto-advancing.
    """
    if os.environ.get("TFACTORY_AUTO_TRIAGE", "1") == "0":
        return None
    task = asyncio.create_task(run_triager(spec_dir, project_dir, mode=mode))
    return anchor_stage_task(
        task,
        _BG_TRIAGER_TASKS,
        spec_dir=spec_dir,
        stage="triager",
        failed_status="triager_failed",
    )
