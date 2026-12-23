"""Tests for the real TFactory Planner agent — Task 5 (#6) commit 4.

The real `run_planner` invokes the Claude Agent SDK; these tests mock
the two SDK seams (`_resolve_planner_client` + `_invoke_session`) so we
exercise the orchestration without burning tokens or needing an API key.

Covered:
  - Happy path: valid plan emitted in one session → status=planned
  - Empty plan: 0 subtasks → status=planned_empty (warning, not failure)
  - Over-budget: 35 subtasks → truncated to 30 + warning
  - Soft warning above 15 subtasks
  - Missing file → retry → valid plan → status=planned
  - Missing file → retry → still missing → status=planner_failed
  - Invalid JSON → retry → valid → status=planned
  - Invalid JSON → retry → still invalid → status=planner_failed
  - Session error → status=planner_failed (no retry)
  - Replan mode: deferred to commit 5 → returns False with clear status
  - Missing spec_dir → returns False, no crash

Plus schedule_planner + _BG_PLANNER_TASKS lifecycle (unchanged since
commit 2; verified here against the real planner).
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from agents.planner import (
    _BG_PLANNER_TASKS,
    run_planner,
    schedule_planner,
)

# ── Fixtures ─────────────────────────────────────────────────────────────


pytestmark = pytest.mark.usefixtures("trust_identity_file")


@pytest.fixture(autouse=True)
def _disable_auto_generate(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin TFACTORY_AUTO_GENERATE=0 for the whole module.

    Without this, the planner's success path schedules Gen-Functional
    (Task 6, #7); the stub would fire concurrently and mutate
    workspace state under the planner tests' assertions. Tests that
    actually exercise the planner→gen_functional chain set
    TFACTORY_AUTO_GENERATE=1 explicitly.
    """
    monkeypatch.setenv("TFACTORY_AUTO_GENERATE", "0")


@pytest.fixture
def spec_dir(tmp_path: Path) -> Path:
    """A workspace spec dir as task_create_and_run would have created."""
    d = tmp_path / "workspaces" / "demo" / "specs" / "001"
    d.mkdir(parents=True)
    for sub in ("context", "tests", "findings", "logs", "memory"):
        (d / sub).mkdir()
    (d / "status.json").write_text(
        json.dumps(
            {
                "task_id": "001",
                "project_id": "demo",
                "spec_id": "001",
                "status": "pending",
                "phase": "created",
            }
        )
    )
    # Minimum context the prompt helper references
    (d / "context" / "aifactory_spec.md").write_text(
        "# spec\n\n## ACs\n- AC#1: works\n"
    )
    (d / "context" / "source.json").write_text("{}")
    return d


@pytest.fixture
def project_dir(tmp_path: Path) -> Path:
    p = tmp_path / "project"
    p.mkdir()
    return p


def _make_valid_plan_json(subtask_count: int = 1) -> str:
    """Build a valid ImplementationPlan JSON string with N functional subtasks."""
    return json.dumps(
        {
            "feature": "demo",
            "workflow_type": "feature",
            "services_involved": [],
            "phases": [
                {
                    "phase": 1,
                    "name": "AC#1: works",
                    "type": "implementation",
                    "subtasks": [
                        {
                            "id": f"s{i}",
                            "description": f"test {i}",
                            "status": "pending",
                            "lane": "functional",
                            "target": f"foo.py::bar{i}",
                            "rationale": "AC#1",
                            "files_to_create": [f"tests/test_{i}.py"],
                            "verification": {
                                "type": "command",
                                "command": f"pytest tests/test_{i}.py",
                                "expected": "exit 0",
                            },
                        }
                        for i in range(subtask_count)
                    ],
                    "parallel_safe": False,
                },
            ],
            "final_acceptance": [],
            "status": "in_progress",
            "planStatus": "pending",
        }
    )


def _make_over_budget_plan_json(subtask_count: int = 35) -> str:
    """Plan with too many subtasks — should be truncated."""
    per_phase = (subtask_count + 2) // 3
    phases = []
    sid = 0
    remaining = subtask_count
    for ph in range(3):
        n = min(per_phase, remaining)
        phases.append(
            {
                "phase": ph + 1,
                "name": f"AC#{ph + 1}",
                "type": "implementation",
                "subtasks": [
                    {
                        "id": f"s{sid + i}",
                        "description": f"test {sid + i}",
                        "status": "pending",
                        "lane": "functional",
                        "target": f"foo.py::bar{sid + i}",
                        "rationale": f"AC#{ph + 1}",
                        "files_to_create": [f"tests/test_{sid + i}.py"],
                        "verification": {
                            "type": "command",
                            "command": f"pytest tests/test_{sid + i}.py",
                            "expected": "exit 0",
                        },
                    }
                    for i in range(n)
                ],
                "parallel_safe": False,
            }
        )
        sid += n
        remaining -= n
    return json.dumps(
        {
            "feature": "demo",
            "workflow_type": "feature",
            "services_involved": [],
            "phases": phases,
            "final_acceptance": [],
            "status": "in_progress",
            "planStatus": "pending",
        }
    )


@pytest.fixture
def mock_sdk(monkeypatch: pytest.MonkeyPatch):
    """Patch the two SDK seams: client resolution + session invocation.

    Returns a setup function. Call it with the canned plan contents per
    session call (None = no Write) and per-call session statuses.
    """
    call_log: list[dict] = []

    class _FakeAsyncCM:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    def _setup(*, plans=None, statuses=None, errors=None):
        plans = list(plans) if plans is not None else [None]
        statuses = list(statuses) if statuses is not None else ["complete"] * len(plans)
        # `errors` is the error_info dict run_agent_session returns alongside a
        # status=error — the classified, sanitised cause (#854).
        errors = list(errors) if errors is not None else []
        plans_iter = iter(plans)
        statuses_iter = iter(statuses)
        errors_iter = iter(errors)

        async def _resolve(*a, **kw):
            return _FakeAsyncCM()

        async def _invoke(client, prompt, spec_dir_arg, verbose):
            call_log.append(
                {
                    "prompt": prompt,
                    "spec_dir": str(spec_dir_arg),
                    "verbose": verbose,
                }
            )
            try:
                canned = next(plans_iter)
            except StopIteration:
                canned = None
            try:
                status = next(statuses_iter)
            except StopIteration:
                status = "complete"
            try:
                error_info = next(errors_iter)
            except StopIteration:
                error_info = {}
            if canned is not None:
                (spec_dir_arg / "test_plan.json").write_text(canned)
            return status, "mock response", error_info

        monkeypatch.setattr("agents.planner._resolve_planner_client", _resolve)
        monkeypatch.setattr("agents.planner._invoke_session", _invoke)
        return call_log

    return _setup


# ── Happy path ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_initial_happy_path_emits_planned(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    mock_sdk(plans=[_make_valid_plan_json(2)])
    ok = await run_planner(spec_dir, project_dir, mode="initial")
    assert ok is True
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planned"
    assert status["subtask_count"] == 2
    assert (spec_dir / "test_plan.json").exists()


@pytest.mark.asyncio
async def test_initial_invokes_session_once_on_happy(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    calls = mock_sdk(plans=[_make_valid_plan_json(1)])
    await run_planner(spec_dir, project_dir)
    assert len(calls) == 1  # no retry needed


# ── Empty plan ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_initial_empty_plan_is_warning_not_failure(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    mock_sdk(plans=[_make_valid_plan_json(0)])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is True  # warning, not failure
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planned_empty"
    assert any("0 subtasks" in w for w in status.get("planner_warnings", []))


# ── Over-budget truncation ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_initial_truncates_over_budget(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    mock_sdk(plans=[_make_over_budget_plan_json(35)])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is True
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planned"
    assert status["subtask_count"] == 30
    assert any("truncated to 30" in w for w in status.get("planner_warnings", []))


@pytest.mark.asyncio
async def test_initial_soft_warning_above_15(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    mock_sdk(plans=[_make_over_budget_plan_json(20)])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is True
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planned"
    assert status["subtask_count"] == 20
    assert any("soft warning above 15" in w for w in status.get("planner_warnings", []))


# ── Missing file → retry ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_initial_retry_succeeds_after_missing_file(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    calls = mock_sdk(plans=[None, _make_valid_plan_json(1)])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is True
    assert len(calls) == 2
    # Retry prompt should mention the Write tool / test_plan.json
    assert "Write" in calls[1]["prompt"] or "test_plan.json" in calls[1]["prompt"]
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planned"


@pytest.mark.asyncio
async def test_initial_fails_when_retry_also_misses(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    calls = mock_sdk(plans=[None, None])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is False
    assert len(calls) == 2
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planner_failed"
    assert "missing" in status["phase"]


@pytest.mark.asyncio
async def test_initial_recovers_on_default_model_when_configured_model_fails(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """#785: when a NON-default per-phase planning model (e.g. a broken Gemini CLI)
    emits no plan even after retry, fall back to the known-good DEFAULT model,
    which succeeds — instead of dead-ending at planner_invalid_missing_after_retry."""
    (spec_dir / "task_metadata.json").write_text(
        json.dumps({"isAutoProfile": True, "phaseModels": {"planning": "gemini"}})
    )
    # first + retry miss (broken gemini), the fallback (default opus) succeeds.
    calls = mock_sdk(plans=[None, None, _make_valid_plan_json(1)])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is True
    assert len(calls) == 3  # primary + retry + fallback attempt
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planned"


@pytest.mark.asyncio
async def test_initial_no_fallback_when_configured_model_is_default(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """No wasted third session when the configured model already IS the default:
    two misses fail directly (the fallback would just re-run the same model)."""
    calls = mock_sdk(plans=[None, None])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is False
    assert len(calls) == 2  # no fallback attempt


# ── Invalid JSON → retry ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_initial_retry_succeeds_after_invalid_json(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    mock_sdk(plans=["not valid json {{{", _make_valid_plan_json(1)])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is True
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planned"


@pytest.mark.asyncio
async def test_initial_fails_when_retry_also_invalid_json(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    mock_sdk(plans=["bad {{{", "still bad ["])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is False
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planner_failed"
    assert "json" in status["phase"]


# ── Session-error path ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_initial_session_error_no_retry(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    calls = mock_sdk(plans=[None], statuses=["error"])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is False
    assert len(calls) == 1  # no retry on session-level error
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planner_failed"
    assert status["phase"] == "planner_session_error"


# ── The record must carry the real cause (#854) ─────────────────────────

_AUTH_FAILURE = {
    "type": "authentication",
    "message": "Failed to authenticate: OAuth session expired and could not be refreshed",
    "exception_type": "RuntimeError",
}


@pytest.mark.asyncio
async def test_session_error_records_the_cause_the_sdk_reported(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """#854: `run_agent_session` already classifies and sanitises the failure.
    Writing a fixed "returned status=error" throws that away, and the task API
    then surfaces no cause at all."""
    mock_sdk(plans=[None], statuses=["error"], errors=[_AUTH_FAILURE])
    assert await run_planner(spec_dir, project_dir) is False
    status = json.loads((spec_dir / "status.json").read_text())
    assert "OAuth session expired" in status["planner_error"], (
        f"the SDK's message was dropped: {status['planner_error']!r}"
    )


@pytest.mark.asyncio
async def test_session_error_names_the_failure_class(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """An auth failure and an invalid plan need different people; say which."""
    mock_sdk(plans=[None], statuses=["error"], errors=[_AUTH_FAILURE])
    await run_planner(spec_dir, project_dir)
    status = json.loads((spec_dir / "status.json").read_text())
    assert "authentication" in status["planner_error"]


@pytest.mark.asyncio
async def test_authentication_failure_is_not_retried(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """A revoked or expired credential is not transient. Retrying doubles the
    cost and the delay to reach the same verdict."""
    calls = mock_sdk(plans=[None], statuses=["error"], errors=[_AUTH_FAILURE])
    await run_planner(spec_dir, project_dir)
    assert len(calls) == 1, (
        f"ran {len(calls)} planner sessions against a dead credential"
    )


@pytest.mark.asyncio
async def test_session_error_without_detail_still_says_something(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """No error_info at all is the one case where a generic line is honest."""
    mock_sdk(plans=[None], statuses=["error"])
    await run_planner(spec_dir, project_dir)
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["planner_error"].strip(), "planner_error is blank"


@pytest.mark.asyncio
async def test_invalid_after_retry_never_ends_in_an_empty_tail(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """The specific defect in #854: `"after retry: missing — "`.

    A populated field carrying nothing is worse than no field — it reads as
    "there was no further detail" rather than "the detail was lost".
    """
    mock_sdk(plans=[None, None])
    assert await run_planner(spec_dir, project_dir) is False
    status = json.loads((spec_dir / "status.json").read_text())
    error = status["planner_error"]
    assert not error.rstrip().endswith("—"), (
        f"planner_error trails off into nothing: {error!r}"
    )
    _, sep, tail = error.partition("—")
    assert not sep or tail.strip(), (
        f"planner_error promises a detail and then supplies none: {error!r}"
    )


@pytest.mark.asyncio
async def test_invalid_after_retry_explains_what_missing_means(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """ "missing" names a file that was never written, not a malformed plan."""
    mock_sdk(plans=[None, None])
    await run_planner(spec_dir, project_dir)
    status = json.loads((spec_dir / "status.json").read_text())
    assert "test_plan.json" in status["planner_error"], (
        f"'missing' is unexplained: {status['planner_error']!r}"
    )


@pytest.mark.asyncio
async def test_invalid_after_retry_keeps_a_real_detail(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """When the session DID produce a detail (bad JSON), it must survive."""
    mock_sdk(plans=["{not json", "{still not json"])
    await run_planner(spec_dir, project_dir)
    status = json.loads((spec_dir / "status.json").read_text())
    _, _, tail = status["planner_error"].partition("—")
    assert tail.strip(), f"the parse error was dropped: {status['planner_error']!r}"


# ── Replan mode (commit 5) ──────────────────────────────────────────────


def _write_replan_request(
    spec_dir: Path,
    subtask_id: str,
    reason: str = "hallucinated import",
    failed_target: str = "foo.py::nope",
) -> None:
    """Drop a context/replan_request.json — what Gen-Functional writes."""
    (spec_dir / "context" / "replan_request.json").write_text(
        json.dumps(
            {
                "subtask_id": subtask_id,
                "reason": reason,
                "failed_target": failed_target,
            }
        )
    )


def _make_plan_with_replan_phase(
    original_subtask_id: str = "s0",
    replan_id: str = "s0-r1",
    replan_phase_name: str = "replan-1",
    original_replan_count_after: int = 0,
) -> str:
    """Build a plan that mimics the agent's post-replan output:
    original plan + appended replan-N phase. The agent does NOT
    bump replan_count itself — our post-session helper does that.
    """
    return json.dumps(
        {
            "feature": "demo",
            "workflow_type": "feature",
            "services_involved": [],
            "phases": [
                {
                    "phase": 1,
                    "name": "AC#1: works",
                    "type": "implementation",
                    "subtasks": [
                        {
                            "id": original_subtask_id,
                            "description": "orig",
                            "status": "pending",
                            "lane": "functional",
                            "target": "foo.py::bar",
                            "rationale": "AC#1",
                            "files_to_create": ["tests/test_orig.py"],
                            "verification": {
                                "type": "command",
                                "command": "pytest tests/test_orig.py",
                                "expected": "exit 0",
                            },
                            # Pre-existing replan_count from earlier rounds.
                            "replan_count": original_replan_count_after,
                        }
                    ],
                    "parallel_safe": False,
                },
                {
                    "phase": 2,
                    "name": replan_phase_name,
                    "type": "implementation",
                    "subtasks": [
                        {
                            "id": replan_id,
                            "description": "corrected",
                            "status": "pending",
                            "lane": "functional",
                            "target": "foo.py::real_func",
                            "rationale": f"Replan of '{original_subtask_id}': original failed",
                            "files_to_create": ["tests/test_corrected.py"],
                            "verification": {
                                "type": "command",
                                "command": "pytest tests/test_corrected.py",
                                "expected": "exit 0",
                            },
                        }
                    ],
                    "parallel_safe": False,
                },
            ],
            "final_acceptance": [],
            "status": "in_progress",
            "planStatus": "pending",
        }
    )


@pytest.mark.asyncio
async def test_replan_happy_path_appends_phase_and_bumps_count(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """First replan: phase appended, count goes 0 → 1, not stuck yet."""
    # Pre-seed the spec dir with an existing plan + replan request.
    (spec_dir / "test_plan.json").write_text(_make_valid_plan_json(1))
    _write_replan_request(spec_dir, "s0")

    # Mock the agent emitting the same plan + a new replan-1 phase.
    mock_sdk(plans=[_make_plan_with_replan_phase("s0")])

    ok = await run_planner(spec_dir, project_dir, mode="replan")
    assert ok is True
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planned"
    assert "replan_complete" in status["phase"]
    assert status["last_replan_for"] == "s0"
    assert status["last_replan_count"] == 1
    assert status["last_replan_stuck"] is False

    # Plan persisted with bumped count on the original subtask.
    final_plan = json.loads((spec_dir / "test_plan.json").read_text())
    s0 = final_plan["phases"][0]["subtasks"][0]
    assert s0["id"] == "s0"
    assert s0["replan_count"] == 1


@pytest.mark.asyncio
async def test_replan_second_round_hits_stuck(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """Second replan on the same subtask flips status to stuck."""
    # Pre-seed: original subtask already has replan_count=1 from a prior round.
    pre_seed = json.loads(_make_valid_plan_json(1))
    pre_seed["phases"][0]["subtasks"][0]["replan_count"] = 1
    (spec_dir / "test_plan.json").write_text(json.dumps(pre_seed))
    _write_replan_request(spec_dir, "s0")

    # Mock the agent emitting the plan with another replan phase appended.
    # Pre-existing replan_count is 1; the bumper takes it to 2.
    plan_with_replan = json.loads(_make_plan_with_replan_phase("s0"))
    plan_with_replan["phases"][0]["subtasks"][0]["replan_count"] = 1
    mock_sdk(plans=[json.dumps(plan_with_replan)])

    ok = await run_planner(spec_dir, project_dir, mode="replan")
    assert ok is True
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["last_replan_count"] == 2
    assert status["last_replan_stuck"] is True
    assert any("stuck" in w for w in status.get("planner_warnings", []))


@pytest.mark.asyncio
async def test_replan_missing_replan_request_fails(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """No context/replan_request.json → planner_failed before SDK invoke."""
    (spec_dir / "test_plan.json").write_text(_make_valid_plan_json(1))
    calls = mock_sdk(plans=[_make_plan_with_replan_phase("s0")])

    ok = await run_planner(spec_dir, project_dir, mode="replan")
    assert ok is False
    assert len(calls) == 0  # SDK never invoked
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planner_failed"
    assert "missing_request" in status["phase"]


@pytest.mark.asyncio
async def test_replan_missing_existing_plan_fails(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """No existing test_plan.json → planner_failed before SDK invoke."""
    _write_replan_request(spec_dir, "s0")
    calls = mock_sdk(plans=[_make_plan_with_replan_phase("s0")])

    ok = await run_planner(spec_dir, project_dir, mode="replan")
    assert ok is False
    assert len(calls) == 0
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planner_failed"
    assert "no_existing_plan" in status["phase"]


@pytest.mark.asyncio
async def test_replan_warns_when_subtask_id_unknown(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """If replan_request.subtask_id doesn't match any subtask, succeed
    but emit a warning (the agent did its job; our bookkeeping just
    can't find the target)."""
    (spec_dir / "test_plan.json").write_text(_make_valid_plan_json(1))
    _write_replan_request(spec_dir, "ghost-subtask")
    mock_sdk(plans=[_make_plan_with_replan_phase("s0")])  # plan still has s0

    ok = await run_planner(spec_dir, project_dir, mode="replan")
    assert ok is True
    status = json.loads((spec_dir / "status.json").read_text())
    assert any("not found" in w for w in status.get("planner_warnings", []))


@pytest.mark.asyncio
async def test_replan_rejects_when_existing_phases_dropped(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """If the agent emits a plan that drops earlier phases, fail clearly."""
    # Pre-seed a plan with TWO phases.
    pre = json.loads(_make_valid_plan_json(2))
    pre["phases"].append(
        {
            "phase": 2,
            "name": "AC#2",
            "type": "implementation",
            "subtasks": [],
            "parallel_safe": False,
        }
    )
    (spec_dir / "test_plan.json").write_text(json.dumps(pre))
    _write_replan_request(spec_dir, "s0")

    # Mock the agent emitting a plan that LOST phase 2 (only kept phase 1 + new replan-3)
    # — a regression we explicitly defend against.
    bad = json.loads(_make_valid_plan_json(1))
    bad["phases"].append(
        {
            "phase": 3,
            "name": "replan-1",
            "type": "implementation",
            "subtasks": [
                {
                    "id": "s0-r1",
                    "description": "x",
                    "status": "pending",
                    "lane": "functional",
                    "target": "f.py::g",
                    "rationale": "r",
                    "files_to_create": ["tests/x.py"],
                    "verification": {
                        "type": "command",
                        "command": "pytest",
                        "expected": "exit 0",
                    },
                }
            ],
            "parallel_safe": False,
        }
    )
    mock_sdk(plans=[json.dumps(bad)])

    ok = await run_planner(spec_dir, project_dir, mode="replan")
    assert ok is False
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planner_failed"
    assert "phases_lost" in status["phase"]
    assert "dropped existing phases" in status.get("planner_error", "")


@pytest.mark.asyncio
async def test_replan_session_error_no_retry(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    (spec_dir / "test_plan.json").write_text(_make_valid_plan_json(1))
    _write_replan_request(spec_dir, "s0")
    calls = mock_sdk(plans=[None], statuses=["error"])

    ok = await run_planner(spec_dir, project_dir, mode="replan")
    assert ok is False
    assert len(calls) == 1
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planner_failed"
    assert status["phase"] == "planner_replan_session_error"


@pytest.mark.asyncio
async def test_replan_retry_succeeds_after_invalid_json(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    (spec_dir / "test_plan.json").write_text(_make_valid_plan_json(1))
    _write_replan_request(spec_dir, "s0")
    mock_sdk(plans=["bad json {{{", _make_plan_with_replan_phase("s0")])

    ok = await run_planner(spec_dir, project_dir, mode="replan")
    assert ok is True
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planned"
    assert status["last_replan_count"] == 1


# ── Failure paths ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_returns_false_for_missing_spec_dir(
    tmp_path: Path, project_dir: Path
) -> None:
    ghost = tmp_path / "does" / "not" / "exist"
    ok = await run_planner(ghost, project_dir)
    assert ok is False


# ── schedule_planner — unchanged surface from commit 2 ──────────────────


def test_schedule_planner_disabled_returns_none(
    spec_dir: Path, project_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "0")

    async def _run():
        return schedule_planner(spec_dir, project_dir)

    assert asyncio.run(_run()) is None


@pytest.mark.asyncio
async def test_schedule_planner_enabled_returns_task(
    spec_dir: Path,
    project_dir: Path,
    mock_sdk,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "1")
    mock_sdk(plans=[_make_valid_plan_json(1)])
    task = schedule_planner(spec_dir, project_dir)
    assert task is not None
    assert isinstance(task, asyncio.Task)
    await task
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planned"


@pytest.mark.asyncio
async def test_scheduled_task_is_gc_anchored_then_cleared(
    spec_dir: Path,
    project_dir: Path,
    mock_sdk,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "1")
    mock_sdk(plans=[_make_valid_plan_json(1)])
    before = len(_BG_PLANNER_TASKS)
    task = schedule_planner(spec_dir, project_dir)
    assert task is not None
    assert len(_BG_PLANNER_TASKS) == before + 1
    await task
    assert len(_BG_PLANNER_TASKS) == before


# =============================================================================
# Task 5 / #21 — Polyglot planner tests (16 new cases)
# =============================================================================


def _make_polyglot_plan_json(subtasks: list[dict]) -> str:
    """Build a valid ImplementationPlan JSON with arbitrary subtask dicts."""
    return json.dumps(
        {
            "feature": "demo",
            "workflow_type": "feature",
            "services_involved": [],
            "phases": [
                {
                    "phase": 1,
                    "name": "AC#1: polyglot test",
                    "type": "implementation",
                    "subtasks": subtasks,
                    "parallel_safe": False,
                }
            ],
            "final_acceptance": [],
            "status": "in_progress",
            "planStatus": "pending",
        }
    )


def _make_polyglot_subtask(
    *,
    subtask_id: str = "s0",
    language: str | None = None,
    framework: str | None = None,
    lane: str = "unit",
    intent: str = "create",
) -> dict:
    """Return a subtask dict with optional polyglot fields."""
    st: dict = {
        "id": subtask_id,
        "description": f"test {subtask_id}",
        "status": "pending",
        "lane": lane,
        "target": "foo.py::bar",
        "rationale": "AC#1",
        "files_to_create": [f"tests/test_{subtask_id}.py"],
        "verification": {
            "type": "command",
            "command": f"pytest tests/test_{subtask_id}.py",
            "expected": "exit 0",
        },
    }
    # The path must sit where the framework's tests are actually run from
    # (registry ``test_path_conventions``; enforced by the Planner since spec
    # 172 put a Playwright spec next to the SUT and the browser lane ran
    # nothing). A pytest path on a playwright subtask is that same bug.
    if framework == "playwright":
        st["files_to_create"] = [f"tests/e2e/{subtask_id}.spec.ts"]
    elif framework in ("jest", "vitest"):
        st["files_to_create"] = [f"tests/{subtask_id}.test.ts"]
    elif framework == "gradle":
        st["files_to_create"] = [f"src/test/kotlin/{subtask_id}Test.kt"]
    elif framework == "maven":
        st["files_to_create"] = [f"src/test/java/{subtask_id}Test.java"]
    if language is not None:
        st["language"] = language
    if framework is not None:
        st["framework"] = framework
    if intent != "create":
        st["intent"] = intent
    return st


# ── Polyglot happy paths ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_polyglot_plan_with_pytest_and_jest_subtasks(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """A plan with (python, pytest, unit) and (typescript, jest, unit) is accepted."""
    subtasks = [
        _make_polyglot_subtask(
            subtask_id="py-1", language="python", framework="pytest", lane="unit"
        ),
        _make_polyglot_subtask(
            subtask_id="ts-1", language="typescript", framework="jest", lane="unit"
        ),
    ]
    mock_sdk(plans=[_make_polyglot_plan_json(subtasks)])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is True
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planned"
    assert status["subtask_count"] == 2


@pytest.mark.asyncio
async def test_polyglot_plan_with_playwright_subtask(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """A plan with (typescript, playwright, browser) is accepted."""
    subtasks = [
        _make_polyglot_subtask(
            subtask_id="e2e-1",
            language="typescript",
            framework="playwright",
            lane="browser",
        ),
    ]
    mock_sdk(plans=[_make_polyglot_plan_json(subtasks)])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is True
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planned"


@pytest.mark.asyncio
async def test_validator_accepts_legacy_v01_subtask_without_framework(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """v0.1-style subtasks (no language/framework) must pass the validator."""
    subtasks = [
        _make_polyglot_subtask(subtask_id="legacy-1"),  # no language/framework
    ]
    mock_sdk(plans=[_make_polyglot_plan_json(subtasks)])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is True
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planned"


@pytest.mark.asyncio
async def test_validator_accepts_kotlin_gradle_unit_subtask(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """(kotlin, gradle, unit) is valid — #1311.

    The evaluator already routes ``language == "kotlin"`` to
    ``run_gradle_lane_via_nix`` (Factory#1712), but the post-emit validator
    checks (language, framework, lane) against the framework registry. Without
    ``frameworks/gradle/descriptor.yaml`` this plan is rejected as
    ``invalid_framework`` and no Kotlin subtask can ever reach the lane.
    """
    subtasks = [
        _make_polyglot_subtask(
            subtask_id="kt-1", language="kotlin", framework="gradle", lane="unit"
        ),
    ]
    calls = mock_sdk(plans=[_make_polyglot_plan_json(subtasks)])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is True
    assert len(calls) == 1, "a valid Kotlin plan must not trigger a retry"
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planned"


@pytest.mark.asyncio
async def test_validator_accepts_java_maven_unit_subtask(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """(java, maven, unit) is valid — #1321.

    Java had no in-cluster lane, so #1311 deliberately left it unplannable.
    frameworks/maven gives it one, and the post-emit validator checks every
    subtask against that registry.
    """
    subtasks = [
        _make_polyglot_subtask(
            subtask_id="jv-1", language="java", framework="maven", lane="unit"
        ),
    ]
    calls = mock_sdk(plans=[_make_polyglot_plan_json(subtasks)])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is True
    assert len(calls) == 1, "a valid Java plan must not trigger a retry"
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planned"


# ── Polyglot validator rejection paths ───────────────────────────────────


@pytest.mark.asyncio
async def test_validator_rejects_kotlin_browser_lane(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """gradle declares only the unit lane → a Kotlin browser subtask is rejected.

    ``languages/kotlin.yaml`` marks browser ``available: false`` with a
    mandatory RFC-0006 reason; the framework descriptor must not widen it.
    """
    bad = _make_polyglot_plan_json(
        [
            _make_polyglot_subtask(
                subtask_id="kt-br",
                language="kotlin",
                framework="gradle",
                lane="browser",
            )
        ]
    )
    calls = mock_sdk(plans=[bad, _make_valid_plan_json(1)])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is True
    assert len(calls) == 2, "the browser lane must be rejected and retried"
    assert "invalid_framework" in calls[1]["prompt"] or "RETRY" in calls[1]["prompt"]


@pytest.mark.asyncio
async def test_validator_rejects_java_on_a_lane_maven_does_not_offer(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """maven declares only the unit lane (#1321), so a browser lane is refused.

    NOT a test that junit rejects java+unit: junit legitimately keeps its unit
    lane for the docker-host substrate (#237), so that pairing is valid and a
    test asserting otherwise would pass only on an unrelated retry.
    """
    bad = _make_polyglot_plan_json(
        [
            _make_polyglot_subtask(
                subtask_id="jv-br", language="java", framework="maven", lane="browser"
            )
        ]
    )
    calls = mock_sdk(plans=[bad, _make_valid_plan_json(1)])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is True
    assert len(calls) == 2, "a lane maven does not declare must be rejected"
    # Specifically invalid_framework: a bare "RETRY" would also match a rejection
    # for an unrelated reason, which is how the test this replaced passed.
    assert "invalid_framework" in calls[1]["prompt"], calls[1]["prompt"][:400]


async def test_validator_rejects_kotlin_on_the_java_framework(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """junit is language=java → (kotlin, junit, unit) is a mismatch, not a shortcut.

    frameworks/junit claims ``build.gradle``/``build.gradle.kts`` as manifest
    signals, so a Kotlin repo can look like Java; the validator must still
    refuse to file a Kotlin subtask under the Java framework, which would route
    it to the docker-host runner instead of the in-cluster Nix Gradle lane.
    """
    bad = _make_polyglot_plan_json(
        [
            _make_polyglot_subtask(
                subtask_id="kt-junit", language="kotlin", framework="junit", lane="unit"
            )
        ]
    )
    calls = mock_sdk(plans=[bad, _make_valid_plan_json(1)])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is True
    assert len(calls) == 2, "a language/framework mismatch must be rejected"
    assert "invalid_framework" in calls[1]["prompt"] or "RETRY" in calls[1]["prompt"]


@pytest.mark.asyncio
async def test_validator_rejects_unknown_framework(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """Framework not in registry triggers invalid_framework and retry."""
    subtasks = [
        _make_polyglot_subtask(
            subtask_id="bad-fw",
            language="python",
            framework="my-fake-framework",
            lane="unit",
        ),
    ]
    bad_plan = _make_polyglot_plan_json(subtasks)
    valid_plan = _make_valid_plan_json(1)

    calls = mock_sdk(plans=[bad_plan, valid_plan])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is True
    assert len(calls) == 2  # retry was triggered
    retry_prompt = calls[1]["prompt"]
    assert "invalid_framework" in retry_prompt or "RETRY" in retry_prompt
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planned"


@pytest.mark.asyncio
async def test_validator_rejects_language_framework_mismatch(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """playwright is typescript, not java → invalid_framework, retry."""
    subtasks = [
        _make_polyglot_subtask(
            subtask_id="mismatch",
            language="java",
            framework="playwright",
            lane="browser",
        ),
    ]
    bad_plan = _make_polyglot_plan_json(subtasks)
    valid_plan = _make_valid_plan_json(1)

    calls = mock_sdk(plans=[bad_plan, valid_plan])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is True
    assert len(calls) == 2
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planned"


@pytest.mark.asyncio
async def test_validator_rejects_lane_not_in_framework_lanes(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """pytest supports unit lane but NOT browser → invalid_framework, retry."""
    subtasks = [
        _make_polyglot_subtask(
            subtask_id="wrong-lane",
            language="python",
            framework="pytest",
            lane="browser",
        ),
    ]
    bad_plan = _make_polyglot_plan_json(subtasks)
    valid_plan = _make_valid_plan_json(1)

    calls = mock_sdk(plans=[bad_plan, valid_plan])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is True
    assert len(calls) == 2
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planned"


@pytest.mark.asyncio
async def test_validator_rejects_partial_language_framework_pair(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """language set but framework absent → invalid_framework (must set both or neither)."""
    subtask = _make_polyglot_subtask(subtask_id="partial")
    subtask["language"] = "python"
    # framework deliberately absent
    bad_plan = _make_polyglot_plan_json([subtask])
    valid_plan = _make_valid_plan_json(1)

    calls = mock_sdk(plans=[bad_plan, valid_plan])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is True
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_planner_invalid_framework_triggers_retry(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """Full path: invalid plan on first try, valid on retry → status=planned."""
    subtasks = [
        _make_polyglot_subtask(
            subtask_id="fw-err", language="python", framework="nonexistent", lane="unit"
        ),
    ]
    bad_plan = _make_polyglot_plan_json(subtasks)
    valid_plan = _make_valid_plan_json(2)

    calls = mock_sdk(plans=[bad_plan, valid_plan])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is True
    assert len(calls) == 2
    assert "RETRY" in calls[1]["prompt"] or "invalid_framework" in calls[1]["prompt"]
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planned"
    assert status["subtask_count"] == 2


@pytest.mark.asyncio
async def test_planner_invalid_framework_twice_marks_failed(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """Both sessions emit invalid framework → status=planner_failed."""
    subtasks = [
        _make_polyglot_subtask(
            subtask_id="bad1",
            language="python",
            framework="no-such-framework",
            lane="unit",
        ),
    ]
    bad_plan = _make_polyglot_plan_json(subtasks)

    calls = mock_sdk(plans=[bad_plan, bad_plan])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is False
    assert len(calls) == 2
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planner_failed"
    assert "invalid_framework" in status["phase"]


# ── intent field ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_intent_create_is_default_in_emitted_plan(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """Subtask with no intent field round-trips as intent='create'."""
    subtasks = [
        _make_polyglot_subtask(subtask_id="no-intent"),  # no intent key
    ]
    mock_sdk(plans=[_make_polyglot_plan_json(subtasks)])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is True
    plan_data = json.loads((spec_dir / "test_plan.json").read_text())
    st = plan_data["phases"][0]["subtasks"][0]
    # intent defaults to "create" so it's NOT emitted in the JSON (omit-when-default)
    # but should round-trip back via Subtask.from_dict
    from test_plan import Subtask

    s = Subtask.from_dict(st)
    assert s.intent == "create"


@pytest.mark.asyncio
async def test_intent_update_when_catalog_hit(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """When catalog has an existing entry and agent sets intent:update, validator accepts."""
    import json as _j

    # Write a frozen catalog into context/
    catalog_data = {
        "version": 1,
        "updated_at": "2026-05-28T10:00:00Z",
        "tests": [
            {
                "test_id": "ac1-login-flow",
                "test_file": "tests/e2e/login-flow.spec.ts",
                "framework": "playwright",
                "lane": "browser",
                "language": "typescript",
                "covers_acs": ["AC#1: User can log in"],
                "generated_at": "2026-05-28T09:00:00Z",
                "generated_by_task": "001",
                "last_verdict": "accept",
            }
        ],
    }
    (spec_dir / "context" / "tests_catalog.json").write_text(_j.dumps(catalog_data))

    # Agent emits a subtask matching the catalog entry with intent=update
    subtasks = [
        _make_polyglot_subtask(
            subtask_id="ac1-login-update",
            language="typescript",
            framework="playwright",
            lane="browser",
            intent="update",
        ),
    ]
    mock_sdk(plans=[_make_polyglot_plan_json(subtasks)])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is True
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planned"
    # Verify intent=update is preserved in the saved plan
    plan_data = json.loads((spec_dir / "test_plan.json").read_text())
    st = plan_data["phases"][0]["subtasks"][0]
    from test_plan import Subtask

    s = Subtask.from_dict(st)
    assert s.intent == "update"


# ── framework_id helper ───────────────────────────────────────────────────


def test_subtask_framework_id_helper_returns_framework_or_none() -> None:
    """Direct test of Subtask.framework_id()."""
    from test_plan import Subtask

    s_with = Subtask(id="1", description="x", framework="pytest")
    assert s_with.framework_id() == "pytest"

    s_without = Subtask(id="2", description="y")
    assert s_without.framework_id() is None

    for fw in ("jest", "playwright", "vitest"):
        s = Subtask(id="x", description="y", framework=fw)
        assert s.framework_id() == fw


# ── replan preserves intent ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_replan_carries_intent_field(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """Replan path also preserves intent field in the corrected subtask."""
    (spec_dir / "test_plan.json").write_text(_make_valid_plan_json(1))
    _write_replan_request(spec_dir, "s0")

    # Corrected subtask in the replan phase has intent=update
    corrected_st = {
        "id": "s0-r1",
        "description": "corrected with intent",
        "status": "pending",
        "lane": "unit",
        "language": "python",
        "framework": "pytest",
        "intent": "update",
        "target": "foo.py::real_func",
        "rationale": "Replan of 's0': original failed",
        "files_to_create": ["tests/test_corrected.py"],
        "verification": {
            "type": "command",
            "command": "pytest tests/test_corrected.py",
            "expected": "exit 0",
        },
    }
    replan_plan = json.loads(_make_plan_with_replan_phase("s0"))
    replan_plan["phases"][1]["subtasks"] = [corrected_st]

    mock_sdk(plans=[json.dumps(replan_plan)])
    ok = await run_planner(spec_dir, project_dir, mode="replan")
    assert ok is True

    final = json.loads((spec_dir / "test_plan.json").read_text())
    corrected = final["phases"][1]["subtasks"][0]
    from test_plan import Subtask

    s = Subtask.from_dict(corrected)
    assert s.intent == "update"
    assert s.framework == "pytest"
    assert s.language == "python"


# ── #742: refuse to plan against a tree that is not this spec's build ────

from agents import planner  # noqa: E402


def _spec_with_sha(tmp_path: Path, sha: str) -> Path:
    spec_dir = tmp_path / "spec"
    (spec_dir / "context").mkdir(parents=True)
    (spec_dir / "context" / "source.json").write_text(
        json.dumps(
            {
                "source_branch": "aifactory/005-x",
                "source_sha": sha,
            }
        )
    )
    return spec_dir


def _repo_at(tmp_path: Path) -> tuple[Path, str]:
    """A git repo with one commit; returns (path, head_sha)."""
    proj = tmp_path / "proj"
    proj.mkdir()

    def _git(*args: str) -> None:
        subprocess.run(  # noqa: S603
            ["git", "-C", str(proj), *args],  # noqa: S607
            check=True,
            capture_output=True,
        )

    _git("init", "-b", "main", "--quiet")
    _git("config", "user.email", "t@t")
    _git("config", "user.name", "t")
    (proj / "a.py").write_text("x = 1\n")
    _git("add", "-A")
    _git("commit", "-qm", "one")
    head = subprocess.run(  # noqa: S603
        ["git", "-C", str(proj), "rev-parse", "HEAD"],  # noqa: S607
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return proj, head


def test_no_drift_when_head_matches(tmp_path: Path) -> None:
    proj, head = _repo_at(tmp_path)
    assert planner._checkout_drift(_spec_with_sha(tmp_path, head), proj) is None


def test_drift_detected_when_clone_moved(tmp_path: Path) -> None:
    """The live failure: the shared clone sat on another spec's branch."""
    proj, _ = _repo_at(tmp_path)
    other = "0" * 40
    drift = planner._checkout_drift(_spec_with_sha(tmp_path, other), proj)
    assert drift is not None
    assert "refusing to plan" in drift


def test_missing_sha_is_not_drift(tmp_path: Path) -> None:
    """Older workspaces have no recorded SHA — absence of evidence, not drift."""
    proj, _ = _repo_at(tmp_path)
    assert planner._checkout_drift(_spec_with_sha(tmp_path, ""), proj) is None
    empty = tmp_path / "nospec"
    (empty / "context").mkdir(parents=True)
    assert planner._checkout_drift(empty, proj) is None


def test_head_sha_records_git_head(tmp_path: Path) -> None:
    proj, head = _repo_at(tmp_path)
    assert planner._head_sha(proj) == head


def test_head_sha_none_outside_git(tmp_path: Path) -> None:
    assert planner._head_sha(tmp_path) is None


@pytest.mark.asyncio
async def test_run_planner_records_tested_sha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    proj, head = _repo_at(tmp_path)
    spec = _spec_with_sha(tmp_path, head)

    def _halt(*_args: object, **_kwargs: object) -> bool:
        return True

    monkeypatch.setattr("agents.services_gate.halt_if_services_declared", _halt)
    assert await run_planner(spec, proj) is True
    status = json.loads((spec / "status.json").read_text())
    assert status["tested_sha"] == head


async def test_run_planner_clears_an_earlier_tested_sha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rerun whose HEAD is unknown records null, never the earlier run's commit."""
    proj = tmp_path / "not-a-repo"
    proj.mkdir()
    spec = _spec_with_sha(tmp_path, "")
    status_path = spec / "status.json"
    status = json.loads(status_path.read_text()) if status_path.exists() else {}
    status["tested_sha"] = "a" * 40
    status_path.write_text(json.dumps(status))

    def _halt(*_args: object, **_kwargs: object) -> bool:
        return True

    monkeypatch.setattr("agents.services_gate.halt_if_services_declared", _halt)
    assert await run_planner(spec, proj) is True
    assert json.loads(status_path.read_text())["tested_sha"] is None


async def test_replan_budget_partial_verify_records_tests_generated(
    spec_dir: Path, project_dir: Path, monkeypatch
) -> None:
    """#1023: the count must be written, as gen_functional's twin path does.

    Without it the field keeps whatever the last generate pass left — 0 when
    that pass had nothing pending — so a run that hands real tests to the
    evaluator reports `tests_generated: 0` at `triaged`, and anything gating on
    `tests_generated > 0` reads a successful verify as empty.
    """
    import json as _json

    from agents import planner
    from test_plan import ImplementationPlan, SubtaskStatus

    plan = ImplementationPlan.from_dict(_json.loads(_make_valid_plan_json(2)))
    done, target = plan.phases[0].subtasks[0], plan.phases[0].subtasks[1]

    # One subtask with a real committed test file — this is what partial-verify
    # is meant to salvage.
    done.status = SubtaskStatus.COMPLETED
    done.files_to_create = ["tests/test_committed.py"]
    (spec_dir / "tests").mkdir(exist_ok=True)
    (spec_dir / "tests" / "test_committed.py").write_text("def test_x():\n    pass\n")

    # A different subtask carries the exhausted budget and is the replan target,
    # so bumping it to stuck cannot disturb the committed one.
    target.replan_count = planner._GLOBAL_REPLAN_BUDGET + 1

    # The branch chains forward into the evaluator; stub it so the test asserts
    # the status patch rather than driving a whole verify.
    monkeypatch.setattr(planner, "_advance_to_evaluator", AsyncMock())

    await planner._finalize_replan(
        spec_dir, project_dir, plan, {"subtask_id": target.id, "reason": "budget"}
    )

    status = json.loads((spec_dir / "status.json").read_text())
    assert status["phase"] == "planner_replan_budget_partial_verify", status
    assert status["status"] == "generated"
    assert status["tests_generated"] == 1, status


def _stage_planning_worker(spec_dir: Path, *, requested: str, observed: str) -> None:
    """Stage the usage record a real session would have folded into status.json.

    UPDATES the existing status rather than replacing it: the ``spec_dir``
    fixture writes ``task_id``/``project_id``/``spec_id``/``status``/``phase``
    exactly as ``task_create_and_run`` would, and ``record_in_status`` only ever
    touches the ``usage`` key. Clobbering the rest would test a status shape
    production never produces and could hide a bug in code that reads them.

    ``worker_id`` is load-bearing: ``usage._workers_from_status`` re-indexes on
    it and drops any record without one.
    """
    path = spec_dir / "status.json"
    try:
        status = json.loads(path.read_text())
    except (OSError, ValueError):
        status = {}
    status["usage"] = {
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
        "workers": [
            {
                "worker_id": "planning",
                "phase": "planning",
                "requested_model": requested,
                "model": observed,
                "input_tokens": 0,
                "output_tokens": 0,
            }
        ],
    }
    path.write_text(json.dumps(status))


# ── End to end: the behaviour the issue actually asked for ────────────────
#
# "with a deliberately invalid credential, assert the resulting status names
#  authentication and that exactly one session is attempted. Asserting only that
#  the run fails would pass today."


@pytest.mark.asyncio
async def test_only_ONE_session_is_attempted_when_the_first_never_ran(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """The whole point: no retry into an auth failure that cannot succeed."""
    calls = mock_sdk(plans=[None, None])  # both sessions would write nothing

    # Faithful to what record_in_status persists when a session never reaches a
    # model: requested id known, observed id empty. The mock does not write
    # usage, so stage it as the session would have.
    _stage_planning_worker(spec_dir, requested="claude-opus-5", observed="")

    ok = await run_planner(spec_dir, project_dir)

    assert ok is False
    assert len(calls) == 1, "a session that never ran must not be retried"
    # The staged usage must not have wiped the spec's own identity fields —
    # a status.json carrying only `usage` is a shape production never writes.
    assert json.loads((spec_dir / "status.json").read_text())["spec_id"] == "001"
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planner_failed"
    assert status["phase"] == "planner_session_never_ran"
    # The record must point at the environment, not at plan validity — the whole
    # misattribution this fixes.
    assert "invalid" not in status["phase"]
    assert "credential" in status["planner_error"]


@pytest.mark.asyncio
async def test_a_local_model_run_still_gets_its_retry(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """The guard must not steal Ollama's legitimate second attempt.

    Zero tokens, observed model set — a real local run. The first session writes
    nothing, the retry succeeds, and the run must PLAN rather than be declared
    an auth failure.
    """
    calls = mock_sdk(plans=[None, _make_valid_plan_json(1)])
    _stage_planning_worker(spec_dir, requested="ollama:qwen3:14b", observed="qwen3:14b")

    ok = await run_planner(spec_dir, project_dir)

    assert ok is True, "a zero-token local run must keep its retry"
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_planner_test_path_off_convention_triggers_retry(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """A browser subtask whose ``files_to_create`` sits outside the framework's
    ``test_path_conventions`` is rejected and the Planner is retried.

    Spec 172 (2026-08-26): the Planner emitted
    ``games/tictactoe/tests/e2e/x.spec.ts`` -- next to the SUT -- instead of
    ``tests/e2e/x.spec.ts``. Nothing checked it; Gen-Functional wrote the
    file where the plan said, and ``_stage_browser_specs`` (which reads
    ``<spec_dir>/tests``) staged zero specs, so the browser lane produced no
    evidence while 7 specs sat on disk. The path is the registry's contract;
    enforce it where the plan is accepted, with the retry that already exists.
    """
    bad = _make_polyglot_subtask(
        subtask_id="ui", language="typescript", framework="playwright", lane="browser"
    )
    bad["files_to_create"] = ["games/tictactoe/tests/e2e/click-empty-cell.spec.ts"]
    good = _make_polyglot_subtask(
        subtask_id="ui", language="typescript", framework="playwright", lane="browser"
    )
    good["files_to_create"] = ["tests/e2e/click-empty-cell.spec.ts"]

    calls = mock_sdk(
        plans=[_make_polyglot_plan_json([bad]), _make_polyglot_plan_json([good])]
    )
    ok = await run_planner(spec_dir, project_dir)
    assert ok is True
    assert len(calls) == 2, "the off-convention plan must NOT be accepted first time"
    assert "invalid_test_path" in calls[1]["prompt"]
    assert "tests/e2e/**/*.spec.ts" in calls[1]["prompt"]
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planned"


# ── systemic replan cause (Factory#1004 / TFactory#1224) ──────────────────
#
# Exhausting the global replan budget reports only "we went round 12 times".
# Six subtasks each stuck at two replans hits that budget identically to six
# genuinely separate problems, so the status record cannot distinguish one
# shared cause -- one fix -- from six. These cover the distinction.


def _status_with(tmp_path, reasons):
    (tmp_path / "status.json").write_text(json.dumps({"replan_reasons": reasons}))
    return tmp_path


def test_one_reason_across_several_subtasks_reads_as_systemic(tmp_path):
    from agents.planner import _systemic_replan_cause

    spec = _status_with(
        tmp_path,
        [
            {"subtask_id": "s1", "reason": "cannot resolve import './game' at line 3"},
            {
                "subtask_id": "s2",
                "reason": "cannot resolve import './board' at line 41",
            },
            {"subtask_id": "s3", "reason": "cannot resolve import './score' at line 7"},
        ],
    )
    found = _systemic_replan_cause(spec)
    assert found is not None, "three subtasks, one cause -- should read as systemic"
    _cause, n = found
    assert n == 3


def test_one_subtask_replanned_repeatedly_is_not_systemic(tmp_path):
    """Ordinary per-subtask stuckness, already handled by _STUCK_AFTER_REPLANS.

    The count is over DISTINCT subtasks; counting entries would report this as
    systemic and send someone hunting a shared cause that does not exist.
    """
    from agents.planner import _systemic_replan_cause

    spec = _status_with(
        tmp_path,
        [
            {"subtask_id": "s1", "reason": "cannot resolve import './game' at line 3"},
            {"subtask_id": "s1", "reason": "cannot resolve import './game' at line 9"},
            {"subtask_id": "s1", "reason": "cannot resolve import './game' at line 12"},
        ],
    )
    assert _systemic_replan_cause(spec) is None


def test_genuinely_different_failures_are_not_systemic(tmp_path):
    from agents.planner import _systemic_replan_cause

    spec = _status_with(
        tmp_path,
        [
            {"subtask_id": "s1", "reason": "cannot resolve import './game'"},
            {"subtask_id": "s2", "reason": "assertion failed: expected 3 got 4"},
            {"subtask_id": "s3", "reason": "timed out after 600s"},
        ],
    )
    assert _systemic_replan_cause(spec) is None


def test_no_replan_history_is_not_systemic(tmp_path):
    from agents.planner import _systemic_replan_cause

    assert _systemic_replan_cause(_status_with(tmp_path, [])) is None


# ── TFactory#1171: a JavaScript project must not be planned TypeScript tests ──


def _write_javascript_project(project_dir: Path) -> None:
    """A checkout that ships JavaScript and no TypeScript (spec 161's shape)."""
    (project_dir / "package.json").write_text('{"name": "tictactoe"}')
    (project_dir / "games").mkdir()
    (project_dir / "games" / "game.js").write_text("export const move = () => {};\n")


def _write_typescript_project(project_dir: Path) -> None:
    """The other side of the signal — the same app, genuinely TypeScript."""
    (project_dir / "package.json").write_text('{"name": "tictactoe"}')
    (project_dir / "tsconfig.json").write_text("{}")
    (project_dir / "games").mkdir()
    (project_dir / "games" / "game.ts").write_text("export const move = () => {};\n")


def _jest_plan_json(test_file: str) -> str:
    st = _make_polyglot_subtask(
        subtask_id="js-1", language="typescript", framework="jest", lane="unit"
    )
    st["files_to_create"] = [test_file]
    return _make_polyglot_plan_json([st])


@pytest.mark.asyncio
async def test_typescript_test_path_normalised_in_a_javascript_project(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """TFactory#1579: a .ts test in a JS-only project becomes .js, no replan."""
    _write_javascript_project(project_dir)
    calls = mock_sdk(plans=[_jest_plan_json("tests/move-places-mark.test.ts")])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is True
    assert len(calls) == 1
    saved = json.loads((spec_dir / "test_plan.json").read_text())
    files = [
        f
        for ph in saved["phases"]
        for st in ph["subtasks"]
        for f in st.get("files_to_create", [])
    ]
    assert files == ["tests/move-places-mark.test.js"]


@pytest.mark.asyncio
async def test_javascript_test_path_accepted_in_a_javascript_project(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """The form the planner must reach for instead — and jest can actually run."""
    _write_javascript_project(project_dir)
    calls = mock_sdk(plans=[_jest_plan_json("tests/move-places-mark.test.js")])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is True
    assert len(calls) == 1  # accepted first time — no replan
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planned"


@pytest.mark.asyncio
async def test_typescript_test_path_accepted_in_a_typescript_project(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """The signal has to cut both ways, or it is not reading the project at all.

    Identical plan to the rejected one above; only the checkout differs.
    """
    _write_typescript_project(project_dir)
    calls = mock_sdk(plans=[_jest_plan_json("tests/move-places-mark.test.ts")])
    ok = await run_planner(spec_dir, project_dir)
    assert ok is True
    assert len(calls) == 1
    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "planned"


# ── TFactory#1579 (reopened): playwright accepts .spec.js and the repo's testDir ──


def _pw_plan_json(test_file: str) -> str:
    st = _make_polyglot_subtask(
        subtask_id="pw-1", language="typescript", framework="playwright", lane="browser"
    )
    st["files_to_create"] = [test_file]
    return _make_polyglot_plan_json([st])


@pytest.mark.asyncio
async def test_playwright_spec_js_accepted_in_a_javascript_project(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    _write_javascript_project(project_dir)
    calls = mock_sdk(plans=[_pw_plan_json("tests/e2e/submit-score.spec.js")])
    assert await run_planner(spec_dir, project_dir) is True
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_playwright_spec_under_configured_testdir_accepted(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    _write_javascript_project(project_dir)
    (project_dir / "playwright.config.js").write_text(
        "module.exports = { testDir: './scoreboard/pw' };\n"
    )
    calls = mock_sdk(plans=[_pw_plan_json("scoreboard/pw/ui/submit.spec.js")])
    assert await run_planner(spec_dir, project_dir) is True
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_playwright_spec_outside_testdir_still_rejected(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    _write_javascript_project(project_dir)
    (project_dir / "playwright.config.js").write_text(
        "module.exports = { testDir: './scoreboard/pw' };\n"
    )
    calls = mock_sdk(
        plans=[_pw_plan_json("other/x.spec.js"), _pw_plan_json("other/x.spec.js")]
    )
    assert await run_planner(spec_dir, project_dir) is False
    assert "invalid_test_path" in calls[1]["prompt"]


@pytest.mark.asyncio
async def test_jest_declared_on_api_lane_is_moved_to_unit(
    spec_dir: Path, project_dir: Path, mock_sdk
) -> None:
    """TFactory#1616: jest is unit-only; lane 'api' is rewritten, not rejected twice."""
    _write_javascript_project(project_dir)
    st = _make_polyglot_subtask(
        subtask_id="js-1", language="typescript", framework="jest", lane="api"
    )
    st["files_to_create"] = ["tests/scoreboard.test.js"]
    calls = mock_sdk(plans=[_make_polyglot_plan_json([st])])
    assert await run_planner(spec_dir, project_dir) is True
    assert len(calls) == 1
    saved = json.loads((spec_dir / "test_plan.json").read_text())
    assert saved["phases"][0]["subtasks"][0]["lane"] == "unit"
