"""#1974: a pod that never started is "could not run", not a failed test.

Only the cluster is a stand-in; the sandbox and the regression runner are real.
"""

from __future__ import annotations

import asyncio
import json
import sys
import types
from dataclasses import dataclass
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "backend"))

from agents import nix_env
from agents.regression import CorpusEntry, run_corpus
from agents.regression import nix_runner as nr
from agents.regression.runner import LaneNotCollectedError
from tools.runners.docker_runner import DockerRunResult
from tools.runners.kube_sandbox import (
    JobRunResult,
    KubeJobSandbox,
    lane_never_ran,
)

NS = types.SimpleNamespace


def _state(kind: str = "", reason: str = "") -> types.SimpleNamespace:
    detail = NS(reason=reason, exit_code=1)
    return NS(
        waiting=detail if kind == "waiting" else None,
        running=detail if kind == "running" else None,
        terminated=detail if kind == "terminated" else None,
    )


def _pod(
    phase: str,
    kind: str = "",
    reason: str = "",
    evicted: str = "",
    disrupted: bool = False,
) -> types.SimpleNamespace:
    """A pod; with no ``kind`` it has no container statuses and is unscheduled."""
    lane = [NS(name="lane", state=_state(kind, reason))] if kind else None
    conditions = []
    if not kind:
        conditions.append(
            NS(type="PodScheduled", status="False", reason="Unschedulable")
        )
    if disrupted:
        conditions.append(
            NS(type="DisruptionTarget", status="True", reason="EvictionByEvictionAPI")
        )
    return NS(
        metadata=NS(name="p"),
        status=NS(
            phase=phase,
            reason=evicted or None,
            init_container_statuses=None,
            container_statuses=lane,
            conditions=conditions or None,
        ),
    )


@dataclass
class _Cluster:
    """What the fake API answers, one item per call; the last one repeats."""

    jobs: list[str]
    pods: list[list[types.SimpleNamespace]]
    log: str = ""

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        cluster = self

        class _Batch:
            async def create_namespaced_job(
                self, _ns: str, _manifest: dict[str, object]
            ) -> None:
                return None

            async def read_namespaced_job(
                self, _name: str, _ns: str
            ) -> types.SimpleNamespace:
                st = cluster.jobs.pop(0) if len(cluster.jobs) > 1 else cluster.jobs[0]
                return NS(status=NS(succeeded=st == "succeeded", failed=st == "failed"))

            async def delete_namespaced_job(self, *_a: object, **_k: object) -> None:
                return None

        class _Core:
            async def list_namespaced_pod(
                self, *_a: object, **_k: object
            ) -> types.SimpleNamespace:
                pods = cluster.pods
                return NS(items=pods.pop(0) if len(pods) > 1 else pods[0])

            async def read_namespaced_pod_log(self, *_a: object, **_k: object) -> str:
                return cluster.log

        class _Api:
            async def close(self) -> None:
                return None

        async def _load() -> None:
            return None

        async def _no_wait(_seconds: float) -> None:
            return None

        mod = types.ModuleType("kubernetes_asyncio")
        mod.client = NS(  # type: ignore[attr-defined]
            ApiClient=_Api,
            BatchV1Api=lambda _api: _Batch(),
            CoreV1Api=lambda _api: _Core(),
        )
        mod.config = NS(load_incluster_config=lambda: None, load_kube_config=_load)  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "kubernetes_asyncio", mod)
        monkeypatch.setattr(asyncio, "sleep", _no_wait)


def _run(monkeypatch: pytest.MonkeyPatch, cluster: _Cluster) -> JobRunResult:
    cluster.install(monkeypatch)
    return KubeJobSandbox("img").run(["pytest -q"], timeout=9)


_PULL = _pod("Pending", "waiting", "ImagePullBackOff")


@pytest.mark.parametrize(
    ("cluster", "reason"),
    [
        (_Cluster(["active"], [[_PULL]]), "lane=waiting(ImagePullBackOff)"),
        (_Cluster(["active"], [[_pod("Pending")]]), "unscheduled(Unschedulable)"),
        # The Job deadline deletes a pending pod before we look for it.
        (_Cluster(["active", "failed"], [[_PULL], []]), "ImagePullBackOff"),
    ],
    ids=["image-pull", "unschedulable", "deleted-at-deadline"],
)
def test_a_pod_that_never_started_never_ran(
    monkeypatch: pytest.MonkeyPatch, cluster: _Cluster, reason: str
) -> None:
    result = _run(monkeypatch, cluster)

    assert not result.ok
    assert lane_never_ran(result.output), result.output
    assert reason in result.output


@pytest.mark.parametrize(
    "cluster",
    [
        _Cluster(["failed"], [[_pod("Failed", "terminated", "Error")]], "1 failed"),
        _Cluster(["active"], [[_pod("Running", "running")]], "collecting"),
        # Ran, then the Job deadline removed the pod.
        _Cluster(["active", "failed"], [[_pod("Running", "running")], []]),
        # A test printing our words is still a failed test.
        _Cluster(
            ["failed"],
            [[_pod("Failed", "terminated", "Error")]],
            "[kube-sandbox] lane never started: x\n__TF_LANE_NOT_COLLECTED__",
        ),
    ],
    ids=["failed", "still-running", "deleted-after-running", "printed-marker"],
)
def test_a_started_lane_is_still_graded(
    monkeypatch: pytest.MonkeyPatch, cluster: _Cluster
) -> None:
    result = _run(monkeypatch, cluster)

    assert not result.ok
    assert not lane_never_ran(result.output), result.output


@pytest.mark.parametrize(
    "cluster",
    [
        # Evicted with no container statuses, with and without a scheduling mark.
        _Cluster(["failed"], [[_pod("Failed", evicted="Evicted")]]),
        _Cluster(["failed"], [[_pod("Pending", evicted="Evicted")]]),
        _Cluster(["failed"], [[_pod("Pending", disrupted=True)]]),
        # Ready to start at the last look, then the deadline removed the pod.
        _Cluster(
            ["active", "failed"],
            [[_pod("Pending", "waiting", "PodInitializing")], []],
        ),
        # No pod was ever seen: gone already, or refused by a quota.
        _Cluster(["failed"], [[]]),
    ],
    ids=["evicted", "evicted-pending", "disrupted", "deadline-near-start", "no-pod"],
)
def test_without_evidence_the_result_is_unchanged(
    monkeypatch: pytest.MonkeyPatch, cluster: _Cluster
) -> None:
    evicted = any(p.status.reason for pods in cluster.pods for p in pods)
    result = _run(monkeypatch, cluster)

    assert not result.ok
    assert not lane_never_ran(result.output), result.output
    assert ("reason=Evicted" in result.output) is evicted


@pytest.mark.parametrize(
    ("output", "runs"),
    [
        ("[kube-sandbox] lane never started: x\n__TF_LANE_NOT_COLLECTED__", 1),
        ("[kube-sandbox] empty lane log", 2),
    ],
    ids=["never-started", "build-flake"],
)
def test_a_pod_that_never_started_is_not_retried(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, output: str, runs: int
) -> None:
    spec = tmp_path / "specs" / "027"
    (spec / "context").mkdir(parents=True)
    env = {"language": "python", "provisioning": {"method": "nix", "ref": "flake.nix"}}
    (spec / "context" / "task_contract.json").write_text(
        json.dumps({"contract_version": "2", "environment": env})
    )
    (tmp_path / "test_x.py").write_text("def test_ok(): assert True\n")
    calls: list[int] = []

    class _Sandbox:
        def run(self, *_a: object, **_k: object) -> JobRunResult:
            calls.append(1)
            return JobRunResult(False, 1, output)

    monkeypatch.setattr(nix_env, "nix_runner_from_env", _Sandbox)
    nix_env.run_pytest_lane_via_nix(spec, tmp_path, tmp_path / "test_x.py")

    assert len(calls) == runs


def test_the_regression_run_could_not_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    output = _run(monkeypatch, _Cluster(["active"], [[_PULL]])).output
    monkeypatch.setattr(
        nr,
        "run_pytest_lane_via_nix",
        lambda *_a, **_k: DockerRunResult(returncode=1, stdout=output, stderr=""),
    )
    entry = CorpusEntry(
        test_id="t",
        lane="unit",
        language="python",
        framework="pytest",
        test_file="tests/test_x.py",
    )

    with pytest.raises(LaneNotCollectedError, match="ImagePullBackOff"):
        run_corpus([entry], nr.NixJobRunner(tmp_path, tmp_path))
