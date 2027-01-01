"""Build a correction request from TFactory's failure artifacts (#184).

Part of epic #182 — the TFactory→AIFactory hand-back. When TFactory's pipeline
surfaces problems in a feature it tested, this module turns the failure
artifacts (``findings/verdicts.json`` + ``findings/triage_report.json``, plus an
optional visual-inspection correction plan) into a structured
``CorrectionRequest`` that the renderer (``render.py``) emits as a
``QA_FIX_REQUEST.md``-shaped payload for AIFactory's QA Fixer.

This is **pure compute** — no LLM, no network, no filesystem. The caller reads
the JSON and passes already-parsed dicts; that keeps the unit tests trivial and
mirrors ``agents/cloud/issues.py`` (pure ``build_*``).

The "what counts as a failure to hand back" policy lives in one place
(``_is_failing``): per the approved design (`docs/plans/2026-06-03-aifactory-
tfactory-handback-design.md`) it is the Evaluator verdict ``reject``. Keeping it
centralised makes it a one-line change to also fold in, say, execution failures
later without touching the rest of the builder.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import PurePath
from typing import Any

from agents.confidence import reason_lines

__all__ = [
    "CorrectionRequest",
    "Failure",
    "blocker_category",
    "build_correction_request",
    "finding_id",
    "round1_ledger",
]

# Explains ``failing_tests[].reasons[].source`` inside the payload itself.
_REASON_PROVENANCE = (
    "failing_tests[].reasons[].source: 'model' = written by the Evaluator's "
    "judge LLM (an interpretation, not verified); 'system' = computed by "
    "TFactory from the run (#1195)"
)

# The verdict label(s) that signal a feature problem worth handing back.
_FAILING_VERDICTS = frozenset({"reject"})


def finding_id(test_id: object) -> str:
    """Stable id of a finding, derived from its test id (#1648)."""
    # str(): the verdict validator accepts a non-string test_id.
    return "F-" + hashlib.sha256(str(test_id).encode()).hexdigest()[:10]


def _ledger(source: dict[str, Any]) -> dict[str, Any] | None:
    """The round-1 ledger in source.json, or None (= round 1, or legacy)."""
    ledger = source.get("round1_ledger")
    return ledger if isinstance(ledger, dict) else None


def _entry_file(entry: dict[str, Any]) -> str | None:
    file = entry.get("test_file") or entry.get("file")
    return str(file) if file else None


def round1_ledger(verdicts: dict[str, Any]) -> dict[str, list[str]]:
    """What round 1 rejected and accepted: the frozen review scope (#1648).

    Test files are a second identity, because the re-run re-plans and the
    Planner may rename an unchanged test.
    """
    ids: dict[str, list[str]] = {"reject": [], "accept": []}
    files: dict[str, set[str]] = {"reject": set(), "accept": set()}
    for entry in verdicts.get("verdicts", []) or []:
        if not isinstance(entry, dict) or entry.get("test_id") is None:
            continue
        verdict = entry.get("verdict")
        if verdict not in ids:
            continue
        ids[verdict].append(str(entry["test_id"]))
        file = _entry_file(entry)
        if file:
            files[verdict].add(file)
    return {
        "failing": sorted(set(ids["reject"])),
        "accepted": sorted(set(ids["accept"])),
        "failing_files": sorted(files["reject"]),
        "accepted_files": sorted(files["accept"]),
    }


@dataclass(frozen=True)
class Failure:
    """One failing test mapped to what AIFactory needs to fix it."""

    test_id: str
    test_file: str | None
    lane: str | None
    verdict: str
    reason: str
    acceptance_criterion: str | None = None
    # (text, "model" | "system") per reason line (#1195). ``reason`` above is
    # kept byte-identical for AIFactory's current receiver; this is additive.
    reasons: tuple[tuple[str, str], ...] = ()
    # Why this reject blocks, "a".."d" (see ``blocker_category``). None in
    # round 1 and for a non-blocking note (#1648).
    category: str | None = None

    @property
    def finding_id(self) -> str:
        return finding_id(self.test_id)

    @property
    def harm(self) -> str:
        return self.reason

    def to_dict(self) -> dict:
        return {
            "test_id": self.test_id,
            "file": self.test_file,
            "lane": self.lane,
            "verdict": self.verdict,
            "reason": self.reason,
            "reasons": [{"text": t, "source": s} for t, s in self.reasons],
            "acceptance_criterion": self.acceptance_criterion,
            "finding_id": self.finding_id,
            "category": self.category,
            "harm": self.harm,
        }


@dataclass(frozen=True)
class CorrectionRequest:
    """A correction hand-back targeting one AIFactory spec.

    ``aifactory`` is the ``source["aifactory"]`` envelope written by the
    snapshotter (P1): ``{project_id, spec_id, api_url, task_id}``. The sender
    (P4) reads it to know where to POST.
    """

    aifactory: dict
    failures: list[Failure] = field(default_factory=list)
    source_kind: str = "triage"  # "triage" | "visual_inspection"
    visual_plan: str | None = None
    # Rejects outside the frozen round-1 review scope: reported, not fixed.
    notes: list[Failure] = field(default_factory=list)

    @property
    def aifactory_task_id(self) -> str:
        af = self.aifactory or {}
        tid = af.get("task_id")
        if tid:
            return tid
        return f"{af.get('project_id', '?')}:{af.get('spec_id', '?')}"

    @property
    def nothing_to_hand_back(self) -> bool:
        """True when there is nothing for AIFactory to correct."""
        return not self.failures and not self.visual_plan

    def to_dict(self) -> dict:
        return {
            "aifactory_task_id": self.aifactory_task_id,
            "aifactory": dict(self.aifactory or {}),
            "source": self.source_kind,
            "failing_tests": [f.to_dict() for f in self.failures],
            "reason_provenance": _REASON_PROVENANCE,
            "has_visual_plan": self.visual_plan is not None,
            "notes": [f.to_dict() for f in self.notes],
        }


def _join_reasons(verdict_entry: dict) -> str:
    """Flatten the Evaluator's ``reasons`` into a single readable line."""
    reasons = verdict_entry.get("reasons")
    if isinstance(reasons, list):
        parts = [str(r).strip() for r in reasons if str(r).strip()]
        if parts:
            return "; ".join(parts)
    # Fall back to a single ``reason`` string, then the semantic call.
    for key in ("reason", "semantic_relevance"):
        val = verdict_entry.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return "(no reason recorded)"


def _is_failing(verdict_entry: dict) -> bool:
    return verdict_entry.get("verdict") in _FAILING_VERDICTS


def blocker_category(entry: dict[str, Any], ledger: dict[str, Any]) -> str | None:
    """Why a reject blocks after round 1, or None when it is only a note.

    First match: ``a`` it already failed in round 1; ``b`` round 1 accepted it
    (the repair broke it); ``c`` it names an acceptance criterion; ``d`` it is
    in the security lane. A test matches the ledger by id or by file name:
    the same file can be a relative path in one run and absolute in the next.
    """
    test_id = str(entry.get("test_id"))
    file = _entry_file(entry)
    name = PurePath(file).name if file else None

    def _in(ids_key: str, files_key: str) -> bool:
        if test_id in (ledger.get(ids_key) or []):
            return True
        return name is not None and name in {
            PurePath(str(f)).name for f in ledger.get(files_key) or []
        }

    if _in("failing", "failing_files"):
        return "a"
    if _in("accepted", "accepted_files"):
        return "b"
    if entry.get("acceptance_criterion") or entry.get("ac"):
        return "c"
    if (entry.get("lane") or entry.get("modality")) == "security":
        return "d"
    return None


def _file_map(triage_report: dict | None) -> dict[str, str]:
    """test_id → test_file, harvested from every triage_report bucket."""
    out: dict[str, str] = {}
    if not isinstance(triage_report, dict):
        return out
    for bucket in ("rejected", "accepted", "committed", "flagged", "tests"):
        for entry in triage_report.get(bucket, []) or []:
            if isinstance(entry, dict):
                tid = entry.get("test_id")
                tf = entry.get("test_file") or entry.get("file")
                if tid and tf:
                    out[tid] = tf
    return out


def build_correction_request(
    verdicts: dict,
    triage_report: dict | None,
    source: dict,
    *,
    visual_correction_plan: str | None = None,
) -> CorrectionRequest:
    """Assemble a :class:`CorrectionRequest` from TFactory failure artifacts.

    Args:
        verdicts: parsed ``findings/verdicts.json`` — ``{"verdicts": [...]}``.
        triage_report: parsed ``findings/triage_report.json`` (or ``None``);
            used only to enrich failures with each test's file path.
        source: parsed ``context/source.json`` — must carry the ``aifactory``
            envelope written by the snapshotter (P1).
        visual_correction_plan: optional prose from the visual module's
            ``render_correction_plan(...)`` (a **string**, not a dict). Present
            only for visual-inspection hand-backs.

    Returns:
        A ``CorrectionRequest``. Check ``.nothing_to_hand_back`` before sending —
        an all-accept run with no visual plan yields an empty request.
    """
    aifactory = dict(source.get("aifactory") or {})
    files = _file_map(triage_report)
    ledger = _ledger(source)

    failures: list[Failure] = []
    notes: list[Failure] = []
    for entry in verdicts.get("verdicts", []) or []:
        if not isinstance(entry, dict) or not _is_failing(entry):
            continue
        test_id = entry.get("test_id")
        if test_id is None or test_id == "":  # 0 is a real id: the ledger holds "0"
            test_id = "(unknown test)"
        category = blocker_category(entry, ledger) if ledger is not None else None
        is_note = ledger is not None and category is None
        (notes if is_note else failures).append(
            Failure(
                test_id=test_id,
                test_file=entry.get("test_file")
                or entry.get("file")
                or files.get(test_id),
                lane=entry.get("lane") or entry.get("modality"),
                verdict=str(entry.get("verdict")),
                reason=_join_reasons(entry),
                reasons=tuple(reason_lines(entry)),
                acceptance_criterion=entry.get("acceptance_criterion")
                or entry.get("ac"),
                category=category,
            )
        )

    # Stable ordering — deterministic renders + diffs.
    failures.sort(key=lambda f: str(f.test_id))
    notes.sort(key=lambda f: str(f.test_id))

    source_kind = "visual_inspection" if visual_correction_plan else "triage"
    return CorrectionRequest(
        aifactory=aifactory,
        failures=failures,
        source_kind=source_kind,
        visual_plan=visual_correction_plan,
        notes=notes,
    )
