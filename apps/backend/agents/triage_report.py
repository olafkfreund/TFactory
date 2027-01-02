"""Triager report rendering — Task 8 (#9) commit 3 + Task 11 (#27) commit 4
+ Task 16 (#32) commit 4 follow-up (evidence-links).

Pure-compute renderer that takes the output of commit 2's dedup +
rank primitives and produces two artefacts:

  - ``triage_report.json`` — structured, machine-readable, stable
    key ordering. Task 9's portal reads this for the lane status grid.

  - ``triage_report.md`` — human-readable. Task 8 commit 5's PR
    comment helper pastes this into the gh pr comment body.

Both renderers are deterministic: given the same TriageReport input,
they produce byte-identical output. That's enforced via a golden-file
snapshot test in tests/test_triage_report.py — anyone who changes the
format has to regenerate the golden file deliberately.

Task 11 (commit 4) extends the report with per-candidate ``intent``
fields (``"create"`` / ``"update"`` / ``"skip"``) surfaced from the
catalog lookup step in ``agents/triager.py``.  A new ``skipped`` bucket
lists operator-locked candidates that were not committed.

Task 16 follow-up (deferred from #32 commit 4): when ``build_report``
is given a ``spec_dir``, the Markdown renderer surfaces portal evidence
links per accepted/flagged candidate.  Evidence URLs follow the contract
shipped in Task 14:
``/api/tfactory/tasks/{spec_id}/evidence/{test_id}/{artifact}``.
Reviewers click the links to inspect screenshots, video, trace.zip and
network HAR for the test before trusting the AI-generated assertion.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agents.confidence import reason_lines
from agents.triage_dedup import DedupCollision, TriageCandidate

if TYPE_CHECKING:
    pass


# ─── Data shape ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class TriageReport:
    """Structured report assembled from dedup + rank output.

    The Triager's commit-5 wiring will:
      1. Read verdicts.json from the Evaluator
      2. Wrap entries as TriageCandidates
      3. Filter out rejects → call dedup_candidates → rank_candidates
      4. Bucket the ranked survivors by verdict label
      5. Pass everything here

    Args (positional):
        mode: 'initial' or 'rerun'.
        generated_at: ISO-8601 timestamp (caller-supplied so tests
            can pin it for the golden snapshot).
        committed: Ranked TriageCandidates with verdict == 'accept'.
        flagged: Ranked TriageCandidates with verdict == 'flag'.
        rejected: TriageCandidates with verdict == 'reject' (NOT ranked
            among the survivors; just listed in input order for the
            report).
        skipped: TriageCandidates excluded because operator_locked
            (Task 11 / #27).
        collisions: DedupCollisions encountered while building the
            survivor set.
        dedup_input_count: How many candidates went IN to dedup. The
            difference vs len(committed)+len(flagged)+len(collisions)
            shows what happened.
        decisions: Mapping from test_id → CandidateDecision (Task 11).
            When absent, all candidates are treated as CREATE intent
            in the rendered output.
    """

    mode: str
    generated_at: str
    committed: tuple[TriageCandidate, ...] = field(default_factory=tuple)
    flagged: tuple[TriageCandidate, ...] = field(default_factory=tuple)
    rejected: tuple[TriageCandidate, ...] = field(default_factory=tuple)
    skipped: tuple[TriageCandidate, ...] = field(default_factory=tuple)
    not_run: tuple[TriageCandidate, ...] = field(default_factory=tuple)  # #2018
    # #2050: test_file → why it stays in the report and is not committed.
    not_committed: dict[str, str] = field(default_factory=dict)
    collisions: tuple[DedupCollision, ...] = field(default_factory=tuple)
    dedup_input_count: int = 0
    decisions: dict = field(default_factory=dict)  # test_id → CandidateDecision
    # Task 16 follow-up: test_id → evidence_urls dict (per evidence_urls_for_test).
    # Empty when build_report was called without spec_dir (e.g. v0.1 callers).
    evidence_urls_by_test_id: dict = field(default_factory=dict)
    # #37: test_id → flaky-history summary (runs / flip_rate / classification).
    # Empty when build_report was called without spec_dir or no history exists.
    flaky_by_test_id: dict = field(default_factory=dict)
    # #241: the Backstage entity ref of the system-under-test these tests cover
    # (``component:default/<name>``). None when no repo/component could be
    # resolved. Surfaced in the report header + JSON for catalog linkage.
    component_ref: str | None = None
    # #1260: the git_writer error when the accepted tests were NOT delivered.
    # None means the write succeeded (or was a declared dry-run). When set, the
    # accepted candidates are still listed — under a heading that says they did
    # not land — and ``committed_count`` reads 0, because nothing was committed.
    delivery_error: str | None = None
    # The paths the git writer put on the branch; empty after a dry run or a
    # skipped write. None: no writer result was given (#2053).
    delivered_paths: frozenset[str] | None = None
    # Why the write never ran (dry run, no branch): not a failure.
    not_delivered_reason: str | None = None
    regenerated: tuple[dict[str, Any], ...] = ()

    source_suites: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    # #1647: files the correction declared as test changes.
    test_changes: tuple[dict[str, Any], ...] = ()
    # Factory#4091: the commit, locks and image of an app with a committed environment.
    environment: dict[str, Any] | None = None
    # #2094: why a required deploy lane gave no result.
    deploy_not_proven: str | None = None

    @property
    def accepted_count(self) -> int:
        """How many candidates the triage ACCEPTED (#1260). Independent of
        whether they were delivered."""
        return len(self.committed)

    @property
    def delivered(self) -> tuple[TriageCandidate, ...]:
        """The accepted tests that reached the branch (#2053)."""
        if self.delivery_error:
            return ()
        paths = self.delivered_paths
        if paths is not None:
            paths = frozenset(Path(p).as_posix() for p in paths)
        return tuple(
            c
            for c in self.committed
            if c.test_file not in self.not_committed
            and (paths is None or Path(c.test_file).as_posix() in paths)
        )

    @property
    def committed_count(self) -> int:
        """How many accepted tests were actually COMMITTED (#1260).

        Zero when the git write failed. ``accepted_count`` is the count of what
        triage decided; this is the count of what landed. Conflating them let a
        run whose ``git_writer.ok`` was false report "5 committed" for work that
        reached no branch.
        """
        return len(self.delivered)

    @property
    def rejected_count(self) -> int:
        return len(self.rejected)

    @property
    def flagged_count(self) -> int:
        return len(self.flagged)

    @property
    def skipped_count(self) -> int:
        return len(self.skipped)


# ─── Build helper ───────────────────────────────────────────────────────


def _collect_evidence_urls(
    spec_dir: Path,
    candidates: Sequence[TriageCandidate],
) -> dict[str, dict]:
    """Walk ``spec_dir/findings/evidence/<test_id>/`` for each candidate
    and build a ``{test_id → evidence_urls dict}`` mapping for the renderer.

    Returns an empty dict if no candidate has evidence on disk. Failures
    to read evidence layout for any single test are swallowed so the
    report never crashes on a malformed evidence dir.
    """
    try:
        from agents.evidence.layout import evidence_urls_for_test
    except Exception:
        return {}
    spec_id = spec_dir.name
    out: dict[str, dict] = {}
    for c in candidates:
        evidence_dir = spec_dir / "findings" / "evidence" / c.test_id
        if not evidence_dir.is_dir():
            continue
        try:
            urls = evidence_urls_for_test(spec_id, c.test_id, evidence_dir)
        except Exception:
            continue
        if urls:
            out[c.test_id] = urls
    return out


def build_report(
    *,
    mode: str,
    generated_at: str,
    committed: Sequence[TriageCandidate],
    flagged: Sequence[TriageCandidate],
    rejected: Sequence[TriageCandidate],
    collisions: Sequence[DedupCollision],
    dedup_input_count: int,
    skipped: Sequence[TriageCandidate] = (),
    not_run: Sequence[TriageCandidate] = (),
    not_committed: dict[str, str] | None = None,
    decisions: dict | None = None,
    spec_dir: Path | None = None,
    component_ref: str | None = None,
    delivery_error: str | None = None,
    delivered_paths: frozenset[str] | None = None,
    not_delivered_reason: str | None = None,
    regenerated: Sequence[dict[str, Any]] = (),
    source_suites: Sequence[dict[str, Any]] = (),
    test_changes: Sequence[dict[str, Any]] = (),
    environment: dict[str, Any] | None = None,
    deploy_not_proven: str | None = None,
) -> TriageReport:
    """Construct a TriageReport from the Triager's commit-5 working set.

    All sequences are converted to tuples so the resulting dataclass
    is fully immutable. Caller controls ordering — pass ranked
    sequences for ``committed`` + ``flagged`` if you want the report
    to reflect rank order.

    Args:
        skipped: Candidates excluded because ``operator_locked`` (Task 11).
        decisions: Mapping test_id → CandidateDecision (Task 11); surfaced
            per candidate in the JSON + Markdown renderers.
        spec_dir: When provided, the report walks
            ``spec_dir/findings/evidence/<test_id>/`` per accepted/flagged
            candidate and surfaces portal evidence links in the Markdown
            (Task 16 follow-up). When None, evidence rendering is skipped.
    """
    evidence_urls_by_test_id: dict[str, dict] = {}
    flaky_by_test_id: dict[str, dict] = {}
    if spec_dir is not None:
        evidence_urls_by_test_id = _collect_evidence_urls(
            spec_dir,
            tuple(committed) + tuple(flagged),
        )
        flaky_by_test_id = _collect_flaky_history(
            spec_dir,
            tuple(committed) + tuple(flagged) + tuple(rejected),
        )
    return TriageReport(
        mode=mode,
        generated_at=generated_at,
        committed=tuple(committed),
        flagged=tuple(flagged),
        rejected=tuple(rejected),
        skipped=tuple(skipped),
        not_run=tuple(not_run),
        not_committed=dict(not_committed or {}),
        collisions=tuple(collisions),
        dedup_input_count=dedup_input_count,
        decisions=dict(decisions) if decisions else {},
        evidence_urls_by_test_id=evidence_urls_by_test_id,
        flaky_by_test_id=flaky_by_test_id,
        component_ref=component_ref,
        delivery_error=delivery_error,
        delivered_paths=delivered_paths,
        not_delivered_reason=not_delivered_reason,
        regenerated=tuple(regenerated),
        source_suites=tuple(source_suites),
        test_changes=tuple(test_changes),
        environment=environment,
        deploy_not_proven=deploy_not_proven,
    )


def _collect_flaky_history(
    spec_dir: Path,
    candidates: Sequence[TriageCandidate],
) -> dict[str, dict]:
    """Look up each candidate's cross-run flip-rate from the project-level
    flaky-history store (``<workspace>/<project>/test_history.json``) and
    return ``{test_id → summary}`` for those with at least one prior run (#37).
    """
    store = spec_dir.parent.parent / "test_history.json"
    if not store.exists():
        return {}
    try:
        from agents.flaky_history import load_history
    except Exception:  # noqa: BLE001
        return {}
    out: dict[str, dict] = {}
    for c in candidates:
        try:
            hist = load_history(store, c.test_id)
        except Exception:  # noqa: BLE001
            continue
        if hist.runs:
            out[c.test_id] = hist.as_dict()
    return out


# ─── JSON renderer ──────────────────────────────────────────────────────


def _candidate_to_json(c: TriageCandidate, decisions: dict | None = None) -> dict:
    """Minimal candidate projection for the JSON report. The full
    verdict dict is included so portal consumers don't need to
    cross-reference verdicts.json.

    Task 11: includes the ``intent`` field from the CandidateDecision
    when decisions is provided.
    """
    result: dict = {
        "test_id": c.test_id,
        "test_file": c.test_file,
        "verdict": c.verdict,
    }
    # CI parity (#302): lift the status onto the candidate so portal
    # consumers don't have to dig into the nested verdict dict.
    ci_parity = (c.verdict.get("signals_summary") or {}).get("ci_parity")
    if ci_parity:
        result["ci_parity"] = ci_parity
    if decisions is not None:
        decision = decisions.get(c.test_id)
        if decision is not None:
            result["intent"] = decision.intent
            if decision.update_target_file is not None:
                result["update_target_file"] = decision.update_target_file
            if decision.skip_reason is not None:
                result["skip_reason"] = decision.skip_reason
            if decision.derived_test_file is not None:
                result["derived_test_file"] = decision.derived_test_file
        else:
            result["intent"] = "create"
    return result


def _collision_to_json(coll: DedupCollision) -> dict:
    return {
        "kind": coll.kind,
        "representative": coll.representative.test_id,
        "dropped": [d.test_id for d in coll.dropped],
    }


def _regenerated_to_json(entry: dict[str, Any]) -> dict[str, Any]:
    original = entry["original"]
    return {
        "original": original["test_id"] if isinstance(original, dict) else original,
        "reason_kind": entry["reason_kind"],
        "quoted_ac": entry.get("quoted_ac"),
        "replacement_id": entry["replacement_id"],
        "replacement_quote": entry.get("replacement_quote"),
        "outcome": entry["outcome"],
        "reason": entry.get("reason"),
        **(
            {"split_evidence": True, "criterion": entry.get("criterion")}
            if entry.get("split_evidence")
            else {}
        ),
    }


def render_json(report: TriageReport) -> str:
    """Render the report as deterministic JSON.

    Uses sort_keys=True + indent=2 so byte-identical output is
    reproducible. The keys at the top level follow a stable order
    via sort_keys; per-test entries use the natural dict order
    (which Python now preserves).

    Task 11: includes per-candidate ``intent`` field and a
    ``skipped`` bucket for operator-locked candidates.
    """
    decisions = report.decisions or None
    doc = {
        "triager_version": "task8-commit3",
        "mode": report.mode,
        "generated_at": report.generated_at,
        "component_ref": report.component_ref,
        "summary": {
            "dedup_input_count": report.dedup_input_count,
            "accepted_count": report.accepted_count,
            "committed_count": report.committed_count,
            "delivery_error": report.delivery_error,
            **(
                {"not_delivered_reason": report.not_delivered_reason}
                if report.not_delivered_reason and report.committed
                else {}
            ),
            "flagged_count": report.flagged_count,
            "rejected_count": report.rejected_count,
            "regenerated_count": len(report.regenerated),
            "skipped_count": report.skipped_count,
            "dedup_collision_count": len(report.collisions),
        },
        **({"not_committed": report.not_committed} if report.not_committed else {}),
        "accepted": [_candidate_to_json(c, decisions) for c in report.committed],
        "committed": [_candidate_to_json(c, decisions) for c in report.delivered],
        "flagged": [_candidate_to_json(c, decisions) for c in report.flagged],
        "rejected": [_candidate_to_json(c) for c in report.rejected],
        "regenerated": [_regenerated_to_json(entry) for entry in report.regenerated],
        "skipped": [_candidate_to_json(c, decisions) for c in report.skipped],
        "dedup_collisions": [_collision_to_json(c) for c in report.collisions],
    }
    if report.not_run:
        doc["not_run"] = [_candidate_to_json(c) for c in report.not_run]
    if report.source_suites:
        doc["source_suites"] = list(report.source_suites)
    if report.test_changes:
        doc["test_changes"] = list(report.test_changes)
    if report.environment:
        doc["environment"] = report.environment
    if report.deploy_not_proven:
        doc["deploy_not_proven"] = report.deploy_not_proven
    return json.dumps(doc, indent=2, sort_keys=True) + "\n"


# ─── Markdown renderer ──────────────────────────────────────────────────


def _md_text(value: Any, limit: int) -> str:
    """Untrusted text on one Markdown line: no newlines or backticks, truncated."""
    return " ".join(str(value or "").replace("`", " ").split())[:limit]


def _signal_summary_line(c: TriageCandidate) -> str:
    """Compact one-line summary of the verdict's signals for the MD report."""
    summary = c.verdict.get("signals_summary") or {}
    cov = summary.get("coverage_delta_pct", 0.0)
    try:
        cov_str = f"{float(cov):+.2f}%"
    except (TypeError, ValueError):
        cov_str = "?"
    reason = summary.get("mutation_reason")
    why = f" ({_md_text(reason, 80)})" if reason else ""
    line = (
        f"coverage {cov_str}, "
        f"stability={summary.get('stability', '?')}, "
        f"mutation={summary.get('mutation', '?')}{why}, "
        f"semantic={c.verdict.get('semantic_relevance', '?')}"
    )
    # CI parity (#302) — only when the Evaluator stamped it (Python lanes).
    ci_parity = summary.get("ci_parity")
    if ci_parity:
        line += f", ci_parity={ci_parity}"
    # Numeric confidence (#238) when the Evaluator stamped it.
    conf = summary.get("confidence")
    if isinstance(conf, (int, float)) and not isinstance(conf, bool):
        line += f", confidence={float(conf):.2f}"
    line += _red_proof_suffix(c.verdict.get("red_proof"))
    return line


def _red_proof_suffix(rp: Any) -> str:
    """``, red_proof=...`` for a verdict stamped by the red-proof check (#1647)."""
    if not isinstance(rp, dict):
        return ""
    label = rp.get("label", "?")
    out = f", red_proof={label} (base {rp.get('base', '?')}, candidate {rp.get('candidate', '?')})"
    if label == "passes_on_nothing":
        out += " PROVES NOTHING"
    elif label == "could_not_compare" and rp.get("reason"):
        out += f": {rp['reason']}"
    return out


def _intent_label(decisions: dict, test_id: str) -> str:
    """Return a human-readable intent label for the Markdown report.

    Formats:
      - ``UPDATE existing tests/foo.py``
      - ``CREATE new tests/bar.spec.ts``
      - ``SKIP (operator locked)``
      - ``CREATE new`` (when derived_test_file is unknown)
    """
    decision = decisions.get(test_id) if decisions else None
    if decision is None:
        return ""
    if decision.intent == "update":
        target = decision.update_target_file or "?"
        return f"UPDATE existing {target}"
    if decision.intent == "skip":
        reason = decision.skip_reason or "unknown reason"
        return f"SKIP ({reason})"
    # intent == "create"
    derived = decision.derived_test_file
    if derived:
        return f"CREATE new {derived}"
    return "CREATE new"


def _evidence_md_lines(urls: dict) -> list[str]:
    """Render an evidence-URLs dict as markdown bullets.

    Ordering is fixed (screenshots → video → trace → network → others)
    so the report stays byte-identical for the same input. Screenshot
    URLs are emitted as a single bullet with a count.
    """
    lines: list[str] = []
    shots = urls.get("screenshots")
    if isinstance(shots, list) and shots:
        lines.append(
            f"  - evidence: 📸 {len(shots)} screenshot"
            f"{'s' if len(shots) != 1 else ''} "
            + " · ".join(f"[{i + 1}]({u})" for i, u in enumerate(shots))
        )
    if isinstance(urls.get("video"), str):
        lines.append(f"  - evidence: 🎥 [video]({urls['video']})")
    if isinstance(urls.get("trace"), str):
        lines.append(f"  - evidence: 🔍 [trace.zip]({urls['trace']})")
    if isinstance(urls.get("network"), str):
        lines.append(f"  - evidence: 🌐 [network.har]({urls['network']})")
    # Surface any other top-level string URLs (e.g. console.log captured
    # by the runner) in stable key order so the renderer stays deterministic.
    seen = {"screenshots", "video", "trace", "network"}
    for key in sorted(urls.keys()):
        if key in seen:
            continue
        val = urls[key]
        if isinstance(val, str):
            lines.append(f"  - evidence: 📄 [{key}]({val})")
    return lines


def _candidate_md_block(
    c: TriageCandidate,
    *,
    show_reasons: bool = True,
    decisions: dict | None = None,
    evidence_urls: dict | None = None,
    flaky: dict | None = None,
) -> str:
    """Render one candidate as a markdown sub-section."""
    lines = [
        f"- **`{c.test_id}`** — `{c.test_file}`",
        f"  - signals: {_signal_summary_line(c)}",
    ]
    if flaky and flaky.get("runs"):
        lines.append(
            f"  - flaky history: {flaky.get('classification', '?')} "
            f"(flip_rate={flaky.get('flip_rate', 0.0):.2f} over "
            f"{flaky.get('runs', 0)} runs)"
        )
    if decisions:
        label = _intent_label(decisions, c.test_id)
        if label:
            lines.append(f"  - intent: {label}")
    if evidence_urls:
        lines.extend(_evidence_md_lines(evidence_urls))
    if show_reasons:
        # Labelled per line (#1195): this Markdown is also the PR comment, and
        # the judge LLM's prose must not read like a measurement.
        for text, source in reason_lines(c.verdict):
            label = "measured" if source == "system" else "model (LLM-authored)"
            lines.append(f"  - {label}: {text}")
    return "\n".join(lines)


def _section(title: str, body: str | None) -> str:
    """One markdown section. ``body`` may be None or empty → emits
    a placeholder line so the section's structure stays consistent."""
    if not body:
        return f"## {title}\n\n_(none)_\n"
    return f"## {title}\n\n{body}\n"


def _not_committed_md(report: TriageReport) -> str:
    kinds = {c.test_file: "accepted, " for c in report.committed}
    kinds |= {c.test_file: "flagged, " for c in report.flagged}
    return "\n".join(
        f"- `{_md_text(path, 200)}` — {kinds.get(path, '')}not committed: "
        f"{_md_text(why, 200)}"
        for path, why in report.not_committed.items()
    )


def _environment_md(environment: dict[str, Any]) -> str:
    lines = [f"- Commit: `{_md_text(environment['commit'], 64)}`"]
    lines += [
        f"- `{_md_text(path, 200)}`: SHA-256 `{_md_text(digest, 64)}`"
        for path, digest in environment["files"].items()
    ]
    image = _md_text(environment["image"], 300) or "none"
    lines.append(f"- Runner image: `{image}`")
    if environment["image_digest"] == "no digest":
        lines[-1] += " (no digest, so the image can change)"
    lines += [
        f"- Not locked: `{_md_text(path, 200)}`" for path in environment["not_locked"]
    ]
    return "\n".join(lines)


def render_markdown(report: TriageReport) -> str:
    """Render the TriageReport as human-readable Markdown.

    Sections:
      1. # Triage Report  (title + mode + generated_at line)
      2. ## Summary  (counts table)
      3. ## Committed  (ranked accepted tests, with intent)
      4. ## Flagged  (ranked flagged tests, with intent)
      5. ## Skipped  (operator-locked, Task 11)
      6. ## Rejected  (rejects, input order, with reasons)
      7. ## Regenerated tests  (originals and replacement outcomes)
      8. ## Dedup Collisions  (representative ← dropped ids)
      9. Footer line with the triager_version

    Output ends with a single trailing newline.
    """
    decisions = report.decisions or None

    summary_table = (
        "| Bucket | Count |\n"
        "|---|---:|\n"
        f"| Dedup input | {report.dedup_input_count} |\n"
        f"| Accepted | {report.accepted_count} |\n"
        f"| Committed (accept) | {report.committed_count} |\n"
        f"| Flagged | {report.flagged_count} |\n"
        f"| Skipped (operator locked) | {report.skipped_count} |\n"
        f"| Rejected | {report.rejected_count} |\n"
        f"| Dedup collisions | {len(report.collisions)} |\n"
    )
    if report.not_run:
        summary_table += f"| Did not run | {len(report.not_run)} |\n"

    ev_urls_by_id = report.evidence_urls_by_test_id or {}
    flaky_by_id = report.flaky_by_test_id or {}
    committed_body = "\n".join(
        _candidate_md_block(
            c,
            decisions=decisions,
            evidence_urls=ev_urls_by_id.get(c.test_id),
            flaky=flaky_by_id.get(c.test_id),
        )
        # Nothing delivered: still show the accepted tests, under another heading.
        for c in report.delivered or report.committed
        if c.test_file not in report.not_committed
    )
    flagged_body = "\n".join(
        _candidate_md_block(
            c,
            decisions=decisions,
            evidence_urls=ev_urls_by_id.get(c.test_id),
            flaky=flaky_by_id.get(c.test_id),
        )
        for c in report.flagged
        if c.test_file not in report.not_committed
    )
    skipped_body = "\n".join(
        _candidate_md_block(c, show_reasons=False, decisions=decisions)
        for c in report.skipped
    )
    rejected_body = "\n".join(
        _candidate_md_block(c, flaky=flaky_by_id.get(c.test_id))
        for c in report.rejected
    )
    regenerated_lines = []
    discarded_lines = []
    for entry in report.regenerated:
        row = _regenerated_to_json(entry)
        if row["outcome"] == "discarded":
            quote = " ".join(row["replacement_quote"].split())[:200]
            discarded_lines.append(f'- `{row["original"]}` — contradicts: "{quote}"')
        replacement = row["replacement_id"] or "none"
        reason = " ".join((row["reason"] or "").split())
        line = (
            f"- `{row['original']}` ({row['reason_kind']}) → "
            f"`{replacement}` ({row['outcome']})"
        )
        regenerated_lines.append(f"{line} — {reason}" if reason else line)
    test_change_lines = [
        f"- `{_md_text(t.get('file'), 200)}` — {_md_text(t.get('why'), 200)}"
        for t in report.test_changes
        if isinstance(t, dict)
    ]
    collisions_body = "\n".join(
        f"- **{coll.kind}**: kept `{coll.representative.test_id}`, "
        f"dropped {', '.join(f'`{d.test_id}`' for d in coll.dropped)}"
        for coll in report.collisions
    )

    parts = [
        "# Triage Report\n",
        f"_Mode: {report.mode} · Generated at {report.generated_at}_\n",
    ]
    if report.delivery_error:
        # #1260: an unsuccessful write must not print a "Committed" table. The
        # accepted tests are still listed — under a heading that says they did
        # not land — so a reader gets the work AND the fact it was not delivered.
        parts.append(
            "> **Delivery FAILED — nothing was committed.** "
            f"{report.accepted_count} test(s) were accepted and none reached the "
            f"branch: `{report.delivery_error}`\n"
        )
    if report.component_ref:
        parts.append(f"_Covers: `{report.component_ref}`_\n")
    parts += [
        _section("Summary", summary_table),
        *(
            [_section("Environment", _environment_md(report.environment))]
            if report.environment
            else []
        ),
        *(
            [_section("Deploy not proven", _md_text(report.deploy_not_proven, 500))]
            if report.deploy_not_proven
            else []
        ),
        _section(
            "Accepted but NOT committed (delivery failed)"
            if report.delivery_error
            else "Accepted, not delivered"
            if report.committed and not report.delivered
            else "Committed",
            committed_body,
        ),
        _section("Flagged", flagged_body),
        *(
            [_section("Not committed", _not_committed_md(report))]
            if report.not_committed
            else []
        ),
        _section("Skipped", skipped_body),
        _section("Rejected", rejected_body),
        *(
            [
                _section(
                    "Did not run",
                    "\n".join(_candidate_md_block(c) for c in report.not_run),
                )
            ]
            if report.not_run
            else []
        ),
        *(
            [
                _section(
                    "Checked-in test suites",
                    "\n".join(
                        f"- **{row['verdict']}** `{row['test_file']}` "
                        f"({row['source_suite']['ac_id']}, "
                        f"`{row['source_suite'].get('source_sha') or 'revision unavailable'}`) — "
                        + "; ".join(row.get("reasons") or ())
                        for row in report.source_suites
                    ),
                )
            ]
            if report.source_suites
            else []
        ),
        *(
            [_section("Discarded (test contradicts spec)", "\n".join(discarded_lines))]
            if discarded_lines
            else []
        ),
        *(
            [_section("Tests changed by the correction", "\n".join(test_change_lines))]
            if test_change_lines
            else []
        ),
        _section("Regenerated tests", "\n".join(regenerated_lines)),
        _section("Dedup Collisions", collisions_body),
        "---\n",
        "_Rendered by triager-task8-commit3._\n",
    ]
    return "\n".join(parts)
