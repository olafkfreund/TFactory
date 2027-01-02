"""Gen-Functional agent — Task 6, issue #7 (v0.1) / issue #22 (v0.2).

Second agent in the six-agent TFactory pipeline (Planner ← Gen-Functional →
Executor → Evaluator → Triager). Reads the Planner's emitted
`test_plan.json`, generates test code for each ``Lane.UNIT`` subtask
via the Claude Agent SDK, runs two MVP guardrails per subtask
(pre-flight static check + flake-risk lint), and either commits the
test file or writes a ``context/replan_request.json`` for the Planner.

**v0.2 (Task 6 / #22) additions:**

  - Per-subtask framework lookup via ``framework_registry.get_descriptor``.
  - The framework descriptor is forwarded to
    ``get_tfactory_gen_functional_prompt`` which injects the framework's
    ``context_block`` into the generic prompt body (replacing the
    Python-specific v0.1 prompt for polyglot subtasks).
  - ``_resolve_runner_fn`` now reads the image from
    ``framework_descriptor.runtime.image`` instead of the hardcoded
    ``tfactory-runner-python:latest`` constant.
  - v0.1-style subtasks (``subtask.framework is None``) degrade
    gracefully with a ``DeprecationWarning`` on both the prompt helper
    and the runner-image paths.

v0.1 Task 6 commits (all landed):

  ✓ commit 1 — Auto-fire scaffold + stub
  ✓ commit 2 — Pre-flight static check (subprocess introspection)
  ✓ commit 3 — Flake-risk lint (AST patterns)
  ✓ commit 4 — gen_functional.md prompt + assembly helper
  ✓ commit 5 — Real run_gen_functional with SDK + guards + replan_request
  ✓ commit 6 — Integration test + close #7
"""

import asyncio
import contextlib
import functools
import hashlib
import json
import logging as _logging
import os
import re
import shutil
import stat
import tempfile
import traceback
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from agents import committed_env, source_identity
from agents.liveness_sweep import default_workspace_root
from agents.source_suite import (
    generated_path_conflicts,
    required_suites,
    validate_suite_plan,
)
from agents.workspace_status import (
    TERMINAL_STATUSES,
    now_iso,
    patch_status_if,
    read_status,
    stop_accepted,
    write_status_patch,
)

if TYPE_CHECKING:
    from agents.criterion_authority import AuthorityResult
    from agents.criterion_literals import LiteralDriftResult
    from framework_registry import FrameworkDescriptor
    from test_plan import ImplementationPlan, Subtask

_gen_log = _logging.getLogger(__name__)

REGEN_SUFFIX = "-regen1"


@dataclass(frozen=True)
class GeneratedTest:
    test_id: str
    test_file: str
    subtask: dict[str, Any]


# ─── Workspace helpers — shared via agents.workspace_status (#451).
# Thin module-local aliases keep the existing call sites unchanged while the
# single shared implementation does the work; the stage discriminator
# ("gen_functional") is bound here.


_now_iso = now_iso


def _read_status(spec_dir: Path) -> dict:
    return read_status(spec_dir)


def _write_status_patch(spec_dir: Path, **fields: object) -> None:
    if stop_accepted():
        _gen_log.info("[gen_functional] stopped, write dropped spec=%s", spec_dir.name)
        return
    write_status_patch(spec_dir, "gen_functional", **fields)


def _end_if_stopped() -> None:
    """End a generator whose stop stands: a session can swallow the cancel (#1995)."""
    if stop_accepted():
        raise asyncio.CancelledError


# ─── The agent itself ─────────────────────────────────────────────────────

# ─── SDK seams (mockable in tests) ──────────────────────────────────────


# RFC-0014 runtime -> TFactory test-gen provider. Only runtimes that map to a
# provider TFactory can actually generate tests with appear here; the gated
# fan-out runtimes (claude-subagents, dynamic-workflow, antigravity) have no
# TFactory provider and are intentionally absent, so they never override the
# provider inferred from the model string.
#
# ``ollama-cloud`` is deliberately NOT the local agentic provider (#870): the
# cloud runtime is an OpenAI-compatible endpoint at https://ollama.com with an
# API key (see providers/ollama_cloud_check.py), while the ``ollama`` provider is
# the self-hosted HTTP server. Mapping cloud onto ``ollama`` sent a contract
# routed to the cloud runtime at http://localhost:11434 with no credentials.
_RUNTIME_TO_PROVIDER: dict[str, str] = {
    "claude": "claude",
    "codex": "codex",
    "ollama": "ollama",
    "ollama-cloud": "openai-compatible",
}


def _apply_runtime_override(
    inferred_provider: str,
    model: str,
    runtime: str | None,
) -> str:
    """Optionally override the model-inferred provider with the routed runtime.

    Only overrides when the runtime maps to a TFactory-supported test-gen
    provider *and* the model string was provider-ambiguous — i.e. inference fell
    back to its ``"claude"`` default for a model that is not actually a Claude
    model (no ``claude``/``opus``/``sonnet``/``haiku`` signal). An explicitly
    Claude model, an already-provider-prefixed model, or an unmapped/gated
    runtime leaves the inferred provider untouched (back-compat).
    """
    if runtime is None:
        return inferred_provider
    mapped = _RUNTIME_TO_PROVIDER.get(runtime)
    if mapped is None or mapped == inferred_provider:
        return inferred_provider
    # Only disambiguate; never override a confidently-inferred provider.
    if inferred_provider != "claude":
        return inferred_provider
    lowered = model.strip().lower()
    is_explicit_claude = lowered.startswith("claude-") or lowered in {
        "opus",
        "fable",
        "opus-1m",
        "opus-4.5",
        "opus-4.7",
        "sonnet",
        "haiku",
    }
    if is_explicit_claude:
        return inferred_provider
    return mapped


async def _resolve_client(spec_dir: Path, project_dir: Path):
    """Resolve the Claude Agent SDK client for the generation phase.

    Same pattern as planner._resolve_planner_client — heavy imports
    deferred to runtime so tests can mock this seam without the SDK chain.
    """
    from agents.model_routing import (  # noqa: PLC0415 - lazy by design
        routed_test_gen_model,
        runtime_from_contract,
    )
    from agents.task_contract import (  # noqa: PLC0415 - lazy by design
        read_task_contract,
    )
    from core.client import create_client
    from phase_config import (
        get_phase_model,
        get_phase_thinking_budget,
        get_provider_extra_kwargs,
        infer_provider_from_model,
        resolve_model_id,
    )
    from providers.factory import get_provider

    # RFC-0014: prefer the cost-aware router's routed ``test_gen`` model from the
    # contract's ``execution.phase_models`` (a cheap-but-capable model the router
    # picked for test generation). Degrade to today's behaviour — the "coding"
    # phase model — when the contract has no routed entry.
    contract = read_task_contract(spec_dir)
    routed_model = routed_test_gen_model(contract)
    # The routed value is a shorthand/provider-prefixed string; resolve it to a
    # full model ID exactly as get_phase_model would for the fallback path.
    gen_model = (
        resolve_model_id(routed_model)
        if routed_model is not None
        else get_phase_model(spec_dir, "coding", None)
    )
    # The provider is inferred from the model string (its prefix carries the
    # provider). Honour the declared ``execution.runtime`` only when (a) a model
    # was routed, (b) the runtime maps to a TFactory-supported test-gen provider,
    # and (c) the model string is otherwise provider-ambiguous (inference fell
    # through to its env/"claude" default for a non-claude model). Gated runtimes
    # with no TFactory provider (claude-subagents, dynamic-workflow, antigravity)
    # are recorded but never override the inferred provider — back-compat.
    provider_name = infer_provider_from_model(gen_model)
    if routed_model is not None:
        provider_name = _apply_runtime_override(
            provider_name, gen_model, runtime_from_contract(contract)
        )
    if provider_name == "claude":
        thinking_budget = get_phase_thinking_budget(spec_dir, "coding")
        return create_client(
            project_dir,
            spec_dir,
            gen_model,
            max_thinking_tokens=thinking_budget,
        )
    extra = get_provider_extra_kwargs(provider_name, gen_model)
    # Ollama runs file ops through TFactory's ToolExecutor (sandboxed to
    # working_dir). Generated tests are written into the spec/workspace dir,
    # outside the SUT project — allow it explicitly. Other agentic providers
    # use their own sandboxes and don't take this kwarg.
    if provider_name == "ollama":
        extra["extra_roots"] = [spec_dir]
    return get_provider(
        provider_name,
        phase="coding",
        working_dir=project_dir,
        model=extra.pop("model", gen_model),
        **extra,
    )


# #792: wall-clock ceiling on ONE gen-functional agent session. A hung LLM/tool
# session (seen: a gcd spec frozen 23 min in `generating`) otherwise strands the
# spec until the liveness sweep flips it ~10 min later; bound it shorter than the
# sweep deadline (APP_LIVENESS_SWEEP_DEADLINE_SECONDS, default 600s) so a stuck
# session fails FAST into the existing `status=error` path (fail the subtask +
# continue) instead of hanging. Generous vs a normal ~1-3 min session; tune with
# TFACTORY_GEN_SESSION_TIMEOUT_S.
_GEN_SESSION_TIMEOUT_S = float(os.environ.get("TFACTORY_GEN_SESSION_TIMEOUT_S", "480"))


async def _run_bounded(
    coro: Awaitable[tuple[str, str, dict[str, Any]]], *, timeout_s: float
) -> tuple[str, str, dict[str, Any]] | None:
    """Await ``coro`` with a wall-clock ceiling; return its result, or ``None``
    on timeout (#792). Pure utility — the timeout unit tests exercise THIS,
    immune to the SDK-session mocking that stubs ``_invoke_session`` wholesale.
    On timeout ``asyncio.wait_for`` cancels ``coro``; the caller's
    ``async with client`` then closes the transport (kills the agent subprocess).
    """
    try:
        return await asyncio.wait_for(coro, timeout=timeout_s)
    except TimeoutError:
        return None


async def _invoke_session(
    client,
    prompt: str,
    spec_dir: Path,
    verbose: bool,
) -> tuple[str, str, dict]:
    """Wrap run_agent_session so tests can patch one symbol.

    Bounded by ``_GEN_SESSION_TIMEOUT_S`` (#792): a hung session fails fast into
    the existing ``status="error"`` path (fail the subtask + continue) instead of
    stranding the spec at ``generating`` until the liveness sweep flips it.
    """
    from agents.session import run_agent_session
    from task_logger import LogPhase

    async with client:
        result = await _run_bounded(
            run_agent_session(
                client,
                prompt,
                spec_dir,
                verbose,
                phase=LogPhase.CODING,
            ),
            timeout_s=_GEN_SESSION_TIMEOUT_S,
        )
        if result is None:
            _gen_log.warning(
                "gen_functional: session exceeded %.0fs wall-clock — treating as "
                "error so the subtask fails fast instead of stranding (#792)",
                _GEN_SESSION_TIMEOUT_S,
            )
            return (
                "error",
                f"gen_functional session timed out after {_GEN_SESSION_TIMEOUT_S:.0f}s",
                {},
            )
        return result


# ─── Workspace helpers ──────────────────────────────────────────────────


def _files_to_create(subtask) -> list[str]:
    """Subtask.files_to_create may be a list (dataclass) or list-via-dict."""
    f = getattr(subtask, "files_to_create", None)
    if f is None and isinstance(subtask, dict):
        f = subtask.get("files_to_create")
    return list(f or [])


def _write_replan_request(
    spec_dir: Path,
    subtask_id: str,
    reason: str,
    failed_target: str,
    replan_count: int,
) -> None:
    """Write context/replan_request.json for the Planner's replan mode.

    Schema matches what the planner_replan.md prompt + the planner's
    _load_replan_request helper expect: {subtask_id, reason, failed_target}.
    ``replan_count`` is the subtask's count before this rejection (#1910).
    """
    rr = spec_dir / "context" / "replan_request.json"
    rr.parent.mkdir(parents=True, exist_ok=True)
    rr.write_text(
        json.dumps(
            {
                "subtask_id": subtask_id,
                "reason": reason,
                "failed_target": failed_target,
                "replan_count": replan_count,
                "rejected_at": _now_iso(),
            },
            indent=2,
        )
    )


def _advance_to_planner_replan(spec_dir: Path, project_dir: Path) -> None:
    """Schedule the Planner in replan mode after a guardrail rejection.

    Lazy import so a circular gen_functional ↔ planner can't form. Same
    GC-anchor pattern as the planner's own _advance_to_gen_functional.
    """
    try:
        from agents.planner import schedule_planner

        schedule_planner(spec_dir, project_dir, mode="replan")
    except ImportError as exc:
        _gen_log.warning(
            "could not auto-schedule planner replan: %s",
            exc,
        )


def _resolve_runner_fn(framework_descriptor=None):
    """Return a runner callable parameterized by the framework's Docker image.

    In v0.2 the runner image is taken from
    ``framework_descriptor.runtime.image``.  For v0.1-style subtasks
    (``framework_descriptor=None``) the legacy default image
    ``tfactory-runner-python:latest`` is used and a ``DeprecationWarning``
    is emitted.

    The returned callable has the signature::

        runner_fn(test_file: Path, project_dir: Path, seed: int) -> RunResultLike

    matching the seam that ``stability_runner.check_stability`` and
    ``mutate_probe.mutate_and_probe`` expect.

    Args:
        framework_descriptor: A ``FrameworkDescriptor`` instance, or ``None``
            for v0.1-style subtasks.

    Returns:
        A callable that runs a test file via DockerRunner.

    Note:
        Heavy imports are deferred so tests can patch this function without
        pulling in the full Docker runtime chain.
    """
    import warnings

    _DEFAULT_IMAGE = "tfactory-runner-python:latest"

    if framework_descriptor is None:
        warnings.warn(
            f"_resolve_runner_fn: framework_descriptor not provided; "
            f"falling back to default image {_DEFAULT_IMAGE!r}. "
            "Pass framework_descriptor for polyglot runner dispatch; "
            "this default will be removed in v0.3.",
            DeprecationWarning,
            stacklevel=2,
        )
        image = _DEFAULT_IMAGE
    else:
        image = (
            getattr(getattr(framework_descriptor, "runtime", None), "image", None)
            or _DEFAULT_IMAGE
        )

    from tools.runners.docker_runner import DockerRunner

    runner = DockerRunner(image=image)

    def _run(test_file: Path, project_dir_arg: Path, seed: int):
        return runner.run_pytest(
            test_file=test_file,
            project_dir=project_dir_arg,
            seed=seed,
        )

    return _run


def _resolve_framework_descriptor(subtask: object) -> "FrameworkDescriptor | None":
    """Look up the FrameworkDescriptor for this subtask's ``framework`` field.

    For polyglot v0.2 subtasks (``subtask.framework`` is set) the descriptor
    is fetched from the framework registry and returned.

    For v0.1-style subtasks (``subtask.framework is None``) ``None`` is
    returned; the caller (``get_tfactory_gen_functional_prompt``) falls back
    to the legacy Python-specific prompt and emits a ``DeprecationWarning``.

    For subtasks whose ``framework`` value is present but unknown to the
    registry, a ``LookupError`` is raised with a helpful message listing the
    available framework names so the operator can diagnose the mismatch.

    Args:
        subtask: A Subtask dataclass or plain dict.

    Returns:
        A ``FrameworkDescriptor`` instance, or ``None`` for v0.1-style subtasks.

    Raises:
        LookupError: When ``subtask.framework`` is set but not registered.
    """
    if isinstance(subtask, dict):
        framework_name = subtask.get("framework")
    else:
        framework_name = getattr(subtask, "framework", None)

    if framework_name is None:
        # v0.1-style subtask — the prompt helper will warn and use the legacy path.
        return None

    try:
        from framework_registry import load_registry

        registry = load_registry()
        if framework_name not in registry:
            available = sorted(registry.keys())
            raise LookupError(
                f"gen_functional: subtask framework {framework_name!r} is not "
                f"registered in the framework registry. "
                f"Available frameworks: {available}. "
                "Check the frameworks/ directory or the subtask's framework field."
            )
        return registry[framework_name]
    except LookupError:
        raise
    except Exception as exc:
        # Registry unavailable (e.g. frameworks/ dir missing in a test env).
        # Log a warning and fall back to None so the legacy path fires rather
        # than crashing the whole gen_functional run.
        _gen_log.warning(
            "gen_functional: could not load framework registry for %r: %s — "
            "falling back to legacy prompt path",
            framework_name,
            exc,
        )
        return None


async def _advance_to_evaluator(spec_dir: Path, project_dir: Path) -> None:
    """Advance to the verify (evaluate→triage) after gen_functional's success path.

    RFC-0016/0017 (#466) control/execution split: when ``TFACTORY_VERIFY_EXEC=kubejob``
    the verify is dispatched as a single k8s Job (running ``agents.verify_pipeline``
    on the nix-base image) instead of running in-pod. The split is fail-safe — if
    the Nix-lane sandbox isn't configured (no ``TFACTORY_NIX_RUNNER_IMAGE``) or the
    apply fails, ``dispatch_verify_job`` returns ``None`` and we fall back to the
    in-pod path so the verify is never stranded on a config/cluster gap. Default
    (unset / any other value) keeps today's in-pod ``schedule_evaluator`` behaviour.

    Lazy import — same defensive shape as _advance_to_planner_replan.
    Gated by ``TFACTORY_AUTO_EVALUATE`` (default ON; tests pin off).

    The gate is checked HERE, before either execution mode (#897). It used to
    live only inside the in-pod ``schedule_evaluator``, so with the production
    ``TFACTORY_VERIFY_EXEC=kubejob`` setting the kubejob branch ran first and the
    flag governed nothing: a hands-on ``run_gen_functional`` in the pod with
    ``TFACTORY_AUTO_EVALUATE=0`` still applied a real verify Job (409-colliding
    with the live one). One flag, both modes — and both callers, since
    ``planner._advance_to_evaluator`` delegates here.
    """
    enabled = os.environ.get("TFACTORY_AUTO_EVALUATE", "1") != "0"
    # #1857: ``generated`` alone does not say that a verify is about to start.
    patch_status_if(
        spec_dir,
        "gen_functional",
        lambda status: status.get("status") == "generated",
        verify_pending=enabled,
    )
    if not enabled:
        _gen_log.info(
            "auto-evaluate disabled (TFACTORY_AUTO_EVALUATE=0); not advancing to verify"
        )
        return
    if await _dispatch_off_loop(spec_dir, project_dir):
        return
    try:
        from agents.evaluator import schedule_evaluator

        schedule_evaluator(spec_dir, project_dir, mode="initial")
    except ImportError as exc:
        _gen_log.warning(
            "could not auto-schedule evaluator: %s",
            exc,
        )


Attempt = tuple[Any, Any]

# Tasks whose verify Job is being created: a stop is refused, a shutdown waits.
DISPATCHING: dict[Path, tuple[Attempt, asyncio.Future[bool]]] = {}
_LOCK_WAIT_SECONDS = 60


def _attempt(status: dict[str, Any]) -> Attempt:
    return status.get("status"), status.get("rerun_count")


def _dispatch_attempt(spec_dir: Path, project_dir: Path, attempt: Attempt) -> bool:
    """Create the Job under the task lock, held by this thread until it is done."""
    from agents import task_lock  # noqa: PLC0415 - lazy like the other agents imports

    with task_lock.writer_lock(spec_dir):
        if _attempt(_read_status(spec_dir)) != attempt:
            return True  # someone took over: neither a Job nor in-pod
        return _dispatch_verify_as_job_if_enabled(spec_dir, project_dir)


async def _dispatch_when_free(
    spec_dir: Path, project_dir: Path, attempt: Attempt
) -> bool:
    from agents import task_lock  # noqa: PLC0415 - lazy like the other agents imports

    for second in range(_LOCK_WAIT_SECONDS + 1):
        if second:
            await asyncio.sleep(1)
        with contextlib.suppress(task_lock.TaskBusyError):
            return await asyncio.to_thread(
                _dispatch_attempt, spec_dir, project_dir, attempt
            )
    with contextlib.suppress(FileNotFoundError):  # the task was deleted
        await asyncio.to_thread(  # waits for the status lock, so off the loop
            write_status_patch,
            spec_dir,
            "gen_functional",
            condition=lambda status: _attempt(status) == attempt,
            status="failed",
            phase="verify_dispatch_failed",
        )
    return True


async def _dispatch_off_loop(spec_dir: Path, project_dir: Path) -> bool:
    """Dispatch in a thread (#1856); ``False`` means run the verify in-pod."""
    if os.environ.get("TFACTORY_VERIFY_EXEC") != "kubejob":
        return False
    attempt = _attempt(_read_status(spec_dir))  # before anything else can run
    while spec_dir in DISPATCHING:
        running, earlier = DISPATCHING[spec_dir]
        if running == attempt:
            return True
        await asyncio.wait({earlier})  # an older attempt that is giving way
    work = asyncio.ensure_future(_dispatch_when_free(spec_dir, project_dir, attempt))
    DISPATCHING[spec_dir] = attempt, work
    work.add_done_callback(lambda _: DISPATCHING.pop(spec_dir, None))
    return await asyncio.shield(work)


def _verify_job_id(spec_dir: Path) -> str:
    explicit = os.environ.get("JOB_ID")
    if explicit:
        return explicit

    try:
        relative = spec_dir.resolve().relative_to(default_workspace_root().resolve())
    except (OSError, RuntimeError, ValueError):
        return spec_dir.name
    match relative.parts:
        case ("workspaces", project_id, "specs", spec_id):
            identity = json.dumps([project_id, spec_id]).encode()
            return f"spec-ingest:{hashlib.sha256(identity).hexdigest()}"
    return spec_dir.name


def _dispatch_verify_as_job_if_enabled(spec_dir: Path, project_dir: Path) -> bool:
    """Dispatch the verify as a k8s Job when the kubejob split is enabled.

    Returns ``True`` when the verify was dispatched as a Job (caller must NOT also
    run the in-pod path), or ``False`` when the in-pod path should run (mode is
    in-pod, or no runner image is set). An unexpected error in kubejob mode fails
    the task: a verify in the server container can get it restarted (#1850).

    The Job writes its terminal row under the same ID the control plane uses
    for dispatch, whether supplied by AgentService or derived from the workspace.
    """
    rerun_count = _read_status(spec_dir).get("rerun_count")
    try:
        from agents.verify_dispatch import (  # noqa: PLC0415 - lazy by design
            verify_exec_mode,
        )

        if verify_exec_mode() != "kubejob":
            return False

        status = _read_status(spec_dir)
        job_id = _verify_job_id(spec_dir)
        correlation_key = status.get("correlation_key") or status.get("issue_number")
        return _run_dispatch_blocking(job_id, spec_dir, project_dir, correlation_key)
    except Exception as exc:  # noqa: BLE001 — never drop the verify on a wiring error
        # Read here, because the import above may be what failed.
        if os.environ.get("TFACTORY_VERIFY_EXEC") != "kubejob":
            _gen_log.warning("verify mode check errored (%s); running in-pod", exc)
            return False
        _gen_log.exception("verify kubejob dispatch errored")
        write_status_patch(
            spec_dir,
            "verify_dispatch",
            # An evaluating task has a registered attempt, which the reconciler
            # ends; another rerun_count means that a rerun has started since.
            condition=lambda status: (
                status.get("status") not in TERMINAL_STATUSES | {"evaluating"}
                and status.get("rerun_count") == rerun_count
            ),
            status="failed",
            phase="verify_dispatch_failed",
        )
        return True


@functools.cache
def _warn_pack_toggle_ignored() -> None:
    _gen_log.warning("TFACTORY_PACK_WORKSPACE is ignored; verify always packs")


def _run_dispatch_blocking(
    job_id: str,
    spec_dir: Path,
    project_dir: Path,
    correlation_key: object,
) -> bool:
    """Run dispatch_verify_job to completion and report whether it dispatched.

    Returns ``True`` only when a Job was actually dispatched (the verify is now
    running as a Job); ``False`` on fall-back (in-pod should run).
    """
    from agents.verify_dispatch import (  # noqa: PLC0415 - lazy by design
        VerifyNotRegisteredError,
        VerifyWorkspacePackError,
        dispatch_verify_job,
    )

    if "TFACTORY_PACK_WORKSPACE" in os.environ:
        _warn_pack_toggle_ignored()

    async def _go() -> bool:
        try:
            result = await dispatch_verify_job(
                job_id=job_id,
                spec_dir=spec_dir,
                project_dir=project_dir,
                correlation_key=correlation_key,  # type: ignore[arg-type]
            )
        except VerifyNotRegisteredError:
            raise  # nothing recorded it, so the caller fails the task
        except VerifyWorkspacePackError as exc:
            _gen_log.warning("verify kubejob dispatch failed: %s", exc)
            return True
        if result is None:
            _gen_log.info(
                "verify kubejob dispatch fell back to in-pod for job_id=%s", job_id
            )
            return False
        _gen_log.info(
            "verify dispatched as k8s Job %s (job_id=%s)", result.job_name, job_id
        )
        return True

    return asyncio.run(_go())


def _advance_to_review(spec_dir: Path, project_dir: Path) -> None:
    """Schedule the opt-in review lane after gen_functional's success path.

    Best-effort + lazy import (same defensive shape as _advance_to_evaluator).
    No-op unless ``TFACTORY_REVIEW_LANE=1`` (the gate lives in schedule_review).
    The review lane is additive — it never blocks or feeds the verdict path.
    """
    try:
        from agents.review_lane import schedule_review

        schedule_review(spec_dir, project_dir, mode="initial")
    except Exception as exc:  # noqa: BLE001 — review is additive; never break gen
        _gen_log.warning("could not auto-schedule review lane: %s", exc)


# ─── The agent ──────────────────────────────────────────────────────────


def _collect_pending_subtasks(plan) -> list:
    """Return every PENDING subtask across all phases, regardless of lane.

    The per-subtask framework descriptor (Playwright / Jest / pytest / httpx)
    drives the prompt + runner image, so we no longer gate on Lane.UNIT —
    doing so silently dropped the browser/api/integration subtasks the Planner
    emitted (→ generated_empty).
    """
    from test_plan import SubtaskStatus

    return [
        st
        for phase in plan.phases
        for st in phase.subtasks
        if st.status == SubtaskStatus.PENDING
    ]


def _committed_test_subtasks(
    spec_dir: Path, plan: "ImplementationPlan"
) -> "list[Subtask]":
    """Subtasks Gen-Functional already committed a test file for in a prior run.

    A subtask counts as committed when it's COMPLETED *and* its first
    ``files_to_create`` path actually exists on disk. Used to decide whether a
    re-run that finds no PENDING subtasks (all remaining ones were rejected) should
    still verify what exists rather than short-circuit to ``generated_empty``
    (#707): a couple of rejected subtasks must not zero out the whole spec's verify.
    """
    # lazy import: test_plan pulls SDK deps, kept out of module import
    from test_plan import SubtaskStatus  # noqa: PLC0415

    committed = []
    for phase in plan.phases:
        for st in phase.subtasks:
            if st.status != SubtaskStatus.COMPLETED:
                continue
            files = _files_to_create(st)
            if getattr(st, "source_suite", None) or (
                files and (spec_dir / files[0]).exists()
            ):
                committed.append(st)
    return committed


def _lost_subtask_warnings(plan: "ImplementationPlan") -> list[str]:
    """One line per FAILED subtask of any pass: a planned test nobody wrote (#1911)."""
    # lazy import: test_plan pulls SDK deps, kept out of module import
    from test_plan import SubtaskStatus  # noqa: PLC0415

    subtasks = [st for phase in plan.phases for st in phase.subtasks]
    bases = [re.sub(r"(-r\d+)+$", "", st.id) for st in subtasks]
    return [
        f"subtask {st.id} produced no test: {st.actual_output or 'no reason recorded'}"
        for i, st in enumerate(subtasks)
        if st.status == SubtaskStatus.FAILED
        # Retired by a replan: its replacement answers for it, unless stuck (#1910).
        and not (
            (st.actual_output or "").startswith("FAILED: rejected, not generated again")
            and any(
                base == bases[i] and later.status != SubtaskStatus.STUCK
                for base, later in zip(bases[i + 1 :], subtasks[i + 1 :], strict=True)
            )
        )
    ]


def _lost_patch(
    spec_dir: Path, plan: "ImplementationPlan", *own: str
) -> dict[str, object]:
    """Status fields naming the lost subtasks; empty when nothing is lost (#1911).

    Earlier warning lines are kept, then the caller's ``own``, then the lost ones.
    """
    lost = _lost_subtask_warnings(plan)
    if not lost:
        return {}
    earlier = _read_status(spec_dir).get("gen_functional_warnings") or []
    return {"gen_functional_warnings": list(dict.fromkeys([*earlier, *own, *lost]))}


def _reject_subtask_for_replan(
    spec_dir: Path,
    project_dir: Path,
    plan,
    plan_file: Path,
    subtask,
    *,
    reason: str,
    phase: str,
    tests_generated: int,
    test_path: Path | None = None,
) -> bool:
    """Record a guardrail rejection and schedule a Planner replan.

    Deletes the offending test file (when one exists), writes
    ``context/replan_request.json``, persists the plan, flips status to
    ``replan_needed``, and forward-chains to the Planner. Always returns
    ``False`` so callers can ``return`` it directly to stop the loop.
    """
    if test_path is not None:
        test_path.unlink(missing_ok=True)
    _write_replan_request(
        spec_dir,
        subtask_id=subtask.id,
        reason=reason,
        failed_target=getattr(subtask, "target", "") or "",
        replan_count=subtask.replan_count,
    )
    # (A) #707: persist WHY on the subtask so it travels with the plan into
    # test_plan.json (the planner marks it stuck later; the reason rides along).
    subtask.replan_reason = reason
    plan.save(plan_file)
    # (A) #707: accumulate replan reasons in status.json so the failure is
    # visible there. The reasons were previously empty in status.json, which
    # made stuck subtasks invisible. read → append → write (write_status_patch
    # overwrites keys, so we carry the running list ourselves).
    replan_reasons = list(_read_status(spec_dir).get("replan_reasons") or [])
    replan_reasons.append(
        {"subtask_id": subtask.id, "phase": phase, "reason": reason, "at": _now_iso()}
    )
    _write_status_patch(
        spec_dir,
        status="replan_needed",
        phase=phase,
        last_rejected_subtask=subtask.id,
        # Persist the concrete rejection reason — #707 noted these were empty in
        # status.json, making stuck/replan loops impossible to diagnose after
        # the fact. replan_request.json is overwritten each replan; this keeps
        # the reason on the durable status record too. replan_reasons carries the
        # running accumulated list built just above.
        last_rejected_reason=reason,
        replan_reasons=replan_reasons,
        tests_generated=tests_generated,
        # #1911: the replan budget may end here, with no later pass.
        **_lost_patch(spec_dir, plan),
    )
    _advance_to_planner_replan(spec_dir, project_dir)
    return False


_LITERAL_PHASE = "gen_functional_criterion_literal_rejected"
_LITERAL_WAIVE_AFTER = 2


def _waive_repeated_literal_rejection(
    spec_dir: Path, subtask: object, rejection: tuple[str, str]
) -> bool:
    """TFactory#1619: stop replanning a subtask lineage the literal gate keeps rejecting.

    The gate compares source literals, so a value the test derives (a padded
    width, ``limit + 1``) or one borrowed from another case in the criterion is
    rejected forever and burns the global replan budget. After
    ``_LITERAL_WAIVE_AFTER`` rejections of the same lineage (``x``, ``x-r1``,
    ``x-r2`` ...) the test is kept and the waiver recorded; the verdict and the
    AC-fidelity ledger still grade it.
    """
    if rejection[1] != _LITERAL_PHASE:
        return False
    sid = getattr(subtask, "id", "") or ""
    lineage = re.sub(r"(-r\d+)+$", "", sid)
    prior = [
        r
        for r in _read_status(spec_dir).get("replan_reasons") or []
        if r.get("phase") == _LITERAL_PHASE
        and re.sub(r"(-r\d+)+$", "", r.get("subtask_id") or "") == lineage
    ]
    if len(prior) < _LITERAL_WAIVE_AFTER:
        return False
    warning = (
        f"{sid}: criterion-literal gate waived after {len(prior)} identical "
        f"rejections ({rejection[0][:120]}) (#1619)"
    )
    _gen_log.warning(warning)
    _write_status_patch(
        spec_dir,
        gen_functional_warnings=[
            *(_read_status(spec_dir).get("gen_functional_warnings") or []),
            warning,
        ],
    )
    return True


_CITED_AC = re.compile(r"\bAC\s*[#-]?\s*(\d+)", re.IGNORECASE)
_LIST_ITEM = re.compile(r"(\d+)[.)]\s+(.*)")
_DIGITS = re.compile(r"\d+(?:\.\d+)?|\.\d+")


def _numbers_of_the_spec(subtask: object, spec_dir: Path) -> set[Decimal] | None:
    """Every number the approved spec holds for this subtask; ``None`` when unknown.

    Left out are headings, list numbers and the numbered criteria the subtask does
    not cite. In doubt a line counts: a number too many only demands more.
    """
    from agents.source_suite import approved_criteria  # noqa: PLC0415 - lazy
    from spec_sources import verbatim_body  # noqa: PLC0415 - lazy

    cited = {
        f"AC#{int(n)}"
        for n in _CITED_AC.findall(
            f"{getattr(subtask, 'description', '')} {getattr(subtask, 'rationale', '')}"
        )
    }
    try:
        criteria = dict(approved_criteria(spec_dir))
        spec = (spec_dir / "context" / "aifactory_spec.md").read_text()
        body = verbatim_body(spec) or spec
    except Exception as exc:  # noqa: BLE001 - then the check works on the words alone
        _gen_log.debug("criterion numbers: spec not readable (%s)", exc)
        return None
    if not cited or not cited <= criteria.keys():
        return None
    kept = [criteria[ac] for ac in cited]
    for line in body.splitlines():
        item = _LIST_ITEM.match(line)
        if item is None:
            kept.append("" if line.startswith("#") else line)
        elif (
            f"AC#{item[1]}" in cited or criteria.get(f"AC#{item[1]}") != item[2].strip()
        ):
            kept.append(item[2])
    text = "\n".join(kept)
    # 1_300 and 1,000 as one number, and [3,7] as two.
    joined = re.sub(r"(?<=\d)[_,](?=\d)", "", text)
    return {Decimal(n) for n in _DIGITS.findall(text) + _DIGITS.findall(joined)}


def _criterion_text(subtask: object, spec_dir: Path | None = None) -> str:
    """The criterion this subtask claims, as the Planner carried it.

    ``description`` is the planner's restatement of the acceptance criterion and
    is where the worked-example values live. ``rationale`` (the raw "AC#N: ..."
    line) is the fallback for plans that put the values only there — union'ing
    both would widen the literal set for no gain on the common shape.

    With ``spec_dir`` only the numbers are returned, without those that only the
    Planner wrote (#1994): "JUnit 5" is no value to assert.
    """
    from agents.criterion_literals import criterion_literals  # noqa: PLC0415 - lazy

    text = (getattr(subtask, "description", None) or "").strip()
    if not text:
        text = (getattr(subtask, "rationale", None) or "").strip()
    stated = _numbers_of_the_spec(subtask, spec_dir) if spec_dir else None
    if stated is None:
        return text
    return " ".join(
        spelled
        for value, spelled in criterion_literals(text).items()
        if value in stated
    )


def _criterion_literal_check(
    subtask: object, source: str, spec_dir: Path | None = None
) -> "LiteralDriftResult | None":
    """Run the #888 criterion-literal check, or ``None`` when it is off.

    Best-effort by construction: the check is pure and unit-tested, but an
    unexpected error must not fail a healthy suite — it degrades to "no
    finding", exactly like the assertion-drift guard.
    """
    from agents.criterion_literals import (  # noqa: PLC0415 - lazy by design
        check_criterion_literals,
        enabled,
    )

    if not enabled():
        return None
    text = _criterion_text(subtask, spec_dir)
    if not text:
        return None
    try:
        return check_criterion_literals(
            text, source, language=getattr(subtask, "language", None)
        )
    except Exception as exc:  # noqa: BLE001 — never block a healthy suite
        _gen_log.warning("criterion-literal check errored (%s); skipping", exc)
        return None


def _criterion_authority_check(
    subtask: object, source: str
) -> "AuthorityResult | None":
    """Run the #995 spec-authority check, or ``None`` when it is off.

    Best-effort like its sibling: pure and unit-tested, but an unexpected error
    must not fail a healthy suite.
    """
    from agents.criterion_authority import (  # noqa: PLC0415 - lazy by design
        check_criterion_authority,
        enabled,
    )

    if not enabled():
        return None
    try:
        return check_criterion_authority(
            source, language=getattr(subtask, "language", None)
        )
    except Exception as exc:  # noqa: BLE001 — never block a healthy suite
        _gen_log.warning("criterion-authority check errored (%s); skipping", exc)
        return None


# Suffixes a JS/TS module specifier may omit, plus the index forms node tries.
_JS_MODULE_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", "")
_JS_INDEX_NAMES = ("index.ts", "index.js", "index.mjs")
_IMPORT_RE = re.compile(r"""(?:from|import|require)\s*\(?\s*['"]([^'"]+)['"]""")


def _unresolvable_imports(
    source: str, project_dir: Path, test_path: Path | None = None
) -> list[str]:
    """Module specifiers in ``source`` that resolve to nothing on disk.

    Spec 182's generated jest tests imported ``app/games/tictactoe/game`` five
    times while the module sits at ``games/tictactoe/game.js``. The regex only
    matches QUOTED specifiers, so it sees JS/TS ``import``/``require`` and never
    a Python ``from x import y``.

    Two shapes are checked, because two shapes are silently rewritten by the
    jest lane's ``moduleNameMapper`` (``nix_env._write_jest_config``):

    * root-relative — contains ``/``, not scoped (``@scope/pkg``), not
      ``node:``, and does not resolve inside ``node_modules``, so a bare package
      and ``lodash/merge`` are left alone. Resolved against ``project_dir``.
    * relative (``./``, ``../``) — resolved against the TEST FILE's directory,
      which is what node does, and only when ``test_path`` is given. This is the
      ``../../.worktree/...`` habit the mapper's second rule redirects.
    """
    if test_path is not None and Path(test_path).suffix in (
        ".go",
        ".rs",
        ".java",
        ".kt",
    ):
        return []  # Go's `import "net/http/httptest"` is not a node module
    pd = Path(project_dir)
    bad: list[str] = []
    for spec in dict.fromkeys(_IMPORT_RE.findall(source)):
        if spec.startswith("."):
            if test_path is None:
                continue
            base = (Path(test_path).parent / spec).resolve()
        else:
            if spec.startswith(("node:", "@")) or "/" not in spec:
                continue
            if (pd / "node_modules" / spec.split("/")[0]).exists():
                continue
            base = pd / spec
        if _module_exists(base):
            continue
        bad.append(spec)
    return bad


def _module_exists(base: Path) -> bool:
    """Whether a JS/TS module specifier's resolved ``base`` names a real module."""
    if any((base.with_suffix(x) if x else base).is_file() for x in _JS_MODULE_SUFFIXES):
        return True
    return any((base / n).is_file() for n in _JS_INDEX_NAMES)


def _rewrite_unambiguous_imports(
    source: str, project_dir: Path, staged: Path, bad: list[str]
) -> tuple[str, list[tuple[str, str]]]:
    """Rewrite each bad specifier whose real module is UNAMBIGUOUS (#1174).

    Drops leading path segments until the remainder resolves under
    ``project_dir`` (``app/games/tictactoe/game`` -> ``games/tictactoe/game``).
    Exactly one candidate -> the specifier becomes the path relative to where
    the test RUNS (``staged``), which node, jest and the Docker runner all
    resolve with no mapper. Zero or several -> left alone: a guessed module is
    a wrong test that looks right. Only the exact quoted token is replaced.
    """
    pd = Path(project_dir)
    rewrites: list[tuple[str, str]] = []
    for spec in bad:
        parts = [s for s in spec.split("/") if s not in ("", ".", "..")]
        candidates = {
            "/".join(parts[k:])
            for k in range(1, len(parts))
            if _module_exists(pd / "/".join(parts[k:]))
        }
        if len(candidates) != 1:
            continue
        rel = os.path.relpath(pd / candidates.pop(), Path(staged).parent)
        new = Path(rel).as_posix()
        new = new if new.startswith(".") else f"./{new}"
        for q in ('"', "'"):
            source = source.replace(f"{q}{spec}{q}", f"{q}{new}{q}")
        rewrites.append((spec, new))
    return source, rewrites


def _import_retry_budget() -> int:
    """``TFACTORY_GEN_IMPORT_RETRIES`` (default 1): extra generation sessions
    for a test whose imports still resolve to nothing after the rewrite."""
    try:
        return max(0, int(os.environ.get("TFACTORY_GEN_IMPORT_RETRIES", "1")))
    except ValueError:
        return 1


def _append_status_list(spec_dir: Path, key: str, entries: list[str]) -> None:
    if entries:
        prior = _read_status(spec_dir).get(key) or []
        _write_status_patch(spec_dir, **{key: [*prior, *entries]})


def _import_feedback(bad: list[str], rel: str) -> str:
    listed = "\n".join(f"- `{s}`" for s in bad)
    return (
        "\n\n## IMPORT FIX REQUIRED\n\n"
        f"The test you wrote at `{rel}` imports module(s) that do not exist in "
        f"the project:\n{listed}\n\n"
        "It runs from its own path inside the project checkout, so write each "
        "import relative to that file and point it at a module that exists "
        "(look it up; do not invent a path prefix such as `app/`). Keep every "
        "assertion as it is. Write the file again at the same path.\n"
    )


def _import_pass(
    spec_dir: Path, project_dir: Path, sid: str, test_path: Path, staged: Path
) -> list[str] | None:
    """Read the test, apply the unambiguous rewrites, return what is still bad.

    None when the file is gone (a retry session that did not write it).
    """
    if not test_path.exists():
        return None
    source = test_path.read_text()
    bad = _unresolvable_imports(source, project_dir, staged)
    if bad:
        source, done = _rewrite_unambiguous_imports(source, project_dir, staged, bad)
        if done:
            test_path.write_text(source)
            _append_status_list(
                spec_dir,
                "import_rewrites",
                [f"{sid}: {old!r} -> {new!r}" for old, new in done],
            )
            bad = _unresolvable_imports(source, project_dir, staged)
    return bad


async def _repair_imports(
    spec_dir: Path,
    project_dir: Path,
    subtask: object,
    rel: str,
    retry: Callable[[str], Awaitable[str]],
) -> None:
    """Rewrite what is unambiguous, retry (bounded) what is not (#1174).

    ``retry(feedback)`` runs one more generation session for this subtask with
    ``feedback`` appended to its prompt and returns the session status. Never
    routed to the Planner: #1192 rejected unresolvable imports into a replan and
    #1194 reverted it for the cost (committed 6 -> 3, 24.7 -> 47.0 min). What
    still does not resolve after the budget is recorded by the caller, and
    generation continues (the #1233 behaviour).
    """
    staged = Path(project_dir) / rel
    test_path = Path(spec_dir) / rel
    sid = str(getattr(subtask, "id", "?"))
    budget = _import_retry_budget()
    for attempt in range(budget + 1):
        bad = await asyncio.to_thread(
            _import_pass, spec_dir, project_dir, sid, test_path, staged
        )
        if not bad or attempt == budget:
            return
        await asyncio.to_thread(
            _append_status_list,
            spec_dir,
            "import_retries",
            [f"{sid}: retry {attempt + 1} for {s!r}" for s in bad],
        )
        if await retry(_import_feedback(bad, rel)) == "error":
            return  # keep the last file; the caller records what is left


def _record_unresolvable_imports(
    spec_dir: Path, subtask: object, source: str, project_dir: Path, test_path: Path
) -> list[str]:
    """Log and persist any specifier the generated test invented (#1174).

    This does NOT reject. #1192 made an unresolvable import a hard guardrail and
    #1194 reverted it: the rejection routes to a Planner replan, and the replan
    storm halved committed tests, took the browser lane from ok to not-ok and
    doubled the run (24.7 -> 47.0 min). The generation defect is real but it is
    smaller than that, so it is recorded rather than rejected.

    Recording is not optional, though. The jest lane maps ``^app/(.*)$`` to
    ``<rootDir>`` so the very same wrong import now PASSES there while still
    failing in the Docker fallback runner and in any project that really ships
    an ``app/`` tree. Naming the specifier in ``status.json`` is what keeps that
    rewrite visible instead of silently green.
    """
    try:
        bad = _unresolvable_imports(source, project_dir, test_path)
    except Exception as exc:  # noqa: BLE001 — never fail generation on a report
        _gen_log.warning("unresolvable-import scan errored (%s); skipping", exc)
        return []
    if not bad:
        return []
    entries = [f"{getattr(subtask, 'id', '?')}: unresolvable import {s!r}" for s in bad]
    _gen_log.warning(
        "gen_functional: %s imports %s, which resolves to no file in %s — the "
        "jest lane's moduleNameMapper may rewrite it to <rootDir> and hide this "
        "(TFactory#1174)",
        test_path.name,
        ", ".join(repr(s) for s in bad),
        project_dir,
    )
    # Accumulate: one patch per subtask, and a later subtask's finding must not
    # clobber an earlier one's.
    record = [*(_read_status(spec_dir).get("unresolvable_imports") or []), *entries]
    _write_status_patch(
        spec_dir,
        unresolvable_imports=record,
        gen_functional_warnings=[
            *(_read_status(spec_dir).get("gen_functional_warnings") or []),
            *entries,
        ],
    )
    return bad


def _source_guardrail_rejection(
    subtask: object,
    source: str,
    project_dir: Path,
    *,
    waive_literal: bool = False,
    spec_dir: Path | None = None,
) -> tuple[str, str] | None:
    """First guardrail to reject the generated source: ``(reason, phase)``.

    ``None`` means every guardrail passed and the file may be committed. Three
    guards run in cost order:

      1. Pre-flight static check — Python only (declared HTTP client #2017, then
         AST + subprocess introspection).
      2. Flake-risk lint — Python only (AST).
      3. Criterion-literal drift (#888) — every language; a test that never
         asserts a value its criterion states verified nothing about it.

    The pre-flight and flake guards parse Python ASTs, so they only apply to
    Python sources; for TS/JS (Playwright / Jest) and other languages they would
    false-reject valid tests. ``language=None`` is the v0.1 legacy Python path,
    so it counts as Python.
    """
    from agents.flake_risk_lint import flake_risk_lint
    from agents.preflight_static import preflight_check, undeclared_client

    is_python = (getattr(subtask, "language", None) or "python") == "python"

    undeclared = undeclared_client(source, project_dir) if is_python else None
    if undeclared:
        return (
            f"pre-flight rejected: {undeclared}",
            "gen_functional_preflight_rejected",
        )

    pre = preflight_check(source, project_dir=project_dir) if is_python else None
    if pre is not None and not pre.ok:
        reasons = (
            ", ".join(f"{f.describe()} — {f.reason[:80]}" for f in pre.failures)
            or pre.summary()
        )
        return f"pre-flight rejected: {reasons}", "gen_functional_preflight_rejected"

    flake = flake_risk_lint(source) if is_python else None
    if flake is not None and not flake.ok:
        reasons = (
            "; ".join(
                f"L{h.lineno} {h.pattern}: {h.detail[:60]}" for h in flake.rejected
            )
            or flake.summary()
        )
        return f"flake-lint rejected: {reasons}", "gen_functional_flake_rejected"

    # #888: a generator that disagrees with a criterion must not quietly assert
    # its own value instead. If a number the criterion states is absent from the
    # test's CODE (comments and docstrings excluded) the criterion was
    # reinterpreted, not tested — route it to a human.
    drift = (
        None if waive_literal else _criterion_literal_check(subtask, source, spec_dir)
    )
    if drift is not None and not drift.ok:
        return (
            "criterion-literal drift: the criterion states "
            f"{', '.join(drift.missing)} but the generated test never asserts "
            "it. Assert the criterion AS WRITTEN and let the test fail; never "
            "substitute the implementation's value (#888).",
            "gen_functional_criterion_literal_rejected",
        )

    # #995: the literal check compares VALUES, so it cannot see a test that
    # asserts the criterion correctly while its prose announces the author
    # decided the spec was wrong. That test has redefined its own oracle — the
    # generator reasoned its way to grading the specification against the
    # implementation, which is the one direction verification must never run.
    authority = _criterion_authority_check(subtask, source)
    if authority is not None and not authority.ok:
        return (
            "criterion authority: the generated test's prose passes judgement on "
            f"the specification — {authority.describe()}. A test does not get to "
            "decide the criterion is wrong; assert it AS WRITTEN and let the test "
            "fail, or raise the conflict for a human (#995).",
            "gen_functional_criterion_authority_rejected",
        )
    return None


def _two_step_enabled() -> bool:
    """``TFACTORY_GEN_TWO_STEP=0`` (or false/off) restores one session (#1502)."""
    return os.environ.get("TFACTORY_GEN_TWO_STEP", "1").lower() not in (
        "0",
        "false",
        "off",
    )


def _code_values(source: str, subtask: object) -> set[Decimal]:
    from agents.criterion_literals import code_values  # noqa: PLC0415 - lazy

    return code_values(source, getattr(subtask, "language", None))


def _regenerated_test_path(original: Path) -> Path:
    if not original.name or original.is_absolute() or ".." in original.parts:
        raise ValueError("original test path must be relative to the spec directory")
    suffix = REGEN_SUFFIX.replace("-", "_", 1)
    if original.name.endswith("_test.go"):
        return original.with_name(
            original.name.removesuffix("_test.go") + suffix + "_test.go"
        )
    stem, dot, extension = original.name.partition(".")
    if original.suffix in (".java", ".kt"):
        # Surefire finds a class by its name's end, and file and class agree.
        named = re.sub(r"(TestCase|Tests|Test|IT)$", r"Regen1\1", stem)
        return original.with_name(
            (named if named != stem else stem + "Regen1") + dot + extension
        )
    return original.with_name(stem + suffix + dot + extension)


# Only what a rename has to tell apart: comments and strings from code, and what
# a name is a member of. A Java text block and a Kotlin raw string are `block`.
_JVM_LEX_RE = re.compile(
    r"(?P<skip>\s+|//[^\n]*)|(?P<open>/\*)|(?P<block>\"\"\")|(?P<quote>\")"
    r"|'(?:\\.[^'\n]*|[^'\\\n])'|`[^`\n]+`|[\w$]+|\?\.|::|\.\.|."
)
_JVM_BLOCK_RE = re.compile(r"/\*|\*/")


def _jvm_comment_end(source: str, at: int, nested: bool) -> int:
    depth = 0
    for mark in _JVM_BLOCK_RE.finditer(source, at):
        depth += 1 if mark[0] == "/*" and (nested or not depth) else 0
        depth -= 1 if mark[0] == "*/" else 0
        if not depth:
            return mark.end()
    raise ValueError("open comment")


def _jvm_string_end(source: str, at: int, quote: str, kotlin: bool) -> int:
    """The index after the string whose ``quote`` opens at ``at``. A Kotlin
    ``${...}`` is code: it may hold strings of its own."""
    raw = kotlin and quote == '"""'
    i = at + len(quote)
    while i < len(source):
        if source.startswith(quote, i):
            i += len(quote)
            while raw and source[i : i + 1] == '"':  # quotes before the closing three
                i += 1
            return i
        if source[i] == "\\" and not raw:
            i += 2
        elif kotlin and source.startswith("${", i):
            depth, i = 1, i + 2
            while depth:
                found = _JVM_LEX_RE.match(source, i)
                if found is None:
                    raise ValueError("open template")
                if found["open"]:
                    i = _jvm_comment_end(source, i, True)
                elif found["block"] or found["quote"]:
                    i = _jvm_string_end(source, i, found[0], True)
                else:
                    depth += (found[0] == "{") - (found[0] == "}")
                    i = found.end()
        else:
            i += 1
    raise ValueError("open string")


def _jvm_tokens(source: str, kotlin: bool) -> list[tuple[str, int]]:
    """``(text, start)`` of the code: no comments, a string is one token."""
    out: list[tuple[str, int]] = []
    at = 0
    while found := _JVM_LEX_RE.match(source, at):
        end = found.end()
        if found["open"]:
            end = _jvm_comment_end(source, at, kotlin)
        elif found["block"] or found["quote"]:
            end = _jvm_string_end(source, at, found[0], kotlin)
        if not (found["skip"] or found["open"]):
            out.append((source[at:end], at))
        at = end
    return out


def _jvm_name_spots(source: str, old: str, kotlin: bool) -> list[tuple[str, int]]:
    """The tokens that are the class name ``old``; ValueError when that is unsure."""
    if not kotlin and "\\u" in source:  # Java reads it anywhere, as any character
        raise ValueError("\\u escape")
    tokens = _jvm_tokens(source, kotlin)
    if kotlin and any(
        text[0] == '"' and "$" in text and re.search(rf"\b{re.escape(old)}\b", text)
        for text, _ in tokens
    ):
        raise ValueError("a string template may name the class")
    words = [text for text, _ in tokens]
    found = [i for i, text in enumerate(words) if text.strip("`") == old]
    before = {words[i - 1] for i in found if i}
    if before & {".", "?.", "::"}:
        raise ValueError("the name is a member of something else")
    if found and not before & {"class", "object", "interface"}:
        raise ValueError("the file has no class of that name: it is someone else's")
    return [tokens[i] for i in found]


def _rename_jvm_class(path: Path, original: Path) -> bool:
    """Give the rewrite its file's class name: the original stays in the build.

    False, and nothing written, when it is not certain which text is that name.
    """
    if path.suffix not in (".java", ".kt"):
        return True
    source = path.read_text()
    try:
        spots = _jvm_name_spots(source, original.stem, path.suffix == ".kt")
    except ValueError as exc:
        _gen_log.warning("gen_functional: %s not renamed: %s", path.name, exc)
        return False
    for text, start in reversed(spots):
        renamed = text.replace(original.stem, path.stem)
        source = source[:start] + renamed + source[start + len(text) :]
    if spots:
        path.write_text(source)
    return True


async def regenerate_test(
    task_dir: Path,
    subtask: Mapping[str, Any],
    brief: str,
    *,
    project_dir: Path,
    verbose: bool = False,
) -> GeneratedTest | None:
    """Generate and guard one replacement within the evaluator's pass."""
    cleanup_path: Path | None = None
    try:
        files = subtask.get("files_to_create")
        original_id = subtask.get("id")
        if (
            subtask.get("source_suite") is not None
            or not isinstance(files, list)
            or not files
            or not isinstance(files[0], str)
            or not original_id
            or not isinstance(original_id, str)
        ):
            return None
        replacement = _regenerated_test_path(Path(files[0]))
        reserved = {ref["path"] for ref in required_suites(task_dir).values()}
        if generated_path_conflicts(
            replacement.as_posix(), reserved, task_dir, project_dir
        ):
            return None
        test_path = task_dir / replacement
        task_root = await asyncio.to_thread(task_dir.resolve)
        if (
            test_path.is_symlink()
            or test_path.exists()
            or not test_path.parent.resolve().is_relative_to(task_root)
        ):
            return None

        from test_plan import Subtask  # noqa: PLC0415 - lazy like the main generator

        test_id = original_id + REGEN_SUFFIX
        test_file = replacement.as_posix()
        replacement_data = deepcopy(dict(subtask))
        replacement_data.update(
            id=test_id, files_to_create=[test_file], status="completed"
        )
        replacement_subtask = Subtask.from_dict(replacement_data)

        cleanup_path = test_path.parent.resolve() / test_path.name
        rejection = await _generate_and_guard(
            task_dir, project_dir, replacement_subtask, verbose, brief=brief
        )
        if (
            rejection is not None
            or test_path.is_symlink()
            or test_path.resolve() != cleanup_path
            or not test_path.is_file()
            or not _rename_jvm_class(test_path, Path(files[0]))
        ):
            return None

        result = GeneratedTest(test_id, test_file, replacement_data)
        cleanup_path = None
        return result
    except Exception as exc:  # noqa: BLE001 - keep the original reject on any failure
        _gen_log.warning("gen_functional: replacement generation failed: %s", exc)
        return None
    finally:
        if cleanup_path is not None:
            with suppress(OSError):
                cleanup_path.unlink(missing_ok=True)


def _stamp(path: Path) -> int | None:
    return path.stat().st_mtime_ns if path.is_file() else None


def _take_from_checkout(
    spec_dir: Path,
    project_dir: Path,
    before: dict[str, tuple[int | None, int | None]],
) -> None:
    """Move a test the agent wrote below its working folder to the spec dir (#1993).

    Only a file that is new in the checkout, and only when this session left the
    one in the spec dir alone.
    """
    for name, (in_spec, in_checkout) in before.items():
        stray, wanted = project_dir / name, spec_dir / name
        if (
            in_checkout is None
            and _stamp(wanted) == in_spec
            and stray.is_file()
            and not stray.is_symlink()
            and stray.resolve().is_relative_to(project_dir.resolve())
            and not wanted.is_symlink()
            and wanted.parent.resolve().is_relative_to(spec_dir.resolve())
        ):
            wanted.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(stray, wanted)
            _gen_log.info("gen_functional: took %s from the code checkout", name)


async def _run_session(
    spec_dir: Path, project_dir: Path, files: list[str], prompt: str, verbose: bool
) -> str:
    """One generation session for ``files``; returns its status."""
    client = await _resolve_client(spec_dir, project_dir)
    _end_if_stopped()  # before the paid session
    before = {f: (_stamp(spec_dir / f), _stamp(Path(project_dir) / f)) for f in files}
    status, _, _ = await _invoke_session(client, prompt, spec_dir, verbose)
    _end_if_stopped()  # before a rejection can schedule a replan
    if status != "error":  # a session that broke off may leave half a file
        _take_from_checkout(spec_dir, Path(project_dir), before)
    return status


def _repair_brief(rel: str, criterion: str, compiler_output: str) -> str:
    return (
        f"\n\n## REPAIR {rel}\n"
        "This file exists and does not compile or load. Read it and write it again "
        "with only what the compiler message below needs. Keep every test function, "
        "every assertion and every expected value as they are; do not skip a test.\n\n"
        f"Criterion: {criterion}\n\nCompiler output:\n```\n{compiler_output}\n```\n"
    )


# Build output; and git, whose link file in a worktree leads back to the real one.
_NOT_COPIED = frozenset({"target", "node_modules", ".git"})


def _plain(path: str) -> bool:
    """A file, folder or link that is still there: not a pipe or a socket."""
    try:
        mode = os.lstat(path).st_mode
    except OSError:
        return False
    return stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode)


def _copy_for_repair(source: Path, copy: Path) -> Path:
    """``source`` as a repair session may see and change it; where that is."""

    def skip(folder: str, names: list[str]) -> set[str]:
        return {
            n
            for n in names
            if n in _NOT_COPIED or not _plain(os.path.join(folder, n))  # noqa: PTH118
        }

    shutil.copytree(source, copy, symlinks=True, ignore=skip)
    copy = copy.resolve()  # before the session: it may replace the folder by a link
    for link in copy.rglob("*"):
        if link.is_symlink() and not link.resolve().is_relative_to(copy):
            link.unlink()  # it leads out of the copy
    return copy


def _own_file(path: Path, spec_dir: Path) -> bool:
    return not path.is_symlink() and path.resolve().is_relative_to(spec_dir.resolve())


def _read_back(spec_copy: Path, rel: str) -> str | None:
    """The repaired test, if it is still a plain file inside the copy."""
    mine = spec_copy / rel
    # Against the copy's own path: the session may have replaced it by a link.
    if mine.is_symlink() or not mine.is_file():
        return None
    if not mine.resolve().is_relative_to(spec_copy):
        return None
    return mine.read_text(errors="replace")


async def repair_test(
    spec_dir: Path,
    project_dir: Path,
    subtask: Mapping[str, Any],
    compiler_output: str,
    *,
    verbose: bool = False,
) -> bool:
    """Have the generation session repair a test that does not build (#2052).

    The session works on throwaway copies of the checkout and the spec dir; only
    the test file is read back from them. True when it was repaired and lost
    nothing. A session that failed, timed out or dropped a test or an assertion
    leaves the old file.
    """
    from agents.evaluator import _repair_diff  # noqa: PLC0415
    from agents.handback.assertion_manifest import lost_in_repair  # noqa: PLC0415
    from prompts_pkg.prompts import (  # noqa: PLC0415 - lazy for SDK dependencies
        MAX_REPAIR_DIFF,
        get_tfactory_gen_functional_prompt,
    )
    from test_plan import Subtask  # noqa: PLC0415 - lazy like the main generator

    rel = str(subtask["files_to_create"][0])
    path = spec_dir / rel
    if not _own_file(path, spec_dir):
        return False
    try:
        before = path.read_text(errors="replace")
        task = Subtask.from_dict(dict(subtask))
        with tempfile.TemporaryDirectory(
            prefix="tf_repair_", ignore_cleanup_errors=True
        ) as folder:
            work = Path(folder)
            project_copy = _copy_for_repair(
                Path(project_dir), work / "project" / Path(project_dir).name
            )
            spec_copy = _copy_for_repair(spec_dir, work / "spec" / spec_dir.name)
            prompt = get_tfactory_gen_functional_prompt(
                spec_copy,
                project_copy,
                task,
                framework_descriptor=_resolve_framework_descriptor(task),
            ) + _repair_brief(rel, _criterion_text(task), compiler_output)
            # One session a round: the next round is the retry.
            client = await _resolve_client(spec_copy, project_copy)
            _end_if_stopped()  # before the paid session
            # The real spec dir takes the task log, the tokens and the ceiling.
            status, _, _ = await _invoke_session(client, prompt, spec_dir, verbose)
            _end_if_stopped()
            after = _read_back(spec_copy, rel)
        if status == "error" or after is None:
            return False
        lost = lost_in_repair(path.suffix, before, after, compiler_output, path.name)
        if lost is None:
            gone = _code_values(before, task) - _code_values(after, task)
            lost = f"expected values {sorted(map(str, gone))}" if gone else None
        if lost is None and len(_repair_diff(rel, before, after)) > MAX_REPAIR_DIFF:
            lost = "too much was rewritten to show the judges"
        rejection = _source_guardrail_rejection(
            task, after, project_dir, spec_dir=spec_dir
        )
        if after == before or lost or rejection or not _own_file(path, spec_dir):
            _gen_log.warning(
                "gen_functional: repair of %s thrown away: %s",
                rel,
                lost or (rejection[0] if rejection else "nothing changed"),
            )
            return False
        path.write_text(after)
    except Exception as exc:  # noqa: BLE001 - the old file stays, and stays not run
        _gen_log.warning("gen_functional: repair of %s failed: %s", rel, exc)
        return False
    return True


async def _generate_and_guard(
    spec_dir: Path,
    project_dir: Path,
    subtask: "Subtask",
    verbose: bool,
    *,
    brief: str | None = None,
) -> tuple[str, str, str | None] | Literal["session_error"] | None:
    """Return a guard rejection (reason, phase, source), a session error, or success."""
    from prompts_pkg.prompts import (  # noqa: PLC0415 - lazy for SDK dependencies
        get_tfactory_gen_functional_prompt,
    )

    files = _files_to_create(subtask)
    test_path = spec_dir / files[0]
    replacement_path = test_path.resolve() if brief is not None else None

    async def _run(prompt: str) -> str:
        if brief:
            prompt += "\n\n" + brief
        status = await _run_session(spec_dir, project_dir, files, prompt, verbose)
        if replacement_path is not None and (
            test_path.is_symlink() or test_path.resolve() != replacement_path
        ):
            raise ValueError("replacement test path changed during generation")
        return status

    # Resolve the framework descriptor (v0.2 polyglot path). For v0.1-style
    # subtasks (framework=None) the descriptor is None, which triggers the
    # legacy prompt + DeprecationWarning.
    framework_descriptor = _resolve_framework_descriptor(subtask)

    # #1502: two steps. The assertion step never sees the diff; the wiring step
    # does, for imports/signatures/fixtures only, and may not change the values.
    two_step = (
        framework_descriptor is not None
        and len(files) == 1
        and not getattr(framework_descriptor, "multi_artifact", False)
        and _two_step_enabled()
    )
    locked: set[Decimal] | None = None
    for step in ("assert", "wire") if two_step else ("single",):
        prompt = get_tfactory_gen_functional_prompt(
            spec_dir,
            project_dir,
            subtask,
            framework_descriptor=framework_descriptor,
            step=step,
        )
        if await _run(prompt) == "error":
            return "session_error"
        if step == "assert":
            if not test_path.exists():
                break  # no draft: skip wiring, the no-write rejection below applies
            # Only the criterion's own values are locked: the draft also holds
            # guessed ids, ports and timeouts that wiring must be free to fix (#1516).
            from agents.criterion_literals import (  # noqa: PLC0415 - lazy
                criterion_literals,
            )

            locked = _code_values(test_path.read_text(), subtask) & set(
                criterion_literals(_criterion_text(subtask, spec_dir))
            )

    # Did the agent actually write the file?
    exists = test_path.is_file() if replacement_path is not None else test_path.exists()
    if not exists:
        return (
            "agent did not Write the expected test file",
            "gen_functional_no_write",
            None,
        )

    async def _retry(feedback: str) -> str:
        status = await _run(prompt + feedback)
        if status == "error" and replacement_path is not None:
            raise RuntimeError("replacement import repair session failed")
        return status

    # Imports are judged from where the test RUNS — staged at its authored path
    # inside the project checkout — not from the spec dir it is written to.
    await _repair_imports(spec_dir, project_dir, subtask, files[0], _retry)
    source = test_path.read_text()
    if locked:
        gone = sorted(locked - _code_values(source, subtask))
        if gone:
            return (
                "an expected value written from the criterion before the diff "
                f"was shown is missing from the final test: {[str(v) for v in gone]}",
                "gen_functional_assertions_changed",
                None,
            )
    _record_unresolvable_imports(
        spec_dir, subtask, source, project_dir, Path(project_dir) / files[0]
    )
    rejection = _source_guardrail_rejection(
        subtask, source, project_dir, spec_dir=spec_dir
    )
    return (*rejection, source) if rejection is not None else None


async def _generate_one_subtask(
    spec_dir: Path,
    project_dir: Path,
    plan: "ImplementationPlan",
    plan_file: Path,
    subtask: "Subtask",
    tests_generated: int,
    verbose: bool,
) -> str:
    """Generate, guard, and record ONE subtask's test file.

    Returns one of:
      ``"generated"`` — file written and both guards passed (caller counts it)
      ``"skipped"``   — recoverable per-subtask failure; move to the next one
      ``"rejected"``  — a guardrail rejected and a Planner replan was scheduled;
                        the caller must stop the loop (return False)
    """
    files = _files_to_create(subtask)
    if not files:
        subtask.fail("subtask had no files_to_create — Planner emit error")
        return "skipped"

    result = await _generate_and_guard(spec_dir, project_dir, subtask, verbose)
    if result == "session_error":
        _gen_log.warning(
            "gen_functional: session error on subtask %s — skipping", subtask.id
        )
        subtask.fail("SDK session returned status=error")
        return "skipped"

    if result is not None:
        reason, phase, source = result
        rejection: tuple[str, str] | None = reason, phase
        if source is not None and _waive_repeated_literal_rejection(
            spec_dir, subtask, rejection
        ):
            # Only the literal gate is waived; authority etc. still run.
            rejection = _source_guardrail_rejection(
                subtask, source, project_dir, waive_literal=True
            )
        if rejection is not None:
            reason, phase = rejection
            _reject_subtask_for_replan(
                spec_dir,
                project_dir,
                plan,
                plan_file,
                subtask,
                test_path=(
                    None if phase == "gen_functional_no_write" else spec_dir / files[0]
                ),
                reason=reason,
                phase=phase,
                tests_generated=tests_generated,
            )
            return "rejected"

    subtask.complete(output=f"wrote {files[0]}")
    return "generated"


def _maybe_scaffold_auth(spec_dir: Path, pending: list) -> None:
    """Scaffold the storageState login-once setup if any browser subtask needs auth.

    #107 (task 5): when a browser subtask authenticates against a ref-auth
    target, scaffold auth.setup.ts (logs in once) + a requires_auth Playwright
    config whose tests depend on the setup project + reuse its session.
    Best-effort: scaffolding must never fail the generation run.
    """
    needs_auth = any(
        getattr(st, "requires_auth", False)
        and "browser" in str(getattr(st, "lane", "")).lower()
        for st in pending
    )
    if not needs_auth:
        return
    try:
        from agents.evidence import scaffold_auth_setup

        scaffold_auth_setup(spec_dir)
    except Exception:  # noqa: BLE001 - never break generation on scaffolding
        pass


async def _finish_without_pending(
    spec_dir: Path,
    project_dir: Path,
    plan: "ImplementationPlan",
    suites: dict[str, dict[str, str]],
) -> bool:
    """Nothing left to generate: verify what earlier passes committed, or say why not."""
    from test_plan import SubtaskStatus  # noqa: PLC0415

    lost = _lost_subtask_warnings(plan)
    # (B) #707: no pending subtasks left, but earlier runs may have
    # committed real test files for subtasks that are now COMPLETED
    # (the rest went STUCK via the replan budget). Verify what we CAN
    # instead of emitting nothing — don't let a couple of stuck
    # subtasks zero out a spec whose other tests are ready to run.
    committed = _committed_test_subtasks(spec_dir, plan)
    if committed:
        stuck = any(
            not st.source_suite and st.status == SubtaskStatus.STUCK
            for phase in plan.phases
            for st in phase.subtasks
        )
        partial = bool(lost) or stuck or len(committed) > len(suites)
        # only lost subtasks: nothing is stuck, so do not say so
        own = (
            [
                f"partial plan: verifying {len(committed)} committed "
                "test(s); remaining subtasks are stuck (see replan_reasons)"
            ]
            if stuck or (partial and not lost)
            else []
        )
        _write_status_patch(
            spec_dir,
            status="generated",
            phase=(
                "gen_functional_partial_verify"
                if partial
                else "gen_functional_complete"
            ),
            tests_generated=len(committed) - len(suites),
            **{
                "gen_functional_warnings": own,
                **_lost_patch(spec_dir, plan, *own),
            },
        )
        await _advance_to_evaluator(spec_dir, project_dir)
        _advance_to_review(spec_dir, project_dir)
        return True
    # #1253: this is the LEGITIMATE zero — the plan asked for nothing,
    # so nothing was generated. State it as a machine-readable reason,
    # not only as prose in a warning, so the completion envelope can
    # tell it apart from "generation silently produced nothing". A
    # warning nobody parses is the same green as no warning at all.
    own = ["no pending subtasks to generate"]
    _write_status_patch(
        spec_dir,
        status="generated_empty",
        phase="gen_functional_no_pending",
        tests_generated=0,
        verify_skip_reason="no pending subtasks to generate",
        **{
            "gen_functional_warnings": own,
            **_lost_patch(spec_dir, plan, *own),
        },
    )
    return True


async def run_gen_functional(  # noqa: PLR0911 - early-exit gates
    spec_dir: Path,
    project_dir: Path,
    mode: Literal["initial", "rerun"] = "initial",
    verbose: bool = False,
) -> bool:
    """Generate a test file for each pending subtask, across all lanes.

    Per-subtask loop (see ``_generate_one_subtask``):
      1. Build prompt via get_tfactory_gen_functional_prompt
      2. SDK session — the agent uses Write to emit ONE test file
      3. Pre-flight static check on the emitted source (commit 2 module)
      4. Flake-risk lint on the source (commit 3 module)
      5. If both pass → mark subtask completed, accumulate count
         If either rejects → delete file, write context/replan_request.json,
         schedule Planner replan, return False (stops the loop; next
         iteration handles whatever the replan emits)
      6. Session error → mark subtask failed, continue with the next

    Status transitions:
      pending/planned → generating → generated (with tests_generated count)
                                   → generated_empty (0 pending subtasks)
                                   → gen_functional_failed (hard error)
                                   → replan_needed (guardrail rejected;
                                                    Planner replan
                                                    auto-scheduled)
    """
    if not spec_dir.is_dir():
        _gen_log.error("gen_functional: spec_dir %s does not exist", spec_dir)
        return False

    from agents.services_gate import (  # noqa: PLC0415 - lazy by design
        halt_if_services_declared,
    )

    if source_identity.halt(spec_dir, "gen_functional") or await asyncio.to_thread(
        committed_env.halt_if_not_reproducible, spec_dir, project_dir
    ):
        return False

    if halt_if_services_declared(spec_dir, project_dir):
        return True

    try:
        _write_status_patch(
            spec_dir,
            status="generating",
            phase=f"gen_functional_{mode}_started",
        )

        from test_plan import ImplementationPlan

        plan_file = spec_dir / "test_plan.json"
        if not plan_file.exists():
            _write_status_patch(
                spec_dir,
                status="gen_functional_failed",
                phase="gen_functional_no_plan",
                gen_functional_error="test_plan.json missing — Planner didn't run?",
            )
            return False

        plan = ImplementationPlan.load(plan_file)
        suites = validate_suite_plan(spec_dir, project_dir, plan.to_dict())
        pending = _collect_pending_subtasks(plan)
        if not pending:
            return await _finish_without_pending(spec_dir, project_dir, plan, suites)

        tests_generated = 0
        total = len(pending)
        for idx, subtask in enumerate(pending, start=1):
            # Heartbeat before each subtask: a multi-subtask generation can run
            # many minutes, and `_generate_one_subtask` writes no status of its
            # own, so without this the spec's `updated_at` freezes for the whole
            # loop and the #95 liveness watchdog false-stalls a healthy run. One
            # patch per subtask keeps `updated_at` fresh so a stall verdict means
            # the process is genuinely gone, not just busy (#742/#774).
            _write_status_patch(
                spec_dir,
                status="generating",
                phase=f"gen_functional_subtask_{idx}_of_{total}",
            )
            outcome = await _generate_one_subtask(
                spec_dir,
                project_dir,
                plan,
                plan_file,
                subtask,
                tests_generated,
                verbose,
            )
            if outcome == "rejected":
                return False
            if outcome == "generated":
                tests_generated += 1

        plan.save(plan_file)

        # #1911: `tests_generated` so far counts this pass only. Earlier passes'
        # test files are still on disk and still to be verified.
        committed = _committed_test_subtasks(spec_dir, plan)
        lost_patch = _lost_patch(spec_dir, plan)

        if tests_generated == 0 and all(st.source_suite for st in committed):
            _write_status_patch(
                spec_dir,
                status="gen_functional_failed",
                phase="gen_functional_no_tests_generated",
                tests_generated=0,
                gen_functional_error=(
                    "every pending subtask failed (session errors); no "
                    "tests generated and no replan request written"
                ),
                **lost_patch,
            )
            return False

        tests_generated = sum(not st.source_suite for st in committed)

        # Assertion pinning (#283): on a handback re-run the suite is
        # regenerated from scratch. If a manifest was pinned on the first
        # failure, the regenerated suite may only *add* assertions — a dropped
        # or loosened one means the verification bar moved, which can mask the
        # very bug the handback is meant to fix. Reject the cycle rather than let
        # a weakened suite advance to the Evaluator and pass. No-op on first
        # runs (nothing pinned → the gate is off), so normal generation is
        # unaffected. Best-effort: a guard error never blocks a healthy suite.
        try:
            from agents.handback.assertion_manifest import check_drift

            drift = check_drift(spec_dir, spec_dir / "tests")
        except Exception:  # noqa: BLE001 — never block generation on the guard
            drift = None
        if drift is not None and not drift.ok:
            (spec_dir / "findings").mkdir(parents=True, exist_ok=True)
            (spec_dir / "findings" / "assertion_drift.json").write_text(
                json.dumps(drift.to_dict(), indent=2)
            )
            _gen_log.warning(
                "gen_functional: assertion drift REJECTED — %d pinned test "
                "file(s) weakened/removed on re-generation: %s",
                len(drift.violations),
                [v.path for v in drift.violations],
            )
            _write_status_patch(
                spec_dir,
                status="gen_functional_failed",
                phase="assertion_drift_rejected",
                tests_generated=tests_generated,
                gen_functional_error=(
                    "regenerated suite weakened pinned assertions in "
                    f"{len(drift.violations)} file(s); rejected to preserve the "
                    "verification bar (#283)"
                ),
                **lost_patch,
            )
            return False

        _maybe_scaffold_auth(spec_dir, pending)

        _write_status_patch(
            spec_dir,
            status="generated",
            phase=(
                "gen_functional_partial_verify"
                if lost_patch
                else "gen_functional_complete"
            ),
            tests_generated=tests_generated,
            **lost_patch,
        )
        # Forward-chain to the Evaluator (Task 7, #8 — commit 1 lands the
        # scheduler + stub). Gated by ``TFACTORY_AUTO_EVALUATE`` env;
        # tests pin it off to keep this layer deterministic.
        await _advance_to_evaluator(spec_dir, project_dir)
        # Opt-in review lane (additive, parallel, never feeds the verdict path).
        # Gated by ``TFACTORY_REVIEW_LANE`` (default OFF).
        _advance_to_review(spec_dir, project_dir)
        return True

    except Exception as exc:
        _gen_log.error("gen_functional failed: %s\n%s", exc, traceback.format_exc())
        _write_status_patch(
            spec_dir,
            status="gen_functional_failed",
            phase=f"gen_functional_{mode}_exception",
            gen_functional_error=str(exc)[:500],
        )
        return False


# ─── Auto-fire scheduler ─────────────────────────────────────────────────
#
# Same GC-anchor pattern as planner's _BG_PLANNER_TASKS. The planner
# success paths call schedule_gen_functional after writing
# status=planned / planned_empty; gating on env keeps tests
# deterministic.

_BG_GEN_FUNCTIONAL_TASKS: set[asyncio.Task] = set()


def schedule_gen_functional(
    spec_dir: Path,
    project_dir: Path,
    mode: Literal["initial", "rerun"] = "initial",
) -> asyncio.Task | None:
    """Fire-and-forget Gen-Functional, gated by ``TFACTORY_AUTO_GENERATE``.

    Default off in test fixtures (set ``TFACTORY_AUTO_GENERATE=0``);
    production sets ``=1`` so the pipeline auto-advances from Planner
    to Gen-Functional with no manual step.

    Returns the scheduled asyncio.Task, or None if the env var disables
    auto-generation. Each scheduled task is anchored in
    ``_BG_GEN_FUNCTIONAL_TASKS`` until done (cleared via done_callback).
    """
    if os.environ.get("TFACTORY_AUTO_GENERATE", "1") == "0":
        return None
    task = asyncio.create_task(
        run_gen_functional(spec_dir, project_dir, mode=mode),
        name=f"generator:{spec_dir}",
    )
    _BG_GEN_FUNCTIONAL_TASKS.add(task)
    task.add_done_callback(_BG_GEN_FUNCTIONAL_TASKS.discard)
    return task
