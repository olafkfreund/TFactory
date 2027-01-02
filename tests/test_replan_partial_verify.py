"""#1619: after the replan budget is spent, the committed tests are really verified.

Real hand-over; only the model session, the test runner and the cluster are stubbed.
"""

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from agents import evaluator, planner, verify_pipeline
from agents import verify_dispatch as vd
from test_plan import ImplementationPlan, SubtaskStatus

from tests import test_verify_dispatch as dispatch_tests
from tests.test_evaluator import (
    _good_verdicts,
    _install_runner_mock,
    _install_sdk_mocks,
)
from tests.test_planner import _make_valid_plan_json
from tests.test_verify_dispatch import _FakeSandbox, _JobCluster

store = dispatch_tests.store  # a fixture


@pytest.fixture
def spent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """One committed test, and a rejected subtask that has used the whole budget."""
    spec = tmp_path / "workspaces" / "proj" / "specs" / "spec1"
    for sub in ("context", "tests", "findings"):
        (spec / sub).mkdir(parents=True)
    project = tmp_path / "project"
    project.mkdir()
    plan = ImplementationPlan.from_dict(json.loads(_make_valid_plan_json(2)))
    done, rejected = plan.phases[0].subtasks
    done.status = SubtaskStatus.COMPLETED
    rejected.replan_count = planner._GLOBAL_REPLAN_BUDGET
    (spec / "tests" / "test_0.py").write_text("def test_x():\n    assert 1\n")
    plan.save(spec / "test_plan.json")
    (spec / "context" / "replan_request.json").write_text(
        json.dumps({"subtask_id": rejected.id, "reason": "literal drift"})
    )
    (spec / "status.json").write_text(json.dumps({"status": "replan_needed"}))
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "1")  # the developer shell sets 0
    monkeypatch.setenv("TFACTORY_AUTO_EVALUATE", "1")
    monkeypatch.setenv("TFACTORY_AUTO_TRIAGE", "0")
    _install_runner_mock(monkeypatch)
    _install_sdk_mocks(
        monkeypatch,
        lambda d, _p: _good_verdicts([done.id], d / "findings" / "verdicts.json"),
    )
    return spec, project


def _status(spec: Path) -> dict:
    return json.loads((spec / "status.json").read_text())


async def _replan(spec: Path, project: Path) -> None:
    await planner.schedule_planner(spec, project, mode="replan")


async def test_in_server_the_evaluator_runs(spent, monkeypatch) -> None:
    spec, project = spent
    monkeypatch.delenv("TFACTORY_VERIFY_EXEC", raising=False)
    await _replan(spec, project)
    await asyncio.gather(*evaluator._BG_EVALUATOR_TASKS)
    assert _status(spec)["status"] == "evaluated", _status(spec)


async def test_kubejob_creates_the_job_and_it_evaluates(
    spent, store, monkeypatch
) -> None:
    spec, project = spent
    cluster = _JobCluster()

    @asynccontextmanager
    async def _store(_given):
        yield store, False

    monkeypatch.setenv("TFACTORY_VERIFY_EXEC", "kubejob")
    monkeypatch.setattr(
        "agents.nix_env.nix_runner_from_env",
        lambda: _FakeSandbox(data_root=str(spec.parents[3])),
    )
    monkeypatch.setattr(vd, "_control_plane_data_root", lambda: str(spec.parents[3]))
    monkeypatch.setattr(
        vd, "_pack_workspace_for", lambda **_kw: "s3://b/workspace.tar.gz"
    )
    monkeypatch.setattr(vd, "_k8s_batch", cluster.batch)
    monkeypatch.setattr(vd, "_store_for", _store)
    await _replan(spec, project)
    assert cluster.creates == 1, _status(spec)
    assert not evaluator._BG_EVALUATOR_TASKS
    _ok, final = await verify_pipeline.run_verify_pipeline(spec, project)
    assert (spec / "findings" / "verdicts.json").exists(), _status(spec)
    assert final.startswith("triaged"), _status(spec)
