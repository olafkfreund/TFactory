"""Evaluator agent — Task 7, issue #8.

Third agent in the six-agent TFactory pipeline:

    Planner → Gen-Functional → Executor → Evaluator → Triager

Reads completed Lane.UNIT subtasks from test_plan.json, computes
five evaluation signals per generated test (coverage delta, 3× stability,
mutate-and-check, lint promotion + the LLM's semantic-relevance call),
hands them to an LLM via the evaluator.md prompt, then validates the
verdicts.json the LLM writes.

Browser-lane AppRuntime status transitions:

  The Evaluator surfaces two Browser-lane phases in status.json so
  the portal's LaneStatusGrid can show operators what is happening:

    ``executor_app_running``  — docker-compose services are up + healthy;
                                the Playwright container is executing.
    ``app_not_healthy``       — the AppRuntime health-poll timed out before
                                all ``wait_for`` URLs replied with their
                                expected HTTP status code.  The error
                                message includes the last observed status
                                code per URL.

  These phases are set by ``_run_browser_subtask_with_runtime()`` which
  wraps the AppRuntime + DockerRunner lifecycle for a single Browser-lane
  subtask.  ``run_evaluator`` calls this helper instead of the plain
  DockerRunner path when the subtask's lane is ``"browser"`` or
  ``"integration"``.

  Implementation note: the status transitions are thin wrappers — the
  heavy lifting (AppRuntime lifecycle, health-poll, TFACTORY_TARGET_URL
  injection) lives in ``tools/runners/app_runtime.py`` and
  ``tools/runners/lane_dispatch.py``.  The Evaluator only owns the
  *status.json* side-effects.
"""

from __future__ import annotations

import asyncio
import contextlib
import difflib
import hashlib
import json
import logging as _logging
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import traceback
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from agents import committed_env, evaluation_files, regeneration, safe_xml
from agents.confidence import add_system_reason, set_system_reasons
from agents.format_tests import exempt_python, format_staged
from agents.handback.loop import NOT_RUN
from agents.preflight_static import package_root_rel_paths, requirements_files
from agents.run_result import RunResultLike
from agents.verdict_vote import majority_vote
from tfactory_secrets.redaction import scrub_log_text

if TYPE_CHECKING:
    from agents.gen_functional import GeneratedTest
    from tools.runners.docker_runner import DockerRunResult

# Cohesive helpers extracted to focused modules (issue #450, god-file split).
# Re-imported here so the in-module callers and the public/test import paths
# (agents.evaluator._validate_verdicts, ._resolve_target, ._kube_runtime_for,
# etc.) keep working unchanged after the split.
from agents import source_identity
from agents.evaluator_targets import (
    _browser_target_url,
    _docker_run_runtime_for,
    _kube_runtime_for,
    _resolve_target,
    _test_credential_specs,
)
from agents.evaluator_verdicts import _validate_verdicts
from agents.mutate_probe import (
    MutationApplied,
    MutationResult,
    MutationVerdict,
    mutate_source_candidates,
)
from agents.mutation_dispatch import is_mutation_supported, mutant_extension
from agents.nix_env import (
    _API_SELF_SERVE_PORT,
    _GOTEST_STAGE,
    _GRADLE_STAGE,
    _MAVEN_STAGE,
    BROWSER_NOT_RUN,
    _api_targets,
    _require_vitest_ran,
    _vitest_dir,
    api_services_fallback_env,
    browser_failure_messages,
    detect_api_serve_command,
    detect_serve_command,
    environment_from_contract,
    has_nix_env,
    parse_mut_exits,
    parse_pytest_exits,
    run_jest_lane_via_nix,
    run_pytest_lane_via_nix,
)
from agents.source_suite import (
    CARGO_SUITE,
    approved_criteria,
    generated_path_conflicts,
    pinned_revision,
    required_suites,
    stage_pinned_checkout,
    validate_source_file,
    validate_suite_plan,
)
from agents.stability_runner import (
    _CLIP_CUT,
    _SHELL_NOT_RUN_CODES,
    _SHOWN_CHARS,
    DEFAULT_SEED,
    RERUN_COUNT,
    StabilityResult,
    StabilityRun,
    StabilityVerdict,
    _clip,
    all_skipped,
    classify_stability_runs,
)
from agents.workspace_status import (
    anchor_stage_task,
    notify_terminal,
    now_iso,
    read_status,
    write_status_patch,
)
from core.child_env import child_env
from core.file_utils import atomic_write
from tools.runners.kube_sandbox import lane_never_ran, lane_not_collected
from tools.runners.lang_registry import UNSUPPORTED_LANGUAGES
from tools.runners.nix_provisioner import ProvisionError
from tools.runners.sandbox_credentials import jobs_lane_evaluation

_eval_log = _logging.getLogger(__name__)

# Schema version stamped into verdicts.json for traceability of the verdicts
# document format the Evaluator produces. Bump when the verdicts.json shape
# changes; this is a contract version, not a commit-provenance string.
_VERDICTS_SCHEMA_VERSION = "1.0"
# Back-compat alias: external readers/tests referenced this name.
_EVALUATOR_VERSION = _VERDICTS_SCHEMA_VERSION


# ─── Workspace helpers — shared via agents.workspace_status (#451).
# Thin module-local aliases keep the existing call sites unchanged while the
# single shared implementation does the work; the stage discriminator
# ("evaluator") is bound here.


_now_iso = now_iso


def _read_status(spec_dir: Path) -> dict:
    return read_status(spec_dir)


def _write_status_patch(spec_dir: Path, **fields: object) -> None:
    write_status_patch(spec_dir, "evaluator", **fields)


# ─── SDK seams (mockable in tests) ──────────────────────────────────────


async def _resolve_evaluator_client(spec_dir: Path, project_dir: Path):
    """Resolve the Claude Agent SDK client for the evaluation phase.

    Same pattern as ``planner._resolve_planner_client`` /
    ``gen_functional._resolve_client``. Heavy imports deferred to
    runtime so tests can mock this seam without the SDK chain.

    Uses the 'coding' phase model for now — same budget as
    Gen-Functional. A 'evaluation' phase can be added to phase_config
    once we know the right thinking-token budget. Conservative for now.
    """
    from core.client import create_client
    from phase_config import (
        get_phase_model,
        get_phase_thinking_budget,
        get_provider_extra_kwargs,
        infer_provider_from_model,
    )
    from providers.factory import get_provider

    eval_model = get_phase_model(spec_dir, "coding", None)
    provider_name = infer_provider_from_model(eval_model)
    if provider_name == "claude":
        thinking_budget = get_phase_thinking_budget(spec_dir, "coding")
        return create_client(
            project_dir,
            spec_dir,
            eval_model,
            max_thinking_tokens=thinking_budget,
        )
    extra = get_provider_extra_kwargs(provider_name, eval_model)
    # Ollama runs file ops through TFactory's ToolExecutor (sandboxed to
    # working_dir); the Evaluator reads/writes within the spec/workspace dir,
    # outside the SUT project — allow it explicitly. Other agentic providers
    # use their own sandboxes and don't take this kwarg.
    if provider_name == "ollama":
        extra["extra_roots"] = [spec_dir]
    return get_provider(
        provider_name,
        phase="coding",
        working_dir=project_dir,
        model=extra.pop("model", eval_model),
        **extra,
    )


async def _invoke_session(
    client,
    prompt: str,
    spec_dir: Path,
    verbose: bool,
) -> tuple[str, str, dict]:
    """Wrap run_agent_session so tests can patch one symbol."""
    from agents.session import run_agent_session
    from task_logger import LogPhase

    async with client:
        return await run_agent_session(
            client,
            prompt,
            spec_dir,
            verbose,
            phase=LogPhase.CODING,
        )


# ─── Runner-fn seam for stability + mutation primitives ─────────────────


# Shared structural result contract (extracted to agents/run_result.py, #426).
# Aliased to the historical local name so the annotation below stays unchanged.
_RunResultLike = RunResultLike


_PYTEST_IMAGE = "tfactory-runner-pytest:latest"


def _parse_marker_exit(stdout: str | None, prefix: str, default: int) -> int:
    """Recover the real exit code from an ``echo <prefix>$?`` marker line.

    Each runner wraps its test command in a shell that always exits 0, appending
    a ``<prefix><code>`` line so the true pass/fail survives. Returns the last
    parseable marker, or ``default`` when none is present. ``prefix`` includes
    the trailing ``=`` (e.g. ``"__PYTEST_EXIT="``).
    """
    code = default
    for line in (stdout or "").splitlines():
        if line.startswith(prefix):
            try:
                code = int(line.split("=", 1)[1])
            except ValueError:
                # Marker line present but not parseable as an int: the
                # verdict falls back to the previous/default code instead of
                # crashing, but a malformed marker is itself a signal the
                # runner's output got corrupted, so log it.
                _eval_log.warning(
                    "[evaluator] unparseable exit marker for prefix %r (line length %d)",
                    prefix,
                    len(line),
                )
    return (
        125
        if prefix == "__PYTEST_EXIT=" and code == 0 and all_skipped(stdout or "")
        else code
    )


# ── Host-execution fallback (no container runtime, e.g. k3d pods) ──────────
# TFactory's pytest lanes run in a hardened DockerRunner container. In a cluster
# whose pods have NO container runtime (k3d — the same constraint that forced
# AIFactory's gates onto k8s Jobs), DockerRunner can't spawn anything and tests
# never execute ("ModuleNotFoundError: pytest"). This fallback runs pytest on the
# host in a per-project venv (project deps + pytest installed once) so the
# generated tests actually run and produce verdicts/junit/coverage. It mirrors
# AIFactory's default *host* gate runner. Selection: TFACTORY_RUNNER_MODE =
# host|docker, else auto (host only when no runtime is available).
_HOST_VENVS: dict[str, Path] = {}


def _container_runtime_available() -> bool:
    import shutil

    return bool(
        shutil.which(os.environ.get("TFACTORY_CONTAINER_BIN", "docker"))
        or shutil.which("podman")
    )


def _host_runner_mode() -> bool:
    mode = os.environ.get("TFACTORY_RUNNER_MODE", "").strip().lower()
    if mode == "host":
        return True
    if mode == "docker":
        return False
    return not _container_runtime_available()  # auto: host when no runtime


def _nix_verify_mode(
    spec_dir: Path,
    project_dir: Path | None = None,
    lane: str | None = None,
    test_file: Path | None = None,
    extra_env: dict[str, str] | None = None,
) -> bool:
    """Whether the pytest lane should run via the Nix k8s Job (RFC-0016 #469).

    nixjob is the DEFAULT verify execution path: ON when a Nix runner image is
    configured (``TFACTORY_NIX_RUNNER_IMAGE``) AND the contract or repo provides
    a Nix environment. ``TFACTORY_VERIFY_BACKEND`` overrides:
    ``nixjob`` forces it on (even without a contract nix env, e.g. a repo-owned
    flake), ``docker``/``host`` force the legacy runner. If nixjob is selected but
    unavailable at run time, the caller falls back to host/docker — a config gap
    must never hard-fail the lane.
    """
    if committed_env.is_committed(spec_dir):
        return True
    backend = os.environ.get("TFACTORY_VERIFY_BACKEND", "").strip().lower()
    if backend in ("docker", "host"):
        return False
    if backend == "nixjob":
        return True
    if not os.environ.get("TFACTORY_NIX_RUNNER_IMAGE"):
        return False
    try:
        # One predicate with run_pytest_lane_via_nix so they cannot drift (#1187, #1397).
        return has_nix_env(spec_dir, project_dir) or (
            api_services_fallback_env(spec_dir, project_dir, lane, test_file, extra_env)
            is not None
        )
    except Exception:  # noqa: BLE001 - any contract-read issue → legacy runner
        return False


def _maybe_nix_verify(  # noqa: PLR0913 - explicit api-lane self-serve knobs
    spec_dir: Path,
    project_dir: Path,
    test_file: Path,
    extra_env: dict[str, str],
    *,
    serve_command: str | None = None,
    serve_port: int | None = None,
    lane: str = "unit",
    source_revision: str | None = None,
) -> DockerRunResult | None:
    """Run the pytest lane via the Nix k8s Job when selected, else None.

    Returns the DockerRunResult-shaped result on a real run, or None when nixjob
    isn't selected / is unavailable / errors — so the caller falls through to the
    legacy host/docker runner. Never raises (a config gap must not fail the lane).
    """
    if not _nix_verify_mode(spec_dir, project_dir, lane, test_file, extra_env):
        return None
    try:
        nix_res = run_pytest_lane_via_nix(
            # Cold Nix builds (seed /nix + build python+fastapi+httpx+pytest from
            # the flake) can exceed 5 min on first use; the warm store amortizes
            # later runs. Give it room so the lane doesn't time out to an empty
            # log and misgrade a passing test (#621).
            spec_dir,
            project_dir,
            test_file,
            extra_env=extra_env,
            timeout=900,
            serve_command=serve_command,
            serve_port=serve_port,
            lane=lane,
            source_revision=source_revision,
        )
    except ProvisionError:
        raise  # not a config gap: the host or docker runner has another Python (#2077)
    except Exception as exc:  # noqa: BLE001 - never fail the lane on a config gap
        _eval_log.warning(
            "[evaluator] nixjob verify errored (%s); falling back to host/docker",
            exc,
        )
        return None
    if nix_res is None:
        _eval_log.info(
            "[evaluator] nixjob verify unavailable for %s; falling back to host/docker",
            Path(spec_dir).name,
        )
    return nix_res


def _stage_sut_into_scratch(scratch: Path, test_file: Path, project_dir: Path) -> None:
    """Copy the SUT into ``scratch`` and drop the specific test under ``tests/``.

    Done on the host (scratch is bind-mounted rw in the docker path) so the
    read-only /work mount + container-uid write constraints don't bite, and the
    whole tree is made world-writable for the non-root container uid. Shared by
    the host + docker pytest runners.
    """
    for item in Path(project_dir).iterdir():
        if item.name == ".git":
            continue
        dst = scratch / item.name
        if item.is_dir():
            shutil.copytree(item, dst, dirs_exist_ok=True)
        else:
            shutil.copy2(item, dst)
    tdir = scratch / "tests"
    tdir.mkdir(exist_ok=True)
    shutil.copy2(test_file, tdir / Path(test_file).name)
    # The container runs as a non-root uid; make scratch world-writable.
    for p in scratch.rglob("*"):
        with contextlib.suppress(OSError):
            p.chmod(0o777)
    scratch.chmod(0o777)


def _ensure_host_venv(project_dir: Path) -> Path:
    """A per-project venv with the project's deps + pytest/pytest-cov (built once)."""
    import subprocess
    import tempfile
    import venv as _venv

    key = str(Path(project_dir).resolve())
    cached = _HOST_VENVS.get(key)
    if cached and (cached / "bin" / "python").exists():
        return cached
    vdir = Path(tempfile.mkdtemp(prefix="tf-hostvenv-"))
    _venv.create(vdir, with_pip=True)
    py = str(vdir / "bin" / "python")
    # requests (#612): api-lane subtasks are generated as plain requests-based
    # httpx-free tests hitting TFACTORY_TARGET_URL (see the pytest framework
    # descriptor's api-lane context_block) — install it unconditionally so
    # those tests import cleanly even when the SUT itself doesn't declare it.
    subprocess.run(  # noqa: S603 — fixed pip argv, no untrusted input
        [py, "-m", "pip", "install", "-q", "pytest", "pytest-cov", "requests"],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
        env=child_env(),
    )
    # #759: a monorepo declares its deps below the root — this repo has no root
    # requirements.txt or pyproject.toml at all, only apps/web-server/ and
    # apps/backend/ ones — so both install branches used to be skipped and the
    # venv got pytest and nothing else. Every test that imported the app then
    # died at collection on a missing third-party package, and the run reported
    # an error against correct code. Installed one file at a time so a single
    # unresolvable pin cannot take the others down with it.
    for req in requirements_files(Path(project_dir)):
        subprocess.run(  # noqa: S603 — fixed pip argv, no untrusted input
            [py, "-m", "pip", "install", "-q", "-r", str(req)],
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
            env=child_env(),
        )
    # Install the SUT itself when it ships a pyproject.toml (best-effort). The
    # bare install pulls in the project's runtime deps AND registers the package
    # — covering src-layout repos that have no requirements.txt, so
    # ``from <pkg> import ...`` resolves in the venv. The ``[test]``/``[dev]``
    # passes then pull common test-only deps (e.g. httpx for FastAPI's
    # TestClient) that live in an optional-dependencies group. Each pass is
    # non-fatal: an undeclared extra simply fails without affecting the others,
    # and the src PYTHONPATH added by the runner still resolves bare-source
    # imports if every install fails (#613).
    if (Path(project_dir) / "pyproject.toml").exists():
        pdir = str(project_dir)
        for target in (pdir, f"{pdir}[test]", f"{pdir}[dev]"):
            subprocess.run(  # noqa: S603 — fixed pip argv, no untrusted input
                [py, "-m", "pip", "install", "-q", "-e", target],
                capture_output=True,
                text=True,
                timeout=600,
                check=False,
                env=child_env(),
            )
    _HOST_VENVS[key] = vdir
    return vdir


def _run_pytest_on_host(  # noqa: PLR0913 - shared generated and pinned pytest execution
    scratch: Path,
    test_file: Path,
    extra_env: dict,
    project_dir: Path,
    targets: list[str] | None = None,
    *,
    source_path: str | None = None,
):
    """Run one pytest file on the host (no container) — same result shape as the
    DockerRunner path. Used when no container runtime is available."""
    import subprocess

    from tools.runners.docker_runner import DockerRunResult

    vdir = _ensure_host_venv(scratch if source_path is not None else project_dir)
    # Use the venv python as-is — do NOT resolve() the symlink, which would
    # jump past the venv to the base interpreter and lose the venv's
    # site-packages (pytest/pytest-cov would then be missing).
    py = str(vdir / "bin" / "python")
    path = shlex.quote(source_path or f"tests/{Path(test_file).name}")
    cmd = (
        f"cd {shlex.quote(str(scratch))} && {shlex.quote(py)} -m pytest {path} "
        "-p no:cacheprovider -q "
        "--junitxml=junit.xml --cov-report=xml:coverage.xml --cov=. 2>&1; "
        "echo __PYTEST_EXIT=$?"
    )
    scratch_root = Path(scratch).resolve()
    # #756: a monorepo keeps its packages below ``src`` and the root (e.g.
    # apps/web-server/server), so without the real roots pytest cannot collect
    # and every AC reports an import error against correct code. The first entry
    # wins on a same-named package (#1637), so the target-holding root leads.
    roots = [
        str(scratch_root if rel == "." else scratch_root / rel)
        for rel in package_root_rel_paths(scratch_root, targets)
    ]
    src_dir = scratch_root / "src"
    for fallback in (str(src_dir) if src_dir.is_dir() else "", str(scratch_root)):
        if fallback and fallback not in roots:
            roots.append(fallback)
    pythonpath = os.pathsep.join(roots)
    env = child_env(extra={**extra_env, "PYTHONPATH": pythonpath})
    res = subprocess.run(
        ["sh", "-c", cmd], capture_output=True, text=True, timeout=300, env=env
    )
    code = _parse_marker_exit(res.stdout, "__PYTEST_EXIT=", res.returncode)
    junit = Path(scratch) / "junit.xml"
    cov = Path(scratch) / "coverage.xml"
    return DockerRunResult(
        returncode=code,
        stdout=res.stdout,
        stderr=res.stderr,
        junit_xml_path=junit if junit.exists() else None,
        coverage_xml_path=cov if cov.exists() else None,
        argv=["sh", "-c", cmd],
    )


def _resolve_runner_fn(  # noqa: PLR0913, PLR0915 - shared pytest sandbox options and lifecycle
    spec_dir: Path,
    project_dir: Path,
    image: str = _PYTEST_IMAGE,
    network: str = "none",
    target_url: str | None = None,
    subtask: dict | None = None,
    *,
    source_revision: str | None = None,
) -> Callable[[Path, Path, int], _RunResultLike]:
    """Return a callable matching the runner_fn seam for the pytest-based lanes
    (unit + api).

    ``runner_fn(test_file, project_dir, seed) -> DockerRunResult``. The given
    ``test_file`` may be the generated test (under the workspace) OR a mutated
    copy (under ``findings/mutants/``) — the runner copies the SUT and the
    specific test into a writable scratch dir on the host, then runs pytest
    inside it so ``from <module> import ...`` resolves (pyproject pythonpath).

    ``network``/``target_url`` support the **api** lane: pass ``network="host"``
    so the in-container test can reach a host-served app, and ``target_url`` to
    inject ``TFACTORY_TARGET_URL`` (httpx tests read it). The unit lane uses the
    defaults (``network="none"``, no target URL) for hermetic execution.

    Tests mock this whole function so the stability + mutation primitives can be
    exercised without Docker.
    """
    import shutil as _sh
    import tempfile as _tmp

    from tools.runners.docker_runner import DockerRunner, DockerRunResult

    reserved = {ref["path"] for ref in required_suites(spec_dir).values()}

    def _run(  # noqa: PLR0912, PLR0915 - all pytest backends share scratch cleanup
        test_file: Path,
        project_dir_arg: Path,
        seed: int,
    ) -> DockerRunResult:
        source_path = None
        artifact_key = test_file
        if source_revision is not None:
            source_path = test_file.relative_to(project_dir_arg).as_posix()
            artifact_key = Path((subtask or {})["id"])
            nix_res = _maybe_nix_verify(
                spec_dir,
                project_dir_arg,
                test_file,
                {"PYTHONHASHSEED": str(seed)},
                source_revision=source_revision,
            )
            if nix_res is not None:
                _with_durable_artifacts(spec_dir, artifact_key, nix_res)
                return nix_res
        elif Path("tests", test_file.name).as_posix() in reserved:
            raise ValueError("generated pytest staging targets a required source suite")
        scratch = Path(_tmp.mkdtemp(prefix="tf-pytest-"))
        try:
            if source_path is not None:
                stage_pinned_checkout(
                    project_dir_arg, scratch, source_path, source_revision or ""
                )
                scratch.chmod(0o777)
            else:
                _stage_sut_into_scratch(scratch, test_file, project_dir_arg)

            runner = DockerRunner(image=image, network=network, read_only_rootfs=False)
            cmd = (
                "cd /scratch && "
                f"python -m pytest {shlex.quote(source_path or f'tests/{test_file.name}')} "
                "-p no:cacheprovider -q --junitxml=/scratch/junit.xml "
                "--cov-report=xml:/scratch/coverage.xml --cov=. 2>&1; "
                "echo __PYTEST_EXIT=$?"
            )
            # ``/scratch/src`` first so src-layout packages import inside the
            # container; ``/scratch`` covers flat layouts. A missing path is
            # simply ignored by the interpreter.
            # #1637: with spec targets, the root that holds them leads, so a
            # same-named package elsewhere (``src/app``) cannot shadow the SUT.
            _targets = _api_targets(spec_dir, Path(project_dir_arg))
            _lead = (
                [
                    "/scratch" if rel == "." else f"/scratch/{rel}"
                    for rel in package_root_rel_paths(scratch, _targets)[:1]
                ]
                if _targets
                else []
            )
            extra_env = {
                "PYTHONHASHSEED": str(seed),
                "PYTHONPATH": os.pathsep.join([*_lead, "/scratch/src", "/scratch"]),
            }
            if target_url:
                extra_env["TFACTORY_TARGET_URL"] = target_url
                extra_env["APP_URL"] = target_url
            # Sandbox credential injection (#73): only the network-enabled api
            # lane (network != "none") gets broker-resolved creds, and only
            # when egress is opted in. Unit lane (network="none") gets neither.
            from tools.runners.sandbox_credentials import resolve_sandbox_credentials

            sandbox_creds = resolve_sandbox_credentials(
                project_dir_arg, spec_dir, network
            )
            # Test-target login credentials (#107): a ref-auth target's
            # username/secret, resolved + injected as env (egress-gated like #73).
            from tools.runners.sandbox_credentials import (
                resolve_test_target_credentials,
            )

            test_creds = resolve_test_target_credentials(
                _test_credential_specs(spec_dir, subtask),
                project_dir_arg,
                spec_dir,
                network,
            )
            try:
                committed_env.refuse_credentials(
                    spec_dir, {*sandbox_creds.env, *test_creds.env}
                )
            except ProvisionError:
                sandbox_creds.wipe()
                test_creds.wipe()
                raise
            extra_env.update(sandbox_creds.env)
            extra_env.update(test_creds.env)
            # RFC-0016 #469: nixjob is the DEFAULT verify path. Run the lane inside
            # the per-task Nix dev shell as a k8s Job (toolchain from the flake, no
            # drift). Returns None / falls through to the legacy host/docker runner
            # on any config gap — never hard-fails the lane. Creds are env-only here
            # and get wiped by whichever fallback path runs below.
            # api lane, no external target (spec-ingest self-serve, #612): the
            # host self-serve path (_maybe_self_serve_api_bundle) can't reach the
            # Nix Job pod, so it's skipped in nix mode and target_url is None here.
            # Boot the SUT INSIDE the Job instead — detect its serve command so
            # run_pytest_lane_via_nix starts it at 127.0.0.1:_API_SELF_SERVE_PORT
            # and injects TFACTORY_TARGET_URL before pytest runs.
            serve_command = None
            if network == "host" and not target_url:
                try:
                    serve_command = detect_api_serve_command(
                        spec_dir,
                        Path(project_dir_arg),
                        environment_from_contract(spec_dir),
                        port=_API_SELF_SERVE_PORT,
                    )
                except Exception:  # noqa: BLE001 - detection is best-effort
                    serve_command = None
            try:
                nix_res = (
                    None
                    if source_path is not None
                    else _maybe_nix_verify(
                        spec_dir,
                        project_dir_arg,
                        test_file,
                        extra_env,
                        serve_command=serve_command,
                        serve_port=_API_SELF_SERVE_PORT,
                        lane=str((subtask or {}).get("lane") or "unit"),
                    )
                )
            except ProvisionError:
                sandbox_creds.wipe()
                test_creds.wipe()
                raise
            if nix_res is not None:
                sandbox_creds.wipe()
                test_creds.wipe()
                return nix_res
            try:
                committed_env.refuse_other_runner(spec_dir, "the host or Docker")
            except ProvisionError:
                sandbox_creds.wipe()
                test_creds.wipe()
                raise
            # No container runtime (k3d pod) → run pytest on the host instead, so
            # the generated tests actually execute and produce verdicts. (Same
            # result shape; secrets still wiped.)
            if _host_runner_mode():
                try:
                    # #1024: this is the branch k3d actually takes, and it also
                    # builds its paths inside `scratch`, which the `finally`
                    # below deletes before the caller sees them. Same dangling
                    # result as the DockerRunner branch, different construction
                    # site — persist here too.
                    host_options: dict[str, Any] = (
                        {"source_path": source_path} if source_path is not None else {}
                    )
                    return _with_durable_artifacts(
                        spec_dir,
                        artifact_key,
                        _run_pytest_on_host(
                            scratch,
                            test_file,
                            extra_env,
                            project_dir_arg,
                            _api_targets(spec_dir, Path(project_dir_arg)),
                            **host_options,
                        ),
                    )
                finally:
                    sandbox_creds.wipe()
                    test_creds.wipe()
            try:
                res = runner.run(
                    repo_path=(
                        scratch if source_path is not None else project_dir_arg
                    ).resolve(),
                    scratch_path=scratch.resolve(),
                    command=["sh", "-c", cmd],
                    extra_env=extra_env,
                    secret_files=sandbox_creds.files,
                    timeout_sec=300,
                )
            finally:
                sandbox_creds.wipe()  # erase materialised secret files
                test_creds.wipe()
            code = _parse_marker_exit(res.stdout, "__PYTEST_EXIT=", res.returncode)
            # #1024: these MUST outlive the scratch dir. The `finally` below
            # deletes it before the returned value ever reaches the caller, so
            # the paths were true at construction (`cov.exists()` passed) and
            # dangling by the time anyone read them — which is why no consumer
            # ever used coverage_xml_path and coverage reached the verdict as a
            # judge-authored guess. Copy them somewhere durable and point at
            # that instead.
            junit = _persist_run_artifact(spec_dir, artifact_key, scratch / "junit.xml")
            cov = _persist_run_artifact(
                spec_dir, artifact_key, scratch / "coverage.xml"
            )
            return DockerRunResult(
                returncode=code,
                stdout=res.stdout,
                stderr=res.stderr,
                junit_xml_path=junit,
                coverage_xml_path=cov,
                argv=res.argv,
            )
        finally:
            if source_path is not None:
                venv = _HOST_VENVS.pop(str(scratch.resolve()), None)
                if venv is not None:
                    _sh.rmtree(venv, ignore_errors=True)
            _sh.rmtree(scratch, ignore_errors=True)

    return _run


# ─── Per-test signal bundle ─────────────────────────────────────────────


@dataclass
class EvaluatorSignals:
    """Per-test bundle of the four pre-computed signals plus identity.

    The fifth signal (semantic relevance) is the LLM's call — it
    doesn't live in this dataclass.

    Any of the four signal fields can be ``None`` if the primitive
    couldn't run (e.g., coverage XML not emitted by the Executor for
    this test). The prompt helper renders missing signals as
    "not computed" rather than crashing.

    ``coverage_delta`` is only set when a baseline snapshot exists. Without
    one, ``coverage_covered_lines`` carries what the lane measured (total SUT
    lines the test executed), and ``coverage_na_reason`` says why coverage does
    not apply to this lane at all (e.g. "browser lane", Decision 11) — set by
    the builder that knows the lane, so the judge is never told "browser lane"
    about a unit test, nor sees "0%" for a lane that cannot measure (#1258).
    """

    test_id: str
    test_file: Path
    target: str
    rationale: str
    coverage_delta: Any = None  # CoverageDelta | None  (None = skip-coverage lane)
    stability: Any = None  # StabilityResult | None
    mutation: Any = None  # MutationResult | None
    lint_promotion: Any = None  # PromotionResult | None
    flaky_history: Any = None  # FlakyHistory | None  (cross-run flip-rate, #37)
    ci_parity: Any = None  # CIParityResult | None  (env-parity + real-imports, #302)
    coverage_covered_lines: int | None = None  # measured, no baseline (#1258)
    lane_note: str = ""  # #2057: a lane finding that is not this test's fault
    rewrite_original: str = ""  # #2054: the faulty test this one rewrites
    rewrite_diff: str = ""  # what the rewrite changed, for the judges
    coverage_na_reason: str | None = None  # why coverage does not apply (#1258)
    mutation_step: bool = False  # #2058: this language has a mutation step
    source_verdict: dict[str, Any] | None = None
    repairs: int = 0  # #2052: times its author repaired it because it did not build
    repair_diff: str = ""  # what those repairs changed, for the judges


# ─── Signal-bundle assembly ─────────────────────────────────────────────


def _filter_completed_subtasks(plan: dict, predicate) -> list[dict]:
    """Return completed subtasks across all phases that match ``predicate``.

    Owns the shared phase/subtask walk plus the common
    ``status == 'completed'`` + ``files_to_create`` gate; ``predicate(subtask)``
    supplies the per-lane/language membership test.
    """
    return [
        st
        for phase in plan.get("phases", [])
        for st in phase.get("subtasks", [])
        if st.get("status") == "completed"
        and st.get("files_to_create")
        and predicate(st)
    ]


def _completed_functional_subtasks(plan: dict) -> list[dict]:
    """Pick subtasks that Gen-Functional successfully generated
    (status='completed', lane in {'unit','functional'}, has files_to_create).

    Accepts both the v0.2 'unit' lane and the v0.1 deprecated 'functional'
    alias so old test_plan.json files still process. v0.3 removes the
    'functional' alias. The pytest runner only handles Python, so a unit-lane
    subtask in another language (e.g. Jest/TypeScript) is excluded here.
    """
    return _filter_completed_subtasks(
        plan,
        lambda st: (
            st.get("lane") in ("unit", "functional")
            and st.get("language") in (None, "python")
        ),
    ) + [
        st
        for phase in plan.get("phases", [])
        for st in phase.get("subtasks", [])
        if st.get("source_suite") is not None
    ]


def _norm_rel(path: object) -> str:
    """Posix form of a relative test path, leading ``./`` stripped."""
    p = str(path or "").strip().replace("\\", "/")
    while p.startswith("./"):
        p = p[2:]
    return p


def _resolve_subtask(
    plan: dict[str, Any], verdict: dict[str, Any]
) -> dict[str, Any] | None:
    """The plan subtask a verdict is about, or None when that is not certain.

    ``test_id`` is written by the judge LLM and nothing checks it against the
    ids it was given, so an exact id match alone left every verdict of a run
    unattributed when the judge paraphrased them (#1258). ``test_file`` is
    tried next — full relative path, then basename only when no other planned
    file shares it. Ambiguity returns None: a guessed subtask is the #1018
    unit-inflation bug in another form.
    """
    subtasks = [
        st
        for phase in plan.get("phases") or []
        if isinstance(phase, dict)
        for st in phase.get("subtasks") or []
        if isinstance(st, dict)
    ]
    tid = str(verdict.get("test_id") or "").strip()
    for st in subtasks:
        if tid and str(st.get("id") or "").strip() == tid:
            return st
    tfile = _norm_rel(verdict.get("test_file"))
    if not tfile:
        return None
    by_path = {_norm_rel((st.get("files_to_create") or [""])[0]): st for st in subtasks}
    if tfile in by_path:
        return by_path[tfile]
    base = tfile.rsplit("/", 1)[-1]
    hits = [st for path, st in by_path.items() if path.rsplit("/", 1)[-1] == base]
    return hits[0] if len(hits) == 1 else None


def _read_plan(spec_dir: Path) -> dict[str, Any] | None:
    try:
        plan = json.loads((spec_dir / "test_plan.json").read_text())
    except (OSError, json.JSONDecodeError) as exc:
        _eval_log.warning("[evaluator] plan unreadable: %s", exc)
        return None
    return plan if isinstance(plan, dict) else None


def _stamp_verdict_lanes(spec_dir: Path, doc: dict[str, Any]) -> tuple[int, int]:
    """Stamp each verdict's ``lane`` from the plan. Returns (stamped, unmatched).

    ``val_block`` groups verdicts into VAL levels by ``verdict["lane"]``, and a
    verdict with no lane silently reads as ``unit`` (its ``or "unit"`` default).
    Nothing ever wrote that field, so every verdict — api, browser, integration
    — was counted as unit: VAL-2 saw no verdicts at all and reported "no
    api/integration/browser lane ran in this verify", which capped every run at
    VAL-0 no matter what actually ran (#1018).

    The tell was in the VAL text itself: a 7-verdict run whose plan had 2 unit
    subtasks still reported "unit lane: 1/7 test verdict(s) did not pass".

    A verdict whose test_id is not in the plan is left WITHOUT a lane rather
    than defaulted, so it stays visibly unattributed instead of silently
    inflating the unit lane — the same failure this fixes.
    """
    plan = _read_plan(spec_dir)
    if plan is None:
        return 0, 0
    stamped = unmatched = 0
    for v in doc.get("verdicts") or []:
        if not isinstance(v, dict):
            continue
        st = _resolve_subtask(plan, v)
        lane = str((st or {}).get("lane") or "").strip().lower()
        if st is not None and lane:
            v["lane"] = lane
            # Re-key to the plan id so every later reader (triage, val_block,
            # evidence links) finds it; the judge's paraphrase keys nothing.
            v["test_id"] = st["id"]
            stamped += 1
        else:
            unmatched += 1
    if unmatched:
        _eval_log.warning(
            "[evaluator] %d verdict(s) have no matching plan subtask; left "
            "unattributed rather than defaulted to unit",
            unmatched,
        )
    return stamped, unmatched


def _is_test_path(path: str) -> bool:
    """Whether a coverage entry is test code rather than the SUT."""
    p = path.replace("\\", "/").lower()
    parts = p.split("/")
    return (
        "tests" in parts
        or "test" in parts
        or parts[-1].startswith("test_")
        or parts[-1].endswith("_test.py")
        or "conftest.py" in parts[-1]
    )


def _measured_coverage(
    spec_dir: Path, test_id: str, stem: str | None = None
) -> tuple[int | None, float | None]:
    """(covered SUT lines, delta pct) for one test, measured from its coverage.xml.

    Returns ``(None, None)`` when no coverage report was captured — "not
    measured", which the confidence scorer drops, as opposed to a numeric zero
    which it scores as "exercises none" (#1024).

    Test files are excluded from the count. A pytest run with ``--cov=.``
    reports the test module itself, and every test covers its own lines, so
    including them would make the signal 1.0 for everything and measure
    nothing.

    ``delta_pct`` is only returned when a baseline snapshot exists, because a
    delta without one is not a delta. Nothing writes ``baseline_coverage.xml``
    today, so it is ``None`` in practice — deliberately left as the honest gap
    rather than reported against an implied-empty baseline, which would inflate
    every test's apparent contribution.

    Looks in ``runs/<test_id>/`` first (``_capturing_coverage``), then in
    ``_run_artifacts/<stem>/`` — where the host runner persists every run and
    the only place the Nix batched path's coverage lands, which nothing read
    (#1258).
    """
    findings = spec_dir / "findings"
    candidates = [findings / "runs" / test_id / "coverage.xml"]
    if stem:
        candidates.append(findings / "_run_artifacts" / stem / "coverage.xml")
    after = next((c for c in candidates if c.is_file()), None)
    if after is None:
        return None, None
    try:
        from agents.coverage_delta import parse_coverage_xml  # noqa: PLC0415

        snap = parse_coverage_xml(after)
    except Exception as exc:  # noqa: BLE001 — a signal must never fail the run
        _eval_log.warning("[evaluator] coverage parse failed for %s: %s", test_id, exc)
        return None, None
    covered = sum(
        len(lines)
        for path, lines in (snap.covered_lines or {}).items()
        if not _is_test_path(path)
    )
    delta_pct: float | None = None
    baseline = spec_dir / "findings" / "baseline_coverage.xml"
    if baseline.is_file():
        with contextlib.suppress(Exception):
            from agents.coverage_delta import compute_delta  # noqa: PLC0415

            delta_pct = compute_delta(parse_coverage_xml(baseline), snap).delta_pct
    return covered, delta_pct


def _stamp_verdict_coverage(spec_dir: Path, doc: dict[str, Any]) -> tuple[int, int]:
    """Overwrite each verdict's coverage signals with the measured ones.

    Returns ``(measured, unmeasured)``. The judge is asked for
    ``coverage_delta_pct`` in the prompt and cannot observe it, so it wrote a
    plausible ``0`` on every verdict — and ``confidence._coverage_subscore``
    scores ``0`` as "exercises none" while ``None`` is dropped, so every test
    was penalised for a check that never ran (#1024). Measured values replace
    the guess; where nothing was measured the keys are set to ``None`` so the
    scorer drops them instead of reading a fabricated zero.
    """
    plan = _read_plan(spec_dir) or {}
    measured = unmeasured = 0
    for v in doc.get("verdicts") or []:
        if not isinstance(v, dict):
            continue
        summary = v.get("signals_summary")
        if not isinstance(summary, dict):
            # Skipping it let whatever the judge wrote survive (#1258).
            summary = v["signals_summary"] = {}
        st = _resolve_subtask(plan, v) or {}
        test_id = str(st.get("id") or v.get("test_id") or "").strip()
        test_file = (st.get("files_to_create") or [v.get("test_file") or ""])[0]
        stem = Path(_norm_rel(test_file)).stem or None
        covered, delta_pct = _measured_coverage(spec_dir, test_id, stem)
        summary["coverage_new_lines"] = covered
        summary["coverage_delta_pct"] = delta_pct
        if covered is None:
            unmeasured += 1
        else:
            measured += 1
    return measured, unmeasured


_UNRESOLVABLE_SEP = ": unresolvable import "


def _stamp_unresolvable_import_reasons(spec_dir: Path, doc: dict[str, Any]) -> int:
    """Name an unresolvable import as the cause on the verdicts it explains (#1174).

    Gen-Functional records ``"<subtask>: unresolvable import '<spec>'"`` in
    status.json when a generated test still imports a module that does not
    exist. That test then fails and reads as a generic flaky/consistent_fail,
    sending the investigation at test quality instead of at the import. This
    adds the measured cause as a system reason; the verdict itself is unchanged.
    Returns how many verdicts were marked.
    """
    by_subtask: dict[str, list[str]] = {}
    for entry in _read_status(spec_dir).get("unresolvable_imports") or []:
        sid, sep, spec = str(entry).partition(_UNRESOLVABLE_SEP)
        if sep:
            by_subtask.setdefault(sid, []).append(spec.strip().strip("'\""))
    if not by_subtask:
        return 0
    plan = _read_plan(spec_dir) or {}
    marked = 0
    for v in doc.get("verdicts") or []:
        if not isinstance(v, dict):
            continue
        st = _resolve_subtask(plan, v) or {}
        specs = by_subtask.get(str(st.get("id") or v.get("test_id") or ""))
        for spec in specs or []:
            add_system_reason(
                v,
                f"unresolvable import {spec!r} — the generated test imports a "
                "module that does not exist in the project (#1174)",
            )
        marked += bool(specs)
    return marked


def _apply_lane_attribution(spec_dir: Path, verdicts_path: Path) -> None:
    """Read verdicts.json, stamp lanes from the plan, write it back.

    Deliberately NOT folded into the confidence/flaky enrichment block that
    precedes its call site: that one is best-effort on purpose because its
    output is additive metadata, whereas the lane is what ``val_block`` groups
    VAL levels by — swallowing a failure there would silently downgrade the run
    to VAL-0, which is the very bug this fixes (#1018).
    """
    try:
        doc = json.loads(verdicts_path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        _eval_log.error("[evaluator] lane attribution failed: %s", exc)
        return
    stamped, unmatched = _stamp_verdict_lanes(spec_dir, doc)
    measured, unmeasured = _stamp_verdict_coverage(spec_dir, doc)
    _stamp_unresolvable_import_reasons(spec_dir, doc)
    _stamp_test_changes(spec_dir, doc)
    with contextlib.suppress(OSError):
        verdicts_path.write_text(json.dumps(doc, indent=2))
    _eval_log.info(
        "[evaluator] deterministic stamps: lane stamped=%d unmatched=%d; "
        "coverage measured=%d unmeasured=%d",
        stamped,
        unmatched,
        measured,
        unmeasured,
    )


def _derive_lane_progress(spec_dir: Path, verdicts_path: Path) -> dict[str, str] | None:
    """Derive each lane's execution state from the lane-stamped verdicts.

    ``lane_progress`` was initialised to ``pending`` for every lane and then
    never advanced: two initialisers, one rerun reset, and no writer anywhere
    that moves a lane off ``pending``. So "every lane pending" was equally true
    of a clean run and a dead one, and every consumer reading it was reading a
    constant — including the cockpit's stage badge and this repo's own demo
    runbook, which told operators to check exactly this field.

    Derived rather than stamped at each lane's call site because the five
    lanes take five different execution paths through ``_build_all_bundles``;
    one derivation covers all of them and cannot drift lane by lane. The rules
    live in ``agents.lane_progress``, shared with the portal's read path so the
    stored value and the live one cannot disagree (#1259).

    ``error`` stays distinct from ``pending`` deliberately. A lane that tried
    and could not run (no flake, no sandbox) is a different fact from a lane
    nobody asked for, and collapsing the two is what let #1152 read as "nothing
    was requested" when the truth was "the runner is broken". Returns ``None``
    when there is nothing to derive, leaving the existing value untouched.
    """
    from agents.lane_progress import derive_lane_progress  # noqa: PLC0415 — cycle

    progress = derive_lane_progress(spec_dir, verdicts_path)
    if progress is None:
        return None
    # status.json still reads "evaluating" here, but this is the end of the
    # run: a lane with no evidence did not run, so storing "running" would
    # leave every non-portal reader a lane that never finishes.
    return {k: "pending" if v == "running" else v for k, v in progress.items()}


def _framework_coverage_strategy(subtask: dict) -> str | None:
    """Look up the framework descriptor's coverage_strategy for a subtask.

    Returns the strategy string ("lcov", "cobertura", "skip") or None
    if the subtask has no ``framework`` field or the registry lookup
    fails (e.g. unknown framework name — v0.1 back-compat).

    Failures are swallowed and logged at DEBUG level so a registry
    misconfiguration never blocks the Evaluator.
    """
    framework_name = subtask.get("framework")
    if not framework_name:
        return None
    try:
        from framework_registry import load_registry

        registry = load_registry()
        desc = registry.get(framework_name)
        if desc is None:
            _eval_log.debug(
                "coverage_strategy: framework %r not in registry; treating as numeric",
                framework_name,
            )
            return None
        return desc.coverage_strategy
    except Exception as exc:  # noqa: BLE001 — never block the Evaluator
        # Surface at WARNING: a registry misconfiguration would otherwise
        # silently skip the coverage strategy for every test in the run.
        _eval_log.warning(
            "coverage_strategy lookup failed for framework %r: %s — "
            "treating coverage as numeric",
            framework_name,
            exc,
        )
        return None


# ─── Browser-lane AppRuntime status transitions (Task 8 / #24) ──────────


def _run_browser_subtask_with_runtime(
    spec_dir: Path,
    subtask: dict,
    runner_fn=None,
    *,
    target=None,
    repo_root: Path | None = None,
) -> tuple[bool, str | None]:
    """Execute a Browser-lane subtask wrapped in an AppRuntime lifecycle.

    Writes status.json phase transitions visible to the portal:

      ``executor_app_running`` — docker-compose is up + healthy; Playwright
                                  container is executing.
      ``app_not_healthy``      — health-poll timed out; the error message
                                  includes the last observed status code per
                                  URL.

    This function is intentionally side-effect-light — it owns ONLY the
    ``status.json`` writes.  The actual docker-compose / HTTP-poll / container
    execution lives in ``tools.runners.app_runtime`` and
    ``tools.runners.lane_dispatch``.

    Args:
        spec_dir: TFactory workspace spec directory.
        subtask: A subtask dict from test_plan.json (lane == "browser" or
            "integration").
        runner_fn: Injectable subprocess.run replacement for tests.
        target: A ``DockerComposeTarget`` instance.  When ``None`` this
            function is a no-op and returns ``(False, "no_target")``.
        repo_root: Absolute path to the AIFactory project root (required
            when ``target`` is not None).

    Returns:
        ``(success, error_phase)`` — where ``success=True`` means the
        Playwright container ran (its exit code is separate), and
        ``error_phase`` is set when AppRuntime itself failed (e.g.
        ``"app_not_healthy"``).
    """
    if target is None:
        # No DockerComposeTarget — Browser subtask with a static base_url;
        # skip AppRuntime lifecycle entirely.
        return False, "no_target"

    from tools.runners.app_runtime import AppRuntime, AppRuntimeError

    _write_status_patch(
        spec_dir,
        phase="executor_app_running",
        browser_subtask_id=subtask.get("id", ""),
    )

    runtime_kwargs: dict = {}
    if runner_fn is not None:
        runtime_kwargs["runner_fn"] = runner_fn

    try:
        with AppRuntime(target, repo_root, **runtime_kwargs) as runtime:
            try:
                runtime.wait_for_healthy()
            except AppRuntimeError as exc:
                _eval_log.error(
                    "app_not_healthy for subtask %s: %s",
                    subtask.get("id", ""),
                    exc,
                )
                _write_status_patch(
                    spec_dir,
                    phase="app_not_healthy",
                    app_runtime_error=str(exc)[:500],
                    browser_subtask_id=subtask.get("id", ""),
                )
                return False, "app_not_healthy"
            # App is healthy — caller proceeds with the test run.
            return True, None
    except AppRuntimeError as exc:
        # start() itself failed (compose up returned non-zero).
        _eval_log.error(
            "app_runtime start failed for subtask %s: %s",
            subtask.get("id", ""),
            exc,
        )
        _write_status_patch(
            spec_dir,
            phase="app_not_healthy",
            app_runtime_error=str(exc)[:500],
            browser_subtask_id=subtask.get("id", ""),
        )
        return False, "app_not_healthy"


def _coverage_delta_for_subtask(
    spec_dir: Path,
    subtask: dict,
):
    """Try to compute coverage delta for one test.

    Returns ``None`` in two distinct cases:

    1. **Skip-coverage lane** (Decision 11): the subtask's framework has
       ``coverage_strategy == "skip"`` (e.g. Playwright Browser lane).
       The Evaluator prompt renders this as "N/A (browser lane)" and does
       NOT penalise the test for zero coverage.

    2. **Coverage XML absent**: baseline or per-test coverage.xml are
       missing — the LLM will see "not computed" (pre-existing behaviour).

    Looks for ``spec_dir/findings/baseline_coverage.xml`` and
    ``spec_dir/findings/runs/<test_id>/coverage.xml`` for case (2).
    """
    # Case 1: framework explicitly opted out of coverage measurement.
    strategy = _framework_coverage_strategy(subtask)
    if strategy == "skip":
        _eval_log.debug(
            "coverage_delta: framework %r uses skip strategy — returning None",
            subtask.get("framework"),
        )
        return None

    # Case 2: try to parse XML coverage artefacts.
    from agents.coverage_delta import compute_delta_from_paths

    baseline = spec_dir / "findings" / "baseline_coverage.xml"
    after = spec_dir / "findings" / "runs" / subtask["id"] / "coverage.xml"
    if not baseline.exists() or not after.exists():
        return None
    try:
        # Parse by the framework's coverage format (jacoco for Java, Cobertura
        # otherwise) so non-Python lanes don't feed JaCoCo XML to the Cobertura
        # parser.
        return compute_delta_from_paths(baseline, after, fmt=strategy)
    except Exception as exc:  # noqa: BLE001 — defensive
        _eval_log.warning(
            "coverage_delta failed for %s: %s",
            subtask["id"],
            exc,
        )
        return None


def _nix_batched_stability(
    spec_dir: Path,
    project_dir: Path,
    test_file: Path,
    lane: str = "unit",
    framework: str | None = None,
) -> StabilityResult | None:
    """#776: the 3x stability samples as ONE Nix Job instead of three.

    Each ``check_stability`` sample is a full Nix Job whose cost (re-lock the
    flake, pip-install the SUT, ``nix develop`` entry) dwarfs the pytest run and
    is IDENTICAL across samples — so a single spec pays it ``rerun_count`` times
    per subtask, serially, and blows the verify deadline. Here one Job runs pytest
    ``rerun_count`` times in the same shell; we recover the per-run exit codes and
    classify them with the SAME rule ``check_stability`` uses, for a byte-identical
    verdict. Unit lane only (hermetic, ``network="none"`` → no creds/serve), which
    is exactly where ``_build_signal_bundle`` calls this.

    Returns the StabilityResult, or None when the Nix lane is unavailable at run
    time so the caller falls back to the per-sample ``check_stability`` path.
    """
    if (framework or "").strip().lower() == "jest":
        # Jest was never on the batched path: this helper called the pytest lane
        # unconditionally, which cannot run a .test.ts, returned None, and every
        # jest subtask fell through to the per-sample route -- three `nix develop`
        # entries at ~44s each (TFactory#1187).
        jres = run_jest_lane_via_nix(
            test_file, project_dir, spec_dir, reruns=RERUN_COUNT, framework="jest"
        )
        if jres is None:
            return None
        jruns = [
            StabilityRun(
                returncode=code,
                stdout_tail=_clip(tail, _RUN_TAIL_CHARS),
                stderr_tail="",
            )
            for code, tail in parse_pytest_exits(jres.stdout)
        ]
        if not jruns:
            return None
        return replace(
            classify_stability_runs(jruns, seed=DEFAULT_SEED, rerun_count=len(jruns)),
            compiler_output=jres.type_errors,
        )
    res = run_pytest_lane_via_nix(
        spec_dir,
        project_dir,
        test_file,
        extra_env={"PYTHONHASHSEED": str(DEFAULT_SEED)},
        reruns=RERUN_COUNT,
        lane=lane,
    )
    if res is None:
        return None
    # #1407: keep junit/coverage where _measured_coverage reads them (both pack modes).
    _with_durable_artifacts(spec_dir, test_file, res)
    runs = [
        StabilityRun(
            returncode=code, stdout_tail=_clip(tail, _RUN_TAIL_CHARS), stderr_tail=""
        )
        for code, tail in parse_pytest_exits(res.stdout)
    ]
    if not runs:
        return None
    return classify_stability_runs(runs, seed=DEFAULT_SEED, rerun_count=len(runs))


def _mutation_from_codes(
    candidates: list[tuple[str, MutationApplied]], codes: list[int]
) -> MutationResult | None:
    """Build a MutationResult from batched per-mutant exit codes (#776 Stage 1b).

    Applies the same rule as ``run_mutate_probe``: the first KILLED wins;
    otherwise the first candidate that ran wins, or NOT_RUN if none ran.
    """
    first: MutationResult | None = None
    for (mutated, mutation), code in zip(candidates, codes, strict=False):
        if code in _SHELL_NOT_RUN_CODES:
            verdict = MutationVerdict.NOT_RUN
        elif code == 0:
            verdict = MutationVerdict.SURVIVED
        else:
            verdict = MutationVerdict.KILLED
        result = MutationResult(
            verdict=verdict, mutation=mutation, mutated_source=mutated
        )
        if verdict == MutationVerdict.KILLED:
            return result
        if first is None or (
            first.verdict == MutationVerdict.NOT_RUN
            and verdict != MutationVerdict.NOT_RUN
        ):
            first = result
    return first


def _nix_batched_signals(
    spec_dir: Path, project_dir: Path, subtask: dict[str, Any]
) -> tuple[StabilityResult | None, MutationResult | None]:
    """#776 Stage 1b: the 3x stability samples AND every mutation candidate for one
    subtask in ONE Nix Job instead of ``1 + M`` Jobs.

    The ~minutes of per-Job cost (mostly k8s pod lifecycle + the ``nix develop``
    env build) is IDENTICAL across the stability samples and the mutants and
    dwarfs the pytest runs (seconds each), so a single subtask paid it ``1 + M``
    times serially and blew the verify deadline. Here one Job runs the original
    test ``rerun_count`` times (stability) plus each mutation-candidate test once
    (mutation); we recover the per-run exit codes and classify them with the SAME
    rules the per-primitive path uses, for byte-identical verdicts.

    Returns ``(StabilityResult | None, MutationResult | None)``:
      - ``(None, None)`` when the Nix lane is unavailable at run time — the caller
        falls back to the per-primitive path.
      - ``mutation is None`` (with a real stability) only when candidates existed
        but the batch didn't return one code per candidate (a truncated Job) — the
        caller then computes mutation via the per-candidate path, so an incomplete
        batch never yields a wrong mutation verdict.
    """
    test_file = spec_dir / subtask["files_to_create"][0]
    if not test_file.exists():
        return None, None

    language = subtask.get("language")
    candidates: list[tuple[str, MutationApplied]] = []
    if is_mutation_supported(language):
        try:
            candidates = mutate_source_candidates(test_file.read_text())
        except OSError:
            candidates = []

    mutant_files: list[Path] = []
    if candidates:
        ext = mutant_extension(language)
        mutant_dir = spec_dir / "findings" / "mutants"
        mutant_dir.mkdir(parents=True, exist_ok=True)
        for k, (mutated, _mutation) in enumerate(candidates, start=1):
            p = mutant_dir / f"{subtask['id']}__c{k}{ext}"
            try:
                p.write_text(mutated)
                mutant_files.append(p)
            except OSError as exc:
                # A mutant that fails to write is a mutant that never gets
                # tested, silently shrinking the mutation-score denominator.
                _eval_log.warning(
                    "[evaluator] failed to write mutant %d/%d for %s: %s",
                    k,
                    len(candidates),
                    subtask.get("id"),
                    exc,
                )

    res = run_pytest_lane_via_nix(
        spec_dir,
        project_dir,
        test_file,
        extra_env={"PYTHONHASHSEED": str(DEFAULT_SEED)},
        reruns=RERUN_COUNT,
        mutant_files=mutant_files or None,
        # TFactory#1152: a browser subtask runs Playwright in this same Job.
        lane=str(subtask.get("lane") or "unit"),
    )
    if res is None:
        return None, None
    # #1407: keep junit/coverage where _measured_coverage reads them (both pack modes).
    _with_durable_artifacts(spec_dir, test_file, res)

    runs = [
        StabilityRun(
            returncode=code, stdout_tail=_clip(tail, _RUN_TAIL_CHARS), stderr_tail=""
        )
        for code, tail in parse_pytest_exits(res.stdout)
    ]
    stability = (
        classify_stability_runs(runs, seed=DEFAULT_SEED, rerun_count=len(runs))
        if runs
        else None
    )

    mutation = None
    if candidates:
        codes = parse_mut_exits(res.stdout)
        if len(codes) >= len(candidates):
            mutation = _mutation_from_codes(candidates, codes)
        # else: truncated batch → leave None so the caller re-runs mutation
        # per-candidate (correctness over the Job-count saving in this rare case).
    elif is_mutation_supported(language):
        mutation = MutationResult(verdict=MutationVerdict.NO_MUTATION)

    return stability, mutation


def _stability_for_subtask(
    spec_dir: Path,
    project_dir: Path,
    subtask: dict,
    runner_fn,
):
    """Run the 3× stability check for one test.

    In Nix mode the three samples are batched into ONE Job (#776); every other
    backend runs them per-sample via ``check_stability`` and ``runner_fn``.
    """
    from agents.stability_runner import check_stability

    test_file = spec_dir / subtask["files_to_create"][0]
    if not test_file.exists():
        return None
    framework = str(subtask.get("framework") or "").strip().lower()
    language = str(subtask.get("language") or "").strip().lower()
    # The batched Nix path runs pytest, or Jest for framework=jest, and nothing
    # else. A Go or Kotlin subtask must use its own runner_fn (gotest / gradle
    # lane); batching it would grade a non-Python test file with pytest
    # (Factory#1712 review).
    # A junit subtask with no language is Java too (#1929, _is_java_api).
    batchable = framework == "jest" or (
        language in ("", "python") and framework != "junit"
    )
    try:
        if batchable and _nix_verify_mode(
            spec_dir, project_dir, str(subtask.get("lane") or "unit")
        ):
            batched = _nix_batched_stability(
                spec_dir,
                project_dir,
                test_file,
                str(subtask.get("lane") or "unit"),
                framework=framework or None,
            )
            if batched is not None:
                return batched
            # Nix lane unavailable at run time → fall through to per-sample runs.
        return check_stability(test_file, project_dir, runner_fn)
    except Exception as exc:  # noqa: BLE001
        if str(exc).startswith(NOT_RUN):
            # #1943: the batched Jest path found a vitest suite it could not run.
            return StabilityResult(
                verdict=StabilityVerdict.ERROR,
                runs=(),
                seed=DEFAULT_SEED,
                rerun_count=0,
                error_message=str(exc),
                compiler_output=getattr(exc, "compiler_output", ""),
            )
        _eval_log.warning(
            "stability check failed for %s: %s",
            subtask["id"],
            exc,
        )
        # #2057: not None, which reads as a lane that records no stability.
        return StabilityResult(
            verdict=StabilityVerdict.ERROR,
            runs=(),
            seed=DEFAULT_SEED,
            rerun_count=0,
            error_message=str(exc)[:500],
        )


def _flaky_store(spec_dir: Path) -> Path:
    return spec_dir.parent.parent / "test_history.json"


def _flaky_history_for_subtask(spec_dir: Path, subtask: dict, stability):
    """Record this run's pass/fail outcome into the project-level flaky
    history store and return the updated FlakyHistory (#37).

    The outcome is derived from the 3× stability verdict: ``STABLE`` is a
    clean pass; anything else (flaky / consistent-fail / error) is a fail.
    Returns ``None`` when stability couldn't run, so we don't pollute the
    history with a phantom outcome. The store lives one level above the
    spec dir (``<workspace>/<project>/test_history.json``) so it persists
    across separate spec runs of the same project.
    """
    if stability is None:
        return None
    from agents.flaky_history import record_outcome
    from agents.stability_runner import StabilityVerdict

    # #787: an ENVIRONMENTAL failure is not a test-reliability signal and must
    # not be recorded. When the runner itself raised (ERROR), or the test never
    # actually ran because the SUT was missing/not booted — a collection/import
    # error, or the api-lane app never came up — recording a `false` outcome
    # poisons the cross-run flip-rate: a deadline-reaped / no-SUT first attempt
    # records `false`, the next real run records `true`, the resulting
    # flip_rate=1.00 deterministically demotes every `accept` -> `flag`. Only a
    # STABLE pass or a GENUINE test failure (assertion / flake) is a real
    # outcome; skip the environmental ones so re-verifying a spec that first
    # reaped does not spuriously flag good tests.
    verdict = stability.verdict
    if verdict == StabilityVerdict.ERROR:
        return None
    if verdict == StabilityVerdict.CONSISTENT_FAIL and getattr(
        stability, "failure_kind", None
    ) in ("import", "app_not_healthy", "environment", "test_setup"):
        return None

    try:
        store = _flaky_store(spec_dir)
        passed = verdict == StabilityVerdict.STABLE
        return record_outcome(store, subtask["id"], passed)
    except Exception as exc:  # noqa: BLE001
        _eval_log.warning(
            "flaky-history record failed for %s: %s",
            subtask["id"],
            exc,
        )
        return None


def _mutation_for_subtask(
    spec_dir: Path,
    project_dir: Path,
    subtask: dict,
    runner_fn,
):
    """Run the mutate-and-check probe for one test, dispatched by language.

    Routes to the Python (mutmut-style AST) or TypeScript (Stryker) backend
    via ``mutation_dispatch`` (#41). Writes the mutant to
    ``spec_dir/findings/mutants/<test_id>.<ext>`` so the original test file
    stays clean. Returns ``None`` for languages with no wired backend.
    """
    from agents.mutation_dispatch import (
        is_mutation_supported,
        mutant_extension,
        run_language_mutation,
    )

    language = subtask.get("language")
    if not is_mutation_supported(language):
        return None
    test_file = spec_dir / subtask["files_to_create"][0]
    if not test_file.exists():
        return None
    ext = mutant_extension(language)
    mutant_path = spec_dir / "findings" / "mutants" / f"{subtask['id']}.{ext}"
    try:
        return run_language_mutation(
            language, test_file, project_dir, runner_fn, mutant_path=mutant_path
        )
    except Exception as exc:  # noqa: BLE001
        _eval_log.warning(
            "mutate probe failed for %s: %s",
            subtask["id"],
            exc,
        )
        return None


def _lint_promotion_for_subtask(spec_dir: Path, subtask: dict):
    """Run flake_risk_lint + promote findings for one test."""
    from agents.flake_risk_lint import flake_risk_lint
    from agents.lint_promotion import promote_flake_findings

    test_file = spec_dir / subtask["files_to_create"][0]
    if not test_file.exists():
        return None
    try:
        source = test_file.read_text()
    except OSError:
        return None
    result = flake_risk_lint(source)
    return promote_flake_findings(result, source)


def _ci_parity_for_subtask(spec_dir: Path, subtask: dict):
    """Compute the CI-parity signal (env-parity + real-imports) for one
    Python test (#302).

    ``env_parity=True`` because the unit/api Docker lanes grade through
    ``DockerRunner.run_pytest`` with ``ci_parity_env()`` applied. The
    real-imports facet is a static scan of the generated source against the
    subtask's ``target``.
    """
    from agents.ci_parity import compute_ci_parity

    test_file = spec_dir / subtask["files_to_create"][0]
    if not test_file.exists():
        return None
    try:
        source = test_file.read_text()
    except OSError:
        return None
    return compute_ci_parity(
        source,
        subtask.get("target"),
        env_parity=True,
    )


def _assemble_signals(
    spec_dir: Path,
    subtask: dict[str, Any],
    stability: StabilityResult | None,
    mutation: MutationResult | None,
) -> EvaluatorSignals:
    """Build the EvaluatorSignals bundle from precomputed stability + mutation,
    filling in the cheap host-side signals (coverage/lint/flaky-history/ci-parity).
    """
    # The lane runs (stability/mutation) already happened, so the lane's own
    # coverage report exists by now — the judge sees what was measured (#1258).
    covered, na_reason = None, None
    if _framework_coverage_strategy(subtask) == "skip":
        na_reason = "browser lane"
    else:
        stem = Path(subtask["files_to_create"][0]).stem or None
        covered, _ = _measured_coverage(spec_dir, subtask["id"], stem)
    return EvaluatorSignals(
        test_id=subtask["id"],
        test_file=spec_dir / subtask["files_to_create"][0],
        target=subtask.get("target") or "?",
        rationale=subtask.get("rationale") or "?",
        coverage_delta=_coverage_delta_for_subtask(spec_dir, subtask),
        coverage_covered_lines=covered,
        coverage_na_reason=na_reason,
        stability=stability,
        mutation=mutation,
        mutation_step=True,
        lint_promotion=_lint_promotion_for_subtask(spec_dir, subtask),
        flaky_history=_flaky_history_for_subtask(spec_dir, subtask, stability),
        ci_parity=_ci_parity_for_subtask(spec_dir, subtask),
    )


def _persist_run_artifact(
    spec_dir: Path, test_file: Path, src: Path | None
) -> Path | None:
    """Copy a run artifact out of the runner's scratch dir before it is deleted.

    Returns the durable path, or None when the runner produced no such file.

    The scratch dir is removed in the runner's ``finally``, which executes
    before the constructed result reaches its caller — so a path into it is
    already dead on arrival (#1024). Keyed by test-file stem because that is
    what ``_run`` knows; ``_capturing_coverage`` re-files it under the
    subtask id that ``_coverage_delta_for_subtask`` looks up.
    """
    if src is None or not Path(src).is_file():
        return None
    src = Path(src)
    dest_dir = spec_dir / "findings" / "_run_artifacts" / Path(test_file).stem
    try:
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / src.name
        shutil.copyfile(src, dest)
    except OSError as exc:
        _eval_log.warning("[evaluator] could not persist %s: %s", src.name, exc)
        return None
    return dest


def _with_durable_artifacts(spec_dir: Path, test_file: Path, res: Any) -> Any:
    """Re-point a run result's artifact paths outside the doomed scratch dir.

    Both runner branches build ``junit_xml_path`` / ``coverage_xml_path`` inside
    the scratch directory that the caller's ``finally`` deletes, so the paths
    are dead before any consumer reads them (#1024). Copy the files somewhere
    durable and swap the paths for the copies.
    """
    junit = _persist_run_artifact(
        spec_dir, test_file, getattr(res, "junit_xml_path", None)
    )
    cov = _persist_run_artifact(
        spec_dir, test_file, getattr(res, "coverage_xml_path", None)
    )
    with contextlib.suppress(AttributeError, TypeError):
        res.junit_xml_path = junit
        res.coverage_xml_path = cov
    return res


def _capturing_coverage(spec_dir: Path, subtask: dict[str, Any], runner_fn: Any) -> Any:
    """Wrap ``runner_fn`` so each run's coverage.xml is kept for this subtask.

    The lanes already ask pytest for ``--cov-report=xml:coverage.xml`` and the
    result carries ``coverage_xml_path``, but it pointed into the runner's
    scratch dir and nothing copied it out. `_coverage_delta_for_subtask` looks
    for ``findings/runs/<test_id>/coverage.xml``, found nothing, and returned
    "not computed" — so the only coverage number reaching the verdict was the
    one the judge invented, uniformly ``0`` (#1024).

    Copies rather than moves: the scratch dir belongs to the runner, and a
    stability check runs the same test several times. The last run wins, which
    is the right one — same test, same code, so the snapshots agree, and a
    mutation run (which deliberately breaks the SUT) is not what we want to
    record. Never raises: coverage is a signal, not a gate.
    """
    dest_dir = spec_dir / "findings" / "runs" / str(subtask.get("id") or "unknown")

    def _run(*args: Any, **kwargs: Any) -> Any:
        res = runner_fn(*args, **kwargs)
        src = getattr(res, "coverage_xml_path", None)
        if src is not None:
            with contextlib.suppress(OSError):
                dest_dir.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dest_dir / "coverage.xml")
        return res

    return _run


def _build_signal_bundle(
    spec_dir: Path,
    project_dir: Path,
    subtask: dict,
    runner_fn,
) -> EvaluatorSignals:
    """Run every available signal primitive against ``subtask`` and
    return a bundle the prompt helper can format.

    In Nix mode the 3x stability + every mutation candidate are batched into ONE
    Job (#776 Stage 1b); every other backend computes them per-primitive. A Nix
    lane that's unavailable at run time, or a truncated mutation batch, falls back
    to the per-primitive path so the verdict is never degraded by the batching.
    """
    # #1024: every pytest lane writes a coverage.xml and nothing kept it, so
    # `_coverage_delta_for_subtask` never found its `after` snapshot and coverage
    # reached the verdict as a judge-authored guess. Persist it at the runner
    # seam — the only place the path is still in scope, and the one both the
    # stability and mutation paths go through.
    runner_fn = _capturing_coverage(spec_dir, subtask, runner_fn)
    if _nix_verify_mode(spec_dir, project_dir):
        try:
            stability, mutation = _nix_batched_signals(spec_dir, project_dir, subtask)
        except ProvisionError:
            stability = None  # each primitive below reports it for its own lane
        if stability is not None:
            if mutation is None:
                mutation = _mutation_for_subtask(
                    spec_dir, project_dir, subtask, runner_fn
                )
            return _assemble_signals(spec_dir, subtask, stability, mutation)
        # Nix unavailable at run time → per-primitive path below.
    stability = _stability_for_subtask(spec_dir, project_dir, subtask, runner_fn)
    mutation = _mutation_for_subtask(spec_dir, project_dir, subtask, runner_fn)
    return _assemble_signals(spec_dir, subtask, stability, mutation)


# ─── Browser-lane signal computation (static base_url path) ─────────────
#
# Wires the browser lane into run_evaluator for the common static-URL case
# (an http target in .tfactory.yml — e.g. a deployed Pages site). The
# docker-compose AppRuntime path (_run_browser_subtask_with_runtime) remains
# for local-app targets; this path runs the generated Playwright test in the
# playwright runner image against the remote URL with --network=bridge and
# TFACTORY_TARGET_URL injected.

_PLAYWRIGHT_IMAGE = "tfactory-runner-playwright:latest"


def _completed_browser_subtasks(plan: dict) -> list[dict]:
    """Completed Playwright/browser subtasks Gen-Functional generated."""
    return _filter_completed_subtasks(plan, lambda st: st.get("lane") == "browser")


def _maybe_run_build(spec_dir: Path, project_dir: Path) -> None:
    """Run `.tfactory.yml` ``build:`` steps before the lanes (#233).

    Reads the snapshotted config (``context/tfactory_yml.json``); no-op when no
    build steps are declared. Best-effort: a build failure is logged + recorded
    in status.json (``build_failed``) but never raises — a downstream docker_run
    lane will then surface the missing image as a clear health failure (#234).
    """
    ctx = spec_dir / "context" / "tfactory_yml.json"
    if not ctx.exists():
        return
    try:
        cfg = json.loads(ctx.read_text())
    except (json.JSONDecodeError, OSError):
        return
    raw_steps = cfg.get("build") or []
    if not raw_steps:
        return
    try:
        from types import SimpleNamespace

        from tools.runners.build_runner import run_build_steps

        steps = [SimpleNamespace(**s) for s in raw_steps]
        result = run_build_steps(steps, repo_root=Path(project_dir))
        if not result.ok:
            _eval_log.error("build steps failed: %s", result.error)
            _write_status_patch(
                spec_dir, build_failed=True, build_error=result.error[:200]
            )
    except Exception as exc:  # noqa: BLE001 — build wiring must never crash the run
        _eval_log.warning("build step execution skipped: %s", exc)


# The files this run created in the checkout; the formatter may only touch these
# (#2072). ``_RUN_FOUND`` holds what was there first: a later rewrite is not ours.
_RUN_CREATED: ContextVar[set[Path]] = ContextVar("tfactory_run_created")
_RUN_FOUND: ContextVar[set[Path]] = ContextVar("tfactory_run_found")
# The spec-dir file each was copied from. Every later write (rename, format, repair)
# goes to both, so a copy that differs was changed by someone else (#2076).
_RUN_SOURCE: ContextVar[dict[Path, Path]] = ContextVar("tfactory_run_source")


def _record_if_new(path: Path, source: Path | None = None) -> None:
    """Call before writing or removing ``path``: the first sight of it decides."""
    created = _RUN_CREATED.get(None)
    if created is not None and source is not None:
        _RUN_SOURCE.get()[path] = source
    if created is None or path in created or path in _RUN_FOUND.get():
        return
    there = path.exists() or path.is_symlink()
    (_RUN_FOUND.get() if there else created).add(path)


def _track_created() -> None:
    """Start this run's record."""
    _RUN_CREATED.set(set())
    _RUN_FOUND.set(set())
    _RUN_SOURCE.set({})


def _remove_created() -> None:
    """Remove the files this run made in the checkout (#2076). No await: the
    in-pod Triager is already scheduled and must start after this."""
    sources = _RUN_SOURCE.get()
    for path in _RUN_CREATED.get():
        try:
            # A link, on the path or above it, is not what was written there.
            source = sources.get(path)
            if (
                source
                and path.resolve() == path
                and path.is_file()
                and path.read_bytes() == source.read_bytes()
            ):
                path.unlink()
        except (OSError, RuntimeError) as exc:
            _eval_log.warning("staged file not removed: %s: %s", path, exc)


def _stage_browser_test(
    spec_dir: Path,
    project_dir: Path,
    subtask: dict,
    staged_tests: set[Path] | None = None,
) -> None:
    """Copy the generated test from the workspace into the project checkout so
    the playwright runner (which mounts project_dir at /repo) can see it."""
    import shutil as _sh

    rel = subtask["files_to_create"][0]
    src = spec_dir / rel
    dst = Path(project_dir) / rel
    if src.exists():
        dst.parent.mkdir(parents=True, exist_ok=True)
        _record_if_new(Path(project_dir).resolve() / rel, src)
        _sh.copy2(src, dst)
        if staged_tests is not None:
            staged_tests.add(Path(project_dir).resolve() / rel)


def _stage_visual_baselines(
    spec_dir: Path | None, subtask: dict | None, dest: Path
) -> int:
    """Stage a target's accepted visual baselines into a browser run scratch (#109).

    Copies ``<spec_dir>/findings/visual_baselines/<target>/`` into ``dest`` so a
    generated ``toHaveScreenshot`` assertion compares against the portal-accepted
    baseline (with ``snapshotPathTemplate`` pointing there) instead of treating
    every capture as new. Returns the number of images staged (0 when none).
    Best-effort — never raises into the run.
    """
    if spec_dir is None:
        return 0
    try:
        from agents.evidence.visual_baseline import stage_baselines

        target_name = (subtask or {}).get("target_name") or "default"
        n = stage_baselines(spec_dir, target_name, dest)
        if n:
            _eval_log.info("staged %d visual baseline(s) for target %s", n, target_name)
        return n
    except Exception as exc:  # noqa: BLE001 — baseline staging must not break the run
        _eval_log.warning("visual baseline staging skipped: %s", exc)
        return 0


def _resolve_browser_runner_fn(
    target_url: str | None,
    image: str = _PLAYWRIGHT_IMAGE,
    *,
    spec_dir: Path | None = None,
    subtask: dict | None = None,
):
    """Return a runner_fn(test_file, project_dir, seed) -> DockerRunResult that
    runs ONE Playwright spec in the runner image against ``target_url``.

    Mirrors the proven invocation: world-writable scratch, copy /repo→/scratch,
    symlink node_modules to the image's global install, --network=bridge, and
    TFACTORY_TARGET_URL injected so the spec hits the deployed site. When the
    target uses ``auth: {type: ref}`` (#107), the login credential is resolved
    and injected as env so the spec's login fixture can authenticate.
    """
    import shutil as _sh
    import tempfile as _tmp

    from tools.runners.docker_runner import DockerRunner, DockerRunResult

    def _run(test_file: Path, project_dir_arg: Path, seed: int) -> DockerRunResult:
        committed_env.refuse_other_runner(spec_dir, "Docker")
        # relative path of the spec inside the project checkout
        try:
            rel = str(
                Path(test_file).resolve().relative_to(Path(project_dir_arg).resolve())
            )
        except ValueError:
            # test_file lives in the workspace, not the checkout — use its
            # path relative to the workspace tests/ layout instead.
            rel = "/".join(Path(test_file).parts[-3:])
        scratch = Path(_tmp.mkdtemp(prefix="tf-pw-"))
        try:
            scratch.chmod(0o777)
            # Stage accepted visual baselines into the run so a generated
            # toHaveScreenshot assertion diffs against them (#109).
            _stage_visual_baselines(spec_dir, subtask, scratch)
            runner = DockerRunner(image=image, network="host", read_only_rootfs=False)
            # DockerRunner mounts the checkout read-only at /work and a
            # writable scratch at /scratch (the workdir). Stage the project
            # into scratch so node_modules (symlinked to the image's global
            # install) resolves and Playwright can write artifacts.
            staged = (
                "cp -r /work/. /scratch/ 2>/dev/null; "
                "ln -sfn /usr/lib/node_modules /scratch/node_modules; "
                "cd /scratch && "
                f"npx playwright test {rel} --reporter=junit "
                "--output=/scratch/pw-artifacts; "
                "echo __PW_EXIT=$?"
            )
            extra_env = {}
            if target_url:
                extra_env["TFACTORY_TARGET_URL"] = target_url
                extra_env["APP_URL"] = target_url
            # Test-target login credentials (#107): inject the ref-auth
            # target's username/secret so the spec's login fixture can sign in.
            # network="host" here, so the egress-gated resolver runs.
            from tools.runners.sandbox_credentials import (
                resolve_test_target_credentials,
            )

            test_creds = resolve_test_target_credentials(
                _test_credential_specs(spec_dir, subtask) if spec_dir else [],
                project_dir_arg,
                spec_dir,
                "host",
            )
            extra_env.update(test_creds.env)
            try:
                res = runner.run(
                    repo_path=Path(project_dir_arg).resolve(),
                    scratch_path=scratch.resolve(),
                    command=["sh", "-c", staged],
                    extra_env=extra_env,
                    timeout_sec=300,
                )
            finally:
                test_creds.wipe()
            # The wrapper shell always exits 0; recover the real playwright exit
            # from the __PW_EXIT marker so stability sees the true pass/fail.
            code = _parse_marker_exit(res.stdout, "__PW_EXIT=", res.returncode)
            return DockerRunResult(
                returncode=code, stdout=res.stdout, stderr=res.stderr, argv=res.argv
            )
        finally:
            _sh.rmtree(scratch, ignore_errors=True)

    return _run


def _browser_evidence_stability(
    spec_dir: Path, subtask: dict, findings: Path | None = None
):
    """Stability for a browser subtask from the Nix-Job junit (findings/
    browser_evidence.json), or None when there's no evidence.

    This is the REAL browser-lane signal in k3d: the in-container DockerRunner
    path can't run, so the per-spec pass/fail the Nix Job already produced is what
    lets a passing UI test be ACCEPTED (and its acceptance criterion VERIFIED)
    rather than stuck flagged on an "error" stability.
    """
    import json as _json

    from agents.stability_runner import (
        StabilityResult,
        StabilityRun,
        StabilityVerdict,
    )

    findings = findings or Path(spec_dir) / "findings"
    not_run = findings / BROWSER_NOT_RUN
    if not_run.is_file():
        lost = StabilityRun(returncode=1, stdout_tail=not_run.read_text("utf-8"))
        return StabilityResult(
            verdict=StabilityVerdict.ERROR,
            runs=(lost,),
            seed=0,
            rerun_count=1,
            error_message=lost.stdout_tail[:500],
        )
    ev_path = findings / "browser_evidence.json"
    if not ev_path.is_file():
        return None
    try:
        results = _json.loads(ev_path.read_text())
    except Exception:  # noqa: BLE001
        return None
    files = subtask.get("files_to_create") or []
    # Match by path (#2057). The junit names a suite by the spec's path below
    # testDir, so `tests/e2e/x.spec.ts` is `e2e/x.spec.ts` there, or a shorter
    # tail of it (TFactory#1176). Two specs of one name never share a result.
    spec = files[0] if files else ""
    key = spec.removeprefix("tests/")
    if key not in results:
        same = [k for k in results if Path(k).name == Path(spec).name]
        if len(same) != 1 or not f"/{spec}".endswith(f"/{same[0]}"):
            return None
        key = same[0]
    passed = bool(results[key])
    verdict = StabilityVerdict.STABLE if passed else StabilityVerdict.CONSISTENT_FAIL
    # Represent the junit outcome as a real graded run (rc 0 pass / 1 fail) so
    # downstream sees a graded result, not "0 runs collected". The Nix Job IS the
    # run; we record its verdict rather than a 3x re-run.
    run = StabilityRun(
        returncode=0 if passed else 1,
        stdout_tail="browser lane graded from the Nix-Job junit (RFC-0005)",
    )
    messages = ""
    if not passed:
        report = findings / "screenshots" / "junit.xml"
        messages = browser_failure_messages(report, files[0])
    return StabilityResult(
        verdict=verdict,
        runs=(run,),
        seed=0,
        rerun_count=1,
        failure_messages=messages,
    )


def _refused_target(spec_dir: Path, subtask: dict[str, Any]) -> StabilityResult | None:
    """Not run: an app with a committed environment cannot be tested on this target."""
    try:
        committed_env.refuse_target(spec_dir, _resolve_target(spec_dir, subtask) or {})
    except ProvisionError as exc:
        return StabilityResult(
            verdict=StabilityVerdict.ERROR,
            runs=(),
            seed=DEFAULT_SEED,
            rerun_count=0,
            error_message=str(exc),
        )
    return None


def _build_browser_signal_bundle(
    spec_dir: Path,
    project_dir: Path,
    subtask: dict,
    runner_fn,
    findings: Path | None = None,
) -> EvaluatorSignals:
    """Signal bundle for a Browser-lane subtask: stability from the Nix-Job junit
    (the real signal in k3d) when available, else 3× Playwright via the runner;
    coverage skipped (Decision 11), mutation skipped (no TS mutation here)."""
    stability = _refused_target(spec_dir, subtask)
    if stability is None:
        stability = _browser_evidence_stability(spec_dir, subtask, findings)
    if stability is None:
        stability = _stability_for_subtask(spec_dir, project_dir, subtask, runner_fn)
    return EvaluatorSignals(
        test_id=subtask["id"],
        test_file=spec_dir / subtask["files_to_create"][0],
        target=subtask.get("target") or "?",
        rationale=subtask.get("rationale") or "?",
        coverage_delta=None,
        coverage_na_reason="browser lane",  # coverage_strategy == "skip"
        stability=stability,
        mutation=None,  # mutation not run for the browser lane
        lint_promotion=_lint_promotion_for_subtask(spec_dir, subtask),
        flaky_history=_flaky_history_for_subtask(spec_dir, subtask, stability),
    )


# ─── API-lane signal computation (httpx against a host-served app) ──────


def _completed_api_subtasks(plan: dict) -> list[dict]:
    """Completed api-lane subtasks (httpx tests) Gen-Functional generated."""
    return _filter_completed_subtasks(plan, lambda st: st.get("lane") == "api")


def _build_api_signal_bundle(
    spec_dir: Path, project_dir: Path, subtask: dict, runner_fn
) -> EvaluatorSignals:
    """Signal bundle for an api-lane subtask: 3× stability via pytest/httpx
    against the host-served app, coverage skipped (the SUT runs out-of-process),
    mutation skipped."""
    stability = _refused_target(spec_dir, subtask) or _stability_for_subtask(
        spec_dir, project_dir, subtask, runner_fn
    )
    return EvaluatorSignals(
        test_id=subtask["id"],
        test_file=spec_dir / subtask["files_to_create"][0],
        target=subtask.get("target") or "?",
        rationale=subtask.get("rationale") or "?",
        coverage_delta=None,
        # the api lane hits a running service out-of-process
        coverage_na_reason="api lane — no line coverage",
        stability=stability,
        mutation=None,
        lint_promotion=_lint_promotion_for_subtask(spec_dir, subtask),
        flaky_history=_flaky_history_for_subtask(spec_dir, subtask, stability),
        ci_parity=_ci_parity_for_subtask(spec_dir, subtask),
    )


# ─── Jest-lane signal computation (TypeScript unit tests) ───────────────

_JEST_IMAGE = "tfactory-runner-jest:latest"
_VITEST_IMAGE = "tfactory-runner-vitest:latest"


def _completed_jest_subtasks(plan: dict) -> list[dict]:
    """Completed unit-lane TypeScript (Jest) subtasks Gen-Functional generated.

    These sit in the unit lane like pytest, but are TypeScript — so they need
    the Jest runner, not pytest.
    """
    return _filter_completed_subtasks(
        plan,
        lambda st: (
            st.get("lane") in ("unit", "functional")
            and st.get("language") == "typescript"
        ),
    )


def _place_jest_suite(
    test_file: Path, project_dir: Path, spec_dir: Path | None, framework: str | None
) -> tuple[Path, str | None]:
    """Where the suite goes in the scratch copy, and its vitest dir if it has one."""
    try:
        rel = Path(test_file).resolve().relative_to(Path(project_dir).resolve())
    except ValueError:
        # Outside the project: no faithful placement exists. The bare
        # name at least runs; a guessed prefix would resolve to the wrong
        # module and produce a confident wrong verdict.
        rel = Path(Path(test_file).name)
    # #1943: a generated vitest suite sits under spec_dir; keep its
    # authored path, as the Nix path does, so its package is found.
    # A Jest suite stays where it was staged before.
    authored = rel
    resolved = Path(test_file).resolve()
    if spec_dir is not None and resolved.is_relative_to(spec_dir.resolve()):
        authored = resolved.relative_to(spec_dir.resolve())
    vt_dir = _vitest_dir(
        framework,
        Path(project_dir),
        authored.as_posix(),
        test_file,
        jest_first=True,
    )
    return (rel if vt_dir is None else authored), vt_dir


def _vitest_docker_command(vt_dir: str, rel: Path) -> str:
    sub_path = shlex.quote(rel.relative_to(vt_dir).as_posix())
    # A real node_modules dir: vite writes its cache inside it.
    return (
        "mkdir -p /scratch/node_modules && "
        "ln -sfn /usr/local/lib/node_modules/* /scratch/node_modules/ && "
        f"cd {shlex.quote(f'/scratch/{vt_dir}')} && "
        f"vitest run --no-color --reporter=default {sub_path} 2>&1; "
        # The container user owns what vite wrote; let the host
        # delete the scratch dir.
        "code=$?; chmod -R a+rwX /scratch/node_modules; "
        "echo __JEST_EXIT=$code"
    )


def _resolve_jest_runner_fn(
    image: str = _JEST_IMAGE,
    spec_dir: Path | None = None,
    framework: str | None = None,
):
    """Return a runner_fn(test_file, project_dir, seed) -> DockerRunResult that
    runs ONE Jest or Vitest TypeScript spec in the runner image.

    The SUT (.ts modules + jest.config + tsconfig) and the test are flattened
    into a writable scratch dir so the test's relative ``./module`` import
    resolves; node_modules is symlinked to the image's global install and
    NODE_PATH spans jest's nested deps (ts-jest requires jest-util).
    """
    import shutil as _sh
    import tempfile as _tmp

    from tools.runners.docker_runner import (
        DockerRunner,
        DockerRunnerError,
        DockerRunResult,
    )

    def _run(test_file: Path, project_dir_arg: Path, seed: int) -> DockerRunResult:
        # TFactory#1165: prefer the in-cluster Nix Job. TFactory pods have no
        # container runtime, so the DockerRunner body below cannot run there at
        # all; it stays for hosts that do have docker. None means "sandbox not
        # configured", which is the only case that should reach the fallback.
        if spec_dir is not None:
            nix_res = run_jest_lane_via_nix(
                test_file, project_dir_arg, spec_dir, framework=framework
            )
            if nix_res is not None:
                return nix_res
        committed_env.refuse_other_runner(spec_dir, "Docker")
        scratch = Path(_tmp.mkdtemp(prefix="tf-jest-"))
        try:
            # Copy the SUT (.ts modules + jest/ts config) into scratch root, then
            # place the test at its ORIGINAL relative path (e.g. tests/x.test.ts)
            # so its relative import (`../slugify` from a tests/ subdir, or
            # `./slugify` from the root) resolves the same way it was authored.
            for item in Path(project_dir_arg).iterdir():
                if item.name in (".git", "node_modules"):
                    continue
                dst = scratch / item.name
                if item.is_dir():
                    _sh.copytree(item, dst, dirs_exist_ok=True)
                else:
                    _sh.copy2(item, dst)
            # Keep the test at its OWN path relative to the project. The SUT is
            # copied above preserving structure, so a test staged anywhere else
            # cannot resolve its relative imports.
            #
            # This used to keep the path only when "tests" appeared in it and
            # flatten to the bare filename otherwise -- so
            # games/tictactoe/game.test.js landed at the scratch ROOT while its
            # require("./game.js") target sat at games/tictactoe/game.js, three
            # directories away. Every JS project that does not use a tests/ dir
            # failed on the import before jest ran an assertion.
            #
            # Same defect as the e2e staging flattening: a test moved away from
            # the layout it was authored against breaks its own fixtures, and
            # reports as a test failure rather than a staging failure.
            rel, vt_dir = _place_jest_suite(
                test_file, project_dir_arg, spec_dir, framework
            )
            dst_test = scratch / rel
            dst_test.parent.mkdir(parents=True, exist_ok=True)
            _sh.copy2(test_file, dst_test)
            # The container runs as a non-root uid; make scratch world-writable.
            # Best-effort: a per-file chmod failure just means that file stays
            # less permissive, which surfaces as a real container failure
            # later rather than a silently wrong verdict.
            for p in scratch.rglob("*"):
                with contextlib.suppress(OSError):
                    p.chmod(0o777)
            scratch.chmod(0o777)

            node_path = (
                "/usr/local/lib/node_modules:"
                "/usr/local/lib/node_modules/jest/node_modules"
            )
            cmd = (
                "ln -sfn /usr/local/lib/node_modules /scratch/node_modules; "
                "cd /scratch && "
                f"npx jest --ci --forceExit {rel.as_posix()} 2>&1; "
                "echo __JEST_EXIT=$?"
            )
            run_image = image
            if vt_dir is not None:
                run_image = _VITEST_IMAGE
                cmd = _vitest_docker_command(vt_dir, rel)
            runner = DockerRunner(
                image=run_image, network="none", read_only_rootfs=False
            )
            try:
                res = runner.run(
                    repo_path=Path(project_dir_arg).resolve(),
                    scratch_path=scratch.resolve(),
                    command=["sh", "-c", cmd],
                    extra_env={"NODE_PATH": node_path},
                    timeout_sec=300,
                )
            except DockerRunnerError as exc:
                if vt_dir is None:
                    raise
                raise RuntimeError(f"{NOT_RUN}{exc}"[:500]) from exc
            code = _parse_marker_exit(res.stdout, "__JEST_EXIT=", res.returncode)
            if vt_dir is not None:
                # Also covers a missing image (docker exits 125, no output).
                _require_vitest_ran(f"{res.stdout}\n{res.stderr}", code)
            return DockerRunResult(
                returncode=code, stdout=res.stdout, stderr=res.stderr, argv=res.argv
            )
        finally:
            _sh.rmtree(scratch, ignore_errors=True)

    return _run


def _build_jest_signal_bundle(
    spec_dir: Path, project_dir: Path, subtask: dict, runner_fn
) -> EvaluatorSignals:
    """Signal bundle for a Jest (TypeScript unit) subtask: 3× stability via
    Jest; coverage + mutation skipped in the demo path."""
    type_errors: list[str] = []

    def _noting(test_file: Path, project: Path, seed: int) -> DockerRunResult:
        res: DockerRunResult = runner_fn(test_file, project, seed)
        if res.type_errors:
            type_errors.append(res.type_errors)
        return res

    stability = _stability_for_subtask(spec_dir, project_dir, subtask, _noting)
    if stability and type_errors:
        stability = replace(stability, compiler_output=type_errors[-1])
    return EvaluatorSignals(
        test_id=subtask["id"],
        test_file=spec_dir / subtask["files_to_create"][0],
        target=subtask.get("target") or "?",
        rationale=subtask.get("rationale") or "?",
        coverage_delta=None,
        coverage_na_reason="coverage not wired for this lane",
        stability=stability,
        mutation=None,
        lint_promotion=_lint_promotion_for_subtask(spec_dir, subtask),
        flaky_history=_flaky_history_for_subtask(spec_dir, subtask, stability),
    )


# ─── Go-lane signal computation (Go unit tests via the per-task Nix shell) ──
#
# Go ``_test.go`` files live next to the code they test, so there's no
# single-file staging like pytest/Jest — the generated tests are copied into
# the worktree at their repo-relative paths and ``gotestsum ./...`` runs the
# whole module inside the per-task Nix dev shell (RFC-0005 Tier A k8s Job).


def _completed_go_subtasks(plan: dict) -> list[dict]:
    """Completed unit-lane Go subtasks Gen-Functional generated.

    Like pytest/Jest these sit in the unit lane, but they're Go — so they run
    via the per-task Nix dev shell (gotestsum over the whole module), not the
    pytest runner. The pytest filter excludes them (language != python) and the
    Jest filter excludes them (language != typescript), so without this lane a
    Go subtask would be silently dropped.
    """
    return _filter_completed_subtasks(
        plan,
        lambda st: (
            st.get("lane") in ("unit", "functional") and st.get("language") == "go"
        ),
    )


_GO_TOP_LEVEL_RE = re.compile(
    r"^(?:func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)|(?:type|var|const)\s+([A-Za-z_]\w*))",
    re.MULTILINE,
)


def _go_top_level_names(text: str, *, funcs_only: bool = False) -> set[str]:
    """Top-level Go identifiers declared in ``text`` (regex, not a parser).

    shortcut: grouped ``var (...)``/``const (...)`` members are not seen, and
    methods are skipped; upgrade to ``go/parser`` if collisions slip through.
    """
    names: set[str] = set()
    for m in _GO_TOP_LEVEL_RE.finditer(text):
        if (
            m.group(1)
            and m.group(1) != "init"
            and not re.match(r"func\s+\(", m.group(0))
        ):
            names.add(m.group(1))
        elif m.group(2) and not funcs_only:
            names.add(m.group(2))
    return names


def _still_staged(
    spec_dir: Path,
    project_dir: Path,
    subtask: dict[str, Any],
    placed: Mapping[str, str],
) -> bool:
    """Whether every file of the subtask is where it was staged, unchanged."""
    for rel in subtask.get("files_to_create") or []:
        staged = placed.get(Path(rel).as_posix())
        if not staged:
            return False
        copy, source = Path(project_dir) / staged, spec_dir / rel
        if not (copy.is_file() and source.is_file()):
            return False
        if copy.read_bytes() != source.read_bytes():
            return False
    return True


def _stage_go_test(
    spec_dir: Path,
    project_dir: Path,
    subtask: dict,
    staged_tests: set[Path] | None = None,
) -> dict[str, str]:
    """Copy a Go subtask's generated ``_test.go`` files from the workspace into
    the worktree at their repo-relative paths, so ``go test ./...`` (which runs
    over the co-mounted worktree) sees them next to the code they exercise.

    TFactory#1577: never overwrite or edit an existing file, write only
    ``*_test.go`` under the project, and when a generated top-level name is
    already declared in the package, rename it (``TFGen`` prefix) in a
    ``*_tfgen_test.go`` copy so the package still compiles.

    Returns ``{source path: path it is staged at}``, both repo-relative.
    """
    import shutil as _sh

    is_go = subtask.get("language") == "go"
    root = Path(project_dir).resolve()
    placed: dict[str, str] = {}
    for rel in subtask.get("files_to_create") or []:
        src = spec_dir / rel
        # Java/Kotlin share this helper: the Go-only rules apply to Go subtasks.
        if (is_go and not rel.endswith("_test.go")) or not src.exists():
            continue
        dst = (root / rel).resolve()
        if not dst.is_relative_to(root):
            continue
        # LF only, so what is staged, tested and committed is one text (#2072).
        if not src.is_symlink() and b"\r\n" in (data := src.read_bytes()):
            src.write_bytes(data.replace(b"\r\n", b"\n"))
        dst.parent.mkdir(parents=True, exist_ok=True)
        key = Path(rel).as_posix()
        if not is_go:
            placed[key] = key
            _record_if_new(dst, src)
            _sh.copy2(src, dst)
            if staged_tests is not None:
                staged_tests.add(root / rel)
            continue
        gen = src.read_text(errors="replace")
        if dst.exists() and dst.read_text(errors="replace") == gen:
            placed[key] = key  # staged by an earlier call
            continue
        existing: set[str] = set()
        for f in dst.parent.glob("*.go"):
            existing |= _go_top_level_names(f.read_text(errors="replace"))
        clash = _go_top_level_names(gen) & existing
        if clash:
            # Rewrite the workspace copy too, so what is evaluated is what the
            # triager later promotes (it reads the workspace file).
            gen = _rename_go_names(gen, clash, existing | _go_top_level_names(gen))
            src.write_text(gen)
        target = dst
        stem = dst.name[: -len("_test.go")]
        n = 0
        while target.exists() and target.read_text(errors="replace") != gen:
            n += 1  # never overwrite a differing file: pick an unused name
            target = dst.with_name(f"{stem}_tfgen{n}_test.go")
        if not target.is_symlink() and target.resolve().is_relative_to(root):
            _record_if_new(target, src)
            target.write_text(gen)
            if staged_tests is not None:
                staged_tests.add((root / rel).with_name(target.name))
            placed[key] = Path(rel).with_name(target.name).as_posix()
    return placed


_GO_LITERAL_OR_NAME = r"\"(?:\\.|[^\"\\\n])*\"|`[^`]*`|'(?:\\.|[^'\\\n])+'|//[^\n]*"


def _rename_go_names(text: str, clash: set[str], taken: set[str]) -> str:
    """Rename declared names (and their references) to unique ``TFGen`` names,
    leaving string/rune literals, comments and ``x.name`` selectors alone."""
    mapping: dict[str, str] = {}
    for name in sorted(clash):
        new = re.sub(r"^(Test|Benchmark|Example|Fuzz)", r"\1TFGen", name, count=1)
        if new == name:
            new = "tfgen_" + name
        while new in taken:
            new += "_"
        taken.add(new)
        mapping[name] = new
    names = "|".join(re.escape(n) for n in mapping)
    pat = re.compile(rf"({_GO_LITERAL_OR_NAME})|(?<![\w.])({names})\b")
    return pat.sub(lambda m: m.group(1) or mapping[m.group(2)], text)


def _resolve_go_runner_fn(
    spec_dir: Path, project_dir: Path, generated: set[Path] | None = None
):
    """Return a runner_fn(test_file, project_dir, seed) -> DockerRunResult that
    runs the Go module's tests in the per-task Nix dev shell (gotestsum ./...).

    ``test_file`` is used only as the module-resolution hint (Go runs the whole
    module each call, since its ``_test.go`` files live next to the code). When
    the Nix-lane sandbox isn't configured (``TFACTORY_NIX_RUNNER_IMAGE`` unset)
    the lane returns a failing result so the gap surfaces honestly in the
    stability signal rather than silently passing.
    """
    from agents.nix_env import run_gotest_lane_via_nix
    from tools.runners.docker_runner import DockerRunResult

    def _run(test_file: Path, project_dir_arg: Path, seed: int) -> DockerRunResult:
        # Prefer the repo-relative path as the hint so the module resolver finds
        # the right go.mod in a multi-module repo; fall back to the raw path.
        try:
            hint = Path(test_file).relative_to(spec_dir)
        except ValueError:
            hint = Path(test_file)
        res = run_gotest_lane_via_nix(
            spec_dir, Path(project_dir_arg), hint=hint, generated=generated or ()
        )
        if res is not None:
            return res
        return DockerRunResult(
            returncode=1,
            stdout="",
            stderr="go nix lane unavailable: TFACTORY_NIX_RUNNER_IMAGE unset",
            argv=["nix", "develop", "--", "go", "test", "./..."],
        )

    return _run


def _completed_kotlin_subtasks(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Completed unit-lane Kotlin subtasks (Factory#1712).

    The pytest filter admits only Python and the Go/Jest filters their own
    languages, so without this lane a Kotlin subtask matched nothing: it was
    silently dropped, and a Kotlin-only plan fell through to evaluated_empty.
    """
    return _filter_completed_subtasks(
        plan,
        lambda st: (
            st.get("lane") in ("unit", "functional") and st.get("language") == "kotlin"
        ),
    )


def _resolve_kotlin_runner_fn(
    spec_dir: Path, _project_dir: Path
) -> Callable[[Path, Path, int], DockerRunResult]:
    """runner_fn(test_file, project_dir, seed) -> DockerRunResult running the
    Gradle build's tests in the per-task Nix dev shell (Factory#1712).

    The twin of :func:`_resolve_go_runner_fn`: ``test_file`` is only the
    build-root hint (``gradle test`` covers the whole build), and an
    unconfigured sandbox returns a failing result so the gap is visible in the
    stability signal instead of silently passing.
    """
    # Lazy on purpose: tests patch agents.nix_env.run_gradle_lane_via_nix on the
    # module, which a top-level `from` import would bind past.
    from agents.nix_env import run_gradle_lane_via_nix  # noqa: PLC0415
    from tools.runners.docker_runner import DockerRunResult  # noqa: PLC0415

    def _run(test_file: Path, project_dir_arg: Path, _seed: int) -> DockerRunResult:
        try:
            hint = Path(test_file).relative_to(spec_dir)
        except ValueError:
            hint = Path(test_file)
        res = run_gradle_lane_via_nix(spec_dir, Path(project_dir_arg), hint=hint)
        if res is not None:
            return res
        return DockerRunResult(
            returncode=1,
            stdout="",
            stderr="kotlin nix lane unavailable: TFACTORY_NIX_RUNNER_IMAGE unset",
            argv=["nix", "develop", "--", "gradle", "test"],
        )

    return _run


def _completed_shell_subtasks(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Completed unit-lane shell subtasks (#1581).

    Without this lane a shell subtask matched no filter and was dropped (the
    generated pytest wrappers were the only way to test a script, and they
    skipped when bats or shellcheck were absent).
    """
    return _filter_completed_subtasks(
        plan,
        lambda st: (
            st.get("lane") in ("unit", "functional") and st.get("language") == "shell"
        ),
    )


def _resolve_shell_runner_fn(
    spec_dir: Path, _project_dir: Path
) -> Callable[[Path, Path, int], DockerRunResult]:
    """runner_fn(test_file, project_dir, seed) -> DockerRunResult running the
    bats suite and shellcheck in the per-task Nix dev shell (#1581).

    The lane always works at the project root (``test_file`` is unused); an
    unconfigured sandbox returns a failing result so the gap is visible in the
    stability signal instead of silently passing.
    """
    # Lazy on purpose: tests patch agents.nix_shell_lane.run_bats_lane_via_nix
    # on the module, which a top-level `from` import would bind past.
    from agents import nix_shell_lane  # noqa: PLC0415
    from tools.runners.docker_runner import DockerRunResult  # noqa: PLC0415

    lane_runs: list[tuple[dict[str, int], bool, dict[str, str]]] = []

    def _run(_test_file: Path, project_dir_arg: Path, _seed: int) -> DockerRunResult:
        res = nix_shell_lane.run_bats_lane_via_nix(spec_dir, Path(project_dir_arg))
        if res is not None:
            lane_runs.append(
                (
                    nix_shell_lane.file_results(res.stdout or ""),
                    "__SHELLCHECK_EXIT=0" in (res.stdout or "").splitlines(),
                    nix_shell_lane.file_output(res.stdout or ""),
                )
            )
            return res
        return DockerRunResult(
            returncode=1,
            stdout="",
            stderr="shell nix lane unavailable: TFACTORY_NIX_RUNNER_IMAGE unset",
            argv=["nix", "develop", "--", "bats", "--tap"],
        )

    # Via __dict__ so mypy sees no undeclared function attribute.
    _run.__dict__["lane_runs"] = lane_runs
    return _run


def _per_file_stability(
    shared: StabilityResult | None,
    lane_runs: list[tuple[dict[str, int], bool, dict[str, str]]],
    subtask: dict[str, Any],
) -> StabilityResult | None:
    if shared is None or shared.verdict == StabilityVerdict.ERROR:
        return shared
    if len(lane_runs) != len(shared.runs):
        return shared
    rel = Path(subtask["files_to_create"][0]).as_posix()
    runs = []
    for run, (files, shellcheck_ok, outputs) in zip(
        shared.runs, lane_runs, strict=True
    ):
        # A bats tool error (exit above 1) fails the lane. ShellCheck reads the
        # project's scripts, not the .bats files: it is noted, not the test's (#2057).
        if (
            (not shellcheck_ok and not files)  # no file ran: the lane's own failure
            or run.returncode in (126, 127)
            or any(c not in (0, 1, 125) for c in files.values())
        ):
            runs.append(run)
            continue
        key = next((p for p in files if p.removeprefix("./") == rel), None)
        if key is None:
            return StabilityResult(
                verdict=StabilityVerdict.ERROR,
                runs=shared.runs,
                seed=shared.seed,
                rerun_count=shared.rerun_count,
                error_message=f"{rel} has no bats result: this test did not run",
            )
        code = files[key]
        runs.append(
            StabilityRun(
                returncode=code,
                stdout_tail=f"FAILED {rel}: this test file failed\n" + outputs[key]
                if code == 1
                else "",
                stderr_tail=run.stderr_tail if code == 1 else "",
            )
        )
    return classify_stability_runs(
        runs, seed=shared.seed, rerun_count=shared.rerun_count
    )


def _shell_bundles(
    spec_dir: Path,
    project_dir: Path,
    subtasks: Iterable[dict[str, Any]],
    runner_fn: Callable[[Path, Path, int], DockerRunResult],
) -> list[EvaluatorSignals]:
    """Run one 3x stability pass, then grade each subtask's bats file."""
    group = list(subtasks)
    shared = _stability_for_subtask(spec_dir, project_dir, group[0], runner_fn)
    lane_runs = getattr(runner_fn, "lane_runs", [])
    note = ""
    if any(files and not shellcheck_ok for files, shellcheck_ok, _ in lane_runs):
        note = "shellcheck reported findings in the project's scripts"
    return [
        replace(
            _build_go_signal_bundle(
                spec_dir,
                project_dir,
                st,
                runner_fn,
                stability=_per_file_stability(shared, lane_runs, st),
            ),
            lane_note=note,
        )
        for st in group
    ]


def _completed_rust_subtasks(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Completed unit-lane Rust subtasks (#1578).

    Every other filter admits one language, so without this lane a Rust subtask
    matched nothing: it was silently dropped, and a Rust-only plan fell through
    to evaluated_empty.
    """
    return _filter_completed_subtasks(
        plan,
        lambda st: (
            st.get("lane") in ("unit", "functional") and st.get("language") == "rust"
        ),
    )


def _resolve_rust_runner_fn(
    spec_dir: Path, _project_dir: Path, generated: set[Path] | None = None
) -> Callable[[Path, Path, int], DockerRunResult]:
    """runner_fn(test_file, project_dir, seed) -> DockerRunResult running the
    crate's tests in the per-task Nix dev shell (#1578).

    The twin of :func:`_resolve_kotlin_runner_fn`: ``test_file`` is only the
    crate-root hint (``cargo test --workspace`` covers the whole crate), and an
    unconfigured sandbox returns a failing result so the gap is visible in the
    stability signal instead of silently passing.
    """
    # Lazy on purpose: tests patch agents.nix_rust_lane.run_cargo_lane_via_nix
    # on the module, which a top-level `from` import would bind past.
    from agents import nix_rust_lane  # noqa: PLC0415
    from tools.runners.docker_runner import DockerRunResult  # noqa: PLC0415

    def _run(test_file: Path, project_dir_arg: Path, _seed: int) -> DockerRunResult:
        try:
            hint = Path(test_file).relative_to(spec_dir)
        except ValueError:
            hint = Path(test_file)
        res = nix_rust_lane.run_cargo_lane_via_nix(
            spec_dir, Path(project_dir_arg), hint=hint, generated=generated or ()
        )
        if res is not None:
            return res
        return DockerRunResult(
            returncode=1,
            stdout="",
            stderr="rust nix lane unavailable: TFACTORY_NIX_RUNNER_IMAGE unset",
            argv=["nix", "develop", "--", "cargo", "test"],
        )

    return _run


_DOES_NOT_COMPILE = "did not run: does not compile"


def _per_test_stability(
    shared: StabilityResult | None,
    records: list[Any],
    outcome: Callable[[Any], bool | str | None],
    own_output: Callable[[Any], str] = lambda _record: "",
) -> StabilityResult | None:
    """Grade one test from each shared run's own record (#2050).

    ``outcome(record)`` is True (passed), False (failed), None (the build itself
    failed: the run's exit code stands) or why the test did not run. A test
    without a result has not run; it is never counted as passed.
    ``own_output(record)`` is what this test printed when it failed, "" when the
    record does not tell: it is only shown, the run decides the grade (#2066).
    """
    # Set aside in any run stays set aside, whatever a later run did.
    for record in records:
        said = outcome(record)
        if isinstance(said, str) and said.endswith(_DOES_NOT_COMPILE):
            return _did_not_run(said, shared)
    if shared is None or shared.verdict == StabilityVerdict.ERROR or shared.never_ran:
        return shared
    why = None
    runs = []
    said = ""
    if len(records) == len(shared.runs):
        for run, record in zip(shared.runs, records, strict=True):
            passed = outcome(record)
            if passed is None and run.returncode != 0:
                runs.append(run)
            elif passed is True:
                runs.append(StabilityRun(returncode=0))
            elif passed is False:
                tail = "FAILED: this test failed\n" + run.stdout_tail
                runs.append(StabilityRun(returncode=1, stdout_tail=tail))
                said = said or own_output(record)
            else:
                why = passed or "the run has no result for this test: it did not run"
                break
    else:
        why = "not every run left a record: this test did not run"
    if why is None:
        graded = classify_stability_runs(
            runs, seed=shared.seed, rerun_count=shared.rerun_count
        )
        return replace(graded, failure_messages=_clip(said, _SHOWN_CHARS))
    return _did_not_run(why, shared)


def _did_not_run(why: str, shared: StabilityResult | None = None) -> StabilityResult:
    return StabilityResult(
        verdict=StabilityVerdict.ERROR,
        runs=shared.runs if shared else (),
        seed=shared.seed if shared else 0,
        rerun_count=shared.rerun_count if shared else 0,
        error_message=why,
    )


def _not_collected(output: str) -> bool:
    """The Job's results were lost: what the kept output says is no result."""
    return lane_not_collected(output.partition("\n__TF_SET_ASIDE=")[0])


_RESULTS_LOST = "the run's results were not collected: this test did not run"


# By name only: the parameter may be unnamed or of an aliased import.
_GO_TEST_FUNC_RE = re.compile(r"(?m)^[ \t]*func\s+(Test(?![a-z])\w*)\s*\(")
_GO_PACKAGE_BROKEN_RE = re.compile(r"(?m)^FAIL\s+\S+\s+\[(?:build|setup) failed\]")


def _with_compiler_output(
    stability: StabilityResult | None, outputs: Iterable[str], staged: str
) -> StabilityResult | None:
    from agents.nix_env import compile_errors  # noqa: PLC0415

    said = next((e[staged] for o in outputs if staged in (e := compile_errors(o))), "")
    if not (stability and said):
        return stability
    return replace(stability, compiler_output=said)


def _go_outcome(  # noqa: PLR0911 - one return per thing a run can say
    record: tuple[str | None, str, int],
    package: str,
    funcs: list[str],
    rel: str,
    staged: str,
) -> bool | str | None:
    """What one ``gotestsum`` run says about the test file ``rel``."""
    from agents.nix_env import set_aside_files  # noqa: PLC0415

    report, output, code = record
    if staged in set_aside_files(output):
        return f"{NOT_RUN}{rel}: {_DOES_NOT_COMPILE}"
    if _not_collected(output):
        return _RESULTS_LOST
    try:
        cases = safe_xml.fromstring(report or "").iter("testcase")
        results = {
            case.get("name"): {child.tag for child in case}
            for case in cases
            if case.get("classname") == package
        }
    except (SyntaxError, ValueError):
        results = {}
    if not report or "<testcase" not in report:
        return None
    # A subtest's failure is its test function's.
    failed = {
        (name or "").partition("/")[0]
        for name, t in results.items()
        if t & {"failure", "error"}
    }
    # TestMain or a teardown: the package failed and none of its tests did.
    if (
        code
        and not failed
        and re.search(rf"(?m)^FAIL\s+{re.escape(package)}\s", output)
    ):
        return False
    tags = [results.get(name) for name in funcs]
    # The files that did not compile are out by now: what still does not build is
    # the app. A test without its own case then proves nothing.
    if _GO_PACKAGE_BROKEN_RE.search(output) and (not funcs or None in tags):
        return None
    if failed & set(funcs):
        return False
    ran = [t for t in tags if t is not None]
    if not funcs or len(ran) < len(tags) or all("skipped" in t for t in ran):
        return f"{rel} has no results in the JUnit report: this test did not run"
    return True


def _go_own_output(
    record: tuple[str | None, str, int], package: str, funcs: list[str]
) -> str:
    """What these test functions and their subtests printed when they failed."""
    try:
        cases = list(safe_xml.fromstring(record[0] or "").iter("testcase"))
    except (SyntaxError, ValueError):
        return ""
    said = [
        (child.text or "").strip()
        for case in cases
        if case.get("classname") == package
        and (case.get("name") or "").partition("/")[0] in funcs
        for child in case
        if child.tag in ("failure", "error")
    ]
    return "\n".join(text for text in said if text)


def _rust_own_output(output: str, rel: str) -> str:
    """What the test file's own target printed; "" when two share its name."""
    from agents.nix_rust_lane import cargo_target_outputs  # noqa: PLC0415

    mine = cargo_target_outputs(output).get("/".join(Path(rel).parts[-2:]), [])
    return mine[0] if len(mine) == 1 else ""


def _rust_outcome(
    output: str, rel: str, project_dir: Path, cargo_root: Path
) -> bool | str | None:
    """What one ``cargo test`` run says about the test file ``rel``."""
    from agents.nix_env import set_aside_files  # noqa: PLC0415
    from agents.nix_rust_lane import cargo_target_counts  # noqa: PLC0415

    aside = set_aside_files(output)
    if rel in aside:
        return f"{NOT_RUN}{rel}: {_DOES_NOT_COMPILE}"
    if _not_collected(output):
        return _RESULTS_LOST
    target = "/".join(Path(rel).parts[-2:])
    counts = cargo_target_counts(output)
    if not counts and "error: could not compile" in output:
        return None
    mine = counts.get(target, [])
    if any(c.failed for c in mine):
        return False
    # Cargo names no package: members with the same file name are graded together,
    # and each file must have its own launch that ran something.
    root = Path(project_dir).resolve()
    twins = [
        path
        for path in cargo_root.rglob(target)
        if "target" not in (below := path.relative_to(root)).parts
        and below.as_posix() not in aside
    ]
    if len(mine) < max(1, len(twins)) or not all(c.passed for c in mine):
        return f"{target} was not run by cargo: this test did not run"
    return True


def _rust_bundles(
    spec_dir: Path,
    project_dir: Path,
    subtasks: Iterable[dict[str, Any]],
    runner_fn: Callable[[Path, Path, int], DockerRunResult],
) -> list[EvaluatorSignals]:
    from agents.nix_rust_lane import _cargo_crate_dir  # noqa: PLC0415

    groups = _by_root(
        subtasks,
        lambda st: _cargo_crate_dir(project_dir, Path(st["files_to_create"][0])),
    )
    bundles = []
    for cargo_root, group in groups.items():
        outputs: list[str] = []

        def recording_runner(
            test_file: Path,
            project: Path,
            seed: int,
            outputs: list[str] = outputs,
        ) -> DockerRunResult:
            res = runner_fn(test_file, project, seed)
            outputs.append(getattr(res, "stdout", "") or "")
            return res

        first = next(
            (st for st in group if (spec_dir / st["files_to_create"][0]).exists()),
            group[0],
        )
        shared = _stability_for_subtask(spec_dir, project_dir, first, recording_runner)
        for st in group:
            rel = Path(st["files_to_create"][0]).as_posix()
            stability = _per_test_stability(
                shared,
                outputs,
                partial(
                    _rust_outcome,
                    rel=rel,
                    project_dir=project_dir,
                    cargo_root=cargo_root,
                ),
                partial(_rust_own_output, rel=rel),
            )
            stability = _with_compiler_output(stability, outputs, rel)
            bundles.append(
                _build_go_signal_bundle(
                    spec_dir, project_dir, st, runner_fn, stability=stability
                )
            )
    return bundles


def _go_bundles(
    spec_dir: Path,
    project_dir: Path,
    subtasks: list[dict[str, Any]],
    runner_fn: Callable[[Path, Path, int], DockerRunResult],
    placed: Mapping[str, str],
) -> list[EvaluatorSignals]:
    """One 3x ``go test ./...`` per module, each test graded from the report."""
    from agents.nix_env import _go_module_dir  # noqa: PLC0415

    root = Path(project_dir).resolve()
    groups = _by_root(
        subtasks,
        lambda st: _go_module_dir(project_dir, Path(st["files_to_create"][0])),
    )
    bundles = []
    for module_dir, members in groups.items():
        group = []
        for st in members:
            rel = Path(st["files_to_create"][0]).as_posix()
            # Outside only when the module found is elsewhere; with no go.mod at
            # all the root is used and `go test` itself says what is wrong.
            if not (root / rel).is_relative_to(module_dir):
                why = "it is in no Go module"
            elif rel not in placed:
                why = "it was not staged as a test file"
            else:
                group.append(st)
                continue
            outside = _did_not_run(f"{NOT_RUN}{rel}: did not run: {why}")
            bundles.append(
                _build_go_signal_bundle(
                    spec_dir, project_dir, st, runner_fn, stability=outside
                )
            )
        if not group:
            continue
        records: list[tuple[str | None, str, int]] = []

        def recording_runner(
            test_file: Path,
            project: Path,
            seed: int,
            records: list[tuple[str | None, str, int]] = records,
        ) -> DockerRunResult:
            res = runner_fn(test_file, project, seed)
            path = getattr(res, "junit_xml_path", None)
            try:
                report = Path(path).read_text() if path else None
            except (OSError, UnicodeError):
                report = None
            output = getattr(res, "stdout", "") or ""
            records.append((report, output, res.returncode))
            return res

        first = next(
            (st for st in group if (spec_dir / st["files_to_create"][0]).exists()),
            group[0],
        )
        shared = _stability_for_subtask(spec_dir, project_dir, first, recording_runner)
        try:
            found = re.search(
                r"(?m)^[ \t]*module\s+(\S+)", (module_dir / "go.mod").read_text()
            )
        except (OSError, UnicodeError):
            found = None
        module = found.group(1).strip('"') if found else ""
        for st in group:
            rel = Path(st["files_to_create"][0]).as_posix()
            below = (root / rel).parent.relative_to(module_dir)
            package = "/".join(p for p in (module, *below.parts) if p)
            try:
                funcs = _GO_TEST_FUNC_RE.findall((spec_dir / rel).read_text())
            except (OSError, UnicodeError):
                funcs = []
            funcs = [n for n in funcs if n != "TestMain"]
            stability = _per_test_stability(
                shared,
                records,
                partial(
                    _go_outcome,
                    package=package,
                    funcs=funcs,
                    rel=rel,
                    staged=placed[rel],
                ),
                partial(_go_own_output, package=package, funcs=funcs),
            )
            stability = _with_compiler_output(
                stability, [r[1] for r in records], placed.get(rel, rel)
            )
            bundles.append(
                _build_go_signal_bundle(
                    spec_dir, project_dir, st, runner_fn, stability=stability
                )
            )
    return bundles


def _completed_java_subtasks(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Completed unit-lane Java subtasks (#1321).

    Java was in Kotlin's pre-#1712 position: no filter admitted it, so a Java
    subtask was silently dropped. It stayed that way through #1311 on purpose —
    there was no in-cluster lane to route it to until frameworks/maven.
    """
    return _filter_completed_subtasks(
        plan,
        lambda st: (
            st.get("lane") in ("unit", "functional") and st.get("language") == "java"
        ),
    )


def _java_build_tool(project_dir: Path) -> str:
    """'gradle' only when no pom.xml exists anywhere and a Gradle build does (#3151)."""
    from agents.nix_env import (  # noqa: PLC0415
        _GRADLE_BUILD_MARKERS,
        _GRADLE_ROOT_MARKERS,
    )

    pd = Path(project_dir)
    if next(pd.rglob("pom.xml"), None) is not None:
        return "maven"
    for name in (*_GRADLE_ROOT_MARKERS, *_GRADLE_BUILD_MARKERS):
        if next(pd.rglob(name), None) is not None:
            return "gradle"
    return "maven"


def _resolve_java_runner_fn(
    spec_dir: Path, project_dir: Path
) -> Callable[[Path, Path, int], DockerRunResult]:
    """runner_fn(test_file, project_dir, seed) -> DockerRunResult running the
    module's tests in the per-task Nix dev shell: Maven, or Gradle when the
    project has no pom.xml (#1321, #3151).

    The Java twin of :func:`_resolve_kotlin_runner_fn`: ``test_file`` is only the
    module-root hint (``mvn test`` covers the whole module), and an unconfigured
    sandbox returns a failing result so the gap shows up in the stability signal
    instead of silently passing.
    """
    # Lazy on purpose: tests patch agents.nix_env.run_maven_lane_via_nix on the
    # module, which a top-level `from` import would bind past.
    from agents.nix_env import (  # noqa: PLC0415
        java_environment,
        run_gradle_lane_via_nix,
        run_maven_lane_via_nix,
    )
    from tools.runners.docker_runner import DockerRunResult  # noqa: PLC0415

    tool = _java_build_tool(project_dir)

    def _run(test_file: Path, project_dir_arg: Path, _seed: int) -> DockerRunResult:
        try:
            hint = Path(test_file).relative_to(spec_dir)
        except ValueError:
            hint = Path(test_file)
        if tool == "gradle":
            res = run_gradle_lane_via_nix(
                spec_dir,
                Path(project_dir_arg),
                hint=hint,
                env=java_environment(spec_dir, gradle=True),
            )
        else:
            res = run_maven_lane_via_nix(spec_dir, Path(project_dir_arg), hint=hint)
        if res is not None:
            return res
        return DockerRunResult(
            returncode=1,
            stdout="",
            stderr="java nix lane unavailable: TFACTORY_NIX_RUNNER_IMAGE unset",
            argv=["nix", "develop", "--", "gradle", "test"]
            if tool == "gradle"
            else ["nix", "develop", "--", "mvn", "-B", "test"],
        )

    return _run


def _build_go_signal_bundle(
    spec_dir: Path, project_dir: Path, subtask: dict, runner_fn, stability=None
) -> EvaluatorSignals:
    """Signal bundle for a Go unit subtask: 3× stability via gotestsum over the
    module; coverage_delta + mutation skipped in the demo path (the lane emits
    Cobertura coverage, but there's no before/after baseline to diff yet).

    ``stability`` may be precomputed and shared across the module's subtasks:
    ``go test ./...`` is module-wide, so every Go unit subtask in the same module
    has the IDENTICAL stability result — computing it once (see _build_all_bundles)
    avoids dispatching 3 redundant Nix Jobs PER subtask, where a single transient
    Job-dispatch error would otherwise flip the whole module to stability=ERROR
    and downgrade accept→flag. Falls back to a per-subtask compute when None."""
    if stability is None:
        stability = _stability_for_subtask(spec_dir, project_dir, subtask, runner_fn)
    return EvaluatorSignals(
        test_id=subtask["id"],
        test_file=spec_dir / subtask["files_to_create"][0],
        target=subtask.get("target") or "?",
        rationale=subtask.get("rationale") or "?",
        coverage_delta=None,
        coverage_na_reason="coverage not wired for this lane",
        stability=stability,
        mutation=None,
        lint_promotion=_lint_promotion_for_subtask(spec_dir, subtask),
        flaky_history=_flaky_history_for_subtask(spec_dir, subtask, stability),
    )


def _class_outcome(report: str, stem: str) -> bool | None:
    """Return whether this class passed, or None when it has no testcases."""
    found = False
    passed = True
    for match in re.finditer(
        r"<testcase\b((?:[^>\"']|\"[^\"]*\"|'[^']*')*?)(?:/\s*>|>(.*?)</testcase\s*>)",
        report,
        re.DOTALL,
    ):
        attr = re.search(r"\bclassname\s*=\s*(['\"])(.*?)\1", match[1])
        # #1929: a skipped test case did not run, so it can never count as a pass.
        if not attr or re.search(r"<skipped\b", match[2] or ""):
            continue
        classname = attr[2]
        if not (
            classname == stem
            or classname.endswith("." + stem)
            or classname.rsplit(".", 1)[-1].startswith(stem + "$")
        ):
            continue
        found = True
        if re.search(r"<(?:failure|error)\b", match[2] or ""):
            passed = False
    return passed if found else None


def _class_own_output(report: str, stem: str) -> str:
    """What this class and its nested classes printed when they failed; "" when
    two packages have a class of that name."""
    try:
        cases = list(safe_xml.fromstring(report).iter("testcase"))
    except (SyntaxError, ValueError):
        return ""
    owners, said = set(), []
    for case in cases:
        owner = (case.get("classname") or "").partition("$")[0]
        if owner != stem and not owner.endswith("." + stem):
            continue
        owners.add(owner)
        said += [
            (child.text or child.get("message") or "").strip()
            for child in case
            if child.tag in ("failure", "error")
        ]
    return "\n".join(text for text in said if text) if len(owners) == 1 else ""


def _per_class_stability(
    shared: StabilityResult | None, reports: list[str | None], subtask: dict[str, Any]
) -> StabilityResult | None:
    if shared is None or shared.verdict == StabilityVerdict.ERROR:
        return shared
    if len(reports) != len(shared.runs):
        return shared
    stem = Path(subtask["files_to_create"][0]).stem
    runs = []
    said = ""
    for run, report in zip(shared.runs, reports, strict=True):
        if report is None:
            runs.append(run)
            continue
        passed = _class_outcome(report, stem)
        if passed is None:
            return StabilityResult(
                verdict=StabilityVerdict.ERROR,
                runs=shared.runs,
                seed=shared.seed,
                rerun_count=shared.rerun_count,
                error_message=f"{stem} has no results in the JUnit report: this test did not run",
            )
        if not passed:
            said = said or _class_own_output(report, stem)
        runs.append(
            StabilityRun(
                returncode=0 if passed else 1,
                stdout_tail=(f"FAILED {stem}: this test failed\n" + run.stdout_tail)
                if not passed
                else "",
            )
        )
    graded = classify_stability_runs(
        runs, seed=shared.seed, rerun_count=shared.rerun_count
    )
    return replace(graded, failure_messages=_clip(said, _SHOWN_CHARS))


def _by_root(
    subtasks: Iterable[dict[str, Any]],
    root_of: Callable[[dict[str, Any]], Path],
) -> dict[Path, list[dict[str, Any]]]:
    groups: dict[Path, list[dict[str, Any]]] = {}
    for subtask in subtasks:
        groups.setdefault(root_of(subtask), []).append(subtask)
    return groups


def _jvm_bundles(
    spec_dir: Path,
    project_dir: Path,
    groups: dict[Path, list[dict[str, Any]]],
    runner_fn: Callable[[Path, Path, int], DockerRunResult],
    require_report: bool = False,
) -> list[EvaluatorSignals]:
    bundles = []
    for group in groups.values():
        reports: list[str | None] = []

        def recording_runner(
            test_file: Path,
            project: Path,
            seed: int,
            reports: list[str | None] = reports,
        ) -> DockerRunResult:
            res = runner_fn(test_file, project, seed)
            path = getattr(res, "junit_xml_path", None)
            try:
                text = Path(path).read_text() if path else None
            except (OSError, UnicodeError):
                text = None
            # The lanes write an empty <testsuites/> when the build fails to
            # compile; that run keeps its build-level record, like a missing report.
            reports.append(text if text and "<testcase" in text else None)
            return res

        shared = _stability_for_subtask(
            spec_dir, project_dir, group[0], recording_runner
        )
        if require_report and (
            shared is None
            or (
                not shared.never_ran  # already environment, not_run (#1936)
                and shared.verdict != StabilityVerdict.ERROR
                and not (reports and all(reports))
            )
        ):
            # #1929: a run that reported no test case did not run the suite, so
            # its exit code is neither a test failure nor a flake.
            last = (
                next(
                    (
                        r
                        for r, t in zip(shared.runs, reports, strict=False)
                        if t is None
                    ),
                    None,
                )
                if shared
                else None
            )
            tail = (last.stderr_tail or last.stdout_tail) if last else ""
            shared = StabilityResult(
                verdict=StabilityVerdict.ERROR,
                runs=(),
                seed=DEFAULT_SEED,
                rerun_count=0,
                error_message="the build produced no test results (compile, "
                f"sandbox or Job failure) {tail[-500:]}".rstrip(),
            )
        for subtask in group:
            stability = _per_class_stability(shared, reports, subtask)
            bundles.append(
                _build_go_signal_bundle(
                    spec_dir, project_dir, subtask, runner_fn, stability=stability
                )
            )
    return bundles


# ─── Verdicts.json validation ───────────────────────────────────────────
#
# Extracted to agents.evaluator_verdicts (issue #450). Re-imported below so
# the public/test import paths (agents.evaluator._validate_verdicts etc.) and
# the in-module callers keep working unchanged.


def _advance_to_triager(spec_dir: Path, project_dir: Path) -> None:
    """Schedule the Triager after evaluator's success path.

    Lazy import — same defensive shape as gen_functional's
    _advance_to_evaluator. Gated by ``TFACTORY_AUTO_TRIAGE`` (default
    ON; tests pin off).
    """
    try:
        from agents.triager import schedule_triager

        schedule_triager(spec_dir, project_dir, mode="initial")
    except ImportError as exc:
        _eval_log.warning(
            "could not auto-schedule triager: %s",
            exc,
        )


# ─── The agent itself ───────────────────────────────────────────────────


def _load_plan_or_fail(spec_dir: Path) -> dict | None:
    """Load + parse test_plan.json. Returns the plan dict, or None after
    writing an ``evaluator_failed`` status patch when missing/unparseable."""
    plan_path = spec_dir / "test_plan.json"
    if not plan_path.exists():
        _write_status_patch(
            spec_dir,
            status="evaluator_failed",
            phase="evaluator_no_plan",
            evaluator_error="test_plan.json not found",
        )
        return None
    try:
        return json.loads(plan_path.read_text())
    except json.JSONDecodeError as exc:
        _write_status_patch(
            spec_dir,
            status="evaluator_failed",
            phase="evaluator_plan_unparseable",
            evaluator_error=f"test_plan.json invalid: {exc}",
        )
        return None


def _write_empty_verdicts(spec_dir: Path, mode: str) -> None:
    """Write an empty verdicts.json + ``evaluated_empty`` status (no work case)."""
    verdicts_dir = spec_dir / "findings"
    verdicts_dir.mkdir(parents=True, exist_ok=True)
    (verdicts_dir / "verdicts.json").write_text(
        json.dumps(
            {
                "evaluator_version": _VERDICTS_SCHEMA_VERSION,
                "mode": mode,
                "verdicts": [],
                "generated_at": _now_iso(),
            },
            indent=2,
        )
    )
    _write_status_patch(
        spec_dir,
        status="evaluated_empty",
        phase="evaluator_no_completed_subtasks",
        verdicts_count=0,
    )


def _build_kube_or_static_bundle(
    spec_dir, project_dir, st, *, make_runner, make_bundle
):
    """Build one signal bundle for a subtask whose target may be Kubernetes.

    When the subtask's target resolves to a kube runtime, port-forward it for
    the run lifetime (#108) and use ``runtime.target_url``; otherwise use the
    static target URL. ``make_runner(url)`` builds the runner_fn and
    ``make_bundle(runner_fn)`` builds the EvaluatorSignals bundle.
    """
    if _refused_target(spec_dir, st) is not None:
        return make_bundle(make_runner(None))  # the bundle says why, nothing starts
    target = _resolve_target(spec_dir, st)
    rt = _kube_runtime_for(target)
    if rt is not None:
        with rt as runtime:
            return make_bundle(make_runner(runtime.target_url))
    # docker_run target (#233): run the (built) image for the lane lifetime,
    # health-poll, then tear down — like the kube path but for a single image.
    drt = _docker_run_runtime_for(target)
    if drt is not None:
        with drt as runtime:
            runtime.wait_for_healthy()
            return make_bundle(make_runner(runtime.target_url))
    target_url = _browser_target_url(spec_dir, st)
    if target_url is None:
        # api lane, spec-ingest, no .tfactory.yml target configured (#612):
        # self-serve the SUT instead of leaving VAL-2 permanently unreachable.
        self_served = _maybe_self_serve_api_bundle(
            spec_dir, project_dir, st, make_runner, make_bundle
        )
        if self_served is not None:
            return self_served
    _gate_target_health(spec_dir, st, target, target_url)
    return make_bundle(make_runner(target_url))


def _maybe_self_serve_api_bundle(
    spec_dir: Path,
    project_dir: Path,
    st: dict[str, Any],
    make_runner: Callable[[str], Any],
    make_bundle: Callable[[Any], Any],
) -> Any | None:
    """Self-serve the SUT for an api-lane subtask with no configured target.

    The spec-ingest case (#612): a freshly-generated app has no
    ``.tfactory.yml`` target yet, so ``_browser_target_url`` returns None and
    the api lane would otherwise always run with no app to hit (VAL-2 stuck
    ``not_run``/failed). Detects the app's entrypoint (``agents.nix_env.
    detect_serve_command``), boots it on a free host port via
    ``LocalServeRuntime``, health-polls it, runs the bundle against it, and
    always tears the process down.

    Only engages when the lane's test process will run in the SAME
    host/network-namespace as this self-served app — i.e. when the run is
    NOT using the Nix k8s Job backend (that lane executes in a separate pod
    and could never reach a ``127.0.0.1`` URL bound here). When nixjob is
    selected, or nothing is detectable/startable, returns None so the caller
    falls through to the existing honest no-target path unchanged. Never
    raises into the run — self-serve is best-effort.
    """
    if st.get("lane") != "api":
        return None
    if _nix_verify_mode(spec_dir, project_dir, "api"):
        _eval_log.info(
            "api lane self-serve skipped for %s: nixjob backend runs the test "
            "in a separate pod that can't reach a host-local URL (follow-up)",
            st.get("id"),
        )
        return None
    try:
        # deferred best-effort imports (file convention)
        from tools.runners.free_port import find_free_port  # noqa: PLC0415
        from tools.runners.local_serve_runtime import (  # noqa: PLC0415
            LocalServeRuntime,
            LocalServeRuntimeError,
        )

        env = environment_from_contract(spec_dir)
        port = find_free_port()
        serve_cmd = detect_serve_command(
            Path(project_dir), env, port=port, packages=False
        )
        if not serve_cmd:
            _eval_log.info(
                "api lane self-serve: no serve command detected for %s", st.get("id")
            )
            return None
        serve_cmd = _host_serve_command(serve_cmd, Path(project_dir))
        runtime = LocalServeRuntime(serve_cmd, Path(project_dir), port)
        with runtime:
            runtime.wait_for_healthy()
            return make_bundle(make_runner(runtime.target_url))
    except LocalServeRuntimeError as exc:
        _eval_log.warning("api lane self-serve did not become healthy: %s", exc)
        return None
    except Exception as exc:  # noqa: BLE001 — self-serve is best-effort
        _eval_log.warning("api lane self-serve errored (non-blocking): %s", exc)
        return None


def _host_serve_command(serve_cmd: str, project_dir: Path) -> str:
    """Rewrite a bare ``python`` serve command to use the project's host venv
    interpreter (built by ``_ensure_host_venv``), so the self-served app sees
    the SUT's installed deps (e.g. uvicorn/fastapi) instead of falling
    through to whatever ``python`` resolves to on PATH. Non-Python serve
    commands (e.g. ``npm start``) are returned unchanged."""
    if not serve_cmd.startswith("python "):
        return serve_cmd
    venv_py = str(_ensure_host_venv(project_dir) / "bin" / "python")
    return venv_py + serve_cmd[len("python") :]


def _gate_target_health(spec_dir, subtask, target, target_url) -> None:
    """Probe a configured ``health_check`` before a static-target lane (#234).

    Best-effort: surfaces a clear "target unhealthy" warning + a status marker
    so a down deployment reads as a target problem, not an opaque test timeout.
    No-op when the target has no health_check. Never raises.
    """
    if not isinstance(target, dict) or not target.get("health_check") or not target_url:
        return
    try:
        from agents.health_gate import gate

        result = gate(target_url, target.get("health_check"))
        if not result.ok:
            _eval_log.warning(
                "target health check FAILED for %s (%s): %s — lane will likely "
                "fail; this is a target problem, not the test.",
                subtask.get("id"),
                result.url,
                result.detail,
            )
            _write_status_patch(
                spec_dir,
                target_unhealthy=True,
                target_health_detail=result.detail[:200],
            )
    except Exception as exc:  # noqa: BLE001 — gating must never break the run
        _eval_log.warning("health gate skipped: %s", exc)


_RUN_OUTPUT_FILE = "lane_runs.json"
_RUN_TAIL_CHARS = 4000


def _persist_run_output(spec_dir: Path, bundles: list[Any]) -> None:
    """Write failing-run output to ``findings/lane_runs.json`` (#1195).

    ``verdicts.json`` is authored by the judge LLM, so a per-run stdout tail
    cannot live there.  Without this file a lane failure is only diagnosable
    by re-running the whole card, which costs 25-45 minutes.  Failing runs
    only, tail-bounded, and scrubbed with the shared secret patterns because
    test output routinely echoes the environment.
    """
    entries: list[dict[str, Any]] = []
    for bundle in bundles:
        stability = getattr(bundle, "stability", None)
        if stability is None:
            continue
        failing = [r for r in getattr(stability, "runs", ()) if r.returncode != 0]
        if not failing:
            continue
        entries.append(
            {
                "test_id": bundle.test_id,
                "test_file": str(bundle.test_file),
                "verdict": getattr(stability.verdict, "value", str(stability.verdict)),
                "failure_kind": stability.failure_kind,
                "error_message": stability.error_message,
                "runs": [
                    {
                        "returncode": r.returncode,
                        "stdout_tail": scrub_log_text(r.stdout_tail[-_RUN_TAIL_CHARS:]),
                        "stderr_tail": scrub_log_text(r.stderr_tail[-_RUN_TAIL_CHARS:]),
                    }
                    for r in failing
                ],
            }
        )
    if not entries:
        return
    out = Path(spec_dir) / "findings" / _RUN_OUTPUT_FILE
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"tests": entries}, indent=2), encoding="utf-8")


_EXCERPT_LINES = 3
_EXCERPT_CHARS = 400
_FAILURE_MARKER = re.compile(
    r"--- FAIL|\bFAIL|\w*Error\b|\bassert|\bpanic\b|_test\.go:\d+:"
)


def _failing_output_excerpt(stability: Any) -> str | None:
    """One literal line of the first failing run's output (#1610).

    The judge's rationale is model-written and can cite a cause the run never
    showed; this puts what the run printed beside it.
    """
    failing = [r for r in getattr(stability, "runs", ()) if r.returncode != 0]
    if not failing:
        return None
    run = failing[0]
    # Scrub whole lines only: a slice here could leave a secret's value
    # without the key name the scrubber needs. Capture already did cut the
    # middle (_clip), so the two lines beside its marker are dropped first;
    # scrubbing first could eat the marker as the value of a cut "KEY=".
    # Each stream, and each side of a cut, on its own: a "KEY=" ending one
    # must not take the next one's first line as its value.
    own = getattr(stability, "failure_messages", "")  # this test's alone (#2066)
    text = "\n".join(
        scrub_log_text(part)
        for tail in ((own,) if own else (run.stdout_tail, run.stderr_tail))
        for part in _CLIP_CUT.split(tail)
    )
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return None
    marked = [ln for ln in lines if _FAILURE_MARKER.search(ln)]
    picked = marked[:_EXCERPT_LINES] or lines[-_EXCERPT_LINES:]
    # One code span, no backtick inside: reasons are interpolated raw into
    # the PR comment, so test output must not render as Markdown.
    return "`" + " | ".join(picked)[:_EXCERPT_CHARS].replace("`", "'") + "`"


def _run_cargo_suite(
    spec_dir: Path, project_dir: Path, sha: str
) -> DockerRunResult | None:
    """``cargo test`` on a copy of the pinned revision, without generated tests."""
    from agents.nix_rust_lane import run_cargo_lane_via_nix  # noqa: PLC0415

    # A sibling, so the Job can co-mount it from the workspaces volume.
    scratch = Path(tempfile.mkdtemp(prefix="_nixrun-", dir=Path(project_dir).parent))
    try:
        stage_pinned_checkout(
            project_dir,
            scratch,
            CARGO_SUITE,
            sha,
            exact=committed_env.is_committed(spec_dir),
        )
        return run_cargo_lane_via_nix(spec_dir, scratch, owner_dir=project_dir)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _suite_passed(
    spec_dir: Path, rel: str, result: RunResultLike, evidence: dict[str, Any]
) -> bool:
    """Whether the run shows executed tests and none failed; adds the counts."""
    junit = getattr(result, "junit_xml_path", None)
    if junit is not None:
        report = safe_xml.parse(junit)
        executed = sum(case.find("skipped") is None for case in report.iter("testcase"))
        failed = sum(1 for tag in ("failure", "error") for _ in report.iter(tag))
        evidence.update(executed=executed, failed=failed)
        evidence["junit"] = junit.relative_to(spec_dir).as_posix()
        return result.returncode == 0 and executed > 0 and failed == 0
    if rel == CARGO_SUITE:
        from agents.nix_rust_lane import parse_cargo_test_output  # noqa: PLC0415

        counts = parse_cargo_test_output(result.stdout or "")
        evidence.update(executed=counts.passed + counts.failed, failed=counts.failed)
        # cargo_verdict already refuses a zero exit without a passed test.
        return result.returncode == 0 and counts.passed > 0
    return False


def _build_source_suite_bundle(
    spec_dir: Path,
    project_dir: Path,
    st: dict[str, Any],
) -> EvaluatorSignals:
    # It checks the revision in git, and always runs in a copy of its own.
    project_dir, _commit = committed_env.origin(project_dir)
    ref = st["source_suite"]
    rel = ref["path"]
    file = project_dir / rel
    evidence: dict[str, Any] = dict(ref)
    suite = "cargo" if rel == CARGO_SUITE else "pytest"
    reason = f"required {suite} suite did not produce passing test evidence"
    passed = never_ran = False
    try:
        sha = pinned_revision(spec_dir)
        if ref["source_sha"] != sha:
            raise ValueError(
                "planned source suite revision differs from the ingested revision"
            )
        evidence["blob_sha256"] = hashlib.sha256(
            validate_source_file(project_dir, rel, sha)
        ).hexdigest()
        result: RunResultLike | None
        if rel == CARGO_SUITE:
            result = _run_cargo_suite(spec_dir, project_dir, sha)
        else:
            runner = _resolve_runner_fn(
                spec_dir, project_dir, subtask=st, source_revision=sha
            )
            result = runner(file, project_dir, DEFAULT_SEED)
        if result is None:
            never_ran = True
            raise RuntimeError("no Nix runner is configured for the cargo suite")
        evidence["returncode"] = result.returncode
        passed = _suite_passed(spec_dir, rel, result, evidence)
        validate_source_file(project_dir, rel, sha)
        never_ran = lane_never_ran(result.stdout or "")
        if passed:
            reason = f"required {suite} suite passed at the ingested revision"
        elif never_ran:
            reason = f"required {suite} suite did not run: the lane never ran"
        elif result.returncode:
            reason = f"required {suite} suite exited {result.returncode}"
        if not passed:
            output = f"{result.stdout or ''}\n{getattr(result, 'stderr', '') or ''}"
            evidence["diagnostic"] = scrub_log_text(output).strip()[-600:]
    except Exception as exc:  # noqa: BLE001 - an unavailable required suite blocks
        passed = False
        never_ran = never_ran or str(exc).startswith(NOT_RUN)
        reason = f"required {suite} suite unavailable: {scrub_log_text(str(exc))[:400]}"
    verdict = {
        "test_id": st["id"],
        "test_file": rel,
        "lane": "unit",
        "verdict": "accept" if passed else "not_run" if never_ran else "reject",
        "source_suite": evidence,
    }
    add_system_reason(verdict, reason)
    return EvaluatorSignals(
        test_id=st["id"],
        test_file=file,
        target=rel,
        rationale=ref["criterion"],
        source_verdict=verdict,
    )


def _java_bundles(
    spec_dir: Path,
    project_dir: Path,
    subtasks: list[dict[str, Any]],
    staged_tests: set[Path] | None,
    require_report: bool = False,
) -> list[EvaluatorSignals]:
    # Same as Kotlin: one pass per Maven module / Gradle build (#1356).
    from agents import nix_env  # noqa: PLC0415 - loaded only for Java suites

    for st in subtasks:
        _stage_go_test(spec_dir, project_dir, st, staged_tests)
    java_runner = _resolve_java_runner_fn(spec_dir, project_dir)
    resolver = (
        nix_env._maven_module_dir
        if _java_build_tool(project_dir) == "maven"
        else nix_env._gradle_module_dir
    )
    return _jvm_bundles(
        spec_dir,
        project_dir,
        _by_root(
            subtasks,
            lambda st: resolver(project_dir, Path(st["files_to_create"][0])),
        ),
        java_runner,
        require_report,
    )


def _java_api_bundles(
    spec_dir: Path,
    project_dir: Path,
    subtasks: list[dict[str, Any]],
    staged_tests: set[Path] | None,
) -> list[EvaluatorSignals]:
    """api-lane JUnit suites run like unit ones; what cannot run says why (#1929)."""
    from agents import nix_env  # noqa: PLC0415 - loaded only for Java suites

    sandbox = nix_env.nix_runner_from_env()
    runnable: list[dict[str, Any]] = []
    bundles: list[EvaluatorSignals] = []
    for st in subtasks:
        if str(st.get("framework") or "").strip().lower() == "karate":
            reason = (
                "TFactory does not run Karate features yet (it generates no runner "
                "class and cannot grade one per file)"
            )
        elif not (spec_dir / st["files_to_create"][0]).exists():
            reason = "the generated test file is missing"
        elif sandbox is None:
            reason = "no Java sandbox (TFACTORY_NIX_RUNNER_IMAGE unset)"
        else:
            runnable.append(st)
            continue
        bundles.append(
            EvaluatorSignals(
                test_id=st["id"],
                test_file=spec_dir / st["files_to_create"][0],
                target=st.get("target") or "?",
                rationale=st.get("rationale") or "?",
                coverage_delta=None,
                stability=StabilityResult(
                    verdict=StabilityVerdict.ERROR,
                    runs=(),
                    seed=DEFAULT_SEED,
                    rerun_count=0,
                    error_message=NOT_RUN + reason,
                ),
                mutation=None,
                lint_promotion=_lint_promotion_for_subtask(spec_dir, st),
                # no history: a suite that never ran is not a failure of the test
                flaky_history=None,
            )
        )
    if runnable:
        for bundle in _java_bundles(
            spec_dir, project_dir, runnable, staged_tests, require_report=True
        ):
            st_result = bundle.stability
            if st_result is not None and st_result.verdict == StabilityVerdict.ERROR:
                bundle.stability = replace(
                    st_result, error_message=f"{NOT_RUN}{st_result.error_message}"
                )
            bundles.append(bundle)
    return [
        replace(b, coverage_na_reason="api lane — no line coverage") for b in bundles
    ]


def _is_java_api(subtask: dict[str, Any]) -> bool:
    """A Java api subtask; the framework decides when the plan names no language."""
    language = str(subtask.get("language") or "").strip().lower()
    framework = str(subtask.get("framework") or "").strip().lower()
    return language == "java" or (not language and framework in ("junit", "karate"))


def _build_all_bundles(  # noqa: PLR0912, PLR0913 - one branch and list per lane
    spec_dir,
    project_dir,
    unit,
    browser,
    api,
    jest,
    go,
    kotlin=(),
    java=(),
    shell=(),
    rust=(),
    *,
    staged_tests: set[Path] | None = None,
    placed: dict[str, str] | None = None,
    browser_findings: Path | None = None,
) -> list:
    """Compute the per-test signal bundle for every completed subtask.

    runner_fn is the mockable seam — tests pass canned results so Docker isn't
    required. Browser/api targets may be Kubernetes (port-forwarded, #108).
    Go runs the whole module in the per-task Nix dev shell (gotestsum ./...).
    """
    bundles = []
    # #1929: a Java suite is not a pytest file, whatever its lane.
    java_api = [st for st in api if _is_java_api(st)]
    api = [st for st in api if not _is_java_api(st)]
    generated_unit = [st for st in unit if "source_suite" not in st]
    exempt_python(spec_dir, project_dir, [*generated_unit, *api])  # #2104
    if generated_unit:
        unit_runner = _resolve_runner_fn(spec_dir, project_dir)
        bundles += [
            _build_signal_bundle(spec_dir, project_dir, st, unit_runner)
            for st in generated_unit
        ]
    bundles.extend(
        _build_source_suite_bundle(spec_dir, project_dir, st)
        for st in unit
        if "source_suite" in st
    )
    for st in browser:
        # Stage the generated spec into the checkout so the Playwright runner
        # (mounts project_dir at /repo) can see it.
        _stage_browser_test(spec_dir, project_dir, st, staged_tests)
        bundles.append(
            _build_kube_or_static_bundle(
                spec_dir,
                project_dir,
                st,
                make_runner=lambda url, st=st: _resolve_browser_runner_fn(
                    url, spec_dir=spec_dir, subtask=st
                ),
                make_bundle=lambda runner, st=st: _build_browser_signal_bundle(
                    spec_dir, project_dir, st, runner, browser_findings
                ),
            )
        )
    for st in api:
        # network="host" so the in-container httpx test can reach the
        # host-served app at the target URL (e.g. http://localhost:8200).
        bundles.append(
            _build_kube_or_static_bundle(
                spec_dir,
                project_dir,
                st,
                make_runner=lambda url, st=st: _resolve_runner_fn(
                    spec_dir, project_dir, network="host", target_url=url, subtask=st
                ),
                make_bundle=lambda runner, st=st: _build_api_signal_bundle(
                    spec_dir, project_dir, st, runner
                ),
            )
        )
    if jest:
        bundles += [
            _build_jest_signal_bundle(
                spec_dir,
                project_dir,
                st,
                _resolve_jest_runner_fn(
                    spec_dir=spec_dir, framework=st.get("framework")
                ),
            )
            for st in jest
        ]
    if go:
        # Stage every generated _test.go into the worktree first, then run the
        # module: `go test ./...` must see all of them on every stability pass.
        generated_go: set[Path] = set()
        placed = {} if placed is None else placed
        for st in go:
            # A second pass (#2052) must not stage a sibling under a second name.
            if not _still_staged(spec_dir, project_dir, st, placed):
                placed |= _stage_go_test(spec_dir, project_dir, st, generated_go)
        if staged_tests is not None:
            staged_tests |= generated_go
        # Also a file an earlier call staged: the lane moves only untracked ones.
        # The workspace is a fresh clone, so an untracked *_test.go there is ours.
        generated_go |= {Path(project_dir).resolve() / p for p in placed.values()}
        made = _RUN_CREATED.get(set())
        format_staged(spec_dir, project_dir, "go", go, placed, made)  # #2072
        go_runner = _resolve_go_runner_fn(spec_dir, project_dir, generated_go)
        bundles += _go_bundles(spec_dir, project_dir, go, go_runner, placed)
    if kotlin:
        # `gradle test` covers a whole build: one 3x pass per build root, and each
        # subtask graded from its own class in the JUnit report (#1341, #1356).
        from agents import nix_env  # noqa: PLC0415

        for st in kotlin:
            _stage_go_test(spec_dir, project_dir, st, staged_tests)
        kotlin_runner = _resolve_kotlin_runner_fn(spec_dir, project_dir)
        bundles += _jvm_bundles(
            spec_dir,
            project_dir,
            _by_root(
                kotlin,
                lambda st: nix_env._gradle_module_dir(
                    project_dir, Path(st["files_to_create"][0])
                ),
            ),
            kotlin_runner,
        )
    if java:
        bundles += _java_bundles(spec_dir, project_dir, java, staged_tests)
    if java_api:
        # After the unit pass: on a first run in a clean checkout, an api suite
        # that does not compile cannot break the unit results.
        bundles += _java_api_bundles(spec_dir, project_dir, java_api, staged_tests)
    if shell:
        # bats and shellcheck cover a whole project: stage every generated
        # .bats first, then one shared 3x pass per project root (#1581).
        for st in shell:
            _stage_go_test(spec_dir, project_dir, st, staged_tests)
        bundles += _shell_bundles(
            spec_dir,
            project_dir,
            shell,
            _resolve_shell_runner_fn(spec_dir, project_dir),
        )
    if rust:
        # `cargo test --workspace` covers a whole crate: one 3x pass per crate
        # root, each subtask graded on its own tests/<name>.rs target (#1578).
        generated_rs: set[Path] = set()
        placed_rs: dict[str, str] = {}
        for st in rust:
            placed_rs |= _stage_go_test(spec_dir, project_dir, st, generated_rs)
        made = _RUN_CREATED.get(set())
        format_staged(spec_dir, project_dir, "rust", rust, placed_rs, made)  # #2072
        if staged_tests is not None:
            staged_tests |= generated_rs
        rust_runner = _resolve_rust_runner_fn(spec_dir, project_dir, generated_rs)
        bundles += _rust_bundles(spec_dir, project_dir, rust, rust_runner)
    return bundles


def _vote_count() -> int:
    """Best-of-N vote count for the judge session (#649). Default 3; min 1."""
    try:
        n = int(os.getenv("TFACTORY_VERDICT_VOTES", "3"))
    except ValueError:
        n = 3
    return max(1, n)


# What the judge is asked to decide (prompts/evaluator.md and the replacement
# instruction), and nothing else. Every other key is dropped: code adds it from a
# record, or nobody does (Factory#3985).
_JUDGE_DOC_KEYS = ("evaluator_version", "mode", "generated_at")
_JUDGE_ROW_KEYS = ("test_id", "test_file", "verdict", "semantic_notes")


def _keep_judge_opinion(doc: dict[str, Any]) -> dict[str, Any]:
    """Rebuild one judge answer from the allow-list."""
    rows: list[dict[str, Any]] = []
    for v in doc.get("verdicts") or []:
        if not isinstance(v, dict):
            continue
        row = {k: v[k] for k in _JUDGE_ROW_KEYS if k in v}
        # Printed beside measured values, so only the three words it may be.
        if v.get("semantic_relevance") in ("high", "medium", "low"):
            row["semantic_relevance"] = v["semantic_relevance"]
        reasons = v.get("reasons")
        if isinstance(reasons, list):
            # One line each: a newline could forge a section of the report.
            row["reasons"] = [" ".join(str(r).split()) for r in reasons]
        quote = v.get("spec_contradiction")
        if isinstance(quote, dict):
            row["spec_contradiction"] = {"criterion": quote.get("criterion")}
        fault = v.get("test_fault")
        if isinstance(fault, dict):
            row["test_fault"] = {k: fault.get(k) for k in ("cause", "quote")}
        if isinstance(v.get("rewrite_keeps_checks"), bool):
            row["rewrite_keeps_checks"] = v["rewrite_keeps_checks"]
        if isinstance(v.get("rewrite_reason"), str):
            row["rewrite_reason"] = " ".join(v["rewrite_reason"].split())
        # A split-evidence replacement is asked for this on accept (#3985).
        criterion = v.get("acceptance_criterion")
        if v.get("verdict") == "accept" and isinstance(criterion, str):
            row["acceptance_criterion"] = " ".join(criterion.split())
        rows.append(row)
    kept = {k: doc[k] for k in _JUDGE_DOC_KEYS if k in doc}
    return {**kept, "verdicts": rows}


async def _judge_once(
    spec_dir: Path, project_dir: Path, prompt: str, verbose: bool
) -> tuple[dict[str, Any] | None, str, str]:
    """One independent judge call: session + verdicts.json validation (#649).

    Returns ``(doc, "", "")`` on success, or ``(None, phase, error)`` on any
    failure so the caller can count the call as a fail-closed deny vote
    without writing a terminal status per call.
    """
    verdicts_path = spec_dir / "findings" / "verdicts.json"
    verdicts_path.unlink(missing_ok=True)
    try:
        client = await _resolve_evaluator_client(spec_dir, project_dir)
        result = await _invoke_session(client, prompt, spec_dir, verbose)
    except Exception as exc:  # noqa: BLE001 — surface in status
        _eval_log.error("evaluator session raised: %s\n%s", exc, traceback.format_exc())
        return None, "evaluator_session_error", str(exc)[:500]
    # A guardrail halt or token ceiling stops the judge: whatever it wrote before
    # the stop is not a vote (fail-closed deny, like any other session error).
    info = result[2] if isinstance(result, tuple) and result[2:] else {}
    if isinstance(info, dict) and info.get("type") in {
        "guardrail_halt",
        "token_ceiling",
    }:
        return None, "evaluator_session_error", str(info.get("message", ""))[:500]
    ok, err, _count = _validate_verdicts(verdicts_path)
    if not ok:
        return None, "evaluator_invalid_verdicts", err
    try:
        doc = json.loads(verdicts_path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        return None, "evaluator_invalid_verdicts", f"verdicts.json unreadable: {exc}"
    if not isinstance(doc, dict):
        return None, "evaluator_invalid_verdicts", "verdicts.json root is not an object"
    doc = _keep_judge_opinion(doc)
    # The one-vote path reads the file again, so the file is cleaned too.
    verdicts_path.write_text(json.dumps(doc, indent=2))
    return doc, "", ""


_REPAIR_ROUNDS = 2  # per run, not per test


def _unstage(project_dir: Path, staged: str, source: str) -> None:
    """Remove the staged copy of a test that was just repaired.

    Left in place, the repaired file would be staged beside it under a new name.
    Only our own: untracked and still exactly what we staged.
    """
    from agents.nix_env import _git_tracks  # noqa: PLC0415

    path = Path(project_dir) / staged
    # The workspace is a fresh clone, so an untracked generated file there is ours.
    if (
        _git_tracks(Path(project_dir), staged) is not True
        and path.is_file()
        and path.read_text(errors="replace") == source
    ):
        # If this run did not stage it, restaging must not make it the run's.
        _record_if_new(Path(project_dir).resolve() / staged)
        path.unlink()


def _root_of(lane: str, project_dir: Path, subtask: Mapping[str, Any]) -> object:
    """What has to run again with a repaired file: its module, workspace or itself."""
    from agents.nix_env import _go_module_dir  # noqa: PLC0415
    from agents.nix_rust_lane import _cargo_crate_dir  # noqa: PLC0415

    rel = Path(subtask["files_to_create"][0])
    if lane == "jest":
        return rel
    find = _go_module_dir if lane == "go" else _cargo_crate_dir
    return find(project_dir, rel)


def _rerun_lane(  # noqa: PLR0913 - what a second lane run needs
    spec_dir: Path,
    project_dir: Path,
    bundles: list[EvaluatorSignals],
    lane: str,
    subs: list[dict[str, Any]],
    placed: dict[str, str],
) -> list[EvaluatorSignals]:
    """``bundles`` with those of ``subs`` measured again."""
    from agents.flaky_history import drop_last  # noqa: PLC0415

    # Only the last run of a test is its outcome in the history.
    ids = {st["id"] for st in subs}
    for b in bundles:
        if b.test_id in ids and b.flaky_history is not None:
            try:
                drop_last(_flaky_store(spec_dir), b.test_id)
            except Exception as exc:  # noqa: BLE001 - history is best-effort
                _eval_log.warning("flaky-history not corrected: %s", exc)
    again = _build_all_bundles(
        spec_dir,
        project_dir,
        [],
        [],
        [],
        subs if lane == "jest" else [],
        subs if lane == "go" else [],
        rust=subs if lane == "rust" else [],
        placed=placed,
    )
    fresh = {b.test_id: b for b in again}
    return [fresh.get(b.test_id, b) for b in bundles]


async def _repair_uncompilable(  # noqa: PLR0913 - what a second lane run needs
    spec_dir: Path,
    project_dir: Path,
    bundles: list[EvaluatorSignals],
    lanes: Mapping[str, list[dict[str, Any]]],
    placed: dict[str, str],
    *,
    verbose: bool,
) -> list[EvaluatorSignals]:
    """Send a generated test that does not build back to its author (#2052).

    ``lanes`` is ``{"go" | "rust" | "jest": subtasks}``. A module, workspace or
    JavaScript file with a repair runs again; nothing of its earlier run is kept.
    """
    from agents import gen_functional  # noqa: PLC0415 - lazy SDK import

    repairs: Counter[str] = Counter()
    originals: dict[str, tuple[str, str]] = {}  # test_id -> (file, before)
    for round_no in range(1, _REPAIR_ROUNDS + 1):
        broken = {
            b.test_id: b.stability.compiler_output
            for b in bundles
            if getattr(b.stability, "compiler_output", "")
        }
        todo = [
            (lane, st)
            for lane, subs in lanes.items()
            for st in subs
            if st["id"] in broken
        ]
        roots: dict[str, set[object]] = {}
        for i, (lane, st) in enumerate(todo, start=1):
            _write_status_patch(
                spec_dir,
                status="evaluating",
                phase=f"evaluator_repairing_{i}_of_{len(todo)}_round_{round_no}",
            )
            rel = Path(st["files_to_create"][0]).as_posix()
            source = (spec_dir / rel).read_text(errors="replace")
            if await gen_functional.repair_test(
                spec_dir, project_dir, st, broken[st["id"]], verbose=verbose
            ):
                repairs[st["id"]] += 1
                originals.setdefault(st["id"], (rel, source))
                roots.setdefault(lane, set()).add(_root_of(lane, project_dir, st))
                if lane != "jest":  # the Jest lane stages and removes its own
                    _unstage(project_dir, placed.get(rel, rel), source)
        for lane, changed in sorted(roots.items()):
            _write_status_patch(  # also moves updated_at, so it is not taken for stuck
                spec_dir,
                status="evaluating",
                phase=f"evaluator_rerunning_repaired_{lane}_round_{round_no}",
            )
            subs = [
                st for st in lanes[lane] if _root_of(lane, project_dir, st) in changed
            ]
            bundles = _rerun_lane(spec_dir, project_dir, bundles, lane, subs, placed)
    return [
        replace(
            b,
            repairs=repairs[b.test_id],
            repair_diff=_repair_diff(
                originals[b.test_id][0],
                originals[b.test_id][1],
                (spec_dir / originals[b.test_id][0]).read_text(errors="replace"),
            ),
        )
        if repairs[b.test_id]
        else b
        for b in bundles
    ]


def _repair_diff(rel: str, before: str, after: str) -> str:
    lines = difflib.unified_diff(
        before.splitlines(), after.splitlines(), rel, rel, lineterm=""
    )
    return "\n".join(lines)


async def _collect_judge_docs(
    spec_dir: Path, project_dir: Path, prompt: str, verbose: bool, n: int
) -> tuple[list[dict[str, Any] | None], tuple[str, str] | None]:
    """Run ``n`` independent judge calls; keep per-call docs + first failure."""
    docs: list[dict[str, Any] | None] = []
    first_failure: tuple[str, str] | None = None
    for i in range(n):
        doc, fail_phase, fail_err = await _judge_once(
            spec_dir, project_dir, prompt, verbose
        )
        docs.append(doc)
        if doc is None:
            # A refused answer is not read by a later step either.
            (spec_dir / "findings" / "verdicts.json").unlink(missing_ok=True)
            first_failure = first_failure or (fail_phase, fail_err)
        elif n > 1:
            # Per-call audit trail (verdicts.json itself is cleared per call).
            (spec_dir / "findings" / f"verdicts.vote{i}.json").write_text(
                json.dumps(doc, indent=2)
            )
    return docs, first_failure


def _entry_for(doc: dict[str, Any] | None, test_id: str) -> dict[str, Any] | None:
    """Find one test's verdict entry in a judge run's doc (None-tolerant)."""
    verdicts = (doc or {}).get("verdicts")
    if not isinstance(verdicts, list):
        return None
    for v in verdicts:
        if isinstance(v, dict) and v.get("test_id") == test_id:
            return v
    return None


def _voted_test_ids(
    docs: list[dict[str, Any] | None], catalog: Iterable[str] = ()
) -> list[str]:
    """Ids to vote on: the generated-test CATALOG first, then judge extras.

    Seeding from ``catalog`` (the test ids the generator actually produced) is
    what makes the fail-closed promise hold. Taking the union of judge output
    alone means a test that EVERY judge omitted — the common LLM truncation
    failure on a long verdict list — is simply absent from the merged doc: no
    vote is taken, and the run reports a clean pass over the tests that
    survived. Judge-only ids are still kept (appended), so an id the catalog
    does not know about is reported rather than dropped.
    """
    order: list[str] = []
    for seeded in catalog:
        if isinstance(seeded, str) and seeded and seeded not in order:
            order.append(seeded)
    for doc in docs:
        verdicts = (doc or {}).get("verdicts")
        for v in verdicts if isinstance(verdicts, list) else []:
            tid = v.get("test_id") if isinstance(v, dict) else None
            if isinstance(tid, str) and tid and tid not in order:
                order.append(tid)
    return order


def _unjudged_entry(test_id: str, test_file: str | None) -> dict[str, Any]:
    """The verdict entry for a generated test NO judge call returned (#649).

    Distinguishable from a judged reject on sight: ``judged`` is False and the
    reason says the verdict was never taken, so a reviewer cannot read this as
    a considered rejection — or, worse, miss it as a silent pass.
    """
    entry: dict[str, Any] = {"test_id": test_id, "verdict": "reject", "judged": False}
    set_system_reasons(
        entry,
        [
            "no judge call returned a verdict for this generated test "
            "(all calls omitted it); an unjudged test casts a fail-closed "
            "reject vote rather than dropping out of the merged verdicts"
        ],
    )
    if test_file:
        entry["test_file"] = test_file
    return entry


async def _merge_voted_verdicts(
    docs: list[dict[str, Any] | None],
    catalog: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Merge N judge runs into one verdicts doc via per-test majority vote (#649).

    A run that crashed/was invalid (``None`` doc) or is simply missing a test
    casts a fail-closed reject vote for that test. ``catalog`` maps every
    GENERATED test id to its file: the vote is taken over those ids, so a test
    every judge omitted votes reject (see :func:`_unjudged_entry`) instead of
    vanishing. Each merged entry carries a
    ``vote`` block (all votes, split, dissent with the dissenter's reasons);
    the doc carries a ``verdict_vote`` split summary for calibration.
    Returns ``(merged_doc, vote_summary)``.
    """
    base = next(d for d in docs if d is not None)

    async def _replay(i: int) -> dict[str, Any] | None:
        return docs[i]

    catalog = catalog or {}
    order = _voted_test_ids(docs, catalog)
    merged: list[dict[str, Any]] = []
    splits: Counter[str] = Counter()
    for tid in order:

        def _extract(doc: dict[str, Any] | None, _tid: str = tid) -> str | None:
            entry = _entry_for(doc, _tid)
            value = entry.get("verdict") if entry else None
            return value if isinstance(value, str) else None

        result = await majority_vote(_replay, _extract, n=len(docs))
        splits[result.split] += 1
        # Prefer a majority voter's entry for the payload; fall back to any
        # run that produced the test (a crash-driven reject majority may have
        # no entry of its own).
        entry: dict[str, Any] | None = None
        for i, vote in enumerate(result.votes):
            candidate = _entry_for(docs[i], tid)
            if vote == result.majority and candidate is not None:
                entry = dict(candidate)
                break
        if entry is None:
            found = next((e for e in (_entry_for(d, tid) for d in docs) if e), None)
            entry = (
                dict(found)
                if found is not None
                else _unjudged_entry(tid, catalog.get(tid))
            )
        if entry.get("verdict") != result.majority:
            add_system_reason(
                entry,
                f"majority vote {result.split}: {result.majority} overrides this "
                f"entry's own judge call ({entry.get('verdict')}); crashed or "
                "missing votes count as reject (fail-closed)",
            )
            entry["verdict"] = result.majority
        said = [(_entry_for(d, tid) or {}).get("verdict") for d in docs]
        missing = not all(said)
        if (
            missing
            and result.majority == "reject"
            and said.count("reject") * 2 <= len(said)
        ):
            entry["crash_driven"] = True
        entry["vote"] = {
            "votes": list(result.votes),
            "split": result.split,
            "dissent": [
                {
                    "call": i,
                    "verdict": result.votes[i],
                    "reasons": (_entry_for(docs[i], tid) or {}).get("reasons"),
                }
                for i in result.dissent
            ],
        }
        merged.append(entry)

    doc = dict(base)
    doc["verdicts"] = merged
    contested = sum(c for s, c in splits.items() if not s.endswith("-0"))
    summary: dict[str, Any] = {
        "calls": len(docs),
        "failed_calls": sum(1 for d in docs if d is None),
        "tests": len(order),
        "unjudged": sum(1 for e in merged if e.get("judged") is False),
        "splits": dict(splits),
        "split_rate": round(contested / len(order), 2) if order else 0.0,
    }
    doc["verdict_vote"] = summary
    return doc, summary


_NO_MUTATION_STEP = "no such step for this language"


def _recorded_signals(spec_dir: Path, bundle: EvaluatorSignals) -> dict[str, Any]:
    """The run signals recorded for one test; "not_run" or None with no record."""
    signals: dict[str, Any] = {}
    for name in ("stability", "mutation"):
        result = getattr(bundle, name, None)
        signals[name] = result.verdict.value if result else "not_run"
    if not (getattr(bundle, "mutation_step", True) or bundle.mutation):
        signals["mutation_reason"] = _NO_MUTATION_STEP
    covered, delta_pct = _measured_coverage(
        spec_dir, bundle.test_id, Path(bundle.test_file).stem
    )
    signals["coverage_new_lines"] = covered
    signals["coverage_delta_pct"] = delta_pct
    lint = getattr(bundle, "lint_promotion", None)
    if lint is not None:
        signals["lint_promotion"] = lint.summary()
    parity = getattr(bundle, "ci_parity", None)
    if parity is not None:
        signals["ci_parity"] = parity.status
    return signals


def _keep_generated_tests(
    spec_dir: Path, doc: dict[str, Any], bundles: list[EvaluatorSignals]
) -> None:
    """Give each judge row its generated test's id; remove a row that has none.

    Before the vote and before the stamp, so an invented test is counted in
    neither, and a paraphrased id is not voted on as a second test (Factory#3985).
    """
    ids = {b.test_id for b in bundles}
    plan = _read_plan(spec_dir) or {}
    rows: list[dict[str, Any]] = []
    for v in doc.get("verdicts") or []:
        if not isinstance(v, dict):
            continue
        test_id = v.get("test_id")
        if not isinstance(test_id, str) or test_id not in ids:
            # A paraphrased id still finds its subtask (#1258).
            v["test_id"] = str((_resolve_subtask(plan, v) or {}).get("id"))
        if v["test_id"] not in ids:
            _eval_log.warning("verdict %r names no generated test; removed", test_id)
            continue
        rows.append(v)
    doc["verdicts"] = rows


def _stamp_measured_signals(
    spec_dir: Path, doc: dict[str, Any], bundles: list[EvaluatorSignals]
) -> None:
    """Add to each judge row what was recorded about its test (Factory#3985).

    An accept with no recorded stable run becomes a flag.
    """
    _keep_generated_tests(spec_dir, doc, bundles)
    by_id = {b.test_id: b for b in bundles}
    plan = _read_plan(spec_dir) or {}
    for v in doc["verdicts"]:
        subtask = _resolve_subtask(plan, v) or {}
        bundle = by_id[v["test_id"]]
        path = Path(bundle.test_file)
        if path.is_relative_to(spec_dir):
            path = path.relative_to(spec_dir)
        v["test_file"] = path.as_posix()
        v.pop("not_committed", None)  # only a measured reason holds a file back
        for key in ("rationale", "framework", "language"):
            if subtask.get(key):
                v[key] = subtask[key]
        signals = v["signals_summary"] = _recorded_signals(spec_dir, bundle)
        if v.get("verdict") == "accept" and signals["stability"] != "stable":
            v["verdict"] = "flag"
            add_system_reason(
                v,
                f"no stable run recorded (stability={signals['stability']}): "
                "accept lowered to flag",
            )
        error = str(getattr(bundle.stability, "error_message", None) or "")
        _, held, why = error.partition(": did not run: ")
        if error.startswith(NOT_RUN) and held:
            # #2050: a file that does not compile or has no place is never committed.
            v["verdict"] = "not_run"
            v["not_committed"] = f"did not run: {why}"
            add_system_reason(v, error)
        elif error.startswith(NOT_RUN):
            # #1929: neither a pass nor a product fault; say why it did not run.
            v["verdict"] = "flag"
            add_system_reason(v, error)
        else:
            _hold_back_bad_test(v, bundle)
            _name_runner_error(v, bundle)
        if note := getattr(bundle, "lane_note", ""):
            add_system_reason(v, note)
        if done := getattr(bundle, "repairs", 0):
            add_system_reason(v, f"repaired {done} time(s) because it did not compile")
        if subtask.get("lane") == "api" and _passed_then_failed(bundle.stability):
            add_system_reason(
                v,
                "passed run 1 and failed a later run against the same service. "
                "Possible causes: data the earlier run left in shared state (test "
                "not isolated), a product fault on a repeated call, a degraded "
                "service, or timing",
            )


def _hold_back_bad_test(row: dict[str, Any], bundle: EvaluatorSignals) -> None:
    """A test that would break the project's own run or build (#2057)."""
    if row.get("verdict") not in ("accept", "flag"):
        return
    if getattr(bundle.stability, "never_passed", False):
        row["verdict"] = "reject"
        add_system_reason(row, "failed in every run")
    elif said := getattr(bundle.stability, "compiler_output", ""):
        row["not_committed"] = f"type error: {said.splitlines()[0][:300]}"
        add_system_reason(row, row["not_committed"])


def _name_runner_error(row: dict[str, Any], bundle: EvaluatorSignals) -> None:
    """A runner that refused to run records no run output, so the row says why."""
    said = getattr(bundle.stability, "error_message", None)
    if said and bundle.stability.verdict == StabilityVerdict.ERROR:
        add_system_reason(row, scrub_log_text(str(said))[:500])


def _passed_then_failed(stability: Any) -> bool:
    """Passed, then kept failing with no lost connection seen (#1632).

    Left-over data does not go away, so a recovery is not this signature. A cut-off
    run also has code 1, so each failing run must show a pytest result.
    """
    if getattr(stability, "verdict", None) != StabilityVerdict.FLAKY:
        return False  # a runner error after two runs is not a measured pattern
    runs = stability.runs
    codes = [r.returncode for r in runs]
    if codes != sorted(codes) or set(codes) != {0, 1}:
        return False
    failed = [f"{r.stdout_tail}\n{r.stderr_tail}" for r in runs if r.returncode]
    return all(
        _PYTEST_FAILED_RE.search(out)
        and not any(marker in out for marker in _CONNECTION_LOST_MARKERS)
        for out in failed
    )


_PYTEST_FAILED_RE = re.compile(r"\b[1-9]\d* (failed|errors?)\b")
# httpx and requests exception names; a bare "Timeout" would also hide real failures.
_CONNECTION_LOST_MARKERS = (
    "ConnectError",
    "ConnectionError",
    "ConnectTimeout",
    "ReadTimeout",
    "RemoteProtocolError",
    "Connection refused",
    "Connection reset",
)


def _enrich_evaluator_verdicts(
    spec_dir: Path,
    doc: dict[str, Any],
    bundles: list[EvaluatorSignals],
    *,
    strict: bool = False,
) -> None:
    """Apply the same deterministic confidence and scope to either vote."""
    from agents.confidence import enrich_verdicts  # noqa: PLC0415 - lazy by design

    flaky_by_test_id = {}
    # Deterministic import-vs-assertion classification for a
    # consistent_fail (#629) — fixes the `reasons` narrative regardless
    # of what the judge LLM guessed. Only populated when stability
    # actually ran and landed on CONSISTENT_FAIL.
    failure_kind_by_test_id = {}
    for b in bundles:
        fh = getattr(b, "flaky_history", None)
        if fh is not None:
            try:
                flaky_by_test_id[b.test_id] = fh.as_dict()
            except Exception:
                if strict:
                    raise
                _eval_log.debug(
                    "evaluator: skipping malformed flaky_history for %s",
                    b.test_id,
                    exc_info=True,
                )
        stability = getattr(b, "stability", None)
        failure_kind = getattr(stability, "failure_kind", None) if stability else None
        if failure_kind is not None:
            failure_kind_by_test_id[b.test_id] = {
                "failure_kind": failure_kind,
                "ran_and_failed": getattr(stability, "ran_and_failed", False),
                "rerun_count": getattr(stability, "rerun_count", 3),
                # The underlying exception line (#892) — so the reason names
                # the missing module instead of just its bucket.
                "failure_detail": getattr(stability, "failure_detail", None),
                # pytest exit 2 = collection error: the test never executed.
                "returncode": getattr(
                    getattr(stability, "runs", [None])[0], "returncode", None
                ),
            }
    _stamp_measured_signals(spec_dir, doc, bundles)
    enrich_verdicts(doc, flaky_by_test_id, failure_kind_by_test_id)
    # Quote the failing run beside the rationale (#1610). After
    # enrich_verdicts: the #629 classifier replaces a row's reasons.
    try:
        by_id = {b.test_id: b for b in bundles}
        for v in doc.get("verdicts") or []:
            if not isinstance(v, dict) or not isinstance(v.get("test_id"), str):
                continue
            excerpt = _failing_output_excerpt(
                getattr(by_id.get(v["test_id"]), "stability", None)
            )
            if excerpt is not None:
                add_system_reason(v, f"failing run output: {excerpt}")
    except Exception as exc:
        if strict:
            raise
        _eval_log.warning("failing output excerpt skipped: %s", exc)
    # Honor the RFC-0002 contract execution scope (#247): record declared
    # coverage_target / mutation_scope / security_scope into the run output.
    try:
        from agents.contract_scope import apply_execution_scope  # noqa: PLC0415
        from agents.task_contract import read_tfactory_profile  # noqa: PLC0415

        apply_execution_scope(doc, read_tfactory_profile(spec_dir))
    except Exception as exc:
        if strict:
            raise
        _eval_log.warning("contract scope skipped: %s", exc)


def _git_head(project_dir: Path) -> str | None:
    _repo, commit = committed_env.origin(project_dir)
    if commit is not None:
        return commit
    try:
        result = subprocess.run(  # noqa: S603 - fixed argv for a local read
            ["git", "-C", str(project_dir), "rev-parse", "HEAD"],  # noqa: S607
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
        return result.stdout.strip() or None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


_CheckoutSnapshot = list[tuple[Path, bytes, str | None]]


def _checkout_path_hash(path: Path) -> str | None:
    if path.parent.resolve() != path.parent:
        return None  # A tracked path can disappear behind a parent symlink.
    try:
        mode = path.lstat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return None  # Git reports deleted paths too.
    if stat.S_ISLNK(mode):
        return hashlib.sha256(os.fsencode(path.readlink())).hexdigest()
    if not stat.S_ISREG(mode):
        raise ValueError("cannot hash checkout entry")
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _checkout_snapshot(
    project_dir: Path, excluded: Iterable[Path] = ()
) -> _CheckoutSnapshot | None:
    try:
        root = project_dir.resolve()
        # TFactory's own state (spec workspace, status.json, findings) is not product.
        state_dir = root / ".tfactory"
        # Nor are the reports the lanes write there, unless the product tracks them.
        reports = {
            root / _GOTEST_STAGE / name
            for name in ("junit.xml", "cover.out", "coverage.xml")
        } | {root / stage / "junit.xml" for stage in (_MAVEN_STAGE, _GRADLE_STAGE)}
        if committed_env.origin(root)[1] is not None:  # no git there: every file
            return [
                (path, b"", _checkout_path_hash(path))
                for path in sorted(root.rglob("*"))
                if (path.is_symlink() or not path.is_dir())
                and path not in excluded
                and path not in reports
                and not path.is_relative_to(state_dir)
            ]
        result = subprocess.run(  # noqa: S603 - fixed argv for a local read
            [  # noqa: S607 - use Git from PATH, as in _git_head
                "git",
                "-C",
                str(root),
                "status",
                "--porcelain",
                "--untracked-files=all",
                "-z",
                # Report both sides of renames independently for path filtering.
                "--no-renames",
            ],
            capture_output=True,
            check=True,
            timeout=30,
        )
        snapshot: _CheckoutSnapshot = []
        for entry in result.stdout.split(b"\0")[:-1]:
            path = root / os.fsdecode(entry[3:])
            if entry[:2] == b"??" and path in reports:
                continue
            if path not in excluded and not path.is_relative_to(state_dir):
                snapshot.append((path, entry[:2], _checkout_path_hash(path)))
        return snapshot
    except (OSError, subprocess.SubprocessError, ValueError, RuntimeError):
        return None


def _mark_checkout_changes(
    project_dir: Path,
    before: _CheckoutSnapshot | None,
    excluded: set[Path],
    attempted: bool,
    entries: list[dict[str, Any]],
) -> bool:
    if not attempted or before is None:
        return False
    if _checkout_snapshot(project_dir, excluded) == [
        entry for entry in before if entry[0] not in excluded
    ]:
        return False
    for entry in entries:
        entry["reason"] = "checkout_changed"
    return True


def _prepare_replacement(
    spec_dir: Path,
    subtask: dict[str, Any],
    candidate: regeneration.Candidate,
    row: dict[str, Any],
    sources: dict[str, str] | None = None,
) -> tuple[Path, str] | None:
    from agents import gen_functional  # noqa: PLC0415 - lazy SDK import

    files = subtask.get("files_to_create")
    if (
        subtask.get("source_suite") is not None
        or not isinstance(files, list)
        or not files
        or not isinstance(files[0], str)
    ):
        return None
    replacement = spec_dir / gen_functional._regenerated_test_path(Path(files[0]))
    root = spec_dir.resolve()
    reserved = {ref["path"] for ref in required_suites(spec_dir).values()}
    if not replacement.parent.resolve().is_relative_to(
        root
    ) or generated_path_conflicts(
        replacement.relative_to(spec_dir).as_posix(),
        reserved,
        spec_dir,
        spec_dir,
    ):
        return None
    replacement.unlink(missing_ok=True)

    source = "(source unavailable)"
    original = (spec_dir / (row.get("test_file") or files[0])).resolve()
    if original.is_relative_to(root) and original == (spec_dir / files[0]).resolve():
        with contextlib.suppress(FileNotFoundError):
            source = original.read_text()
            if sources is not None:  # what a rewrite has to keep (#2054)
                sources[candidate.test_id] = source
    criterion = candidate.ac_text or (
        subtask.get("criterion")
        or subtask.get("rationale")
        or subtask.get("description")
    )
    quote = f"Quoted AC: {candidate.quoted_ac}\n" if candidate.quoted_ac else ""
    contradiction = candidate.reason_kind == regeneration.REASON_SPEC_CONTRADICTION
    fault = candidate.reason_kind == regeneration.REASON_TEST_FAULT
    note = row.get("semantic_notes")
    judge_note = (
        f"Judge's note: {' '.join(note.split())[:500]}\n"
        if contradiction and isinstance(note, str) and note.strip()
        else ""
    )
    instruction = (
        "The original asserted an expectation that contradicts the quoted criterion; "
        "correct or drop that expectation and keep the rest. "
        if contradiction
        else "The test itself is at fault. Change only how it sets up, waits, "
        "selects or runs; keep every test name and every assertion as written.\n"
        f"{candidate.fault}\n"
        if fault
        else "Assert the acceptance criterion's behaviour fully, including ordering "
        "and edge cases targeted by the original. "
    )
    if replacement.suffix == ".go":
        instruction += (
            "The original stays in the package. Keep its names all the same: "
            "TFactory renames what clashes when it runs the new file. "
        )
    elif replacement.suffix in (".java", ".kt"):
        instruction += (
            f"The original stays in the build: name the class {replacement.stem}, "
            "and nest any other type or give it a name the original does not use. "
        )
    brief = (
        f"Regenerate {candidate.test_id}. Reason kind: {candidate.reason_kind}\n"
        f"Rejection reasons: {json.dumps(row.get('reasons'))}\n"
        f"{quote}Acceptance criterion: {criterion}\n"
        f"{judge_note}{instruction}Never weaken an expectation "
        "to make the test pass.\n\n"
        f"Original test source:\n{source}"
    )
    return replacement, brief


def _archive_first_pass_votes(findings: Path, n: int) -> None:
    for i in range(n):
        current = findings / f"verdicts.vote{i}.json"
        archived = findings / f"verdicts.pass1.vote{i}.json"
        archived.unlink(missing_ok=True)
        if current.exists():
            current.rename(archived)


def _replacement_prompt(
    spec_dir: Path,
    project_dir: Path,
    bundles: list[EvaluatorSignals],
    entries: list[dict[str, Any]],
) -> str:
    from prompts_pkg.prompts import get_tfactory_evaluator_prompt  # noqa: PLC0415

    context = []
    for entry in entries:
        item = {
            "replacement_id": entry["replacement_id"],
            "original_id": entry["original"]["test_id"],
            "original_test_file": entry["original"].get("test_file"),
        }
        if entry["reason_kind"] == regeneration.REASON_SPEC_CONTRADICTION:
            item["reason_kind"] = entry["reason_kind"]
        else:
            item["rejection_reasons"] = entry["original"].get("reasons")
            if "quoted_ac" in entry:
                item["quoted_ac"] = entry["quoted_ac"]
        if entry.get("split_evidence"):
            item["requires_criterion_quote"] = True
        context.append(item)
    instruction = (
        "Each listed test replaces a previously rejected test. A replacement "
        "must assert the originally targeted behaviour at least as strongly "
        "as the original. Accept only then, otherwise reject.\n"
    )
    if any(e["reason_kind"] == regeneration.REASON_SPEC_CONTRADICTION for e in entries):
        quality_instruction = instruction.replace(
            "Each listed test replaces", "Each test_quality replacement replaces"
        ).replace("A replacement must assert", "A test_quality replacement must assert")
        instruction = (
            "Judge each spec_contradiction replacement on its own against the acceptance criteria. "
            "It may omit or correct an expectation of the original that contradicts a criterion; "
            "it must still assert every other behaviour the original targeted.\n"
        ) + (
            quality_instruction
            if any(
                e["reason_kind"] != regeneration.REASON_SPEC_CONTRADICTION
                for e in entries
            )
            else ""
        )
    if any(e.get("split_evidence") for e in entries):
        instruction += (
            "For replacements marked requires_criterion_quote, identify the acceptance "
            'criterion independently. On accept, include "acceptance_criterion": '
            '"<verbatim excerpt of the criterion actually asserted>" in the verdict.\n'
        )
    return (
        get_tfactory_evaluator_prompt(spec_dir, project_dir, bundles)
        + "\n\n## REPLACEMENTS\n"
        + instruction
        + json.dumps(context, indent=2)
    )


async def _judge_replacements(  # noqa: PLR0913 - vote and enrichment share the evidence
    spec_dir: Path,
    project_dir: Path,
    bundles: list[EvaluatorSignals],
    entries: list[dict[str, Any]],
    verbose: bool,
    n: int,
) -> tuple[dict[str, Any] | None, list[dict[str, Any] | None]]:
    prompt = _replacement_prompt(spec_dir, project_dir, bundles, entries)
    _archive_first_pass_votes(spec_dir / "findings", n)
    docs, _ = await _collect_judge_docs(spec_dir, project_dir, prompt, verbose, n)
    if all(doc is None for doc in docs):
        return None, docs
    doc: dict[str, Any] | None
    if n > 1:
        for answer in filter(None, docs):
            _keep_generated_tests(spec_dir, answer, bundles)
        doc, _summary = await _merge_voted_verdicts(
            docs, {b.test_id: str(b.test_file) for b in bundles}
        )
    else:
        doc = docs[0]
    if doc is not None:
        _enrich_evaluator_verdicts(spec_dir, doc, bundles, strict=True)
    return doc, docs


def _jvm_fault_refusal(
    candidate: regeneration.Candidate, subtask: dict[str, Any]
) -> str | None:
    """Why a faulty Java or Kotlin test is not rewritten, or None (#2067): text
    comparisons of the rewrite let weaker ones through."""
    if candidate.reason_kind != regeneration.REASON_TEST_FAULT or not any(
        str(f).endswith((".java", ".kt")) for f in subtask.get("files_to_create") or []
    ):
        return None
    return (
        "TFactory cannot prove that a Java/Kotlin rewrite still checks the same thing"
    )


def _planned_criterion(spec_dir: Path, subtask: dict[str, Any]) -> str | None:
    intake = spec_dir / "context" / "aifactory_spec.md"
    return regeneration.planned_criterion(
        subtask,
        intake.read_text() if intake.is_file() else "",
        [text for _, text in approved_criteria(spec_dir)],
    )


async def _collect_replacements(  # noqa: PLR0913 - track paths before generation awaits
    spec_dir: Path,
    project_dir: Path,
    doc: dict[str, Any],
    eligible: list[regeneration.Candidate],
    verbose: bool,
    attempted: dict[Path, dict[str, Any]],
    sources: dict[str, str],
) -> tuple[
    list[dict[str, Any]],
    list[tuple[GeneratedTest, dict[str, Any], str | None]],
    str | None,
    _CheckoutSnapshot | None,
]:
    from agents import gen_functional  # noqa: PLC0415 - lazy SDK import

    plan = _read_plan(spec_dir) or {}
    head = _git_head(project_dir)
    checkout = _checkout_snapshot(project_dir) if head is not None else None
    cap = regeneration.MAX_REGENERATIONS_PER_RUN
    entries: list[dict[str, Any]] = []
    generated: list[tuple[GeneratedTest, dict[str, Any], str | None]] = []
    for i, candidate in enumerate(eligible, start=1):
        row = _entry_for(doc, candidate.test_id)
        if row is None or row.get("verdict") != "reject":
            raise ValueError(f"ambiguous original reject for {candidate.test_id}")
        entry: dict[str, Any] = {
            "original": dict(row),
            "reason_kind": candidate.reason_kind,
            "replacement_id": None,
            "outcome": "kept_reject",
        }
        if candidate.quoted_ac is not None:
            entry["quoted_ac"] = candidate.quoted_ac
        if candidate.split_evidence:
            entry["split_evidence"] = True
            entry["criterion"] = candidate.ac_text
        entries.append(entry)
        if head is None:
            entry["reason"] = "git HEAD unreadable"
            continue
        if checkout is None:
            entry["reason"] = "git checkout unreadable"
            continue
        if i > cap:
            entry["reason"] = f"over the per-run regeneration cap ({cap})"
            continue
        subtask = _resolve_subtask(plan, row)
        if subtask is None or (why := _jvm_fault_refusal(candidate, subtask)):
            entry["reason"] = "original subtask missing" if subtask is None else why
            continue
        entry["planned_criterion"] = _planned_criterion(spec_dir, subtask)
        _write_status_patch(
            spec_dir,
            status="evaluating",
            phase=f"evaluator_regenerating_{i}_of_{min(cap, len(eligible))}",
        )
        prepared = _prepare_replacement(spec_dir, subtask, candidate, row, sources)
        if prepared is None:
            entry["reason"] = "original test path unavailable"
            continue
        replacement, brief = prepared
        if replacement in attempted:
            raise ValueError(f"duplicate replacement path for {candidate.test_id}")
        attempted[replacement] = entry
        gen = await gen_functional.regenerate_test(
            spec_dir, subtask, brief, project_dir=project_dir, verbose=verbose
        )
        if gen is None:
            entry["reason"] = "no replacement generated"
            continue
        if (
            gen.test_id != f"{candidate.test_id}{gen_functional.REGEN_SUFFIX}"
            or spec_dir / gen.test_file != replacement
            or replacement.is_symlink()
            or not replacement.is_file()
        ):
            raise ValueError(f"invalid replacement for {candidate.test_id}")
        entry["replacement_id"] = gen.test_id
        generated.append((gen, entry, subtask.get("lane")))
    return entries, generated, head, checkout


def _merge_replacement_rows(  # noqa: PLR0913 - compare verdicts to independent evidence
    spec_dir: Path,
    final_rows: list[dict[str, Any]],
    generated: list[tuple[GeneratedTest, dict[str, Any], str | None]],
    bundles: list[EvaluatorSignals],
    second: dict[str, Any] | None,
    *,
    docs2: Sequence[dict[str, Any] | None] = (),
    approved_ac: Sequence[str] = (),
    sources: Mapping[str, str] | None = None,
) -> None:
    by_id = {bundle.test_id: bundle for bundle in bundles}
    for gen, entry, lane in generated:
        bundle = by_id.get(gen.test_id)
        row = _entry_for(second, gen.test_id)
        if bundle is None:
            entry["reason"] = "replacement bundle missing"
            continue
        if second is None:
            entry["reason"] = "replacement vote failed"
            continue
        if row is None or row.get("judged") is False:
            entry["reason"] = "replacement verdict missing"
            continue
        if not (spec_dir / gen.test_file).is_file():
            entry["reason"] = "a selected replacement is missing"
            continue
        counts, cap_at_flag, reason = regeneration.replacement_gate(row, bundle, lane)
        entry["reason"] = reason
        if not counts:
            continue
        if entry["reason_kind"] == regeneration.REASON_TEST_FAULT:
            refusal = regeneration.fault_rewrite_refusal(
                row,
                (sources or {}).get(entry["original"]["test_id"]),
                spec_dir / gen.test_file,
                docs2,
            )
            if refusal is not None:
                entry["reason"] = refusal
                continue
        if entry.get("split_evidence"):
            quote = regeneration.split_replacement_quote(
                gen.test_id,
                docs2,
                approved_ac,
                {entry["criterion"], entry.get("planned_criterion")},
            )
            if row.get("verdict") != "accept" or cap_at_flag or quote is None:
                entry["reason"] = (
                    "replacement lacked fresh accepts on one criterion: the "
                    "contradicted one or the one the test was planned for"
                )
                continue
            entry["replacement_quote"] = quote
        replacement = dict(
            row,
            test_id=gen.test_id,
            test_file=gen.test_file,
            lane=lane,
            regenerated_from=entry["original"]["test_id"],
        )
        if cap_at_flag and replacement["verdict"] == "accept":
            replacement["verdict"] = "flag"
            add_system_reason(replacement, reason)
        final_rows.remove(entry["original"])
        final_rows.append(replacement)
        entry["outcome"] = "replaced"


def _plan_row(row: dict[str, Any]) -> dict[str, Any]:
    """A replacement row resolves to its plan subtask through its original ID."""
    origin = row.get("regenerated_from")
    return {"test_id": origin} if isinstance(origin, str) and origin else row


def _discard_confirmed_contradictions(  # noqa: PLR0913 - evidence from both passes
    spec_dir: Path,
    final_rows: list[dict[str, Any]],
    generated: list[tuple[GeneratedTest, dict[str, Any], str | None]],
    replacements: list[EvaluatorSignals],
    second: dict[str, Any] | None,
    docs2: list[dict[str, Any] | None],
    ac_texts: list[str],
    ac_by_id: dict[str, str | None],
    n: int,
) -> None:
    if second is None or min(n, len(docs2)) < regeneration.MIN_DISCARD_VOTES:
        return
    plan = _read_plan(spec_dir) or {}
    by_id = {bundle.test_id: bundle for bundle in replacements}
    for gen, entry, _ in generated:
        replacement_id = entry.get("replacement_id")
        if (
            entry.get("reason_kind") != regeneration.REASON_SPEC_CONTRADICTION
            or entry.get("split_evidence")
            or entry.get("outcome") != "kept_reject"
            or not isinstance(replacement_id, str)
            or not replacement_id
        ):
            continue
        row = _entry_for(second, replacement_id)
        bundle = by_id.get(replacement_id)
        stability = getattr(bundle, "stability", None)
        verdict = getattr(stability, "verdict", None)
        if (
            row is None
            or row.get("judged") is False
            or row.get("verdict") != "reject"
            or getattr(verdict, "value", verdict) != "consistent_fail"
            or getattr(stability, "failure_kind", None) != "assertion"
            or not (spec_dir / gen.test_file).is_file()
        ):
            continue
        ac_text = regeneration.confirmed_contradiction(replacement_id, docs2, ac_texts)
        if ac_text is None or regeneration.normalize_quote(
            ac_text
        ) != regeneration.normalize_quote(
            ac_by_id.get(entry["original"].get("test_id"))
        ):
            continue
        original = entry["original"]
        subtask = _resolve_subtask(plan, original)
        phase = next(
            (
                phase
                for phase in plan.get("phases") or []
                if isinstance(phase, dict)
                and subtask is not None
                and any(st is subtask for st in phase.get("subtasks") or [])
            ),
            None,
        )
        original_id = original.get("test_id")
        others = [row for row in final_rows if row.get("test_id") != original_id]
        if phase is None or not any(
            row.get("verdict") in ("accept", "flag")
            and (resolved := _resolve_subtask(plan, _plan_row(row))) is not None
            and any(st is resolved for st in phase.get("subtasks") or [])
            for row in others
        ):
            continue
        if not any(row.get("verdict") == "accept" for row in others):
            continue
        final_rows.remove(original)
        entry["outcome"] = "discarded"
        entry["reason"] = (
            "original and replacement both contradict the quoted criterion"
        )
        entry["replacement_quote"] = ac_text


def _replacement_bundles(
    spec_dir: Path,
    project_dir: Path,
    generated: list[tuple[GeneratedTest, dict[str, Any], str | None]],
    staged_tests: set[Path],
) -> tuple[list[EvaluatorSignals], list[dict[str, Any]]]:
    """Run the rewrites of every lane but the browser's, whose subtasks come back."""
    mini_plan = {"phases": [{"subtasks": [gen.subtask for gen, _, _ in generated]}]}
    browser = _completed_browser_subtasks(mini_plan)
    if len(browser) == len(generated):
        return [], browser
    bundles = _build_all_bundles(
        spec_dir,
        project_dir,
        _completed_functional_subtasks(mini_plan),
        [],  # after the checkout check: that lane writes into it
        _completed_api_subtasks(mini_plan),
        _completed_jest_subtasks(mini_plan),
        _completed_go_subtasks(mini_plan),
        _completed_kotlin_subtasks(mini_plan),
        _completed_java_subtasks(mini_plan),
        _completed_shell_subtasks(mini_plan),
        _completed_rust_subtasks(mini_plan),
        staged_tests=staged_tests,
    )
    return bundles, browser


def _rerun_browser_lane(
    spec_dir: Path,
    project_dir: Path,
    subtasks: list[dict[str, Any]],
    staged_tests: set[Path],
) -> list[EvaluatorSignals]:
    """Run rewritten browser tests in their own lane, with the app started (#2054).

    Only the rewrites run, and their evidence has its own folder: what the first
    run left stays where it is.
    """
    if not subtasks:
        return []
    from agents.nix_env import run_browser_evidence  # noqa: PLC0415

    findings = spec_dir / "findings" / "browser_rerun"
    shutil.rmtree(findings, ignore_errors=True)
    only = {spec_dir / st["files_to_create"][0] for st in subtasks}
    try:
        run_browser_evidence(spec_dir, project_dir, rerun=(findings, only))
    except Exception as exc:  # noqa: BLE001 - no result keeps the rejection
        _eval_log.warning("browser rerun failed: %s", exc)
    return _build_all_bundles(
        spec_dir,
        project_dir,
        [],
        subtasks,
        [],
        [],
        [],
        [],
        [],
        [],
        [],
        staged_tests=staged_tests,
        browser_findings=findings,
    )


def _with_rewrite_diffs(
    spec_dir: Path,
    bundles: list[EvaluatorSignals],
    generated: list[tuple[GeneratedTest, dict[str, Any], str | None]],
    sources: Mapping[str, str],
) -> list[EvaluatorSignals]:
    """Hand the judges what each rewrite of a faulty test changed (#2054)."""
    changed: dict[str, tuple[str, str]] = {}
    for gen, entry, _ in generated:
        before = sources.get(entry["original"]["test_id"])
        if entry["reason_kind"] == regeneration.REASON_TEST_FAULT and before:
            after = (spec_dir / gen.test_file).read_text(errors="replace")
            changed[gen.test_id] = before, _repair_diff(gen.test_file, before, after)
    return [
        replace(
            b,
            rewrite_original=changed[b.test_id][0],
            rewrite_diff=changed[b.test_id][1],
        )
        if b.test_id in changed
        else b
        for b in bundles
    ]


async def _run_regeneration_pass(  # noqa: PLR0913 - use the caller's rollback snapshot
    spec_dir: Path,
    project_dir: Path,
    bundles: list[EvaluatorSignals],
    docs: list[dict[str, Any] | None],
    verbose: bool,
    pass1: bytes,
) -> None:
    doc: dict[str, Any] = json.loads(pass1)
    rows: list[dict[str, Any]] = doc["verdicts"]
    n = len(docs)
    findings = spec_dir / "findings"
    vote_docs = regeneration.load_vote_docs(findings, n) if n > 1 else []
    for i, raw_doc in enumerate(docs):
        if n > 1 and raw_doc is None:
            vote_docs[i] = None  # A crashed call may have a stale vote file.
    approved_ac = [text for _, text in approved_criteria(spec_dir)]
    ac_texts = approved_ac or regeneration.load_ac_texts(spec_dir)
    eligible = regeneration.eligible_candidates(
        rows,
        bundles,
        vote_docs,
        ac_texts,
        split_ac_texts=approved_ac,
    )
    if not eligible:
        return

    attempted: dict[Path, dict[str, Any]] = {}
    sources: dict[str, str] = {}
    workspace = await asyncio.to_thread(spec_dir.resolve)
    verdicts_written = False
    try:
        entries, generated, head, checkout = await _collect_replacements(
            spec_dir, project_dir, doc, eligible, verbose, attempted, sources
        )
        final_rows = list(rows)
        staged_tests: set[Path] = set()
        replacements, browser = _replacement_bundles(
            spec_dir, project_dir, generated, staged_tests
        )
        excluded = staged_tests | {
            workspace / path.relative_to(spec_dir) for path in attempted
        }
        checkout_changed = _mark_checkout_changes(
            project_dir, checkout, excluded, bool(attempted), entries
        )
        if generated and not checkout_changed:
            if _git_head(project_dir) != head:
                raise RuntimeError(
                    "git HEAD changed while generating replacement evidence"
                )
            replacements += await asyncio.to_thread(
                _rerun_browser_lane, spec_dir, project_dir, browser, staged_tests
            )
            replacements = _with_rewrite_diffs(
                spec_dir, replacements, generated, sources
            )
            expected = Counter(gen.test_id for gen, _, _ in generated)
            actual = Counter(bundle.test_id for bundle in replacements)
            if actual - expected:
                raise ValueError("unexpected or duplicate replacement bundles")
            second = None
            docs2: list[dict[str, Any] | None] = []
            if replacements:
                second, docs2 = await _judge_replacements(
                    spec_dir,
                    project_dir,
                    replacements,
                    [entry for gen, entry, _ in generated if gen.test_id in actual],
                    verbose,
                    n,
                )
            _merge_replacement_rows(
                spec_dir,
                final_rows,
                generated,
                replacements,
                second,
                docs2=docs2,
                approved_ac=approved_ac,
                sources=sources,
            )
            _discard_confirmed_contradictions(
                spec_dir,
                final_rows,
                generated,
                replacements,
                second,
                docs2,
                ac_texts,
                {c.test_id: c.ac_text for c in eligible},
                n,
            )

        violation = regeneration.check_merge_invariant(rows, final_rows, entries)
        if violation is not None:
            raise ValueError(violation)
        doc["verdicts"] = final_rows
        doc["regenerated"] = entries
        (findings / "verdicts.json").write_text(json.dumps(doc, indent=2))
        verdicts_written = True
    finally:
        for path, entry in attempted.items():
            if not verdicts_written or entry["outcome"] != "replaced":
                with contextlib.suppress(OSError):
                    path.unlink(missing_ok=True)


def _append_source_verdicts(
    spec_dir: Path,
    project_dir: Path,
    verdicts_path: Path,
    source_rows: list[dict[str, Any]],
) -> int:
    doc = json.loads(verdicts_path.read_text())
    ids = {row["test_id"] for row in source_rows}
    paths = {row["test_file"] for row in source_rows}
    doc["verdicts"] = [
        row
        for row in doc["verdicts"]
        if row.get("test_id") not in ids
        and not generated_path_conflicts(
            row.get("test_file") or "",
            paths,
            spec_dir,
            project_dir,
        )
    ] + source_rows
    verdicts_path.write_text(json.dumps(doc, indent=2))
    return len(doc["verdicts"])


def _stamp_test_changes(spec_dir: Path, doc: dict[str, Any]) -> None:
    """Carry the test files a correction declared into verdicts.json (#1647)."""
    try:
        guard = json.loads(
            (spec_dir / "findings" / "test_change_guard.json").read_text("utf-8")
        )
    except (OSError, ValueError):
        return
    if not isinstance(guard, dict):
        return
    declared = guard.get("declared")
    if guard.get("status") == "accepted" and isinstance(declared, list) and declared:
        doc["test_changes"] = declared


def _write_deterministic_verdicts(
    spec_dir: Path, mode: str, rows: list[dict[str, Any]]
) -> None:
    path = spec_dir / "findings" / "verdicts.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "evaluator_version": _VERDICTS_SCHEMA_VERSION,
        "mode": mode,
        "generated_at": _now_iso(),
        "verdicts": rows,
    }
    _stamp_test_changes(spec_dir, doc)
    path.write_text(json.dumps(doc, indent=2))


async def _run_evaluator_session(
    spec_dir: Path,
    project_dir: Path,
    bundles: list[EvaluatorSignals],
    verbose: bool,
    triage_dir: Path | None = None,
) -> bool:
    """Invoke the judge LLM best-of-N (#649) and write the voted verdicts.json.

    The judge session is the one GATING LLM verdict in TFactory, so it never
    gates on a single pass: ``TFACTORY_VERDICT_VOTES`` (default 3) independent
    sessions run over the same prompt and each test's verdict is the majority,
    with judge crashes counted as reject votes (fail-closed). Deterministic
    signals are computed once, before the vote, and stay untouched.

    Returns True on success (status → ``evaluated`` and Triager scheduled),
    False when every judge call failed (status → ``evaluator_failed``).
    """
    from prompts_pkg.prompts import get_tfactory_evaluator_prompt

    source_rows = [
        row for b in bundles if (row := getattr(b, "source_verdict", None)) is not None
    ]
    bundles = [b for b in bundles if not getattr(b, "source_verdict", None)]
    prompt = get_tfactory_evaluator_prompt(spec_dir, project_dir, bundles)
    verdicts_path = spec_dir / "findings" / "verdicts.json"
    n = _vote_count()
    docs, first_failure = await _collect_judge_docs(
        spec_dir, project_dir, prompt, verbose, n
    )

    if all(d is None for d in docs):
        if source_rows:
            _write_deterministic_verdicts(
                spec_dir,
                "initial",
                source_rows
                + [_unjudged_entry(b.test_id, str(b.test_file)) for b in bundles],
            )
        fail_phase, fail_err = first_failure or ("evaluator_session_error", "unknown")
        _write_status_patch(
            spec_dir,
            status="evaluator_failed",
            phase=fail_phase,
            evaluator_error=fail_err,
        )
        return False

    vote_summary: dict[str, Any] | None = None
    if n > 1:
        # The bundles ARE the catalog of generated tests: seed the vote from
        # them so a test every judge omitted still votes reject (fail-closed).
        for answer in filter(None, docs):
            _keep_generated_tests(spec_dir, answer, bundles)
        merged, vote_summary = await _merge_voted_verdicts(
            docs, {b.test_id: str(b.test_file) for b in bundles}
        )
        verdicts_path.write_text(json.dumps(merged, indent=2))
        count = len(merged.get("verdicts") or [])
    else:
        count = len((docs[0] or {}).get("verdicts") or [])

    # Like lane attribution below, a failure here fails the run (Factory#3985).
    try:
        doc = json.loads(verdicts_path.read_text())
        _enrich_evaluator_verdicts(spec_dir, doc, bundles)
        verdicts_path.write_text(json.dumps(doc, indent=2))
        count = len(doc.get("verdicts") or [])
    except Exception:
        verdicts_path.unlink(missing_ok=True)  # its accepts were never checked
        raise

    _apply_lane_attribution(spec_dir, verdicts_path)

    pass1 = verdicts_path.read_bytes()
    try:
        await _run_regeneration_pass(
            spec_dir, project_dir, bundles, docs, verbose, pass1
        )
    except Exception:  # noqa: BLE001 - keep the first-pass verdicts on failure
        _eval_log.exception("evaluator regeneration failed")
        verdicts_path.write_bytes(pass1)
    except BaseException:
        verdicts_path.write_bytes(pass1)
        raise

    if source_rows:
        count = _append_source_verdicts(
            spec_dir, project_dir, verdicts_path, source_rows
        )

    _maybe_stamp_red_proof(spec_dir, project_dir, bundles, verdicts_path)

    # Vote splits ride on status.json so the Triager's completion envelope
    # surfaces them (calibration hook, #649 step 5).
    _extra_fields: dict[str, object] = (
        {"verdict_vote": vote_summary} if vote_summary else {}
    )
    _lane_progress = _derive_lane_progress(spec_dir, verdicts_path)
    if _lane_progress:
        _extra_fields["lane_progress"] = _lane_progress
    _write_status_patch(
        spec_dir,
        status="evaluated",
        phase="evaluator_complete",
        verdicts_count=count,
        tests_evaluated=len(bundles) + len(source_rows),
        **_extra_fields,
    )
    # Forward-chain to the Triager (Task 8, #9). Gated by ``TFACTORY_AUTO_TRIAGE``
    # env; tests pin it off to keep this layer deterministic.
    _advance_to_triager(spec_dir, triage_dir or project_dir)
    return True


def _equivalence_lane_enabled() -> bool:
    return os.getenv("TFACTORY_EQUIVALENCE_LANE", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _red_proof_enabled() -> bool:
    return os.getenv("TFACTORY_RED_PROOF", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _maybe_stamp_red_proof(
    spec_dir: Path,
    project_dir: Path,
    bundles: list[EvaluatorSignals],
    verdicts_path: Path,
) -> None:
    """Label each verdict row with its red proof when enabled (#1647).

    Additive metadata only: it never changes a verdict, and any failure leaves
    verdicts.json as it was.
    """
    if not _red_proof_enabled():
        return

    def _drop_host_venv(base_dir: Path) -> None:
        # The host runner caches one venv per project directory; the base
        # checkout is a new directory, so it would leave one behind per run.
        venv = _HOST_VENVS.pop(str(base_dir.resolve()), None)
        if venv is not None:
            shutil.rmtree(venv, ignore_errors=True)

    try:
        from agents import red_proof  # noqa: PLC0415 - only when enabled

        doc = json.loads(verdicts_path.read_text())
        stamped = red_proof.run_red_proof(
            spec_dir,
            project_dir,
            doc["verdicts"],
            _read_plan(spec_dir) or {},
            bundles,
            _resolve_runner_fn(spec_dir, project_dir),
            cleanup=_drop_host_venv,
        )
        if stamped is None:
            return
        doc["red_proof"] = stamped
        # a failed write must not truncate the live file
        with atomic_write(verdicts_path, perms=0o666) as f:
            f.write(json.dumps(doc, indent=2))
    except Exception as exc:  # noqa: BLE001 - red proof never fails the verify
        _eval_log.warning("red proof skipped: %s", exc)


def _record_equivalence_not_measured(
    spec_dir: Path, reason: str, *, verdict: str
) -> None:
    """Leave the not-measured record in findings, or say why we could not."""
    try:
        from agents.equivalence_lane import (  # noqa: PLC0415 - lazy by design
            record_not_measured,
        )

        record_not_measured(spec_dir, reason, verdict=verdict)
    except Exception:  # noqa: BLE001 - recording must never fail the verify
        _eval_log.exception(
            "equivalence lane: could not record the not-measured finding (%s)", reason
        )


def _maybe_run_equivalence_lane(spec_dir: Path, project_dir: Path) -> None:
    """Run the RFC-0010 equivalence lane when enabled + the contract declares one.

    Reads the signed contract from ``context/task_contract.json``; a true no-op
    when the contract is absent or carries no ``tfactory.equivalence`` block —
    nothing was declared, so there is nothing to report.

    Once a contract DOES declare the lane, every exit from here leaves a record
    in ``findings/`` (#972). Best-effort still means the verify does not fail on
    an infrastructure problem, but "best-effort" must not mean "silent": a
    skipped lane that leaves only a log line makes the findings file — the
    artifact a human reads — identical whether the lane passed or never ran.
    """
    contract_path = Path(spec_dir) / "context" / "task_contract.json"
    if not contract_path.is_file():
        return
    try:
        contract = json.loads(contract_path.read_text())
    except (OSError, ValueError) as exc:
        # Unreadable contract: we cannot know whether a lane was declared, so
        # there is nothing honest to record against it. Log and leave.
        _eval_log.warning("equivalence lane: unreadable task_contract.json: %s", exc)
        return
    if not ((contract.get("tfactory") or {}).get("equivalence")):
        return

    if not _equivalence_lane_enabled():
        # Declared by the contract, switched off by the operator. Not a failure
        # — but it must not read as a lane that ran and passed.
        reason = "equivalence lane is disabled (TFACTORY_EQUIVALENCE_LANE is not set)"
        _eval_log.info("equivalence lane: %s", reason)
        _record_equivalence_not_measured(spec_dir, reason, verdict="not_run")
        return

    if committed_env.is_committed(spec_dir):
        reason = "the equivalence lane runs in an image, not in the app's flake.nix"
        _eval_log.info("equivalence lane: %s", reason)
        _record_equivalence_not_measured(spec_dir, reason, verdict="not_run")
        return

    try:
        from agents.equivalence_lane import run_from_spec

        result = run_from_spec(spec_dir, project_dir, contract)
        if result is not None:
            _eval_log.info("equivalence lane: %s", result.get("claim"))
    except Exception as exc:  # noqa: BLE001 - equivalence is best-effort
        # Declared, enabled, tried, could not run: no Docker daemon, the Job
        # could not be created, the image is missing. Fail closed, the same call
        # the dead-harness path makes (#959).
        _eval_log.warning("equivalence lane could not run: %s", exc)
        _record_equivalence_not_measured(
            spec_dir, f"the lane could not run: {exc}", verdict="reject"
        )


def _finish_without_completed(spec_dir: Path, plan: dict[str, Any], mode: str) -> bool:
    """No lane admitted any completed subtask: fail closed on unadmitted ones, else empty."""
    # Completed test-bearing subtasks that no lane admits are infra, not
    # "no work" (#1580): fail closed instead of a quiet evaluated_empty.
    unadmitted = _filter_completed_subtasks(plan, lambda _st: True)
    if unadmitted:
        tuples = sorted(
            {
                f"{st.get('language')}/{st.get('framework')}/{st.get('lane')}"
                for st in unadmitted
            }
        )
        # The pipeline triages after a failed evaluator; a stale file
        # from an earlier run must not become this run's verdicts.
        (spec_dir / "findings" / "verdicts.json").unlink(missing_ok=True)
        _write_status_patch(
            spec_dir,
            status="evaluator_failed",
            phase=f"evaluator_{mode}_no_lane_for_completed_subtasks",
            evaluator_error=(
                f"{len(unadmitted)} completed subtask(s) match no evaluator "
                f"lane (language/framework/lane): {', '.join(tuples)}"
            ),
        )
        return False
    _write_empty_verdicts(spec_dir, mode)
    return True


@jobs_lane_evaluation
async def run_evaluator(
    spec_dir: Path,
    project_dir: Path,
    mode: Literal["initial", "rerun"] = "initial",
    verbose: bool = False,
) -> bool:
    """Run the TFactory Evaluator agent.

    Args:
        spec_dir: TFactory workspace spec directory.
        project_dir: AIFactory project root (passed to docker runner +
            available to the LLM via Read/Glob/Grep).
        mode: 'initial' on first run; 'rerun' if invoked after a
            Triager-requested re-evaluation. Reserved — both modes
            currently share behaviour but the value is surfaced in
            status.json + verdicts.json for traceability.
        verbose: forwarded to ``run_agent_session``.

    Returns:
        True on a clean evaluation pass (including empty-test case);
        False on hard failure.

    Status transitions:
      generated   → evaluating          (in-flight marker)
                  → evaluated            (verdicts.json validated)
                  → evaluated_empty     (no tests to evaluate)
                  → evaluator_failed    (validation / session error)
    """
    # The spec tree is a linked worktree whose gitdir pointer is absolute, so it
    # is wrong for anyone who mounted the workspace at a different root (#868).
    # Repair toward THIS process's view before any stage runs git. Idempotent and
    # a no-op when the pointer already resolves.
    from agents.utils import repair_linked_worktree  # noqa: PLC0415 - lazy by design

    repair_linked_worktree(project_dir)
    from agents.services_gate import (  # noqa: PLC0415 - lazy by design
        halt_if_services_declared,
    )

    evaluation_files.clear(spec_dir)
    if source_identity.halt(spec_dir, "evaluator"):
        return False

    # An earlier run's verdicts must never be triaged as this run's (#1866).
    (spec_dir / "findings" / "verdicts.json").unlink(missing_ok=True)

    if await asyncio.to_thread(
        committed_env.halt_if_not_reproducible, spec_dir, project_dir
    ):
        return False

    if halt_if_services_declared(spec_dir, project_dir):
        return True

    from agents.ci_native_lane import (  # noqa: PLC0415 - lazy by design
        maybe_run_ci_native_lane,
    )

    await maybe_run_ci_native_lane(spec_dir)

    try:
        with committed_env.verified_checkout(spec_dir, project_dir) as checkout:
            return await _evaluate(spec_dir, checkout, mode, verbose, project_dir)
    except committed_env.CommittedEnvError as exc:
        committed_env.stop(spec_dir, str(exc))
        return False


async def _evaluate(  # noqa: PLR0915 - linear orchestration of all evaluator lanes
    spec_dir: Path,
    project_dir: Path,
    mode: str,
    verbose: bool,
    task_dir: Path,
) -> bool:
    """Run the lanes in ``project_dir``; the triage works on ``task_dir``."""
    _track_created()
    try:
        _write_status_patch(
            spec_dir,
            status="evaluating",
            phase=f"evaluator_{mode}_started",
        )

        # 1. Load the plan + filter to completed subtasks per lane.
        plan = _load_plan_or_fail(spec_dir)
        if plan is None:
            return False

        try:
            validate_suite_plan(spec_dir, project_dir, plan)
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            (spec_dir / "findings" / "verdicts.json").unlink(missing_ok=True)
            raise

        unsupported = _filter_completed_subtasks(
            plan,
            lambda st: str(st.get("language") or "").lower() in UNSUPPORTED_LANGUAGES,
        )
        if unsupported:
            language = unsupported[0]["language"].lower()
            _write_status_patch(
                spec_dir,
                status="evaluator_failed",
                phase=f"evaluator_{mode}_unsupported_language",
                evaluator_error=UNSUPPORTED_LANGUAGES[language],
            )
            return False

        unit_completed = _completed_functional_subtasks(plan)
        browser_completed = _completed_browser_subtasks(plan)
        api_completed = _completed_api_subtasks(plan)
        jest_completed = _completed_jest_subtasks(plan)
        go_completed = _completed_go_subtasks(plan)
        kotlin_completed = _completed_kotlin_subtasks(plan)
        java_completed = _completed_java_subtasks(plan)
        shell_completed = _completed_shell_subtasks(plan)
        rust_completed = _completed_rust_subtasks(plan)
        completed = (
            unit_completed
            + browser_completed
            + api_completed
            + jest_completed
            + go_completed
            + kotlin_completed
            + java_completed
            + shell_completed
            + rust_completed
        )

        # 2. No work — early exit with evaluated_empty.
        if not completed:
            return _finish_without_completed(spec_dir, plan, mode)

        # 2b. Build the artifact under test if the config declares build steps
        #     (#233) — e.g. docker build an image a docker_run target then runs.
        _maybe_run_build(spec_dir, project_dir)

        # 2c. RFC-0005 Tier A browser evidence: when the contract declares a nix
        #     env and there's a browser lane, run that lane in a Nix k8s Job and
        #     collect screenshots into findings/. Additive — never blocks the
        #     verdict pipeline; a no-op when the Nix-lane sandbox isn't configured
        #     (TFACTORY_NIX_RUNNER_IMAGE unset) or there's no browser lane. Runs
        #     off the evaluator's loop (the sandbox uses asyncio.run internally).
        if browser_completed:
            try:
                from agents.nix_env import run_browser_evidence

                ev = await asyncio.to_thread(
                    run_browser_evidence, spec_dir, project_dir
                )
                if ev is not None:
                    _eval_log.info(
                        "nix browser evidence: ok=%s screenshots=%d",
                        ev["ok"],
                        len(ev["screenshots"]),
                    )
                    _write_status_patch(
                        spec_dir,
                        browser_evidence={
                            "ok": ev["ok"],
                            "screenshots": len(ev["screenshots"]),
                            "serve_command": ev["serve_command"],
                        },
                    )
            except Exception as exc:  # noqa: BLE001 - evidence is best-effort
                _eval_log.warning("nix browser evidence failed (non-blocking): %s", exc)

        # 3. Per-test signal computation (real primitives; runner_fn seam
        #    mocked in tests so docker isn't required).
        placed: dict[str, str] = {}
        bundles = _build_all_bundles(
            spec_dir,
            project_dir,
            unit_completed,
            browser_completed,
            api_completed,
            jest_completed,
            go_completed,
            kotlin_completed,
            java_completed,
            shell_completed,
            rust_completed,
            placed=placed,
        )
        bundles = await _repair_uncompilable(
            spec_dir,
            project_dir,
            bundles,
            {"go": go_completed, "rust": rust_completed, "jest": jest_completed},
            placed,
            verbose=verbose,
        )

        # 3b. Persist failing-run output for post-mortem (#1195). The judge
        #     owns verdicts.json, so the stdout tails need their own file.
        try:
            _persist_run_output(spec_dir, bundles)
        except Exception as exc:  # noqa: BLE001 - diagnostics are best-effort
            _eval_log.warning("persisting run output failed (non-blocking): %s", exc)

        # 4-5. Invoke the SDK session + validate the verdicts it wrote.
        source_rows = [
            row
            for b in bundles
            if (row := getattr(b, "source_verdict", None)) is not None
        ]
        if source_rows and len(source_rows) == len(bundles):
            _write_deterministic_verdicts(spec_dir, mode, source_rows)
            _write_status_patch(
                spec_dir,
                status="evaluated",
                phase="evaluator_complete",
                verdicts_count=len(source_rows),
                tests_evaluated=len(source_rows),
            )
            _advance_to_triager(spec_dir, task_dir)
            ok = True
        else:
            ok = await _run_evaluator_session(
                spec_dir, project_dir, bundles, verbose, task_dir
            )
        # 6. RFC-0010 differential/equivalence lane (opt-in). Runs the legacy
        #    oracle vs the new impl over the golden corpus and merges its VAL-2
        #    verdicts. Guarded by env + the contract carrying an equivalence
        #    block; best-effort and never fatal to the verify.
        _maybe_run_equivalence_lane(spec_dir, project_dir)
        return ok

    except Exception as exc:
        _eval_log.error("evaluator failed: %s\n%s", exc, traceback.format_exc())
        _write_status_patch(
            spec_dir,
            status="evaluator_failed",
            phase=f"evaluator_{mode}_exception",
            evaluator_error=str(exc)[:500],
        )
        return False

    finally:
        _remove_created()


# ─── Auto-fire scheduler ─────────────────────────────────────────────────
#
# Same GC-anchor pattern as _BG_PLANNER_TASKS and _BG_GEN_FUNCTIONAL_TASKS.
# Gen-Functional's success path (status=generated, tests_generated >= 1)
# calls schedule_evaluator after writing the status — gated on env so the
# test suite stays deterministic.

_BG_EVALUATOR_TASKS: set[asyncio.Task] = set()


def schedule_evaluator(
    spec_dir: Path,
    project_dir: Path,
    mode: Literal["initial", "rerun"] = "initial",
) -> asyncio.Task | None:
    """Fire-and-forget Evaluator, gated by ``TFACTORY_AUTO_EVALUATE``.

    Default ON (env var unset or "1"). Test fixtures should set
    ``TFACTORY_AUTO_EVALUATE=0`` to keep gen_functional's success path
    from auto-advancing.

    Returns the scheduled asyncio.Task, or None if the env var disables
    auto-evaluation. Each scheduled task is anchored in
    ``_BG_EVALUATOR_TASKS`` until done (cleared via done_callback).
    """
    if os.environ.get("TFACTORY_AUTO_EVALUATE", "1") == "0":
        return None

    async def _run_in_pod() -> bool:
        ok = await run_evaluator(spec_dir, project_dir, mode=mode)
        # In-pod there is no Triager after a failed Evaluator, so notify here (#1366).
        if read_status(spec_dir).get("status") == "evaluator_failed":
            notify_terminal(spec_dir)
        return ok

    task = asyncio.create_task(_run_in_pod())
    return anchor_stage_task(
        task,
        _BG_EVALUATOR_TASKS,
        spec_dir=spec_dir,
        stage="evaluator",
        failed_status="evaluator_failed",
    )
