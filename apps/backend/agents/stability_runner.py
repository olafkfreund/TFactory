"""3× stability re-run primitive — Task 7 (#8) commit 2.

One of the FIVE evaluation signals the Evaluator (commit 5) will use:

  coverage delta · 3× stability re-run · LLM semantic relevance ·
  mutate-and-check probe · flake-lint promotion

A flaky test is one whose pass/fail status changes between identical
runs with the same seed. The 3× re-run is the cheapest cross-check
that catches the most common flake sources (timing, ordering,
non-deterministic data structures).

Verdict logic (all three runs against the same test file, same seed):

  STABLE          — all three runs exit 0
  FLAKY           — runs disagree (mix of pass/fail OR pass/error)
  CONSISTENT_FAIL — all three runs exit non-zero with the same code

The Evaluator commit-5 wiring will:
  1. For each generated test that passed the Executor's first run,
     call ``check_stability(test_file, project_dir, runner=docker_runner)``.
  2. Pass the resulting StabilityVerdict to the verdict-assembly
     prompt (FLAKY → reject, CONSISTENT_FAIL → reject, STABLE → ok).

This module exposes the docker_runner as an injected seam
(``runner_fn``) so unit tests can verify the orchestration without
spinning Docker.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from agents.handback.loop import NOT_RUN
from agents.run_result import RunResultLike
from tfactory_secrets.redaction import scrub_log_text
from tools.runners.kube_sandbox import lane_never_ran, lane_not_collected

# How many times to re-run. Three is the smallest N that can yield
# all four verdict outcomes (stable, flaky, consistent_fail, error)
# without arbitrary-tie-breaking.
RERUN_COUNT = 3

# Default fixed seed for pytest-randomly (or PYTHONHASHSEED) — same
# seed across all three runs means a deterministic test stays
# deterministic. The seed is intentionally a non-zero, non-1 value
# so it's distinguishable from "unset" or "default".
DEFAULT_SEED = 424242


class StabilityVerdict(str, Enum):
    """Outcome of a 3× re-run."""

    STABLE = "stable"
    FLAKY = "flaky"
    CONSISTENT_FAIL = "consistent_fail"
    ERROR = "error"  # the runner itself raised, not a test failure


# Shared structural result contract (extracted to agents/run_result.py, #426).
# Aliased to the historical local name so the annotation below stays unchanged.
_RunResultLike = RunResultLike


@dataclass(frozen=True)
class StabilityRun:
    """One of N re-runs in a stability check."""

    returncode: int
    stdout_tail: str = ""
    stderr_tail: str = ""

    @property
    def ok(self) -> bool:
        return self.returncode == 0


# ─── Failure-kind classifier (#629) ─────────────────────────────────────
# The Evaluator's judge LLM previously had to *guess* whether a
# CONSISTENT_FAIL was an import/collection error or a genuine assertion
# failure, from the numeric ``consistent_fail`` verdict alone. With no
# deterministic signal to distinguish the two, it sometimes labelled a
# real assertion failure ("assert 0.0 == 300.0") as "the subject module
# is not resolvable/importable" — sending a human chasing a phantom
# import/co-mount bug. This helper reads the captured pytest stdout/stderr
# (deterministically, no LLM) to tell the two apart.

# ponytail: mirror of nix_env._APP_NOT_HEALTHY_MARKER — a wire marker the api
# lane's verify Job echoes when the self-served SUT never boots. Duplicated (not
# imported) to keep this low-level module dependency-light / cycle-free.
_APP_NOT_HEALTHY_MARKER = "__TF_APP_NOT_HEALTHY__"

_IMPORT_MARKERS = (
    "ModuleNotFoundError",
    "ImportError",
    "No module named",
    "error during collection",
    "errors during collection",
    "cannot import name",
)

# #1344: a test that never reached the subject because its own environment is
# missing — e.g. the api lane's TFACTORY_TARGET_URL. Literal markers, both
# quoting styles, never a regex over prose: inferring cause from prose is the
# defect this issue exists to fix.
_ENVIRONMENT_MARKERS = (
    "KeyError: 'TFACTORY_TARGET_URL'",
    'KeyError: "TFACTORY_TARGET_URL"',
    # #1343: the lane's Nix env failed to build -- no test code ran.
    "Cannot build '/nix/store/",
    # #2057: no sandbox for the Go, Kotlin, Java, shell or Rust lane.
    " nix lane unavailable",
    # #2057: the vitest or Jest runner did not install, so no test ran.
    "__JEST_SETUP_FAILED",
)

_ASSERTION_MARKERS = (
    "AssertionError",
    "assert ",
    "FAILED",
    "E   assert",
)

# Pytest exit codes: 0 = all passed, 1 = tests failed (assertions), 2 = usage
# error / collection error, 5 = no tests collected.
_PYTEST_COLLECTION_ERROR_CODE = 2
_PYTEST_TEST_FAILURE_CODE = 1
# #1401, #1573: pytest never exits 125-127. 126/127 come from the shell, 125 from
# `docker run` failing before the container starts (e.g. runner image missing).
# Either way the test never ran.
_SHELL_NOT_RUN_CODES = (125, 126, 127)


# A runner's own count of failed tests: pytest, Gradle and cargo say "N failed";
# Maven counts a throwing test under "Errors".
_FAILED_COUNT_RE = re.compile(
    r"\b[1-9]\d* failed\b"
    r"|\bTests run: \d+, (?:Failures: [1-9]|Failures: \d+, Errors: [1-9])"
)


# pytest's own words for a test it could not start (#2054). A missing module of
# the app is not one of them.
_TEST_SETUP_RE = re.compile(
    r"^(?:(?:Failed: )?async def functions are not natively supported\."
    r"|E\s+fixture '[^'\n]+' not found)$",
    re.M,
)
# Any other traceback line or failed case: something in the file really ran.
_OTHER_FAILURE_RE = re.compile(
    r"^E\s+(?!fixture '[^'\n]+' not found$)\S"
    r"|^(?:FAILED|ERROR) \S+::\S+ - (?!Failed: async def )",
    re.M,
)
# pytest's closing line, e.g. "== 1 failed, 2 passed in 0.1s ==".
_COUNT_LINE_RE = re.compile(r"^(?:=+ )?((?:\d+ [a-z]+(?:, )?)+) in [\d.]+s\b", re.M)


def _test_setup_failure(text: str) -> bool:
    """Is every failed or errored case one pytest could not start?"""
    if "chars truncated]" in text or _OTHER_FAILURE_RE.search(text):
        return False  # cut-off output proves nothing
    failed = sum(
        int(n)
        for line in _COUNT_LINE_RE.findall(text)
        for n in re.findall(r"(\d+) (?:failed|errors?)\b", line)
    )
    return 0 < failed <= len(_TEST_SETUP_RE.findall(text))


# The line cut at its end, _clip's marker, and the line cut at its start.
_CLIP_CUT = re.compile(r"[^\n]*\n\.\.\.\[\d+ chars truncated\]\.\.\.\n[^\n]*")
# Lines TFactory adds itself: no proof of anything.
_OWN_LINE_RE = re.compile(
    r"^(?:FAILED(?: [^:\n]+)?: this test(?: file)? failed"
    r"|browser lane graded from the Nix-Job junit \(RFC-0005\)"
    r"|Page at the failure:)$",
    re.M,
)
_SHOWN_CHARS = 3000


def shown_failure_output(stability: object) -> str:
    """The failure output the judges read and have to quote from (#2054)."""
    text = getattr(stability, "failure_messages", "")
    limit = None  # the browser report is shortened where it is read
    if not text:
        limit = _SHOWN_CHARS
        failed = [r for r in getattr(stability, "runs", ()) if r.returncode]
        text = f"{failed[0].stdout_tail}\n{failed[0].stderr_tail}" if failed else ""
    text = "\n".join(scrub_log_text(part) for part in _CLIP_CUT.split(text))
    text = _OWN_LINE_RE.sub("", text).strip()
    if limit and len(text) > limit:
        half = limit // 2
        text = f"{text[:half]}\n...\n{text[-half:]}"
    return text


def fenced(text: str) -> str:
    """Untrusted text with a margin on every line, so it cannot pose as a prompt."""
    return "\n".join(f"    | {line}" for line in text.splitlines())


def all_skipped(text: str) -> bool:
    """Whether pytest's summary reports skips without any executed outcomes."""
    return bool(re.search(r"\b[1-9]\d*\s+skipped\b", text)) and not bool(
        re.search(r"\b\d+\s+(?:passed|failed|errors?|xfailed|xpassed)\b", text)
    )


def classify_pytest_failure(stdout: str, returncode: int) -> str:
    """Deterministically classify *why* a pytest run failed.

    Args:
        stdout: Captured stdout (+ stderr, if the caller concatenates it) of
            the pytest invocation. Only substring markers are checked — this
            is intentionally a cheap heuristic, not a parser.
        returncode: The process exit code pytest returned.

    Returns:
        - ``"app_not_healthy"`` — the api lane's self-served app-under-test
          never came up (the verify Job emitted ``__TF_APP_NOT_HEALTHY__``), so
          the endpoint test failed against a down app. Infra, not a wrong
          subject — takes precedence over the connection-error noise below.
        - ``"environment"`` — the test never reached the subject because its
          environment was unusable: a known environment marker appeared, or
          the shell exited 126/127 before the test runner could execute.
        - ``"import"`` — a collection/import error: the text contains one of
          ``ModuleNotFoundError``, ``ImportError``, ``No module named``,
          ``error during collection``, ``errors during collection``,
          ``cannot import name``, OR the exit code is 2 (pytest's dedicated
          collection-error/usage-error code).
        - ``"assertion"`` — a genuine test failure: the text contains
          ``AssertionError``, ``assert ``, ``FAILED``, or ``E   assert``,
          AND the exit code is 1 (pytest's test-failure code).
        - ``"unknown"`` — neither pattern matched (includes a clean pass,
          and any failure shape this heuristic doesn't recognise).
    """
    # The lane marker counts on stdout only: a test can print it on stderr.
    return _classify(stdout or "", returncode, lane_not_collected(stdout or ""))


def _classify(
    text: str, returncode: int, lost: bool, runs: tuple[str, ...] = ()
) -> str:
    if _APP_NOT_HEALTHY_MARKER in text:
        return "app_not_healthy"
    if (
        lost
        or any(m in text for m in _ENVIRONMENT_MARKERS)
        or returncode in _SHELL_NOT_RUN_CODES
    ):
        return "environment"
    if returncode == _PYTEST_COLLECTION_ERROR_CODE or any(
        marker in text for marker in _IMPORT_MARKERS
    ):
        return "import"
    # Every run on its own: one complete summary proves nothing for another.
    if returncode == _PYTEST_TEST_FAILURE_CODE and all(
        map(_test_setup_failure, runs or (text,))
    ):
        return "test_setup"
    if returncode == _PYTEST_TEST_FAILURE_CODE and any(
        marker in text for marker in _ASSERTION_MARKERS
    ):
        return "assertion"
    return "unknown"


# The exception classes worth quoting verbatim in a verdict's reason. #892: the
# reason said "import/collection error" and stopped there, so every diagnosis
# started with a pod exec to find out WHICH module was missing — the difference
# between a five-minute fix and an issue. pytest already prints the answer; this
# lifts the one line that carries it.
_DETAIL_PREFIXES = (
    "E   ModuleNotFoundError:",
    "E   ImportError:",
    "ModuleNotFoundError:",
    "ImportError:",
)


def error_detail(stdout: str) -> str | None:
    """The first underlying exception line in a pytest run, or None.

    Deterministic and cheap: scans for the first line starting with one of
    ``_DETAIL_PREFIXES`` and returns it stripped of pytest's ``E   `` gutter.
    Returns None when the captured text holds no such line (e.g. the tail was
    truncated past it) — callers then keep their generic wording rather than
    inventing a cause.
    """
    for raw in (stdout or "").splitlines():
        line = raw.strip()
        for prefix in _DETAIL_PREFIXES:
            if line.startswith(prefix):
                detail = line.removeprefix("E   ").strip()
                return detail[:200]
    return None


@dataclass(frozen=True)
class StabilityResult:
    """Aggregate verdict + per-run record from ``check_stability``."""

    verdict: StabilityVerdict
    runs: tuple[StabilityRun, ...] = field(default_factory=tuple)
    seed: int = DEFAULT_SEED
    rerun_count: int = RERUN_COUNT
    error_message: str | None = None
    # #2052: what the compiler said when the generated test itself did not build.
    compiler_output: str = ""
    # A browser report's failure text. Kept apart from the runs: the app writes
    # it, and it must never decide failure_kind (#2054).
    failure_messages: str = ""

    @property
    def is_acceptable(self) -> bool:
        """Convenience: did the test prove itself stable?"""
        return self.verdict == StabilityVerdict.STABLE

    @property
    def never_ran(self) -> bool:
        """No run got its workspace: nothing here says anything about the test."""
        return bool(self.runs) and all(lane_never_ran(r.stdout_tail) for r in self.runs)

    @property
    def never_passed(self) -> bool:
        """No run that reported passed, and each failed on the test or the app
        (#2057). Exit codes 1, 2, 1 read as flaky, but nothing passed."""
        failing = (StabilityVerdict.FLAKY, StabilityVerdict.CONSISTENT_FAIL)
        ran = [r for r in self.runs if not lane_not_collected(r.stdout_tail)]
        if self.verdict not in failing or self.never_ran or not ran:
            return False
        return all(
            r.returncode
            and _classify(f"{r.stdout_tail}\n{r.stderr_tail}", r.returncode, lost=False)
            not in ("environment", "app_not_healthy")
            for r in ran
        )

    @property
    def ran_and_failed(self) -> bool:
        """Every run executed the test and its assertions failed (#2004).

        ``assertion`` alone is not proof: a Gradle compile error prints
        "BUILD FAILED". So each run must also count a failed test.
        """
        return self.failure_kind == "assertion" and all(
            _FAILED_COUNT_RE.search(f"{r.stdout_tail}\n{r.stderr_tail}")
            for r in self.runs
        )

    @property
    def failure_kind(self) -> str | None:
        """Deterministic classification of *why* a CONSISTENT_FAIL failed (#629).

        Only meaningful for ``CONSISTENT_FAIL`` — a ``STABLE`` run has
        nothing to classify, and a ``FLAKY`` run's runs disagree on outcome
        (a mixed signal a single classification can't represent). Returns
        ``None`` in those cases, or when there are no captured runs.

        Combines every run's stdout_tail + stderr_tail (all runs share the
        same returncode for a CONSISTENT_FAIL, so this is just widening the
        marker search across whatever each run's truncated tail happened to
        retain).
        """
        # Any verdict: the per-test "did it run" checks make this an ERROR.
        if self.never_ran:
            return "environment"
        if self.verdict != StabilityVerdict.CONSISTENT_FAIL or not self.runs:
            return None
        # A lost lane is read from its own stdout (bats and cargo add stderr
        # after it) and is no evidence about the runs that did report.
        ran = [r for r in self.runs if not lane_not_collected(r.stdout_tail)]
        if not ran:
            return "environment"
        texts = tuple(f"{r.stdout_tail}\n{r.stderr_tail}" for r in ran)
        return _classify(
            "\n".join(texts), self.runs[0].returncode, lost=False, runs=texts
        )

    @property
    def failure_detail(self) -> str | None:
        """The underlying exception line behind a CONSISTENT_FAIL, or None (#892).

        ``failure_kind`` says *which bucket*; this says *what actually broke*, so
        the verdict's reason can name the missing module instead of leaving a
        human to go and find it.
        """
        if self.verdict != StabilityVerdict.CONSISTENT_FAIL or not self.runs:
            return None
        return error_detail(self._combined_output)

    @property
    def _combined_output(self) -> str:
        """Every run's captured stdout+stderr tails, concatenated.

        All runs of a CONSISTENT_FAIL share a returncode, so this just widens the
        search across whatever each run's truncated tail happened to retain.
        """
        return "\n".join(f"{r.stdout_tail}\n{r.stderr_tail}" for r in self.runs)


# ─── Public entrypoint ──────────────────────────────────────────────────


def _clip(text: str, limit: int) -> str:
    """Keep BOTH ends of ``text`` when it exceeds ``limit``.

    A tail-only clip is the wrong half for the failures that matter: a node or
    jest stack trace puts the diagnosis ("Cannot find module 'x'") on the FIRST
    line and pads the rest with frames, so a 500-char tail preserved the noise
    and discarded the cause (TFactory#1195).
    """
    if len(text) <= limit:
        return text
    half = limit // 2
    return f"{text[:half]}\n...[{len(text) - limit} chars truncated]...\n{text[-half:]}"


def check_stability(
    test_file: Path,
    project_dir: Path,
    runner_fn: Callable[[Path, Path, int], _RunResultLike],
    *,
    seed: int = DEFAULT_SEED,
    rerun_count: int = RERUN_COUNT,
    tail_chars: int = 4000,
) -> StabilityResult:
    """Re-run ``test_file`` ``rerun_count`` times via ``runner_fn``;
    return a stability verdict.

    Args:
        test_file: Absolute path to the pytest file to re-run.
        project_dir: Project root the runner will mount (forwarded
            to ``runner_fn``).
        runner_fn: Callable that invokes the actual test runner. Sig:
            ``runner_fn(test_file, project_dir, seed) -> RunResultLike``.
            The Evaluator commit-5 wiring will pass a thin wrapper
            around docker_runner.DockerRunner.run_pytest; unit tests
            pass a fixture. Keeping this as a seam means we don't
            import docker_runner here (no circular risk).
        seed: Pytest seed passed to all 3 runs (same seed every time
            to keep determinism honest).
        rerun_count: How many times to re-run. Default 3.
        tail_chars: How many trailing chars of stdout/stderr to
            retain per run. Default 500 — enough to see a failure
            without blowing up the verdicts.json.

    Returns:
        StabilityResult capturing the verdict + per-run records.

    Raises:
        ValueError: if rerun_count < 2 (single-run can't detect flake).

    The runner_fn must not raise; any exception there bubbles up as
    a StabilityResult(verdict=ERROR, error_message=...).
    """
    if rerun_count < 2:
        raise ValueError(
            f"rerun_count must be at least 2 to detect flake; got {rerun_count}"
        )

    runs: list[StabilityRun] = []
    for _ in range(rerun_count):
        try:
            res = runner_fn(test_file, project_dir, seed)
        except Exception as exc:  # noqa: BLE001 — bubble runner errors up
            return StabilityResult(
                verdict=StabilityVerdict.ERROR,
                runs=tuple(runs),
                seed=seed,
                rerun_count=rerun_count,
                # #1943: a "not run: <reason>" keeps its prefix, which the
                # verdict step reads.
                error_message=(
                    str(exc)
                    if str(exc).startswith(NOT_RUN)
                    else f"{type(exc).__name__}: {exc}"
                )[:500],
                compiler_output=getattr(exc, "compiler_output", ""),
            )
        runs.append(
            StabilityRun(
                returncode=res.returncode,
                stdout_tail=_clip(res.stdout or "", tail_chars),
                stderr_tail=_clip(res.stderr or "", tail_chars),
            )
        )

    return classify_stability_runs(runs, seed=seed, rerun_count=rerun_count)


def classify_stability_runs(
    runs: list[StabilityRun], *, seed: int, rerun_count: int
) -> StabilityResult:
    """Turn N per-run records into a stability verdict.

    The single source of truth for the STABLE / CONSISTENT_FAIL / FLAKY rule,
    shared by ``check_stability`` (host/docker: one runner_fn call per run) and
    the Nix batched path (#776: all N runs in ONE Job, then classified here) so
    both produce a byte-identical verdict from the same return codes.
    """
    codes = {r.returncode for r in runs}
    if codes == {0}:
        verdict = StabilityVerdict.STABLE
    elif len(codes) == 1:
        # All non-zero, all the same code → consistent failure.
        verdict = StabilityVerdict.CONSISTENT_FAIL
    else:
        # Mix of codes (e.g., 0 and 1, or 1 and 2) → flake.
        verdict = StabilityVerdict.FLAKY

    return StabilityResult(
        verdict=verdict,
        runs=tuple(runs),
        seed=seed,
        rerun_count=rerun_count,
    )
