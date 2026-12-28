"""A replan counts each rejection once and keeps its replacement subtask (#1910)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from agents import gen_functional, planner
from test_plan import ImplementationPlan, SubtaskStatus


def _sub(sid: str, **extra) -> dict:
    return {"id": sid, "description": sid, "status": "pending", **extra}


def _plan(*phases: list[dict]) -> ImplementationPlan:
    return ImplementationPlan.from_dict(
        {
            "feature": "f",
            "workflow_type": "feature",
            "phases": [
                {"phase": n, "name": f"p{n}", "subtasks": subs}
                for n, subs in enumerate(phases, 1)
            ],
        }
    )


@pytest.fixture(autouse=True)
def _no_advance(monkeypatch):
    monkeypatch.setattr(planner, "_advance_to_gen_functional", lambda *a: None)


def plan_of(tmp_path: Path) -> ImplementationPlan:
    return ImplementationPlan.load(tmp_path / "test_plan.json")


async def _finalize(tmp_path: Path, plan, request: dict):
    await planner._finalize_replan(tmp_path, tmp_path, plan, request)
    saved = ImplementationPlan.load(tmp_path / "test_plan.json")
    status = json.loads((tmp_path / "status.json").read_text())
    return {s.id: s for p in saved.phases for s in p.subtasks}, status


def test_rejection_writes_the_count_it_saw(tmp_path, monkeypatch):
    monkeypatch.setattr(gen_functional, "_advance_to_planner_replan", lambda *a: None)
    plan = _plan([_sub("a", replan_count=1)])
    gen_functional._reject_subtask_for_replan(
        tmp_path,
        tmp_path,
        plan,
        tmp_path / "test_plan.json",
        plan.phases[0].subtasks[0],
        test_path=None,
        reason="r",
        phase="p",
        tests_generated=0,
    )
    request = json.loads((tmp_path / "context" / "replan_request.json").read_text())
    assert request["replan_count"] == 1


async def test_one_rejection_counts_once(tmp_path):
    """The model also raised the field, or the replan ran again after a restart."""
    request = {"subtask_id": "a", "replan_count": 0, "reason": "r"}
    plan = _plan([_sub("a", replan_count=1)], [_sub("a-r1")])
    for _ in range(2):
        subtasks, status = await _finalize(tmp_path, plan, request)
        assert subtasks["a"].replan_count == 1
        assert subtasks["a"].status == SubtaskStatus.FAILED
        assert subtasks["a"].replan_reason == "r"
        pending = gen_functional._collect_pending_subtasks(plan_of(tmp_path))
        assert [s.id for s in pending] == ["a-r1"]
        assert status["last_replan_count"] == 1
        plan = plan_of(tmp_path)


async def test_replan_without_a_replacement_keeps_the_original(tmp_path, monkeypatch):
    """The session appends nothing: the criterion must not be dropped."""
    (tmp_path / "context").mkdir()
    (tmp_path / "context" / "replan_request.json").write_text(
        json.dumps(
            {"subtask_id": "a", "reason": "r", "failed_target": "", "replan_count": 0}
        )
    )
    monkeypatch.setattr(
        planner,
        "_validate_emitted_plan",
        lambda *a: (True, "", _plan([_sub("a")])),
    )

    async def _unchanged(*a, **kw):
        return True, _plan([_sub("a")])

    monkeypatch.setattr(planner, "_run_session_with_retry", _unchanged)
    assert await planner._run_planner_replan(tmp_path, tmp_path, False)
    [kept] = gen_functional._collect_pending_subtasks(plan_of(tmp_path))
    assert (kept.id, kept.replan_count) == ("a", 1)
    status = json.loads((tmp_path / "status.json").read_text())
    assert "replan added no replacement" in status["planner_warnings"][0]


async def test_full_plan_keeps_one_replacement(tmp_path):
    full = [_sub(f"s{i}") for i in range(planner._HARD_SUBTASK_CAP)]
    plan = _plan(full, [_sub("s0-r1"), _sub("extra")])
    subtasks, status = await _finalize(
        tmp_path, plan, {"subtask_id": "s0", "replan_count": 0}
    )
    assert "s0-r1" in subtasks
    assert "extra" not in subtasks
    assert status["subtask_count"] == planner._HARD_SUBTASK_CAP + 1


def _fake_planner(tmp_path: Path, monkeypatch, forget: bool = False) -> list[str]:
    """A Planner session that appends one replacement; returns what it replaced.

    With ``forget`` it also rewrites the earlier subtasks without their state.
    """
    sessions: list[str] = []

    async def _session(*a, **kw):
        request = json.loads((tmp_path / "context" / "replan_request.json").read_text())
        sessions.append(request["subtask_id"])
        data = plan_of(tmp_path).to_dict()
        if forget:
            for phase in data["phases"]:
                phase["subtasks"] = [_sub(s["id"]) for s in phase["subtasks"]]
        data["phases"].append(
            {
                "phase": len(data["phases"]) + 1,
                "name": "replan",
                "subtasks": [_sub(f"{request['subtask_id']}-r1")],
            }
        )
        ImplementationPlan.from_dict(data).save(tmp_path / "test_plan.json")
        return True, plan_of(tmp_path)

    async def _no_evaluator(*a):
        pass

    monkeypatch.setattr(planner, "_run_session_with_retry", _session)
    monkeypatch.setattr(planner, "_advance_to_evaluator", _no_evaluator)
    monkeypatch.setattr(
        planner, "_validate_emitted_plan", lambda *a: (True, "", plan_of(tmp_path))
    )
    monkeypatch.setattr(gen_functional, "_advance_to_planner_replan", lambda *a: None)
    return sessions


async def _reject_and_replan(tmp_path: Path, plan) -> dict:
    target = gen_functional._collect_pending_subtasks(plan)[0]
    gen_functional._reject_subtask_for_replan(
        tmp_path,
        tmp_path,
        plan,
        tmp_path / "test_plan.json",
        target,
        test_path=None,
        reason=f"r {target.id}",
        phase="p",
        tests_generated=0,
    )
    assert await planner._run_planner_replan(tmp_path, tmp_path, False)
    return json.loads((tmp_path / "status.json").read_text())


async def test_replan_loop_ends_at_the_budget(tmp_path, monkeypatch):
    """Generate, reject, replan on a full plan until the run stops."""
    sessions = _fake_planner(tmp_path, monkeypatch)
    plan = _plan([_sub(f"s{i}") for i in range(planner._HARD_SUBTASK_CAP)])
    status: dict = {}
    rejections = 0
    while status.get("status") != "failed" and rejections < 20:
        status = await _reject_and_replan(tmp_path, plan)
        rejections += 1
        plan = plan_of(tmp_path)
    budget = planner._GLOBAL_REPLAN_BUDGET
    assert rejections == budget
    # the rejection that spends the budget is not paid for
    assert sessions == [f"s{i}" for i in range(budget - 1)]
    assert status["phase"] == "planner_replan_budget_exhausted"
    assert status["subtask_count"] == planner._HARD_SUBTASK_CAP + budget - 1
    subtasks = {s.id: s for p in plan.phases for s in p.subtasks}
    assert all(f"{sid}-r1" in subtasks for sid in sessions)
    for i in range(budget):
        assert subtasks[f"s{i}"].status == SubtaskStatus.FAILED


async def test_model_rewrite_keeps_earlier_rejections(tmp_path, monkeypatch):
    """The second session drops the state of the first rejection."""
    _fake_planner(tmp_path, monkeypatch, forget=True)
    plan = _plan([_sub(f"s{i}") for i in range(planner._HARD_SUBTASK_CAP)])
    await _reject_and_replan(tmp_path, plan)
    status = await _reject_and_replan(tmp_path, plan_of(tmp_path))
    subtasks = {s.id: s for p in plan_of(tmp_path).phases for s in p.subtasks}
    assert (subtasks["s0"].status, subtasks["s0"].replan_count) == (
        SubtaskStatus.FAILED,
        1,
    )
    assert subtasks["s0"].replan_reason == "r s0"
    assert {"s0-r1", "s1-r1"} <= set(subtasks)
    assert status["subtask_count"] == planner._HARD_SUBTASK_CAP + 2


@pytest.mark.parametrize("stored", [planner._GLOBAL_REPLAN_BUDGET - 1, 12, 22])
async def test_spent_budget_starts_no_planner_session(tmp_path, monkeypatch, stored):
    """Stored counts at or over the budget, as the old double count left them."""
    sessions = _fake_planner(tmp_path, monkeypatch)
    old = [_sub(f"old{i}", status="stuck", replan_count=1) for i in range(stored)]
    plan = _plan([*old, _sub("a")])
    status = await _reject_and_replan(tmp_path, plan)
    assert sessions == []
    assert status["phase"] == "planner_replan_budget_exhausted"
    assert status["total_replans"] == stored + 1
    assert gen_functional._collect_pending_subtasks(plan_of(tmp_path)) == []


async def test_doubled_stored_counts_do_not_raise_the_cap_past_42(
    tmp_path, monkeypatch
):
    async def _no_evaluator(*a):
        pass

    monkeypatch.setattr(planner, "_advance_to_evaluator", _no_evaluator)
    old = [_sub(f"old{i}", replan_count=2, status="stuck") for i in range(10)]
    plan = _plan(old, [_sub(f"s{i}") for i in range(40)])
    _, status = await _finalize(tmp_path, plan, {"subtask_id": "s0", "replan_count": 0})
    assert status["subtask_count"] == 42


def test_replan_prompt_leaves_the_count_to_the_code():
    prompt = Path(planner.__file__).parents[1] / "prompts" / "planner_replan.md"
    assert "Do not change any `replan_count`" in prompt.read_text()


def test_new_subtasks_never_push_out_an_older_one() -> None:
    """The model put two into phase 1 of a full plan and gave one a false count."""
    before = _plan(
        [_sub(f"s{i}") for i in range(20)],
        [_sub(f"t{i}", replan_count=1) for i in range(10)],
    )
    after = ImplementationPlan.from_dict(before.to_dict())
    extra = _plan([_sub("x", replan_count=-5, status="completed"), _sub("y")])
    after.phases[0].subtasks += extra.phases[0].subtasks

    planner._restore_existing_subtasks(before, after)
    planner._truncate_subtasks(after, 31)

    kept = [s for p in after.phases for s in p.subtasks]
    assert [s.id for s in kept[:30]] == [f"s{i}" for i in range(20)] + [
        f"t{i}" for i in range(10)
    ]
    assert [s.id for s in kept[30:]] == ["x"]
    assert (kept[30].replan_count, kept[30].status) == (0, SubtaskStatus.PENDING)


@pytest.mark.parametrize(("status", "lost"), [("pending", 0), ("stuck", 1)])
def test_a_stuck_replacement_does_not_hide_the_lost_test(
    status: str, lost: int
) -> None:
    gone = "FAILED: rejected, not generated again: r"
    plan = _plan(
        [_sub("a", status="failed", actual_output=gone)], [_sub("a-r1", status=status)]
    )
    assert len(gen_functional._lost_subtask_warnings(plan)) == lost
