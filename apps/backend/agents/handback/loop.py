"""Bounded closed-loop decision for the AIFactory hand-back (#187, epic #182).

After TFactory hands a correction to AIFactory and AIFactory's QA Fixer runs,
TFactory re-tests. This module is the *decision* half of that loop — pure and
unit-testable — while the polling + ``task_rerun`` orchestration lives in the
``/tfactory-fixloop`` skill (driven by ``/loop``), mirroring how
``/tfactory-watch`` keeps its verdict logic testable and its polling in the
skill.

The loop is bounded the same way the Planner's replan loop is
(``replan_count >= 2 → stuck``):

  - **passed** — the latest run has no failing tests; the feature is fixed.
  - **stuck**  — the correction-cycle cap is reached, OR the same tests still
    fail after a correction (no progress). A human takes over.
  - **retest** — there are failures and we're under the cap and making progress:
    hand back again + re-test.

Loop state (``correction_cycle`` + ``last_failure_signature`` +
``round1_ledger``) is persisted in ``context/source.json`` alongside the cycle
counter seeded by the snapshotter (P1). ``round1_ledger`` is written once, at
the first correction, and freezes the review scope: from round 2 only rejects
that ``request.blocker_category`` classifies count as failures (#1648).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agents.confidence import reason_lines

from .request import blocker_category, round1_ledger

__all__ = [
    "NOT_RUN",
    "LoopDecision",
    "decide_loop",
    "failure_signature",
    "has_verdicts",
    "judged_this_run",
    "max_cycles",
    "read_loop_state",
    "read_round1_ledger",
    "record_cycle",
    "unrun_failures",
]

# Mirrors the Planner's replan cap. Override with TFACTORY_HANDBACK_MAX_CYCLES.
_DEFAULT_MAX_CYCLES = 2

# The verdict label that counts as a failing test (kept in step with
# ``request._FAILING_VERDICTS``).
_FAILING_VERDICTS = frozenset({"reject"})


@dataclass(frozen=True)
class LoopDecision:
    action: str  # "passed" | "stuck" | "retest"
    reason: str
    cycle: int

    def to_dict(self) -> dict:
        return {"action": self.action, "reason": self.reason, "cycle": self.cycle}


def max_cycles() -> int:
    """The correction-cycle cap. Env-tunable; defaults to 2."""
    raw = os.environ.get("TFACTORY_HANDBACK_MAX_CYCLES")
    if raw is None:
        return _DEFAULT_MAX_CYCLES
    try:
        val = int(raw)
    except ValueError:
        return _DEFAULT_MAX_CYCLES
    return val if val > 0 else _DEFAULT_MAX_CYCLES


def failure_signature(verdicts: dict, ledger: dict[str, Any] | None = None) -> set[str]:
    """The set of failing test_ids in a run — the loop's progress fingerprint.

    With a round-1 ``ledger`` only blockers count; other rejects are notes.
    """
    return {
        entry.get("test_id")
        for entry in verdicts.get("verdicts", []) or []
        if isinstance(entry, dict)
        and entry.get("verdict") in _FAILING_VERDICTS
        and (ledger is None or blocker_category(entry, ledger) is not None)
    }


# Prefix of the measured reason on a test that could not run (#1929).
NOT_RUN = "not run: "


def unrun_failures(
    verdicts: dict[str, Any], ledger: dict[str, Any], previous: set[str]
) -> set[str]:
    """test_ids that failed before and could not run this time.

    A test failed before when its id is in ``previous``, or round 1 rejected its
    id or file name: the re-run re-plans and may rename an unchanged test.
    """
    return {
        str(entry.get("test_id"))
        for entry in verdicts.get("verdicts", []) or []
        if isinstance(entry, dict)
        and (
            entry.get("verdict") == "not_run"  # the app did not start (#2018)
            or any(
                source == "system" and text.startswith(NOT_RUN)
                for text, source in reason_lines(entry)
            )
        )
        and (entry.get("test_id") in previous or blocker_category(entry, ledger) == "a")
    }


def has_verdicts(verdicts: Any) -> bool:
    """True when ``verdicts.json`` was readable and judged at least one test."""
    rows = verdicts.get("verdicts") if isinstance(verdicts, dict) else None
    return isinstance(rows, list) and any(
        isinstance(row, dict)
        and row.get("test_id") not in (None, "")
        and row.get("verdict") in ("accept", "reject", "flag")
        for row in rows
    )


def judged_this_run(status: dict[str, Any]) -> bool:
    """True when the run got as far as the Triager, so the verdicts are its own.

    An allow-list (#1866): any other status (``generated_empty``, ``stalled``,
    ``*_failed``...) may sit on an earlier run's ``verdicts.json``.
    """
    return status.get("status") in (
        "triaged",
        "triaged_empty",
        "triager_failed",
    ) and status.get("phase") not in ("identity_mismatch", "triager_no_candidates")


def decide_loop(
    *,
    cycle: int,
    current_failures: set[str],
    previous_failures: set[str] | None,
    cap: int | None = None,
) -> LoopDecision:
    """Decide the next loop action from the latest run's failing set.

    Args:
        cycle: how many correction cycles have already run for this spec.
        current_failures: failing test_ids in the latest run.
        previous_failures: failing test_ids from the prior run (``None`` on the
            first pass — no correction has happened yet).
        cap: correction-cycle cap (defaults to ``max_cycles()``).
    """
    limit = max_cycles() if cap is None else cap

    if not current_failures:
        return LoopDecision("passed", "no blocking failures remain", cycle)

    if cycle >= limit:
        return LoopDecision(
            "stuck", f"reached the correction-cycle cap ({limit})", cycle
        )

    if previous_failures is not None and current_failures == previous_failures:
        return LoopDecision(
            "stuck",
            "the same tests still fail after a correction (no progress)",
            cycle,
        )

    n = len(current_failures)
    return LoopDecision("retest", f"{n} failing test(s) — hand back + re-test", cycle)


def _source_path(spec_dir: Path | str) -> Path:
    return Path(spec_dir) / "context" / "source.json"


def read_loop_state(spec_dir: Path | str) -> tuple[int, set[str] | None]:
    """Read ``(correction_cycle, last_failure_signature)`` from source.json.

    Returns ``(0, None)`` when source.json is missing/unreadable or the loop
    has not run yet.
    """
    try:
        data = json.loads(_source_path(spec_dir).read_text())
    except (OSError, ValueError):
        return 0, None
    cycle = int(data.get("correction_cycle") or 0)
    sig = data.get("last_failure_signature")
    return cycle, (set(sig) if isinstance(sig, list) else None)


def read_round1_ledger(spec_dir: Path | str) -> dict[str, Any] | None:
    """The round-1 ledger from source.json, or ``None`` when there is none."""
    try:
        data = json.loads(_source_path(spec_dir).read_text())
    except (OSError, ValueError):
        return None
    ledger = data.get("round1_ledger") if isinstance(data, dict) else None
    return ledger if isinstance(ledger, dict) else None


def record_cycle(
    spec_dir: Path | str,
    *,
    cycle: int,
    failure_signature: set[str],
    verdicts: dict[str, Any] | None = None,
) -> None:
    """Persist the new cycle count + failing signature into source.json.

    Given the round-1 ``verdicts`` at ``cycle == 1``, also writes
    ``round1_ledger`` — once, never overwritten.
    """
    path = _source_path(spec_dir)
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        data = {}
    # cycle == 1 only: a legacy workspace past round 1 must not record a later
    # round as "round 1".
    if verdicts is not None and cycle == 1 and "round1_ledger" not in data:
        data["round1_ledger"] = round1_ledger(verdicts)
    data["correction_cycle"] = cycle
    data["last_failure_signature"] = sorted(failure_signature, key=str)
    data.pop("guard_base_sha", None)
    data.pop("handback_sha", None)
    path.write_text(json.dumps(data, indent=2))
