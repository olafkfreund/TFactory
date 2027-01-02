"""Red proof: does a generated test fail on base and pass on the candidate? (#1647)

A test that passes on the candidate only proves the change when it also FAILS,
by assertion, on the code before the change. This module runs each generated
Python unit test once against the base commit and labels its verdict row:

- ``fails_before``: an assertion failure on base, a pass on the candidate.
- ``passes_on_nothing``: passes on both, so it does not demonstrate the change.
- ``could_not_compare``: anything else, with a ``reason``.

It never changes ``accept`` / ``flag`` / ``reject``. Deliberately free of any
``agents.evaluator`` import: the Evaluator passes the runner in.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agents import committed_env
from agents.confidence import add_system_reason
from agents.stability_runner import (
    DEFAULT_SEED,
    all_skipped,
    classify_pytest_failure,
)

_log = logging.getLogger(__name__)

_PASSED_RE = re.compile(r"\b[1-9]\d*\s+passed\b")
_FAILED_RE = re.compile(r"\b[1-9]\d*\s+failed\b")
_ERRORS_RE = re.compile(r"\b[1-9]\d*\s+errors?\b")
# The classifier's "assertion" also matches pytest's generic FAILED line, so a
# ValueError failure would count as red without this.
_ASSERT_LINE_RE = re.compile(r"^E\s+(AssertionError|assert\b)", re.MULTILINE)

_GIT_ENV_DROP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")
_NOT_RUN = "not_run"
_COULD_NOT = "could_not_compare"


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    # Stripped env so an ambient GIT_DIR cannot point "-C" at another repository.
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_DROP}
    return subprocess.run(  # noqa: S603 - fixed git argv
        ["git", "-C", str(committed_env.origin(cwd)[0]), *args],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env=env,
    )


def _json_field(path: Path, key: str) -> str | None:
    try:
        value = json.loads(path.read_text()).get(key)
    except (OSError, ValueError, AttributeError):
        return None
    return value if isinstance(value, str) and value.strip() else None


def resolve_base(
    spec_dir: Path, project_dir: Path
) -> tuple[str | None, str | None, str | None]:
    """``(base_ref, base_sha, reason)``; ``reason`` is set when no base run is possible."""
    from agents.dependency_review import _detect_base_ref  # noqa: PLC0415 - lazy

    repo, commit = committed_env.origin(project_dir)
    try:
        candidates: tuple[Callable[[], str | None], ...] = (
            lambda: _json_field(spec_dir / "status.json", "base_ref"),
            lambda: _json_field(spec_dir / "context" / "source.json", "base_ref"),
            lambda: _detect_base_ref(repo),  # only reached when the others fail
        )
        ref = None
        for get in candidates:
            candidate = get()
            # The ref comes from a status file: never let it be read as an option.
            if not candidate or candidate.startswith("-"):
                continue
            verified = _git(
                project_dir,
                "rev-parse",
                "--verify",
                "--quiet",
                "--end-of-options",
                f"{candidate}^{{commit}}",
            )
            if verified.returncode == 0:
                ref = candidate
                break
        if ref is None:
            return None, None, "base_ref_missing"
        merge_base = _git(
            project_dir, "merge-base", "--end-of-options", ref, commit or "HEAD"
        )
        sha = merge_base.stdout.strip()
        if merge_base.returncode != 0 or not sha:
            return ref, None, "base_ref_missing"
        head = commit or _git(project_dir, "rev-parse", "HEAD").stdout.strip()
        if sha == head:
            return ref, sha, "base_equals_candidate"
        return ref, sha, None
    except (OSError, subprocess.SubprocessError) as exc:
        _log.warning("red proof: base not resolved: %s", type(exc).__name__)
        return None, None, "base_ref_missing"


def _is_timeout(exc: BaseException) -> bool:
    if isinstance(exc, subprocess.TimeoutExpired):
        return True
    try:
        from tools.runners.docker_runner import (  # noqa: PLC0415 - lazy, as the Evaluator
            DockerTimeoutError,
        )
    except ImportError:
        return False
    return isinstance(exc, DockerTimeoutError)


def _classify_failure(text: str, code: int) -> tuple[str, str, str | None]:
    kind = classify_pytest_failure(text, code)
    if kind != "assertion":
        return _NOT_RUN, _COULD_NOT, kind
    if not _ASSERT_LINE_RE.search(text):
        return _NOT_RUN, _COULD_NOT, "error"
    if _ERRORS_RE.search(text):
        return _NOT_RUN, _COULD_NOT, "setup_error"  # fixture failed, not the test
    if not _FAILED_RE.search(text):
        return _NOT_RUN, _COULD_NOT, "error"
    return "failed", "fails_before", None


def classify_base(result_or_exc: Any) -> tuple[str, str, str | None]:
    """``(base, label, reason)`` for one run of a test against the base checkout."""
    if isinstance(result_or_exc, BaseException):
        reason = "timeout" if _is_timeout(result_or_exc) else "runner_error"
        return _NOT_RUN, _COULD_NOT, reason
    code = result_or_exc.returncode
    stdout = result_or_exc.stdout or ""
    stderr = result_or_exc.stderr or ""
    text = f"{stdout}\n{stderr}"
    # First: the runners report a skip-only run as exit 125, not 0.
    if all_skipped(text):
        return _NOT_RUN, _COULD_NOT, "skipped"
    if code == 0:
        if _PASSED_RE.search(text):
            return "passed", "passes_on_nothing", None
        return _NOT_RUN, _COULD_NOT, "no_pass"  # e.g. xfail only
    return _classify_failure(text, code)


def _run(runner: Callable[..., Any], test_file: Path, project_dir: Path) -> Any:
    try:
        return runner(test_file, project_dir, DEFAULT_SEED)
    except Exception as exc:  # noqa: BLE001 - classified, never raised
        return exc


def _subtask_for(plan: dict[str, Any], row: dict[str, Any]) -> dict[str, Any] | None:
    subtasks = [
        st
        for phase in plan.get("phases") or []
        if isinstance(phase, dict)
        for st in phase.get("subtasks") or []
        if isinstance(st, dict)
    ]
    # A replacement row has the id "<original>-regen1", which is in no plan.
    for key in ("test_id", "regenerated_from"):
        wanted = row.get(key)
        if not isinstance(wanted, str) or not wanted:
            continue
        for st in subtasks:
            if st.get("id") == wanted:
                return st
    return None


def _supported(plan: dict[str, Any], row: dict[str, Any]) -> bool:
    st = _subtask_for(plan, row)
    if st is None or row.get("source_suite") or st.get("source_suite"):
        return False
    lane = str(st.get("lane") or "").strip().lower()
    language = str(st.get("language") or "").strip().lower()
    return lane == "unit" and language in ("", "python")


def _test_file(spec_dir: Path, row: dict[str, Any]) -> Path | None:
    rel = row.get("test_file")
    if not isinstance(rel, str) or not rel:
        return None
    path = (spec_dir / rel).resolve()
    if not path.is_relative_to(spec_dir.resolve()) or not path.is_file():
        return None
    return path


def _bundle_candidate(bundle: Any) -> str:
    stability = getattr(bundle, "stability", None)
    verdict = getattr(stability, "verdict", None)
    verdict = getattr(verdict, "value", verdict)
    if verdict == "stable":
        # Stability grades by exit code alone, and an xfail-only run exits 0.
        runs = getattr(stability, "runs", None) or ()
        first = runs[0] if runs else None
        tail = (
            f"{getattr(first, 'stdout_tail', '')}\n{getattr(first, 'stderr_tail', '')}"
        )
        return "passed" if _PASSED_RE.search(tail) else _NOT_RUN
    if not isinstance(verdict, str):
        return _NOT_RUN
    return {"consistent_fail": "failed", "flaky": "flaky"}.get(verdict, _NOT_RUN)


def _candidate(
    row: dict[str, Any],
    test_file: Path,
    project_dir: Path,
    bundles: list[Any],
    runner: Callable[..., Any],
) -> str:
    for bundle in bundles:
        if getattr(bundle, "test_id", None) != row.get("test_id"):
            continue
        try:
            same = Path(bundle.test_file).resolve() == test_file
        except (OSError, TypeError):
            same = False
        if same:
            return _bundle_candidate(bundle)
    # No first-pass bundle (a regenerated replacement): one candidate run.
    outcome, _label, _reason = classify_base(_run(runner, test_file, project_dir))
    return outcome


def _base_run(
    spec_dir: Path, test_file: Path, base_dir: Path, runner: Callable[..., Any]
) -> Any:
    """Run on base without letting its junit/coverage replace the candidate's."""
    artifacts = spec_dir / "findings" / "_run_artifacts" / test_file.stem
    aside = artifacts.with_name(artifacts.name + ".candidate")
    if aside.exists():  # left by a killed run
        # shortcut: fresh files win over a stale backup; a killed run followed by no
        # candidate rerun keeps the base run's files (rare, never the verdict).
        if artifacts.exists():
            shutil.rmtree(aside, ignore_errors=True)
        else:
            aside.rename(artifacts)
    moved = artifacts.exists()
    if moved:
        artifacts.rename(aside)
    try:
        return _run(runner, test_file, base_dir)
    finally:
        shutil.rmtree(artifacts, ignore_errors=True)
        if moved:
            aside.rename(artifacts)


def _stamp(  # noqa: PLR0913 - the fields of one record
    row: dict[str, Any],
    label: str,
    base: str,
    candidate: str,
    reason: str | None = None,
    base_sha: str | None = None,
    test_sha256: str | None = None,
) -> None:
    record: dict[str, str] = {"label": label, "base": base, "candidate": candidate}
    if reason:
        record["reason"] = reason
    if base_sha:
        record["base_sha"] = base_sha
    if test_sha256:
        record["test_sha256"] = test_sha256
    row["red_proof"] = record
    if label == "passes_on_nothing":
        add_system_reason(
            row,
            f"red proof: this test also passes on base {(base_sha or '')[:12]}; "
            "it does not demonstrate the change",
        )


def _checkout_base(project_dir: Path, base_sha: str) -> tuple[Path, Path | None]:
    """Create a detached worktree at ``base_sha``; returns ``(tmp_dir, base_dir | None)``."""
    tmp = Path(tempfile.mkdtemp(prefix="tf-redproof-"))
    if committed_env.origin(project_dir)[1] is not None:
        try:
            committed_env.write_snapshot(project_dir, base_sha, tmp / "base")
        except committed_env.CommittedEnvError as exc:
            _log.warning("red proof: base checkout failed: %s", exc)
            return tmp, None
        return tmp, tmp / "base"
    try:
        added = _git(
            project_dir,
            "worktree",
            "add",
            "--detach",
            str(tmp / "base"),
            base_sha,
        )
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    if added.returncode == 0:
        return tmp, tmp / "base"
    _log.warning("red proof: base checkout failed")
    return tmp, None


def _cleanup_base_checkout(
    project_dir: Path,
    tmp: Path | None,
    base_dir: Path | None,
    cleanup: Callable[[Path], None] | None,
) -> None:
    if base_dir is not None:
        if cleanup is not None:
            try:
                cleanup(base_dir)
            except Exception:  # noqa: BLE001 - the checkout must still go
                _log.warning("red proof: cleanup failed", exc_info=True)
        try:
            if committed_env.origin(base_dir)[1] is not None:
                committed_env.drop_snapshot(base_dir)
            else:
                _git(project_dir, "worktree", "remove", "--force", str(base_dir))
        except (OSError, subprocess.SubprocessError):
            _log.warning("red proof: worktree remove failed", exc_info=True)
    if tmp is not None:
        shutil.rmtree(tmp, ignore_errors=True)


def run_red_proof(  # noqa: PLR0913 - the Evaluator hands over its own state
    spec_dir: Path,
    project_dir: Path,
    rows: list[Any],
    plan: dict[str, Any],
    bundles: list[Any],
    runner: Callable[..., Any],
    cleanup: Callable[[Path], None] | None = None,
) -> dict[str, Any] | None:
    """Stamp ``red_proof`` on every row in place; return the document field.

    ``runner(test_file, project_dir, seed)`` returns an object with
    ``returncode``, ``stdout`` and ``stderr``. ``cleanup(base_dir)`` runs before
    the base checkout is removed, also when a run raised.
    """
    rows = [row for row in rows if isinstance(row, dict)]
    if not rows:
        return None
    base_ref, base_sha, blocked = resolve_base(spec_dir, project_dir)
    document = {"base_ref": base_ref, "base_sha": base_sha}
    if blocked:
        for row in rows:
            _stamp(row, _COULD_NOT, _NOT_RUN, _NOT_RUN, blocked, base_sha)
        return document

    tmp: Path | None = None
    base_dir: Path | None = None
    base_failed = False
    try:
        for row in rows:
            if not _supported(plan, row):
                _stamp(
                    row, _COULD_NOT, _NOT_RUN, _NOT_RUN, "lane_not_supported", base_sha
                )
                continue
            test_file = _test_file(spec_dir, row)
            if test_file is None:
                _stamp(
                    row, _COULD_NOT, _NOT_RUN, _NOT_RUN, "test_file_missing", base_sha
                )
                continue
            digest = hashlib.sha256(test_file.read_bytes()).hexdigest()
            candidate = _candidate(row, test_file, project_dir, bundles, runner)
            if candidate != "passed":
                _stamp(
                    row,
                    _COULD_NOT,
                    _NOT_RUN,
                    candidate,
                    "candidate_not_passing",
                    base_sha,
                    digest,
                )
                continue
            if base_dir is None and not base_failed:
                # One checkout serves every test of the run.
                tmp, base_dir = _checkout_base(project_dir, str(base_sha))
                base_failed = base_dir is None
            if base_dir is None:
                _stamp(
                    row,
                    _COULD_NOT,
                    _NOT_RUN,
                    candidate,
                    "base_checkout_failed",
                    base_sha,
                    digest,
                )
                continue
            base, label, reason = classify_base(
                _base_run(spec_dir, test_file, base_dir, runner)
            )
            _stamp(row, label, base, candidate, reason, base_sha, digest)
    finally:
        _cleanup_base_checkout(project_dir, tmp, base_dir, cleanup)
    return document
