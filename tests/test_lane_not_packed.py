"""A Nix lane whose workspace cannot be packed is not a failed test (#1936)."""

from __future__ import annotations

from pathlib import Path

import pytest
from agents import evaluator, nix_env
from agents.confidence import apply_environment_override
from agents.deploy_lane import _discover_deploy_files
from agents.nix_env import run_deploy_lane_via_nix
from agents.regression import nix_runner
from agents.regression.corpus import CorpusEntry
from agents.regression.retry import RetryingRunner
from agents.regression.runner import LaneNotCollectedError, run_corpus
from agents.stability_runner import StabilityRun, classify_stability_runs
from tools.runners.docker_runner import DockerRunResult
from tools.runners.kube_sandbox import KubeJobSandbox, _collected


def _entry(test_id: str) -> CorpusEntry:
    return CorpusEntry(
        test_id=test_id,
        lane="unit",
        framework="pytest",
        language="python",
        test_file="test_a.py",
    )


def _runner(monkeypatch, tmp_path, out: str) -> nix_runner.NixJobRunner:
    monkeypatch.setattr(
        nix_runner,
        "run_pytest_lane_via_nix",
        lambda *a, **k: DockerRunResult(1, out, "", []),
    )
    return nix_runner.NixJobRunner(spec_dir=tmp_path, project_dir=tmp_path)


def test_lane_without_object_store_is_not_run(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("S3_ENDPOINT", raising=False)
    res = KubeJobSandbox("img").run(["pytest"], workdir=str(tmp_path))

    run = StabilityRun(returncode=res.returncode, stdout_tail=res.stdout[-500:])
    stability = classify_stability_runs([run] * 3, seed=0, rerun_count=3)
    verdict = {"verdict": "reject"}
    apply_environment_override(verdict, {"failure_kind": stability.failure_kind})

    assert verdict["verdict"] == "not_run"


def test_deploy_steps_without_object_store_are_not_run(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("S3_ENDPOINT", raising=False)
    (tmp_path / "main.tf").write_text('resource "null_resource" "a" {}\n')

    res = run_deploy_lane_via_nix(
        tmp_path,
        files=_discover_deploy_files(tmp_path),
        required_scans=("tfsec", "trivy"),
        target_level="VAL-1",
        sandbox=KubeJobSandbox("img"),
    )

    lost = [s for s in res.steps if s.reason == "lane not collected"]
    assert lost
    assert {(s.status, s.returncode) for s in lost} == {("not_run", None)}
    assert not [s for s in res.steps if s.status == "failed"]


def test_marker_printed_by_a_deploy_step_still_fails(tmp_path) -> None:
    (tmp_path / "main.tf").write_text('resource "null_resource" "a" {}\n')
    log = "".join(
        f"__DEPLOY_STEP_{i}_BEGIN\n__TF_LANE_NOT_COLLECTED__\n"
        f"__DEPLOY_STEP_{i}_EXIT=1\n"
        for i in range(10)
    )

    class Sandbox:
        def run(self, *a, **k):
            return DockerRunResult(1, log, "", [])

    res = run_deploy_lane_via_nix(
        tmp_path,
        files=_discover_deploy_files(tmp_path),
        required_scans=("tfsec", "trivy"),
        target_level="VAL-1",
        sandbox=Sandbox(),
    )

    ran = [s for s in res.steps if s.returncode is not None]
    assert ran
    assert {(s.status, s.returncode) for s in ran} == {("failed", 1)}


def test_regression_run_without_object_store_stops(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("S3_ENDPOINT", raising=False)
    lost = KubeJobSandbox("img").run(["pytest"], workdir=str(tmp_path))
    runner = _runner(monkeypatch, tmp_path, lost.stdout)

    with pytest.raises(LaneNotCollectedError):
        run_corpus([_entry("t")], RetryingRunner(runner, 2))


def test_marker_printed_by_a_test_does_not_stop_the_run(monkeypatch, tmp_path) -> None:
    out = "__TF_LANE_NOT_COLLECTED__\n__PYTEST_EXIT=1\n"
    runner = _runner(monkeypatch, tmp_path, out)

    assert run_corpus([_entry("t")], runner)[0].status.is_fail


def test_lane_that_cannot_fetch_its_input_stops_the_run(monkeypatch, tmp_path) -> None:
    def cleanup() -> None:
        raise RuntimeError("no results")

    log = "[kube-sandbox] lane input fetch failed\n__TF_LANE_NOT_COLLECTED__"
    lost = _collected(cleanup, False, log)
    with pytest.raises(LaneNotCollectedError):
        run_corpus([_entry("a")], _runner(monkeypatch, tmp_path, lost.stdout))


def test_results_lost_after_the_lane_ran_fail_only_that_entry(
    monkeypatch, tmp_path
) -> None:
    def cleanup() -> None:
        raise RuntimeError("no results")

    lost = _collected(cleanup, False, "OOMKilled")
    runner = _runner(monkeypatch, tmp_path, lost.stdout)

    outcomes = run_corpus([_entry("a"), _entry("b")], runner)

    assert [o.status.is_fail for o in outcomes] == [True, True]


@pytest.mark.parametrize(
    "out",
    [
        "__TF_LANE_NOT_COLLECTED__\n1 failed, assert 0\n",
        "1 failed, assert x == '__TF_LANE_NOT_COLLECTED__'\n",
    ],
)
def test_marker_in_test_output_is_still_an_assertion(out) -> None:
    run = StabilityRun(returncode=1, stdout_tail=out)

    assert classify_stability_runs([run] * 3, seed=0, rerun_count=3).failure_kind == (
        "assertion"
    )


def test_lost_lane_with_a_reason_on_stderr_is_environment() -> None:
    # bats and cargo put their own reason on stderr, after the sandbox's marker.
    run = StabilityRun(
        returncode=1,
        stdout_tail="[kube-sandbox] lane pack failed: x\n__TF_LANE_NOT_COLLECTED__",
        stderr_tail="missing exit marker",
    )

    stability = classify_stability_runs([run] * 3, seed=0, rerun_count=3)

    assert stability.failure_kind == "environment"


def test_one_lost_run_does_not_hide_the_runs_that_failed() -> None:
    failed = StabilityRun(returncode=1, stdout_tail="E   assert 0\n1 failed")
    lost = StabilityRun(returncode=1, stdout_tail="__TF_LANE_NOT_COLLECTED__")

    stability = classify_stability_runs([failed, failed, lost], seed=0, rerun_count=3)

    assert stability.failure_kind == "assertion"


def test_fetch_failure_printed_by_a_test_with_lost_results_does_not_stop_the_run(
    monkeypatch, tmp_path
) -> None:
    def cleanup() -> None:
        raise RuntimeError("no results")

    printed = "[kube-sandbox] lane input fetch failed\n__TF_LANE_NOT_COLLECTED__"
    lost = _collected(cleanup, False, f"{printed}\n__PYTEST_EXIT=1")
    runner = _runner(monkeypatch, tmp_path, lost.stdout)

    assert run_corpus([_entry("a")], runner)[0].status.is_fail


def test_marker_on_stderr_does_not_hide_a_failure() -> None:
    run = StabilityRun(
        returncode=1,
        stdout_tail="E   assert 0\n1 failed",
        stderr_tail="__TF_LANE_NOT_COLLECTED__",
    )

    stability = classify_stability_runs([run] * 3, seed=0, rerun_count=3)

    assert stability.failure_kind == "assertion"


# Rust, the Java api lane and bats check per test that it ran, after the runs.

_PACK_FAILED = "[kube-sandbox] lane pack failed: no S3\n__TF_LANE_NOT_COLLECTED__"
_RAN_BUT_LOST = (
    "OOMKilled\n[kube-sandbox] lane results not collected: x\n__TF_LANE_NOT_COLLECTED__"
)


def _per_test_lane(monkeypatch, tmp_path: Path, lane: str, out: str):
    spec_dir, project_dir = tmp_path / "spec", tmp_path / "project"
    language, framework, name = {
        "rust": ("rust", "cargo", "tests/calc.rs"),
        "java": ("java", "junit", "OrderApiTest.java"),
        "shell": ("shell", "bats", "tests/calc.bats"),
    }[lane]
    st = {
        "id": "st",
        "status": "completed",
        "lane": "api" if lane == "java" else "unit",
        "language": language,
        "framework": framework,
        "target": "t",
        "rationale": "AC#1",
        "files_to_create": [name],
    }
    (spec_dir / name).parent.mkdir(parents=True)
    (spec_dir / name).write_text("x\n")
    project_dir.mkdir()
    result = DockerRunResult(1, out, "", [])
    for target in (
        "agents.nix_rust_lane.run_cargo_lane_via_nix",
        "agents.nix_shell_lane.run_bats_lane_via_nix",
        "agents.nix_env.run_maven_lane_via_nix",
    ):
        monkeypatch.setattr(target, lambda *a, **k: result)
    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", object)
    lanes = {"rust": [], "java": [], "shell": []} | {lane: [st]}
    api = lanes.pop("java")
    bundles = evaluator._build_all_bundles(
        spec_dir, project_dir, [], [], api, [], [], **lanes
    )
    return spec_dir, bundles


@pytest.mark.parametrize("lane", ["rust", "java", "shell"])
@pytest.mark.parametrize("judged", ["accept", "flag", "reject"])
def test_per_test_lane_that_never_ran_is_not_run(
    monkeypatch, tmp_path, lane, judged
) -> None:
    spec_dir, bundles = _per_test_lane(monkeypatch, tmp_path, lane, _PACK_FAILED)
    doc = {"verdicts": [{"test_id": "st", "verdict": judged}]}

    evaluator._enrich_evaluator_verdicts(spec_dir, doc, bundles)

    assert doc["verdicts"][0]["verdict"] == "not_run"


# bats already reads a lost lane as environment, with or without results.
@pytest.mark.parametrize("lane", ["rust", "java"])
def test_per_test_lane_with_lost_results_keeps_its_verdict(
    monkeypatch, tmp_path, lane
) -> None:
    spec_dir, bundles = _per_test_lane(monkeypatch, tmp_path, lane, _RAN_BUT_LOST)
    doc = {"verdicts": [{"test_id": "st", "verdict": "reject"}]}

    evaluator._enrich_evaluator_verdicts(spec_dir, doc, bundles)

    assert doc["verdicts"][0]["verdict"] in ("reject", "flag")


def test_browser_lane_that_never_ran_is_not_run(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("S3_ENDPOINT", raising=False)
    spec, project = tmp_path / "spec", tmp_path / "project"
    shots = project / nix_env._SHOTS
    shots.mkdir(parents=True)
    (spec / "findings").mkdir(parents=True)
    # Left by an earlier run: it says nothing about this one.
    (shots / "junit.xml").write_text(
        '<testsuites><testsuite name="a.spec.ts" failures="1" errors="0"/></testsuites>'
    )
    (spec / "findings" / "browser_evidence.json").write_text('{"a.spec.ts": false}')
    plan = nix_env.NixPlan(project, [], [], "none", generated=False)
    monkeypatch.setattr(nix_env, "materialize_flake", lambda *a, **k: plan)
    monkeypatch.setattr(nix_env, "nix_runner_from_env", lambda: KubeJobSandbox("img"))
    monkeypatch.setattr(nix_env, "_stage_browser_specs", lambda *a: 1)

    evidence = nix_env.run_browser_evidence(spec, project)

    subtask = {"id": "t1", "files_to_create": ["tests/e2e/a.spec.ts"]}

    def no_fallback(*_args: object) -> DockerRunResult:
        raise AssertionError("the fallback runner cannot run a browser here")

    bundle = evaluator._build_browser_signal_bundle(spec, project, subtask, no_fallback)
    verdict = {"verdict": "reject"}
    kind = bundle.stability.failure_kind if bundle.stability else None
    apply_environment_override(verdict, {"failure_kind": kind})
    assert evidence is not None and evidence["ok"] is False
    assert verdict["verdict"] == "not_run"

    # The next evaluation starts clean, also when no sandbox is configured.
    monkeypatch.setattr(nix_env, "nix_runner_from_env", lambda: None)
    nix_env.run_browser_evidence(spec, project)
    assert not (spec / "findings" / nix_env.BROWSER_NOT_RUN).exists()


def test_an_old_browser_report_in_the_checkout_is_not_graded(
    monkeypatch, tmp_path
) -> None:
    """The specs ran, but left no report of their own (#2095)."""
    spec, project = tmp_path / "spec", tmp_path / "project"
    (project / "shots").mkdir(parents=True)
    (project / "shots" / "junit.xml").write_text(
        '<testsuites><testsuite name="a.spec.ts" tests="1" failures="0" errors="0"/>'
        "</testsuites>"
    )
    earlier = project / "shots-0123abcd"  # its report would be uploaded with this run's
    earlier.mkdir()
    (earlier / "junit.xml").write_text("<testsuites/>")
    plan = nix_env.NixPlan(project, [], [], "none", generated=False)
    monkeypatch.setattr(nix_env, "materialize_flake", lambda *a, **k: plan)
    monkeypatch.setattr(nix_env, "_stage_browser_specs", lambda *a: 1)

    class _Sandbox:
        def run(self, *_a: object, **_k: object) -> DockerRunResult:
            return DockerRunResult(1, "crashed", "", 0.1, None, None)

    monkeypatch.setattr(nix_env, "nix_runner_from_env", _Sandbox)

    evidence = nix_env.run_browser_evidence(spec, project)

    assert evidence is not None and evidence["results"] == {}
    assert evidence["ok"] is False
    assert not (spec / "findings" / "browser_evidence.json").exists()
    assert not earlier.exists()
