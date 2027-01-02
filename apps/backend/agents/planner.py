"""
TFactory Planner Agent
======================

Turns an AIFactory acceptance-criteria spec + diff into a fresh, lane-tagged
``test_plan.json`` (initial mode), and revises it when Gen-Functional rejects
a subtask (replan mode).

The legacy "add subtasks to a completed spec" flow (``run_followup_planner``)
lives in ``followup_planner.py`` — it shares no logic with this module and is
re-exported below only for backward-compatible attribute access.
"""

# ---------------------------------------------------------------------------
# TFactory Planner (Tasks 5-6, #6 / Task 5 v0.2 polyglot extension #21)
#
# v0.1 (Task 5 #6): initial SDK wiring, lane-tagged subtasks, retry logic,
#   replan mode, auto-fire scheduling.
# v0.2 (Task 5 #21): polyglot schema — each subtask carries
#   (language, framework, lane, target_name, intent).
#   _validate_emitted_plan now enforces (language, framework, lane) against
#   the framework registry (error_kind="invalid_framework").
#   get_tfactory_planner_prompt injects FRAMEWORK REGISTRY + TESTS CATALOG
#   context blocks so the agent picks the right framework per subtask.
# ---------------------------------------------------------------------------
import asyncio
import json
import logging as _logging
import os
import re
import subprocess
import traceback
import weakref
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

if TYPE_CHECKING:
    from test_plan import ImplementationPlan, Subtask

from agents import committed_env, source_identity
from phase_config import DEFAULT_PHASE_MODELS, get_phase_model, resolve_model_id

from .ac_fidelity import _split_ac
from .auth_tagging import apply_requires_auth_from_config
from .followup_planner import run_followup_planner  # noqa: F401 — back-compat re-export
from .nix_env import playwright_test_dir
from .source_suite import (
    generated_path_conflicts,
    pinned_revision,
    required_suites,
    suite_toolchain,
    validate_source_file,
    validate_suite_plan,
)
from .workspace_status import (
    STOP_ACCEPTED,
    now_iso,
    read_status,
    stop_accepted,
    write_status_patch,
)

_planner_log = _logging.getLogger(__name__ + ".tfactory")

# Per-agent workspace-status infra is shared via agents.workspace_status (#451).
# These thin module-local aliases keep the existing call sites unchanged while
# the single shared implementation does the work; this module's stage
# discriminator ("planner") is bound here.
_now_iso = now_iso


def _read_status(spec_dir: Path) -> dict:
    return read_status(spec_dir)


def _write_status_patch(spec_dir: Path, **fields: object) -> None:
    if stop_accepted():
        _planner_log.info("[planner] stopped, write dropped spec=%s", spec_dir.name)
        return
    write_status_patch(spec_dir, "planner", **fields)


# Subtask cap — anything above is truncated post-emit with a warning.
_HARD_SUBTASK_CAP = 30
_SOFT_SUBTASK_WARN = 15


def _count_subtasks(plan) -> int:
    """Total subtasks across all phases."""
    return sum(len(p.subtasks) for p in plan.phases)


def _truncate_subtasks(plan, cap: int) -> int:
    """Drop subtasks past ``cap`` (keeping phase ordering).

    Returns the number of subtasks dropped.
    """
    dropped = 0
    keep = cap - sum(
        bool(getattr(st, "source_suite", None))
        for phase in plan.phases
        for st in phase.subtasks
    )
    for phase in plan.phases:
        kept = []
        for st in phase.subtasks:
            if getattr(st, "source_suite", None):
                kept.append(st)
            elif keep > 0:
                kept.append(st)
                keep -= 1
            else:
                dropped += 1
        phase.subtasks = kept
    return dropped


async def _resolve_planner_client(
    spec_dir: Path, project_dir: Path, model_override: str | None = None
):
    """Resolve the Claude Agent SDK client for the planning phase.

    Wraps the inherited `create_client` / `get_provider` factories so
    tests can monkey-patch this one function instead of two.

    ``model_override`` forces a specific model instead of the per-phase resolution
    — used by the #785 fallback to recover on the known-good default model when the
    configured planning provider fails to emit a plan.
    """
    # Heavy imports deferred to runtime so test_planner_stub.py can
    # mock the SDK surface without forcing the full backend chain
    # at module import time.
    from core.client import create_client
    from phase_config import (
        get_phase_model,
        get_phase_thinking_budget,
        get_provider_extra_kwargs,
        infer_provider_from_model,
    )
    from providers.factory import get_provider

    planning_model = model_override or get_phase_model(spec_dir, "planning", None)
    provider_name = infer_provider_from_model(planning_model)
    if provider_name == "claude":
        thinking_budget = get_phase_thinking_budget(spec_dir, "planning")
        return create_client(
            project_dir,
            spec_dir,
            planning_model,
            max_thinking_tokens=thinking_budget,
        )
    # get_provider_extra_kwargs may itself return a "model" (e.g. the stripped
    # name for openai-compatible / studio endpoints) — let it win and avoid
    # passing model= twice (TypeError: multiple values for 'model').
    extra = get_provider_extra_kwargs(provider_name, planning_model)
    # The Ollama AND OpenAI-compatible providers run file ops through TFactory's
    # ToolExecutor, sandboxed to working_dir (the SUT project). The Planner writes
    # test_plan.json into the spec/workspace dir, OUTSIDE that boundary — so allow
    # it explicitly, else the Write is denied and the plan never persists
    # (planner_invalid_missing). openai-compatible covers local Ollama reached via
    # OPENAI_COMPATIBLE_BASE_URL plus github-models. Other agentic providers
    # (codex/copilot/gemini) use their own sandboxes and don't take this kwarg.
    if provider_name in ("ollama", "openai-compatible", "github-models"):
        extra["extra_roots"] = [spec_dir]
    return get_provider(
        provider_name,
        phase="planning",
        working_dir=project_dir,
        model=extra.pop("model", planning_model),
        **extra,
    )


async def _invoke_session(
    client,
    prompt: str,
    spec_dir: Path,
    verbose: bool,
) -> tuple[str, str, dict]:
    """Thin wrapper around run_agent_session so tests can patch one symbol.

    Returns the (status, response, error_info) triple that
    run_agent_session yields.
    """
    from agents.session import run_agent_session
    from task_logger import LogPhase

    async with client:
        return await run_agent_session(
            client, prompt, spec_dir, verbose, phase=LogPhase.PLANNING
        )


def _bind_source_suites(
    spec_dir: Path,
    project_dir: Path,
    plan: "ImplementationPlan",
) -> bool:
    """Attach deterministic suite subtasks to their approved criterion phases."""
    from test_plan import (  # noqa: PLC0415 - lazy SDK imports
        Lane,
        Phase,
        Subtask,
        SubtaskStatus,
    )

    refs = required_suites(spec_dir)
    sha = pinned_revision(spec_dir) if refs else ""
    refs = {tid: dict(ref, source_sha=sha) for tid, ref in refs.items()}
    reserved = {ref["path"] for ref in refs.values()}
    for existing in plan.phases:
        for st in existing.subtasks:
            ref = getattr(st, "source_suite", None)
            if ref is not None and (
                st.id not in refs
                or ref != refs[st.id]
                or _split_ac(existing.name, existing.phase)
                != (ref["ac_id"], ref["criterion"])
            ):
                raise ValueError(f"unapproved source suite on {st.id!r}")
            if reserved and any(
                generated_path_conflicts(path, reserved, spec_dir, project_dir)
                for path in (*(st.files_to_create or ()), *(st.files_to_modify or ()))
            ):
                raise ValueError("generated output targets a required source suite")
    if not refs:
        return False
    if len(refs) > _HARD_SUBTASK_CAP:
        raise ValueError("required source suites exceed the plan's subtask budget")

    next_phase = max((phase.phase for phase in plan.phases), default=0) + 1
    for tid, ref in refs.items():
        validate_source_file(project_dir, ref["path"], sha)
        phase = next(
            (
                p
                for p in plan.phases
                if _split_ac(p.name, p.phase)[1] == ref["criterion"]
            ),
            None,
        )
        if phase is None:
            phase = Phase(phase=next_phase, name="")
            next_phase += 1
            plan.phases.append(phase)
        phase.name = f"{ref['ac_id']}: {ref['criterion']}"
        phase.subtasks = [
            st
            for st in phase.subtasks
            if st.id != tid
            and (
                getattr(st, "source_suite", None)
                or getattr(st, "lane", None) != Lane.UNIT
                or getattr(st, "framework", None) not in (None, "pytest")
            )
        ]
        phase.subtasks.append(
            Subtask(
                id=tid,
                description=f"Run checked-in {ref['path']}",
                status=SubtaskStatus.COMPLETED,
                lane=Lane.UNIT,
                language=suite_toolchain(ref["path"])[0],
                framework=suite_toolchain(ref["path"])[1],
                rationale=ref["criterion"],
                source_suite=ref,
            )
        )
    validate_suite_plan(spec_dir, project_dir, plan.to_dict())
    return True


def _validate_emitted_plan(  # noqa: PLR0911 - distinct validation errors
    spec_dir: Path, project_dir: Path
) -> tuple[bool, str, object | None]:
    """Load + validate test_plan.json the agent just wrote.

    Returns ``(ok, error_kind, plan)``:
      - ok=True, error_kind="", plan=ImplementationPlan → valid
      - ok=False, error_kind="missing"          → file not written
      - ok=False, error_kind="json"             → invalid JSON
      - ok=False, error_kind="schema"           → JSON valid but not a plan
      - ok=False, error_kind="invalid_framework" → (language, framework, lane)
          not consistent with the framework registry (v0.2 polyglot check).
      - ok=False, error_kind="invalid_test_path" → a ``files_to_create`` entry
          sits outside the framework's ``test_path_conventions``. Downstream
          reads the plan's path literally (Gen-Functional writes there,
          ``_stage_browser_specs`` stages from ``<spec_dir>/tests``), so a
          plan that puts a Playwright spec next to the SUT produces a lane
          with zero evidence (spec 172, 2026-08-26). Reject it here, where
          the retry already exists. Same kind is returned for a TypeScript
          test path planned into a project that ships no TypeScript
          (TFactory#1171).
          v0.1 subtasks that have neither language nor framework set pass
          through this check unchanged — backward-compat is preserved.
    """
    from test_plan import ImplementationPlan  # local: avoid SDK cost on import

    plan_file = spec_dir / "test_plan.json"
    if not plan_file.exists():
        return False, "missing", None
    try:
        # ImplementationPlan.load reads + parses + builds the dataclass.
        plan = ImplementationPlan.load(plan_file)
    except json.JSONDecodeError as exc:
        return False, "json", str(exc)
    except (KeyError, TypeError, ValueError) as exc:
        return False, "schema", str(exc)

    try:
        if _bind_source_suites(spec_dir, project_dir, plan):
            plan.save(plan_file)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        return False, "invalid_test_path", str(exc)

    # v0.2: validate every subtask's (language, framework, lane) against
    # the framework registry.  v0.1-style subtasks (no language / framework
    # fields) skip this check so legacy plans round-trip cleanly.
    try:
        from framework_registry import load_registry  # deferred: not on hot path

        registry = load_registry()
    except Exception as exc:
        # Registry unavailable (e.g. frameworks/ dir missing in tests).
        # Log and skip the check — a missing registry is not a plan error.
        _planner_log.warning(
            "planner: framework registry unavailable, skipping (language, framework)"
            " validation: %s",
            exc,
        )
        return True, "", plan

    # TFactory#1579: a .ts test planned into a JS-only project is rewritten to .js
    # (saved back, since downstream reads test_plan.json) rather than rejected.
    # TFactory#1616: a framework with exactly one lane (jest: unit) declared on
    # another lane is unambiguous, so the lane is rewritten rather than rejected.
    changed = _normalise_js_test_paths(plan, registry, project_dir)
    changed = _normalise_same_test_names(plan, project_dir) or changed
    if _normalise_single_lane(plan, registry) or changed:
        plan.save(plan_file)

    # Looped rather than two `if not ok: return` blocks so adding a validator
    # does not grow the return count past the strict bar (PLR0911).
    checks: tuple[tuple[Callable[[Any, Any], tuple[bool, str]], str], ...] = (
        (_validate_framework_consistency, "invalid_framework"),
        (partial(_validate_test_paths, project_dir=project_dir), "invalid_test_path"),
    )
    for check, kind in checks:
        ok, detail = check(plan, registry)
        if not ok:
            return False, kind, detail
    return True, "", plan


def _validate_framework_consistency(plan, registry) -> tuple[bool, str]:
    """Check every subtask's (language, framework, lane) against the registry.

    v0.1-style subtasks (neither ``language`` nor ``framework`` set) skip the
    check so legacy plans round-trip cleanly. Returns ``(ok, detail)`` where
    ``detail`` is the human-readable reason on failure and ``""`` on success.
    """
    for phase in plan.phases:
        for st in phase.subtasks:
            # Both None → v0.1 subtask; skip.
            if st.framework is None and st.language is None:
                continue
            # Exactly one set → malformed.
            if st.framework is None or st.language is None:
                return False, (
                    f"subtask {st.id!r}: must set both 'language' AND 'framework', "
                    f"or neither (got language={st.language!r}, "
                    f"framework={st.framework!r})"
                )
            # Framework not in registry.
            if st.framework not in registry:
                return False, (
                    f"subtask {st.id!r}: framework {st.framework!r} is not in the "
                    f"registry. Known frameworks: {sorted(registry.keys())}"
                )
            descriptor = registry[st.framework]
            # Language mismatch.
            if descriptor.language != st.language:
                return False, (
                    f"subtask {st.id!r}: framework {st.framework!r} targets language "
                    f"{descriptor.language!r}, but subtask declared "
                    f"language={st.language!r}"
                )
            # Lane not supported by this framework.
            lane_str = st.lane.value if hasattr(st.lane, "value") else str(st.lane)
            supported = [
                ln.value if hasattr(ln, "value") else str(ln) for ln in descriptor.lanes
            ]
            if lane_str not in supported:
                return False, (
                    f"subtask {st.id!r}: framework {st.framework!r} supports lanes "
                    f"{supported}, but subtask declared lane {lane_str!r}"
                )

    return True, ""


def _glob_matches(pattern: str, rel: str) -> bool:
    """Globstar match: ``**/`` spans zero or more directories, ``*`` and ``?``
    stop at ``/``. ``fnmatch`` is the wrong tool here -- its ``*`` crosses
    ``/`` and its ``**/`` demands at least one directory, so
    ``tests/**/test_*.py`` would reject ``tests/test_x.py``.
    """
    out, i = "", 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out += "(?:.*/)?"
            i += 3
        elif pattern[i] == "*":
            out += "[^/]*"
            i += 1
        elif pattern[i] == "?":
            out += "[^/]"
            i += 1
        else:
            out += re.escape(pattern[i])
            i += 1
    return re.fullmatch(out, rel) is not None


# Vendored / generated trees say nothing about what the project is written in:
# node_modules ships .ts type declarations for packages a plain-JS app merely
# consumes, which is exactly the false TypeScript signal this must not read.
_NON_SOURCE_DIRS = frozenset({".git", "node_modules", "dist", "build", ".next"})


def _project_is_plain_javascript(project_dir: Path) -> bool:
    """True when the checkout ships JavaScript and no TypeScript.

    A POSITIVE JavaScript signal is required, not merely the absence of
    TypeScript: an empty or non-Node checkout must read as "unknown" and leave
    path validation exactly as it was.

    Best-effort — an unreadable tree returns False, which only ever loosens the
    check.
    """
    if (project_dir / "tsconfig.json").exists():
        return False
    has_js = has_ts = False
    try:
        for _root, dirs, files in os.walk(project_dir):
            dirs[:] = [d for d in dirs if d not in _NON_SOURCE_DIRS]
            for name in files:
                ext = Path(name).suffix.lower()
                if ext in (".ts", ".tsx"):
                    has_ts = True
                elif ext in (".js", ".jsx", ".mjs", ".cjs"):
                    has_js = True
            if has_ts:
                return False
    except OSError:
        return False
    return has_js


def _normalise_single_lane(plan: Any, registry: Any) -> bool:
    """Move an 'api'-lane subtask onto its unit-only framework's unit lane
    (TFactory#1616: the planner put jest on lane 'api' twice and died). Other
    wrong lanes (a browser lane on kotlin) stay rejected. True when changed."""
    from test_plan.enums import Lane  # noqa: PLC0415 - lazy, as elsewhere here

    changed = False
    for phase in plan.phases:
        for st in phase.subtasks:
            desc = registry.get(st.framework) if st.framework else None
            if (
                desc is not None
                and tuple(desc.lanes) == (Lane.UNIT,)
                and st.lane == Lane.API
            ):
                st.lane = Lane.UNIT
                changed = True
    return changed


def _normalise_js_test_paths(plan: Any, registry: Any, project_dir: Path) -> bool:
    """Rewrite ``.ts``/``.tsx`` test paths to ``.js``/``.jsx`` in a plain-JavaScript
    project, for frameworks that offer a JavaScript convention (TFactory#1579:
    the planner emitted .ts twice and died). True when anything changed."""
    if not _project_is_plain_javascript(project_dir):
        return False
    changed = False
    for phase in plan.phases:
        for st in phase.subtasks:
            desc = registry.get(st.framework) if st.framework else None
            if desc is None or not any(
                pat.endswith((".js", ".jsx"))
                for pat in desc.test_path_conventions or []
            ):
                continue
            new = [
                re.sub(r"\.ts(x?)$", r".js\1", rel) for rel in st.files_to_create or []
            ]
            if new != (st.files_to_create or []):
                st.files_to_create = new
                changed = True
    return changed


def _python_test_files(project_dir: Path) -> dict[str, set[str]]:
    """File name -> paths of the project's Python tests, dependencies left out."""
    found: dict[str, set[str]] = {}
    for folder, dirs, files in os.walk(project_dir):
        dirs[:] = [
            d for d in dirs if d[0] != "." and d not in ("node_modules", "venv", "env")
        ]
        for name in files:
            if name.endswith(".py") and ("test_" in name or "_test" in name):
                rel = Path(folder, name).relative_to(project_dir).as_posix()
                found.setdefault(name, set()).add(rel)
    return found


def _normalise_same_test_names(plan: Any, project_dir: Path) -> bool:
    """Give each planned Python test its own file name (#2041): pytest stops at the
    second ``test_summary.py`` of a project whose test folders are no packages.
    True when anything changed."""
    taken = _python_test_files(project_dir)
    subtasks = [st for phase in plan.phases for st in phase.subtasks]
    planned = {Path(rel).name for st in subtasks for rel in st.files_to_create or []}
    changed = False
    for st in subtasks:
        new = []
        for rel in st.files_to_create or []:
            path, n = Path(rel), 1
            while path.suffix == ".py" and (
                taken.get(path.name, set()) - {path.as_posix()}
                or (n > 1 and path.name in planned)
            ):
                # "_tf": never the name of a test the project wrote itself, and the
                # same name when the test is planned again.
                stem = Path(rel).stem.removeprefix("test_")
                number = n if n > 1 else ""
                path = path.with_name(f"test_{path.parent.name}_{stem}_tf{number}.py")
                n += 1
            taken.setdefault(path.name, set()).add(path.as_posix())
            planned.add(path.name)
            new.append(path.as_posix() if path != Path(rel) else rel)
        if new != (st.files_to_create or []):
            st.files_to_create = new
            changed = True
    return changed


def _matches_conventions(desc: Any, rel: str, project_dir: Path) -> bool:
    if any(_glob_matches(pat, rel) for pat in desc.test_path_conventions):
        return True
    td = playwright_test_dir(project_dir) if desc.name == "playwright" else None
    return bool(td) and any(
        _glob_matches(f"{td}/**/*.spec.{ext}", rel) for ext in ("ts", "js")
    )


def _validate_test_paths(
    plan: Any, registry: Any, project_dir: Path
) -> tuple[bool, str]:
    """Every ``files_to_create`` entry must match one of the subtask's
    framework ``test_path_conventions`` (fnmatch globs, as the registry
    validator compiles them). Subtasks without a framework, and frameworks
    that declare no conventions, are not checked. Also rejects absolute
    paths and ``..`` -- the path is joined onto the spec workspace verbatim.

    A ``.ts``/``.tsx`` test planned into a plain-JavaScript checkout is rejected
    too (TFactory#1171): spec 161 built a JavaScript tic-tac-toe and the plan
    named ``tests/*.test.ts``, because the whole jest lane is described as
    TypeScript -- the registry's language, its ``test_path_conventions`` and its
    ``context_block`` all say so -- and nothing downstream ever consults the
    project. Only frameworks that offer a JavaScript convention are held to it,
    so this cannot reach a framework with no ``.js`` form to fall back on.
    """
    plain_js = _project_is_plain_javascript(project_dir)
    for phase in plan.phases:
        for st in phase.subtasks:
            desc = registry.get(st.framework) if st.framework else None
            if desc is None or not desc.test_path_conventions:
                continue
            js_form = plain_js and any(
                pat.endswith((".js", ".jsx")) for pat in desc.test_path_conventions
            )
            for rel in st.files_to_create or []:
                parts = Path(rel).parts
                if Path(rel).is_absolute() or ".." in parts:
                    return False, (
                        f"subtask {st.id!r}: files_to_create entry {rel!r} must be "
                        "a plain path relative to the spec workspace"
                    )
                if js_form and rel.endswith((".ts", ".tsx")):
                    return False, (
                        f"subtask {st.id!r}: files_to_create entry {rel!r} is a "
                        f"TypeScript test, but this project ships JavaScript and no "
                        f"TypeScript -- write the JavaScript form instead "
                        f"(framework {st.framework!r} conventions: "
                        f"{list(desc.test_path_conventions)})"
                    )
                if not _matches_conventions(desc, rel, project_dir):
                    return False, (
                        f"subtask {st.id!r}: files_to_create entry {rel!r} does not "
                        f"match any test_path_conventions of framework "
                        f"{st.framework!r}: {list(desc.test_path_conventions)}"
                    )
    return True, ""


# ─── Replan helpers (commit 5 of 6) ────────────────────────────────────────

# After this many replans on a single subtask, mark it stuck. The Triager
# omits stuck subtasks from the commit phase but they remain in the plan
# for the report.
_STUCK_AFTER_REPLANS = 2
# Global ceiling on total replans across the whole plan. "Stuck" only flags a
# single subtask (the Triager omits it) but does not halt the run, so a plan can
# oscillate plan<->generate indefinitely. When the summed replan_count over all
# subtasks hits this budget, fail the run loudly instead of looping forever.
_GLOBAL_REPLAN_BUDGET = 12


# Distinct subtasks rejected for the SAME normalised reason before we call the
# cause systemic rather than per-subtask. Two is a coincidence; three is a
# pattern worth naming in the failure.
_SYSTEMIC_CAUSE_MIN_SUBTASKS = 3
_FINGERPRINT_CHARS = 80
# Volatile pieces of a rejection reason: subtask ids, line/column numbers, hex
# digests, quoted paths. Two subtasks failing the same way produce reasons that
# differ only in these, so they must be stripped before comparing.
_VOLATILE_RE = re.compile(r"(0x[0-9a-f]+|\b\d+\b|'[^']*'|\"[^\"]*\"|`[^`]*`)")


def _reason_fingerprint(reason: str) -> str:
    """Normalise a rejection reason so the same failure compares equal."""
    return _VOLATILE_RE.sub("*", (reason or "").lower()).strip()[:_FINGERPRINT_CHARS]


def _systemic_replan_cause(spec_dir: Path) -> tuple[str, int] | None:
    """The one rejection reason shared by several DIFFERENT subtasks, if any.

    The global replan budget bounds the plan<->generate loop, but exhausting it
    says only "we went round 12 times" -- and that is what a run reports when
    every lane is failing for one shared reason, which is the case worth acting
    on. Six subtasks each stuck at two replans hits the budget exactly like six
    genuinely separate problems would, and the two are indistinguishable in the
    status record even though the fix for one is a single change and for the
    other is six.

    Counts DISTINCT subtasks, not entries: a single subtask replanned twice for
    the same reason is ordinary per-subtask stuckness, already handled by
    ``_STUCK_AFTER_REPLANS``, and must not be reported as systemic.
    """
    by_fingerprint: dict[str, set[str]] = {}
    for entry in _read_status(spec_dir).get("replan_reasons") or []:
        if not isinstance(entry, dict):
            continue
        fingerprint = _reason_fingerprint(str(entry.get("reason") or ""))
        if not fingerprint:
            continue
        by_fingerprint.setdefault(fingerprint, set()).add(
            str(entry.get("subtask_id") or "")
        )
    if not by_fingerprint:
        return None
    fingerprint, subtasks = max(by_fingerprint.items(), key=lambda kv: len(kv[1]))
    if len(subtasks) < _SYSTEMIC_CAUSE_MIN_SUBTASKS:
        return None
    return fingerprint, len(subtasks)


def _load_replan_request(spec_dir: Path) -> tuple[bool, str, dict | None]:
    """Read + validate context/replan_request.json.

    Returns ``(ok, error, payload)``. On success, ``payload`` has at
    minimum the ``subtask_id`` field (other fields optional).
    """
    rr_path = spec_dir / "context" / "replan_request.json"
    if not rr_path.exists():
        return (
            False,
            "replan_request.json missing — Gen-Functional should write this",
            None,
        )
    try:
        data = json.loads(rr_path.read_text())
    except (json.JSONDecodeError, OSError) as exc:
        return False, f"replan_request.json unreadable: {exc}", None
    if not isinstance(data, dict) or "subtask_id" not in data:
        return False, "replan_request.json missing required 'subtask_id'", None
    return True, "", data


def _find_subtask_by_id(plan, subtask_id: str):
    """Locate a Subtask by ID across all phases. Returns (phase, subtask) or (None, None)."""
    for phase in plan.phases:
        for subtask in phase.subtasks:
            if subtask.id == subtask_id:
                return phase, subtask
    return None, None


def _bump_replan_count_and_maybe_stuck(
    plan,
    subtask_id: str,
    seen_count: int | None = None,
    reason: str | None = None,
    replaced: bool = True,
) -> tuple[int, bool]:
    """Count the rejection and retire the original subtask (stuck at ≥ 2).

    ``seen_count`` is the count when the rejection was recorded, so a model edit
    or a second run of the same replan cannot count one rejection twice.
    Without a replacement (``replaced`` false) the original is not retired, so
    its criterion is not lost; the count still bounds the loop.

    Returns ``(new_count, became_stuck)``. Caller is responsible for
    saving the plan back.
    """
    # Need the dataclass-level enum to set status. Imported here to keep
    # the module top-level light.
    from test_plan import SubtaskStatus

    _phase, subtask = _find_subtask_by_id(plan, subtask_id)
    if subtask is None:
        # The original subtask no longer exists — defensive no-op.
        return 0, False
    if seen_count is None:  # request written before #1910
        seen_count = subtask.replan_count or 0
    subtask.replan_count = seen_count + 1
    # The model rewrites the plan and may drop the reason.
    subtask.replan_reason = subtask.replan_reason or reason
    became_stuck = subtask.replan_count >= _STUCK_AFTER_REPLANS
    if became_stuck:
        # STUCK is a first-class SubtaskStatus member; it serialises as
        # "stuck" via to_dict and round-trips through from_dict.
        subtask.status = SubtaskStatus.STUCK
    elif replaced:
        # A replan replaces this one, or the budget ends the run; never retry it.
        subtask.fail(f"rejected, not generated again: {subtask.replan_reason}")
    return subtask.replan_count, became_stuck


def _existing_phase_ids(plan) -> set[int]:
    """Return the set of phase numbers in the plan (for the preserve check)."""
    return {p.phase for p in plan.phases}


def _check_existing_phases_preserved(
    plan_before,
    plan_after,
) -> tuple[bool, str]:
    """Verify the agent didn't drop / renumber existing phases on replan.

    Returns ``(ok, error)``. The replan prompt says "preserve every
    existing phase verbatim, append exactly one new replan-N phase".
    Soft check: phases present BEFORE must still be present AFTER (by
    .phase number). We don't deep-compare subtasks; the agent may bump
    a replan_count which is legitimate.
    """
    before_ids = _existing_phase_ids(plan_before)
    after_ids = _existing_phase_ids(plan_after)
    missing = before_ids - after_ids
    if missing:
        return False, f"agent dropped existing phases: {sorted(missing)}"
    # Allow exactly one new phase (the replan-N). If more, flag.
    new_phases = after_ids - before_ids
    if len(new_phases) > 1:
        return False, f"agent added {len(new_phases)} new phases; expected 1 replan-N"
    return True, ""


def _restore_existing_subtasks(plan_before, plan_after) -> None:
    """Keep the pre-session subtasks; take only the new ones from the model.

    The model rewrites the whole plan and can drop an earlier rejection's count
    or status, which would generate a retired subtask again (#1910). New ones go
    last, so the cap never cuts an older one, and start uncounted and pending.
    """
    from test_plan import SubtaskStatus  # noqa: PLC0415 - keeps the module light

    seen = {s.id for p in plan_before.phases for s in p.subtasks}
    old = _existing_phase_ids(plan_before)
    new = [s for p in plan_after.phases for s in p.subtasks if s.id not in seen]
    for subtask in new:
        subtask.replan_count = 0
        subtask.status = SubtaskStatus.PENDING
    added = [p for p in plan_after.phases if p.phase not in old]
    for phase in added:
        phase.subtasks = []
    plan_after.phases = plan_before.phases + added
    if plan_after.phases:
        plan_after.phases[-1].subtasks += new


def _session_error_text(error_info: object, when: str) -> str:
    """Describe why a planner session failed, using what the SDK reported.

    ``run_agent_session`` already classifies (``authentication``, ``rate_limit``,
    ...) and sanitises the failure. Recording a fixed "returned status=error"
    threw that away, so a dead credential and a broken provider produced the
    same characterless record and the task API surfaced no cause at all (#854).
    """
    info = error_info if isinstance(error_info, dict) else {}
    kind = str(info.get("type") or "").strip()
    detail = str(info.get("message") or "").strip()[:300]
    if not detail:
        # Genuinely nothing to add — say that, rather than implying a detail.
        return f"{when} session failed with no detail reported by the SDK"
    return f"{when} session failed ({kind or 'unclassified'}): {detail}"


# What an error_kind means when the session left nothing behind to quote. Only
# `missing` can reach here empty — the others carry the parse/validation text —
# but the fallback keeps any future kind from trailing off into nothing.
_ERR_KIND_MEANING = {
    "missing": "the session ended without writing test_plan.json",
}


def _planning_reached_a_model(spec_dir: Path) -> bool:
    """Did any planning session actually reach a model? (#1011)

    NOT a token check, deliberately. Ollama and the OpenAI-compatible endpoints
    report **no token counts at all** but DO report which model served the turn
    — ``usage.record_in_status`` exists to capture exactly that. A zero-token
    predicate would classify every local-model planner run as "never ran",
    suppress its legitimate retry, and blame a credential that was fine.

    The honest signal is the OBSERVED model id, which ``usage.record_in_status``
    already refuses to guess: *"NEVER the requested model — a request is not
    evidence that anything ran."* A session that never started leaves
    ``workers[planning].model`` empty while ``requested_model`` is set, and the
    record degrades to the ``model: "<synthetic>"`` seen in #1011's failure.

    Cumulative by design: ``_fold_worker`` only ever overwrites ``model`` with
    another observed id, so once ANY planning session has reached a model this
    stays True and the normal retry applies.

    Returns **True when it cannot tell** — an unreadable status must behave
    exactly as today rather than invent an auth failure. Same reason
    ``credential_validity`` keeps ``unknown`` out of ``invalid`` (#858).
    """
    try:
        # Deferred: keeps this diagnosis off the module import path, and the
        # whole call is inside the try so an import failure degrades to "cannot
        # tell" rather than taking the planner down.
        from usage import usage_block_from_status  # noqa: PLC0415

        block = usage_block_from_status(spec_dir) or {}
    except Exception:  # noqa: BLE001 - diagnosis must never break the planner
        return True
    workers = block.get("workers")
    if not isinstance(workers, list):
        # No per-phase record at all: nothing to conclude from, so behave as
        # today. (The key is omitted entirely when nothing was observed, #869.)
        return True
    for w in workers:
        if not isinstance(w, dict):
            continue
        if str(w.get("phase") or "") == "planning" and str(w.get("model") or ""):
            return True
    return False


# Planners asked to stop, from the cancel on: the session can swallow the cancel.
_STOP_REQUESTED: weakref.WeakSet[asyncio.Task[Any]] = weakref.WeakSet()


def _end_if_stop_requested() -> None:
    """End a planner that was asked to stop before it pays for another session."""
    if asyncio.current_task() in _STOP_REQUESTED:
        raise asyncio.CancelledError


async def _run_session_with_retry(  # noqa: PLR0911 - one guard clause per way a planner session can end
    spec_dir: Path,
    project_dir: Path,
    prompt: str,
    verbose: bool,
    *,
    session_error_phase: str,
    invalid_after_retry_prefix: str,
) -> tuple[bool, object | None]:
    """Invoke a planner session, validate the emitted plan, and retry once.

    Shared by initial and replan modes — only the status-phase strings differ:
      - ``session_error_phase``: written on any session ``status=error``.
      - ``invalid_after_retry_prefix``: prefix for the post-retry invalid
        phase, e.g. ``"planner_invalid_"`` → ``"planner_invalid_<kind>_after_retry"``.

    Returns ``(ok, plan)``. On failure it has already written the appropriate
    ``planner_failed`` status patch, so the caller just returns ``False``.
    """
    refs = required_suites(spec_dir)
    if refs:
        prompt += (
            "\n\nTFactory binds checked-in test suites (pytest files, or the app's own "
            "`cargo test`) for these approved criteria. Keep their criterion phases but "
            "do not generate subtasks that only run them again, or declare source_suite "
            "fields for them (preserve existing bindings on replan). "
            "Plan other criteria as usual.\n" + json.dumps(list(refs.values()))
        )
    client = await _resolve_planner_client(spec_dir, project_dir)
    session_status, _response, error_info = await _invoke_session(
        client, prompt, spec_dir, verbose
    )
    if session_status == "error":
        # No retry, deliberately. The dominant cause here is a dead credential
        # (#854), which is not transient: a second full session costs the same
        # tokens and the same minutes to reach the same verdict.
        _write_status_patch(
            spec_dir,
            status="planner_failed",
            phase=session_error_phase,
            planner_error=_session_error_text(error_info, "first"),
        )
        return False, None

    ok, err_kind, plan = _validate_emitted_plan(spec_dir, project_dir)
    if ok:
        return True, plan

    # #1011: the session returned WITHOUT error and wrote nothing because it
    # never reached a model — a dead credential, on 2026-08-07. The #854 guard
    # above misses this: it keys on ``status == "error"``, and this session did
    # not error, so control fell through to "plan missing -> retry". Retrying an
    # auth failure cannot succeed; it spends another wall-clock minute reaching
    # the same verdict, and the run is then filed under a phase that names plan
    # validity while the record's own ``model: "<synthetic>"`` says the session
    # never started.
    if not _planning_reached_a_model(spec_dir):
        _planner_log.error(
            "planner: the session never reached a model (no observed model id "
            "recorded for the planning phase) — not retrying"
        )
        _write_status_patch(
            spec_dir,
            status="planner_failed",
            phase="planner_session_never_ran",
            planner_error=(
                "the planning session never reached a model — no observed model "
                "id was recorded, so no plan could have been produced. This is an "
                "environment failure (most often an expired or revoked Claude "
                "credential), not an invalid plan. Not retried: an auth failure "
                "cannot succeed on a second attempt."
            ),
        )
        return False, None

    _end_if_stop_requested()
    _planner_log.warning(
        "planner: first session produced %s (%s); retrying once", err_kind, plan
    )
    retry_prompt = _build_retry_prompt(prompt, err_kind, str(plan or "")[:300])
    client_retry = await _resolve_planner_client(spec_dir, project_dir)
    retry_status, _r, retry_error = await _invoke_session(
        client_retry, retry_prompt, spec_dir, verbose
    )
    if retry_status == "error":
        _write_status_patch(
            spec_dir,
            status="planner_failed",
            phase=session_error_phase,
            planner_error=_session_error_text(retry_error, "retry"),
        )
        return False, None

    ok, err_kind, plan = _validate_emitted_plan(spec_dir, project_dir)
    if ok:
        return True, plan

    _end_if_stop_requested()
    # #785: the configured per-phase planning model produced no valid plan even
    # after a retry — e.g. a broken provider (Gemini CLI's trust gate / an invalid
    # GEMINI_API_KEY) that emits nothing. Rather than dead-end the whole run at
    # `planner_invalid_missing_after_retry`, make ONE final attempt on the
    # known-good DEFAULT planning model, so a misconfigured per-phase choice can't
    # block verification entirely. Skipped when the configured model already IS the
    # default (nothing to fall back to).
    fallback_model = resolve_model_id(DEFAULT_PHASE_MODELS["planning"])
    primary_model = get_phase_model(spec_dir, "planning", None)
    if fallback_model != primary_model:
        _planner_log.warning(
            "planner: %s after retry on %s; falling back to default model %s",
            err_kind,
            primary_model,
            fallback_model,
        )
        client_fb = await _resolve_planner_client(
            spec_dir, project_dir, model_override=fallback_model
        )
        fb_status, _fr, _fe = await _invoke_session(
            client_fb, prompt, spec_dir, verbose
        )
        if fb_status != "error":
            ok, err_kind, plan = _validate_emitted_plan(spec_dir, project_dir)
            if ok:
                _planner_log.info(
                    "planner: recovered on fallback model %s", fallback_model
                )
                return True, plan

    # `plan` here holds the validation detail (a parse error, a schema
    # complaint), or nothing at all when the file was never written. The old
    # unconditional f-string emitted "after retry: missing — " in that case: a
    # field that exists, is populated, and carries nothing, which reads as
    # "there was no further detail" rather than "the detail was lost" (#854).
    detail = str(plan or "").strip()[:200] or _ERR_KIND_MEANING.get(
        err_kind, "no detail reported by the session"
    )
    _write_status_patch(
        spec_dir,
        status="planner_failed",
        phase=f"{invalid_after_retry_prefix}{err_kind}_after_retry",
        planner_error=f"after retry: {err_kind} — {detail}",
    )
    return False, None


def _apply_auth_and_truncate(
    spec_dir: Path, project_dir: Path, plan
) -> tuple[list[str], int]:
    """Tag requires_auth from .tfactory.yml and enforce the subtask cap.

    Persists the plan whenever it mutates it. Returns ``(warnings, subtask_count)``.
    """
    plan_file = spec_dir / "test_plan.json"
    subtask_count = _count_subtasks(plan)
    warnings: list[str] = []

    # #107 task 6: deterministically tag subtasks whose target uses ref-auth
    # in .tfactory.yml so the storageState login path is used. Best-effort —
    # a missing/malformed config tags nothing.
    auth_tagged = apply_requires_auth_from_config(plan, project_dir)
    if auth_tagged:
        plan.save(plan_file)
        warnings.append(
            f"tagged {auth_tagged} subtask(s) requires_auth from "
            ".tfactory.yml ref-auth targets (#107)"
        )

    if subtask_count > _HARD_SUBTASK_CAP:
        dropped = _truncate_subtasks(plan, _HARD_SUBTASK_CAP)
        warnings.append(
            f"emitted {subtask_count} subtasks; truncated to "
            f"{_HARD_SUBTASK_CAP} (dropped {dropped})"
        )
        plan.save(plan_file)
        subtask_count = _count_subtasks(plan)
    elif subtask_count > _SOFT_SUBTASK_WARN:
        warnings.append(
            f"emitted {subtask_count} subtasks "
            f"(soft warning above {_SOFT_SUBTASK_WARN})"
        )
    return warnings, subtask_count


def _total_replans(plan: "ImplementationPlan") -> int:
    return sum(s.replan_count or 0 for p in plan.phases for s in p.subtasks)


async def _finalize_replan(
    spec_dir: Path,
    project_dir: Path,
    plan_after: "ImplementationPlan",
    replan_request: dict,
    *,
    replaced: bool = True,
) -> None:
    """Bump replan_count, truncate if over the cap, persist, and chain forward.

    Covers replan steps 6-8: replan-count bookkeeping (incl. stuck detection),
    over-cap truncation, plan persistence, the terminal status patch, and
    scheduling Gen-Functional to pick up the new replan-N subtask.
    """
    original_subtask_id = replan_request["subtask_id"]
    new_count, became_stuck = _bump_replan_count_and_maybe_stuck(
        plan_after,
        original_subtask_id,
        replan_request.get("replan_count"),
        replan_request.get("reason"),
        replaced,
    )

    warnings: list[str] = []
    if not replaced:
        warnings.append(
            f"replan added no replacement for subtask {original_subtask_id!r}"
        )
    if new_count == 0:
        warnings.append(
            f"replan_request.subtask_id={original_subtask_id!r} not found "
            f"in plan — replan_count NOT bumped"
        )
    elif became_stuck:
        warnings.append(
            f"subtask {original_subtask_id!r} hit stuck at replan_count="
            f"{new_count} — Triager will omit from commit phase"
        )

    total_replans = _total_replans(plan_after)
    # Each counted rejection adds one replacement, which must not be cut off a
    # full plan (#1910). The replan budget bounds the extra room.
    cap = _HARD_SUBTASK_CAP + min(total_replans, _GLOBAL_REPLAN_BUDGET)
    subtask_count = _count_subtasks(plan_after)
    if subtask_count > cap:
        dropped = _truncate_subtasks(plan_after, cap)
        warnings.append(
            f"plan grew to {subtask_count} subtasks post-replan; truncated "
            f"to {cap} (dropped {dropped})"
        )
        subtask_count = _count_subtasks(plan_after)

    plan_after.save(spec_dir / "test_plan.json")

    # Global replan budget: bound the plan<->generate loop so a run can't
    # oscillate forever (it would otherwise sit "running" until something else
    # kills it). Fail loudly with the budget in the status so it's diagnosable.
    if total_replans >= _GLOBAL_REPLAN_BUDGET:
        # (B) #707: the plan<->generate loop is exhausted, but earlier runs may
        # have committed real test files for subtasks that are now COMPLETED.
        # Verify what we CAN rather than failing the whole spec with nothing —
        # a couple of rejected subtasks must not zero out the spec's verify.
        committed = _committed_test_subtasks_for_verify(spec_dir, plan_after)
        base_warnings = [
            *warnings,
            f"global replan budget {_GLOBAL_REPLAN_BUDGET} exhausted "
            f"(total replans={total_replans}); inspect rejected subtasks",
        ]
        systemic = _systemic_replan_cause(spec_dir)
        if systemic is not None:
            cause, n_subtasks = systemic
            base_warnings.append(
                f"{n_subtasks} different subtasks were rejected for the same "
                f"reason — this is one systemic cause, not "
                f"{n_subtasks} separate ones: {cause!r}"
            )
        if committed:
            _write_status_patch(
                spec_dir,
                status="generated",
                phase="planner_replan_budget_partial_verify",
                planner_warnings=[
                    *base_warnings,
                    f"verifying {len(committed)} committed test(s) despite the "
                    "exhausted budget; remaining subtasks were rejected or not generated",
                ],
                # #1023: record the count, like the equivalent partial-verify
                # path in gen_functional does. Without it the field keeps
                # whatever the last generate pass left — 0 when that pass had
                # nothing pending — so a run that hands real tests to the
                # evaluator reports `tests_generated: 0` at `triaged`, and
                # anything gating on `tests_generated > 0` reads a successful
                # verify as empty. The number is already known here; it is in
                # the warning text directly above.
                tests_generated=sum(
                    not getattr(st, "source_suite", None) for st in committed
                ),
                subtask_count=subtask_count,
                last_replan_for=original_subtask_id,
                last_replan_count=new_count,
                last_replan_stuck=became_stuck,
                total_replans=total_replans,
            )
            await _advance_to_evaluator(spec_dir, project_dir)
            return
        _write_status_patch(
            spec_dir,
            status="failed",
            phase="planner_replan_budget_exhausted",
            planner_warnings=[
                *base_warnings,
                "failing the run instead of looping — no committed tests to verify",
            ],
            subtask_count=subtask_count,
            last_replan_for=original_subtask_id,
            last_replan_count=new_count,
            last_replan_stuck=became_stuck,
            total_replans=total_replans,
        )
        return  # do NOT advance — terminal

    _write_status_patch(
        spec_dir,
        status="planned",
        phase="planner_replan_complete",
        planner_warnings=warnings,
        subtask_count=subtask_count,
        last_replan_for=original_subtask_id,
        last_replan_count=new_count,
        last_replan_stuck=became_stuck,
    )
    # Replan succeeded — schedule Gen-Functional to pick up the new replan-N
    # subtask (it'll skip already-generated ones from prior phases).
    _advance_to_gen_functional(spec_dir, project_dir)


def _head_sha(project_dir: Path) -> str | None:
    """Return the lower-cased 40-hex HEAD commit of ``project_dir``, or ``None``."""
    try:
        out = subprocess.run(  # noqa: S603
            ["git", "-C", str(project_dir), "rev-parse", "HEAD"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    sha = out.stdout.strip()
    return sha.lower() if re.fullmatch(r"[0-9a-fA-F]{40}", sha) else None


def _checkout_drift(spec_dir: Path, project_dir: Path) -> str | None:
    """Describe the mismatch if ``project_dir`` no longer holds this spec's build.

    ``project_dir`` is one shared clone per project and spec ingest moves its
    HEAD, so a spec ingesting in between silently repoints the tree that the
    planner's Glob/Grep, the language signal, the import pre-flight (#732) and
    the delivered-symbols block (#737) all resolve against. Observed live: while
    spec 005 was being verified, the clone was still on spec 003's branch from
    the previous evening, so every one of those readers was describing a
    different build than the one under test.

    Refusing to plan is the honest outcome — verifying an unrelated tree
    produces a confident verdict about code nobody asked about, which is the
    failure #729 made expensive to learn. Re-checking-out instead would be
    self-healing but can yank the tree out from under a concurrently running
    spec; per-spec worktrees are the real fix (#742) and are a larger change.

    Returns ``None`` when there is nothing to check (no recorded SHA, older
    workspace, unreadable git) — silence here must mean "no evidence of drift",
    never "assumed fine but unverified".
    """
    src = source_identity.load(spec_dir)
    expected = str(src.get("source_sha") or "")
    if not expected:
        return None
    try:
        out = subprocess.run(  # noqa: S603
            ["git", "-C", str(project_dir), "rev-parse", "HEAD"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except Exception:  # noqa: BLE001 — an unreadable git is not evidence of drift
        return None
    actual = out.stdout.strip() if out.returncode == 0 else ""
    if not actual or actual == expected:
        return None
    return (
        f"{project_dir} is on {actual[:12]} but this spec ingested "
        f"{expected[:12]} ({src.get('source_branch')}) — the shared clone was "
        "repointed by another spec; refusing to plan against a different build"
    )


def _planner_blocked(spec_dir: Path, project_dir: Path) -> bool:
    """True when the workspace is unusable and planning must not start.

    Two conditions, kept together so ``run_planner`` bails once: the spec dir is
    missing, or the shared clone no longer holds this spec's build (#742).
    """
    if not spec_dir.is_dir():
        _planner_log.error("planner: spec_dir %s does not exist", spec_dir)
        return True
    drift = _checkout_drift(spec_dir, project_dir)
    if drift:
        _planner_log.error("planner: %s", drift)
        _write_status_patch(
            spec_dir,
            status="failed",
            phase="planner_source_checkout_drift",
            planner_warnings=[drift],
        )
        return True
    return False


async def run_planner(  # noqa: PLR0911 - early-exit guards
    spec_dir: Path,
    project_dir: Path,
    mode: Literal["initial", "replan"] = "initial",
    verbose: bool = False,
) -> bool:
    """Run the TFactory Planner agent.

    Builds the test-oriented system prompt via ``get_tfactory_planner_prompt``,
    invokes the Claude Agent SDK session via the inherited
    ``run_agent_session`` machinery, then post-validates the emitted
    ``test_plan.json``. Retries once on missing/malformed output with a
    reminder turn before giving up.

    Replan mode (commit 5) is currently a stub that surfaces the
    deferred status and returns False — it'll wire up when the replan
    path lands.

    Args:
        spec_dir: TFactory workspace spec dir
            (``~/.tfactory/workspaces/<project_id>/specs/<spec_id>/``).
        project_dir: AIFactory project root_path. Used by the SDK
            client for Glob/Grep over the diffed code surface.
        mode: 'initial' for first plan, 'replan' for follow-up after
            Gen-Functional rejection (commit 5).
        verbose: forwarded to ``run_agent_session``.

    Returns:
        ``True`` on a valid plan (including ``planned_empty`` — that's
        a warning state, not a failure). ``False`` on hard failure
        (session error, missing file after retry, parse failure after
        retry, malformed workspace).

    Side effects:
        - Updates ``spec_dir/status.json`` (status, phase, planner_*).
        - The SDK agent writes ``spec_dir/test_plan.json`` via its
          Write tool. This function may also write to status.json's
          ``planner_warnings`` list with truncation / soft-fail notes.
    """
    if source_identity.halt(spec_dir, "planner"):
        return False

    if _planner_blocked(spec_dir, project_dir):
        return False

    # The commit this run tests, sent in the handback (#1744).
    _write_status_patch(spec_dir, tested_sha=_head_sha(project_dir))

    if await asyncio.to_thread(
        committed_env.halt_if_not_reproducible, spec_dir, project_dir
    ):
        return False

    from agents.services_gate import (  # noqa: PLC0415 - lazy by design
        halt_if_services_declared,
    )

    if halt_if_services_declared(spec_dir, project_dir):
        return True

    if mode == "replan":
        return await _run_planner_replan(spec_dir, project_dir, verbose)

    try:
        _write_status_patch(
            spec_dir, status="planning", phase="planner_initial_started"
        )

        # Build the system prompt (loads planner.md + prepends SPEC CONTEXT)
        from prompts_pkg.prompts import get_tfactory_planner_prompt

        prompt = get_tfactory_planner_prompt(spec_dir, project_dir)

        # Run the agent session (agent's Write tool emits test_plan.json),
        # validate the output, and retry once on missing/malformed.
        ok, plan = await _run_session_with_retry(
            spec_dir,
            project_dir,
            prompt,
            verbose,
            session_error_phase="planner_session_error",
            invalid_after_retry_prefix="planner_invalid_",
        )
        if not ok:
            return False

        # plan is now a valid ImplementationPlan instance.
        warnings, subtask_count = _apply_auth_and_truncate(spec_dir, project_dir, plan)

        if subtask_count == 0:
            _write_status_patch(
                spec_dir,
                status="planned_empty",
                phase="planner_initial_complete",
                planner_warnings=warnings
                + [
                    "agent emitted 0 subtasks — downstream pipeline will have nothing to do"
                ],
                subtask_count=0,
            )
            _advance_to_gen_functional(spec_dir, project_dir)
            return True

        _write_status_patch(
            spec_dir,
            status="planned",
            phase="planner_initial_complete",
            planner_warnings=warnings,
            subtask_count=subtask_count,
        )
        _advance_to_gen_functional(spec_dir, project_dir)
        return True

    except Exception as exc:
        _planner_log.error("planner failed: %s\n%s", exc, traceback.format_exc())
        _write_status_patch(
            spec_dir,
            status="planner_failed",
            phase=f"planner_{mode}_exception",
            planner_error=str(exc)[:500],
        )
        return False


async def _run_replan_session(
    spec_dir: Path,
    project_dir: Path,
    verbose: bool,
    plan_before: "ImplementationPlan",
) -> "ImplementationPlan | None":
    """Amend the plan in one replan session; None once the failure is recorded."""
    # 3. Build the replan prompt, invoke the session, validate, retry once.
    from prompts_pkg.prompts import get_tfactory_planner_replan_prompt

    prompt = get_tfactory_planner_replan_prompt(spec_dir, project_dir)
    ok_after, plan_after = await _run_session_with_retry(
        spec_dir,
        project_dir,
        prompt,
        verbose,
        session_error_phase="planner_replan_session_error",
        invalid_after_retry_prefix="planner_replan_invalid_",
    )
    if not ok_after or plan_after is None:
        return None

    # 4. Verify the agent preserved existing phases (didn't rewrite the plan).
    preserve_ok, preserve_err = _check_existing_phases_preserved(
        plan_before, plan_after
    )
    if not preserve_ok:
        _write_status_patch(
            spec_dir,
            status="planner_failed",
            phase="planner_replan_phases_lost",
            planner_error=preserve_err,
        )
        return None
    return cast("ImplementationPlan", plan_after)


async def _run_planner_replan(
    spec_dir: Path,
    project_dir: Path,
    verbose: bool,
) -> bool:
    """Replan-mode body. Mirrors initial-mode structure with the additional
    post-session bookkeeping that distinguishes replan from initial:

      - Reads context/replan_request.json for the rejection details
      - Verifies the existing test_plan.json before the session
      - Verifies the agent preserved existing phases after the session
      - Bumps replan_count (once per rejection) on the original (rejected) subtask
      - Marks the original subtask stuck if replan_count >= 2

    Returns True on success, False on hard failure. Failures leave
    status.json with a descriptive phase + planner_error.
    """
    try:
        _write_status_patch(
            spec_dir,
            status="planning",
            phase="planner_replan_started",
        )

        # 1. Load + validate replan_request.json
        rr_ok, rr_err, replan_request = _load_replan_request(spec_dir)
        if not rr_ok or replan_request is None:
            _write_status_patch(
                spec_dir,
                status="planner_failed",
                phase="planner_replan_missing_request",
                planner_error=rr_err,
            )
            return False

        # 2. Load the existing test_plan.json — replan MUST have an
        #    existing plan to amend; if it's missing, the caller should
        #    invoke initial mode instead.
        ok_before, kind_before, validated = _validate_emitted_plan(
            spec_dir, project_dir
        )
        if not ok_before or validated is None:
            _write_status_patch(
                spec_dir,
                status="planner_failed",
                phase="planner_replan_no_existing_plan",
                planner_error=(
                    f"replan requires an existing valid test_plan.json — got {kind_before}"
                ),
            )
            return False

        plan_before = cast("ImplementationPlan", validated)

        # A rejection that spends the budget gets no session: its replacement
        # could never be generated. Retire the original and stop (#1910).
        total = _total_replans(plan_before)
        _, original = _find_subtask_by_id(plan_before, replan_request["subtask_id"])
        if original is not None:
            seen = replan_request.get("replan_count")
            if seen is not None:
                total += seen + 1 - original.replan_count
            else:
                total += 1
        if total >= _GLOBAL_REPLAN_BUDGET:
            await _finalize_replan(spec_dir, project_dir, plan_before, replan_request)
            return True

        # 3 + 4. Run the session and check it kept the existing phases.
        plan_after = await _run_replan_session(
            spec_dir, project_dir, verbose, plan_before
        )
        if plan_after is None:
            return False

        # 5. Bump replan-count, truncate if over budget, persist, chain forward.
        before_ids = {s.id for p in plan_before.phases for s in p.subtasks}
        _restore_existing_subtasks(plan_before, plan_after)
        await _finalize_replan(
            spec_dir,
            project_dir,
            plan_after,
            replan_request,
            replaced=any(
                s.id not in before_ids for p in plan_after.phases for s in p.subtasks
            ),
        )
        return True

    except Exception as exc:
        _planner_log.error("planner replan failed: %s\n%s", exc, traceback.format_exc())
        _write_status_patch(
            spec_dir,
            status="planner_failed",
            phase="planner_replan_exception",
            planner_error=str(exc)[:500],
        )
        return False


_RETRY_REMINDERS = {
    "missing": (
        "Your previous turn did not emit `test_plan.json`. "
        "You MUST use the Write tool to create the file at "
        "`{spec_dir}/test_plan.json`. Re-emit the full plan now."
    ),
    "json": (
        "Your previous turn produced `test_plan.json` but it failed to "
        "parse as JSON: {detail}. Re-emit the full plan, double-check "
        "JSON syntax (commas, quotes, brackets) before calling Write."
    ),
    "schema": (
        "Your previous turn produced `test_plan.json` but it didn't "
        "match the ImplementationPlan schema: {detail}. "
        "Re-emit the full plan; pay attention to required Subtask keys: "
        "id, description, status, lane, target, rationale, "
        "files_to_create, verification."
    ),
    # v0.2 polyglot: (language, framework, lane) must be consistent with
    # the framework registry that was injected into your CONTEXT block.
    "invalid_framework": (
        "Your previous turn produced `test_plan.json` but one or more "
        "subtasks declared an invalid (language, framework, lane) "
        "combination: {detail}. "
        "Rules: (1) 'framework' must be a key in the FRAMEWORK REGISTRY "
        "block in your CONTEXT. (2) 'language' must match the registry "
        "entry's language exactly. (3) 'lane' must be listed in the "
        "registry entry's lanes. (4) v0.1 subtasks with neither "
        "'language' nor 'framework' set are allowed — omit both fields "
        "if you don't need polyglot metadata. "
        "Re-emit the corrected plan now."
    ),
    "invalid_test_path": (
        "Your previous turn produced `test_plan.json` but a subtask's "
        "`files_to_create` path is outside where its framework's tests are "
        "run from: {detail}. Test files are written into the TFactory spec "
        "workspace, NOT next to the code under test -- a Playwright spec goes "
        "under `tests/e2e/`, a pytest file under `tests/`, regardless of "
        "where the target lives. Re-emit the plan with every "
        "`files_to_create` path matching its framework's conventions. If the "
        "detail says the project ships JavaScript and no TypeScript, EVERY test "
        "file must be JavaScript (`.js`/`.jsx`, never `.ts`/`.tsx`)."
    ),
}


def _build_retry_prompt(original_prompt: str, err_kind: str, detail: str) -> str:
    """Build a retry-turn prompt that re-presents the original system
    prompt + a short corrective note describing what went wrong.
    """
    reminder = _RETRY_REMINDERS.get(
        err_kind,
        "Your previous turn did not produce a valid test_plan.json. Re-emit.",
    ).format(spec_dir="<workspace>", detail=detail)
    return f"## RETRY ({err_kind})\n\n{reminder}\n\n---\n\n{original_prompt}"


def _advance_to_gen_functional(spec_dir: Path, project_dir: Path) -> None:
    """Schedule Gen-Functional after planner success.

    Lazy-imports schedule_gen_functional so a circular import between
    planner.py ↔ gen_functional.py is impossible. ImportError is non-
    fatal — the workspace is in a valid `planned` state regardless;
    the operator can drive Gen-Functional manually if the auto-fire
    path is unavailable.
    """
    if stop_accepted():
        return
    try:
        from agents.gen_functional import schedule_gen_functional

        schedule_gen_functional(spec_dir, project_dir, mode="initial")
    except ImportError as exc:
        _planner_log.warning(
            "could not auto-schedule gen_functional: %s — manual invocation required",
            exc,
        )


def _committed_test_subtasks_for_verify(
    spec_dir: Path, plan: "ImplementationPlan"
) -> "list[Subtask]":
    """Completed subtasks whose test file exists on disk (#707 partial verify).

    Lazy-imports Gen-Functional's shared helper so the two stages agree on what
    counts as "committed" without a top-level circular import.
    """
    try:
        # lazy import avoids the planner<->gen_functional cycle
        from agents.gen_functional import _committed_test_subtasks  # noqa: PLC0415

        return _committed_test_subtasks(spec_dir, plan)
    except Exception:  # noqa: BLE001 — never break the terminal path on this check
        return []


async def _advance_to_evaluator(spec_dir: Path, project_dir: Path) -> None:
    """Schedule the verify (evaluate→triage) to run on the committed tests.

    Reuses Gen-Functional's ``_advance_to_evaluator`` so the kubejob/in-pod
    dispatch behaviour is identical. Best-effort + lazy import (same shape as
    ``_advance_to_gen_functional``).
    """
    if stop_accepted():
        return
    try:
        # lazy import avoids the planner<->gen_functional cycle
        from agents.gen_functional import (  # noqa: PLC0415
            _advance_to_evaluator as _gf_advance,
        )

        await _gf_advance(spec_dir, project_dir)
    except Exception as exc:  # noqa: BLE001 — advisory; never break the caller
        _planner_log.warning("could not auto-schedule evaluator: %s", exc)


# Module-level set so asyncio.create_task'd planner runs aren't GC'd while
# the scheduling caller returns. Each completed task is removed via the
# `done_callback`. Auto-fire path in task_control.py uses this directly.
_BG_PLANNER_TASKS: set[asyncio.Task] = set()


def schedule_planner(
    spec_dir: Path,
    project_dir: Path,
    mode: Literal["initial", "replan"] = "initial",
) -> asyncio.Task | None:
    """Fire-and-forget the planner, gated by TFACTORY_AUTO_PLAN env var.

    Returns the asyncio.Task that was scheduled, or None if auto-plan is
    disabled. Caller doesn't need to await; the task is GC-anchored in
    ``_BG_PLANNER_TASKS`` until it completes.
    """
    if os.environ.get("TFACTORY_AUTO_PLAN", "1") == "0":
        return None
    task = asyncio.create_task(
        run_planner(spec_dir, project_dir, mode=mode), name=f"planner:{spec_dir}"
    )
    _BG_PLANNER_TASKS.add(task)

    def _on_done(t: asyncio.Task, _sid: str = spec_dir.name) -> None:
        # Surface background-planner failures — a discard-only callback made a
        # crashed planner invisible: the ingested spec just sat at
        # status=pending with no log (TFactory #347).
        _BG_PLANNER_TASKS.discard(t)
        if t.cancelled():
            _planner_log.warning("[planner] background task cancelled spec=%s", _sid)
            return
        exc = t.exception()
        if exc is not None:
            _planner_log.error(
                "[planner] background task FAILED spec=%s: %r", _sid, exc, exc_info=exc
            )
        else:
            _planner_log.info("[planner] background task finished spec=%s", _sid)

    task.add_done_callback(_on_done)
    _planner_log.info(
        "[planner] scheduled background planner spec=%s mode=%s", spec_dir.name, mode
    )
    return task


# How long a stop waits for the cancelled planner: the agent session's cleanup
# can hang, and the stop request must not hang with it (#1785).
_STOP_TIMEOUT_S = 30.0


# Statuses a planner that did not produce a plan leaves behind.
_UNFINISHED = frozenset({"pending", "planning", "planner_failed", "failed"})
# Statuses under which a running generator still has tests to write.
_BEFORE_TESTS = frozenset(
    {"pending", "planning", "planned", "planned_empty", "generating"}
)


def _running_tasks(spec_dir: Path) -> list[asyncio.Task[Any]]:
    """The running planner and generator tasks of ``spec_dir`` in THIS process."""
    from agents.gen_functional import (  # noqa: PLC0415 - circular import
        _BG_GEN_FUNCTIONAL_TASKS,
    )

    names = {f"planner:{spec_dir}", f"generator:{spec_dir}"}
    return [
        t
        for t in (*_BG_PLANNER_TASKS, *_BG_GEN_FUNCTIONAL_TASKS)
        if t.get_name() in names and not t.done()
    ]


def _is_generator(task: asyncio.Task[Any]) -> bool:
    return task.get_name().startswith("generator:")


def live_planner(spec_dir: Path) -> asyncio.Task[Any] | None:
    """A running planner of ``spec_dir``, or a stopped generator still unwinding."""
    return next(
        (
            t
            for t in _running_tasks(spec_dir)
            if not _is_generator(t) or t in STOP_ACCEPTED
        ),
        None,
    )


def _outran_stop(task: asyncio.Task[Any], after: dict[str, Any]) -> bool:
    """Whether the planner's own outcome stands despite the stop.

    Only a planner that ended cleanly WITH a plan outran the stop. The agent
    session's cleanup can turn the cancel into another error, or swallow it;
    the spec is then left unfinished, and that is the stop's doing.
    A dispatch it made that has already failed is not ours to overwrite either.
    """
    dispatch_failed = after.get("status") == "failed" and str(
        after.get("phase")
    ).startswith("verify_")
    return dispatch_failed or (
        task.done()
        and not task.cancelled()
        and task.exception() is None
        and after.get("status") not in _UNFINISHED
    )


async def stop_planner(spec_dir: Path) -> str | None:
    """Cancel ``spec_dir``'s background planner (#1785) and generator (#1995).

    A generator's stop stands from the cancel on; a planner's only after
    ``"stopping"``, because one that finished its plan is not overwritten.

    Returns ``"stopped"`` once the planner has unwound, ``"stopping"`` when it
    has not ended within ``_STOP_TIMEOUT_S`` (the status then carries
    ``stop_state: cancel_pending`` until it does; the stop stands, and a plan it
    finishes later is discarded), and ``None`` when no planner
    is running for this spec or it finished its plan before the cancel landed:
    the status is then the planner's and nothing is written. ``"dispatching"``
    refuses the stop while the spec's verify Job is being created (#1856).
    """
    from agents.gen_functional import DISPATCHING  # noqa: PLC0415 - circular import

    if spec_dir in DISPATCHING:
        return "dispatching"
    # A generator that has written its outcome only hands over to the next stage
    # (or has done so): nothing is left to stop, and its outcome stands.
    finished = _read_status(spec_dir).get("status") not in _BEFORE_TESTS
    tasks = [
        t
        for t in _running_tasks(spec_dir)
        if not (finished and _is_generator(t)) or t in STOP_ACCEPTED
    ]
    if not tasks:
        return None
    generating = any(_is_generator(t) for t in tasks)
    for task in tasks:
        (STOP_ACCEPTED if _is_generator(task) else _STOP_REQUESTED).add(task)
        task.cancel()
    _, pending = await asyncio.wait(tasks, timeout=_STOP_TIMEOUT_S)
    if spec_dir in DISPATCHING:
        return "dispatching"
    after = _read_status(spec_dir)
    if not generating and _outran_stop(tasks[0], after):
        # It may have started a generator on its way out: stop that one.
        return await stop_planner(spec_dir) if _running_tasks(spec_dir) else None
    _write_status_patch(
        spec_dir,
        status="planner_failed",
        phase="stopped",
        planner_error="stopped by request",
        stopped_at=now_iso(),
        stop_state="cancel_pending" if pending else None,
    )
    if not pending:
        return "stopped"

    def _settle(_t: asyncio.Task[Any]) -> None:
        # All have ended: nothing is pending, so a re-ingest may replace it.
        if not all(t.done() for t in pending):
            return
        try:
            write_status_patch(
                spec_dir,
                "planner",
                condition=lambda s: (
                    s.get("status") == "planner_failed" and s.get("phase") == "stopped"
                ),
                stop_state=None,
            )
        except Exception:  # noqa: BLE001 - a done-callback must never raise
            _planner_log.exception("[planner] could not clear the pending stop mark")

    for task in pending:
        STOP_ACCEPTED.add(task)
        task.add_done_callback(_settle)
    return "stopping"
