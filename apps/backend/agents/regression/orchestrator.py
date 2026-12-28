"""Regression orchestrator — RFC-0018 #484 (part 4).

Ties the slices together into one regression run:

  load_corpus -> run_corpus(runner) -> assemble RegressionRun
    -> diff_runs(vs baseline, with flaky lookup) -> save_run + write report

The runner and the clock (``run_id`` / ``ran_at``) are injected so the whole
flow is unit-testable with a fake runner and no cluster; the CLI (and the
scheduler, #488) supply a :class:`~agents.regression.nix_runner.NixJobRunner`
and real timestamps.
"""

from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from agents.coverage_delta import parse_coverage, union_coverage_pct
from agents.flaky_history import FlakyClass, load_history

from .corpus import load_corpus
from .coverage_trend import (
    CoveragePoint,
    DriftResult,
    compute_drift,
    coverage_trend_path,
    load_trend,
    record_coverage,
)
from .diff import RegressionDiff, diff_runs
from .impact import select_impacted
from .models import RegressionRun, TestOutcome, TestStatus
from .quarantine import quarantine_path, quarantined_ids
from .report import render_json, render_markdown
from .retry import DEFAULT_MAX_ATTEMPTS, RetryingRunner
from .runner import RegressionRunner, run_corpus
from .store import list_runs, load_baseline, load_run, save_run, set_baseline

logger = logging.getLogger(__name__)

# Stands in for a baseline whose pointer exists but whose run cannot be read.
_UNREADABLE = "unreadable"

# Reading HEAD is a local rev-parse; a hung git must not stall a whole run.
_GIT_TIMEOUT_S = 5


@dataclass(frozen=True)
class RegressionRequest:
    """Everything a single regression pass needs except the runner.

    ``run_id`` / ``ran_at`` are supplied by the caller (CLI / scheduler) so the
    orchestrator stays clock-free and deterministic under test.
    """

    project_id: str
    repo_root: Path
    reg_dir: Path
    run_id: str
    ran_at: str
    commit: str | None = None
    target_url: str | None = None
    lanes: tuple[str, ...] | None = None
    flaky_store_path: Path | None = None
    # Per-test attempts (within-run retry); 1 disables retry.
    retry_attempts: int = DEFAULT_MAX_ATTEMPTS
    # Impact selection: when either is set, only re-run the corpus subset
    # covering these changed AC ids / changed test files (full corpus otherwise).
    changed_acs: tuple[str, ...] | None = None
    changed_files: tuple[str, ...] | None = None


def _flaky_lookup_from_store(store_path: Path) -> Callable[[str], FlakyClass]:
    """Build a ``test_id -> FlakyClass`` lookup backed by the flaky-history store."""

    def lookup(test_id: str) -> FlakyClass:
        return load_history(store_path, test_id).classification

    return lookup


def run_regression(
    request: RegressionRequest, runner: RegressionRunner
) -> tuple[RegressionRun, RegressionDiff]:
    """Run one regression pass over the persisted corpus.

    Loads the corpus from ``request.repo_root``, runs every test through
    *runner*, assembles an immutable :class:`RegressionRun`, diffs it against
    the stored baseline (classifying flakes via the flaky-history store when
    ``request.flaky_store_path`` is set), persists the run, and writes
    ``<run_id>-report.{md,json}`` into ``request.reg_dir``.

    Returns the run and its classified diff.
    """
    reg_dir = request.reg_dir
    entries = load_corpus(request.repo_root, lanes=request.lanes)
    selected = bool(request.changed_acs or request.changed_files)
    if selected:
        entries = select_impacted(
            entries,
            changed_acs=list(request.changed_acs or ()),
            changed_files=list(request.changed_files or ()),
        )
    logger.info(
        "regression: project=%s run=%s — %d test(s)%s",
        request.project_id,
        request.run_id,
        len(entries),
        " (impact-selected)" if selected else " in corpus",
    )

    # Within-run retry: absorb transient blips before they look like failures.
    active_runner = (
        RetryingRunner(runner, request.retry_attempts)
        if request.retry_attempts > 1
        else runner
    )
    outcomes = run_corpus(entries, active_runner)

    # Cross-run quarantine: chronically-flaky tests are excluded from the gate.
    outcomes = _apply_quarantine(reg_dir, outcomes)

    baseline = load_baseline(reg_dir)
    if baseline is None and (reg_dir / "baseline.json").exists():
        baseline = RegressionRun(_UNREADABLE, request.project_id, request.ran_at)
    if baseline is not None:
        baseline = _with_earlier_passes(reg_dir, baseline, outcomes)
    run = RegressionRun(
        run_id=request.run_id,
        project_id=request.project_id,
        ran_at=request.ran_at,
        results=tuple(outcomes),
        commit=request.commit or _head_sha(request.repo_root),
        target_url=request.target_url,
        baseline_run_id=baseline.run_id if baseline else None,
        coverage_pct=_aggregate_coverage(outcomes),
    )

    flaky_lookup = (
        _flaky_lookup_from_store(request.flaky_store_path)
        if request.flaky_store_path
        else None
    )
    # For an impact-selected (partial) run, scope the baseline to the tests we
    # actually re-ran so un-selected baseline tests aren't mis-classified as
    # "dropped". run.baseline_run_id still records the real baseline.
    diff_baseline = baseline
    if selected and baseline is not None:
        ran = set(run.test_ids)
        diff_baseline = replace(
            baseline, results=tuple(r for r in baseline.results if r.test_id in ran)
        )
    diff = diff_runs(run, diff_baseline, flaky_lookup=flaky_lookup)

    # Coverage trend: drift vs the trailing baseline, then record this point.
    drift = _coverage_drift_and_record(reg_dir, run)

    save_run(reg_dir, run)
    _write_reports(reg_dir, run, diff, drift)
    _advance_baseline(reg_dir, run, baseline, partial=selected or bool(request.lanes))

    logger.info(
        "regression: run=%s done — %s (regressions=%d)",
        request.run_id,
        "REGRESSIONS" if diff.has_regressions else "clean",
        len(diff.regressions),
    )
    return run, diff


def _with_earlier_passes(
    reg_dir: Path, baseline: RegressionRun, outcomes: list[TestOutcome]
) -> RegressionRun:
    """Let passes from stored runs count in *baseline* for this run's *outcomes*.

    A test the baseline lacks takes a pass from any stored run. A test it records
    as failing, and that fails now, takes a pass only from a run after it, so
    deleting ``baseline.json`` still accepts a failure. Without this, a test
    added or fixed while the baseline is old or held could break unseen.
    """
    recorded = {r.test_id for r in baseline.results if r.status.is_fail}
    refailed = recorded & {o.test_id for o in outcomes if o.status.is_fail}
    wanted = {o.test_id for o in outcomes} - set(baseline.test_ids) | refailed
    found: dict[str, TestOutcome] = {}
    # shortcut: reads stored runs on every run while a test has never passed;
    # keep an index of passes if the history gets large.
    for run_id in reversed(list_runs(reg_dir)):
        if run_id <= baseline.run_id:  # sorts by time: ids come from cli.now_run_id
            wanted -= refailed
        if not wanted:
            break
        earlier = load_run(reg_dir, run_id)
        for r in earlier.results if earlier else ():
            if r.test_id in wanted and r.status is TestStatus.PASSED:
                wanted.discard(r.test_id)
                found[r.test_id] = r
    kept = tuple(r for r in baseline.results if r.test_id not in found)
    return replace(baseline, results=kept + tuple(found.values()))


def _advance_baseline(
    reg_dir: Path,
    run: RegressionRun,
    baseline: RegressionRun | None,
    *,
    partial: bool,
) -> None:
    """Make *run* the next baseline if it is a full run that made nothing worse.

    Otherwise the old baseline stays, so a failure is reported again next time.
    A *baseline* of None (no pointer file) is replaced by any full run with
    tests, an unreadable one only by a run with no failing test: a failed read
    must not accept a break.
    """
    if partial or not run.results:
        return
    if baseline is not None:
        passing = {r.test_id for r in baseline.results if not r.status.is_fail}
        # Raw statuses, so a failure classed ``flaky`` is not recorded either.
        broke = [
            r.test_id
            for r in run.results
            if r.status.is_fail
            and (r.test_id in passing or baseline.run_id == _UNREADABLE)
        ]
        if broke:
            logger.info("regression: baseline held by %s", ", ".join(broke))
            return
    try:
        set_baseline(reg_dir, run.run_id)
    except OSError:
        # The write is atomic, so the previous baseline is still in place.
        logger.warning("regression: baseline not updated", exc_info=True)


def _apply_quarantine(reg_dir: Path, outcomes: list[TestOutcome]) -> list[TestOutcome]:
    """Mark quarantined tests' outcomes as QUARANTINED (excluded from the gate).

    Reads the per-project quarantine store; a quarantined test is reported but
    never fails the run, regardless of its raw pass/fail this time.
    """
    quarantined = quarantined_ids(quarantine_path(reg_dir))
    if not quarantined:
        return outcomes
    return [
        replace(o, status=TestStatus.QUARANTINED) if o.test_id in quarantined else o
        for o in outcomes
    ]


def _aggregate_coverage(outcomes: list[TestOutcome]) -> float | None:
    """Project coverage for the run: the UNION of what every test covered.

    Each corpus entry runs in its own Job with ``--cov=.``, so its report is
    project-wide coverage achieved by that ONE test. The mean of those is not
    project coverage by any reading: for N narrow tests it converges on the
    average blast radius of one test, which would sit in the trend and in
    ``/api/coverage`` looking exactly like a coverage percentage (#865,
    Factory#431). The union of the covered-line sets is the honest figure.

    None when no outcome carried a readable report — and then no trend point is
    recorded, because a figure we cannot compute must not be invented.
    """
    snapshots = []
    for outcome in outcomes:
        if not outcome.coverage_report_path:
            continue
        try:
            snapshots.append(parse_coverage(Path(outcome.coverage_report_path)))
        except (OSError, ValueError) as exc:  # CoverageParseError is a ValueError
            logger.warning(
                "regression: skipping unreadable coverage report for test_id=%s: %s",
                outcome.test_id,
                exc,
            )
    return union_coverage_pct(snapshots)


def _head_sha(repo_root: Path) -> str | None:
    """HEAD of the project worktree — the commit this run measured, or None.

    Every automated caller (HTTP trigger, nightly CronJob, MCP tool without an
    explicit SHA) left ``commit`` unset, and ``/api/coverage`` skips trend
    points that carry no commit — so a point recorded today could never be
    matched back to a SHA (#865). Resolving it here covers every surface at
    once; an explicit ``request.commit`` still wins.
    """
    try:
        res = subprocess.run(  # noqa: S603 - fixed argv, path from our own store
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    sha = res.stdout.strip()
    return sha if res.returncode == 0 and sha else None


def _coverage_drift_and_record(reg_dir: Path, run: RegressionRun) -> DriftResult | None:
    """Compute drift vs the trailing baseline, then record this run's point.

    Returns None when the run has no coverage figure. Drift is computed BEFORE
    recording so the new point isn't its own baseline.
    """
    if run.coverage_pct is None:
        return None
    path = coverage_trend_path(reg_dir)
    drift = compute_drift(load_trend(path), run.coverage_pct)
    record_coverage(
        path,
        CoveragePoint(
            run_id=run.run_id,
            ran_at=run.ran_at,
            coverage_pct=run.coverage_pct,
            commit=run.commit,
        ),
    )
    if drift.dropped:
        logger.warning(
            "regression: coverage dropped %.1f pts (%.1f%% -> %.1f%%) at run=%s",
            -drift.delta if drift.delta is not None else 0.0,
            drift.baseline_pct if drift.baseline_pct is not None else 0.0,
            run.coverage_pct,
            run.run_id,
        )
    return drift


def _write_reports(
    reg_dir: Path,
    run: RegressionRun,
    diff: RegressionDiff,
    drift: DriftResult | None = None,
) -> None:
    reg_dir.mkdir(parents=True, exist_ok=True)
    (reg_dir / f"{run.run_id}-report.md").write_text(
        render_markdown(diff, run, drift), encoding="utf-8"
    )
    (reg_dir / f"{run.run_id}-report.json").write_text(
        json.dumps(render_json(diff, run, drift), indent=2, sort_keys=True),
        encoding="utf-8",
    )
