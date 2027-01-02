"""Tests for the live deploy-lane dispatch (#597).

``agents.deploy_lane.maybe_run_deploy_lane`` is the missing wire between the
RFC-0013 deploy executor and the triager's deploy-gate: when a spec's contract
marks the change high-risk/production it runs the DRY-RUN deploy lane and persists
``findings/deploy_verification.json``. These tests inject a fake step runner so
they exercise the full dispatch without any real terraform/helm installed.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from agents.deploy_lane import _discover_deploy_files, maybe_run_deploy_lane
from tools.runners.deploy_runner import StepResult, plan_deploy_steps


def _write_contract(spec_dir: Path, deployment: dict | None) -> None:
    ctx = spec_dir / "context"
    ctx.mkdir(parents=True, exist_ok=True)
    # read_task_contract only accepts a doc with contract_version / a tfactory
    # block (RFC-0002); real contracts always carry it.
    contract: dict = {"contract_version": "2"}
    if deployment is not None:
        contract["deployment"] = deployment
    (ctx / "task_contract.json").write_text(json.dumps(contract))


def _ok(argv: tuple[str, ...]) -> StepResult:
    """A fake step runner that reports every step as passed."""
    return StepResult(name=argv[0], level="VAL-0", status="passed", returncode=0)


_PROOF = "findings/deploy_verification.json"


def test_low_risk_is_noop(tmp_path: Path) -> None:
    """A non-high-risk / non-production contract dispatches nothing."""
    spec_dir = tmp_path / "spec"
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / "main.tf").write_text('resource "null_resource" "x" {}')
    _write_contract(
        spec_dir, {"risk_class": "low", "production_classification": "internal"}
    )

    result = maybe_run_deploy_lane(
        spec_dir, project_dir, run_fn=_ok, tool_available=lambda _t: True
    )

    assert result is None
    assert not (spec_dir / _PROOF).exists()


def test_absent_deployment_block_is_noop(tmp_path: Path) -> None:
    """No deployment block at all → not required → no dispatch."""
    spec_dir = tmp_path / "spec"
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    _write_contract(spec_dir, None)

    assert maybe_run_deploy_lane(spec_dir, project_dir, run_fn=_ok) is None
    assert not (spec_dir / _PROOF).exists()


def test_high_risk_with_tools_writes_dry_run_proof(tmp_path: Path) -> None:
    """High-risk contract + IaC files + present tools → persisted dry-run proof."""
    spec_dir = tmp_path / "spec"
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / "main.tf").write_text('resource "null_resource" "x" {}')
    _write_contract(spec_dir, {"risk_class": "high"})

    result = maybe_run_deploy_lane(
        spec_dir, project_dir, run_fn=_ok, tool_available=lambda _t: True
    )

    assert result is not None
    # terraform validate (VAL-0) + plan (VAL-2) both pass → achieved VAL-2.
    assert result["achieved_level"] == "VAL-2"
    # The proof the triager's deploy-gate reads is on disk and matches.
    proof = json.loads((spec_dir / _PROOF).read_text())
    assert proof["achieved_level"] == "VAL-2"


def test_production_classification_forces_dispatch(tmp_path: Path) -> None:
    """production_classification=production requires the lane even at low risk."""
    spec_dir = tmp_path / "spec"
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / "main.tf").write_text('resource "null_resource" "x" {}')
    _write_contract(spec_dir, {"production_classification": "production"})

    result = maybe_run_deploy_lane(
        spec_dir, project_dir, run_fn=_ok, tool_available=lambda _t: True
    )

    assert result is not None
    assert (spec_dir / _PROOF).exists()


def test_high_risk_tools_absent_is_honest_not_run(tmp_path: Path) -> None:
    """When the runner lacks the tools, the proof records an honest VAL-0 (never a
    silent pass) — so the gate keeps holding rather than overclaiming."""
    spec_dir = tmp_path / "spec"
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / "main.tf").write_text('resource "null_resource" "x" {}')
    _write_contract(spec_dir, {"risk_class": "high"})

    result = maybe_run_deploy_lane(
        spec_dir, project_dir, tool_available=lambda _t: False
    )

    assert result is not None
    assert result["achieved_level"] == "VAL-0"
    assert (spec_dir / _PROOF).exists()


class _FakeJobResult:
    def __init__(self, stdout: str) -> None:
        self.stdout = stdout


class _FakeSandbox:
    """A stand-in ExecutionSandbox: records calls and returns canned Job stdout."""

    def __init__(self, stdout: str) -> None:
        self._stdout = stdout
        self.calls: list[tuple] = []

    def run(self, commands, *, workdir=None, timeout=900):  # noqa: ANN001, ANN002
        self.calls.append((commands, workdir, timeout))
        return _FakeJobResult(self._stdout)


def _deploy_stdout(
    *,
    tf_init: int = 0,
    tf_validate: int = 0,
    tf_plan: int = 0,
    tfsec: int = 0,
    trivy: int = 0,
) -> str:
    """Job stdout for the five runnable deploy steps of a ``main.tf`` fixture, in
    ``plan_deploy_steps`` order: terraform-init(0), terraform-validate(1),
    terraform-plan(2), tfsec(3), trivy(4) — each bracketed by exit markers."""
    exits = [tf_init, tf_validate, tf_plan, tfsec, trivy]
    lines: list[str] = []
    for i, code in enumerate(exits):
        lines += [
            f"__DEPLOY_STEP_{i}_BEGIN",
            f"step {i}",
            f"__DEPLOY_STEP_{i}_EXIT={code}",
        ]
    return "\n".join(lines)


def test_run_deploy_lane_via_nix_runs_terraform_and_scanners(tmp_path: Path) -> None:
    """The Nix path runs the OpenTofu rung + tfsec/trivy in ONE Job, writes the
    flake to a dedicated subdir (never clobbering an app flake), and reaches VAL-2
    when terraform-plan passes (the dry-run ceiling); prowler stays not_run."""
    from agents.nix_env import run_deploy_lane_via_nix

    project = tmp_path / "project"
    project.mkdir()
    (project / "main.tf").write_text('resource "null_resource" "x" {}')
    sandbox = _FakeSandbox(_deploy_stdout())

    result = run_deploy_lane_via_nix(project, files=["main.tf"], sandbox=sandbox)

    assert result is not None
    # terraform-plan (VAL-2) passed → achieved the dry-run ceiling.
    assert result.verification["achieved_level"] == "VAL-2"
    # The generated deploy flake lives in the dedicated subdir, not the worktree
    # root, so it can never overwrite an app-owned flake.nix.
    assert (project / ".tf_deploy" / "flake.nix").exists()
    assert not (project / "flake.nix").exists()
    by_name = {s.name: s.status for s in result.steps}
    assert by_name["terraform-init"] == "passed"
    assert by_name["terraform-validate"] == "passed"
    assert by_name["terraform-plan"] == "passed"
    assert by_name["tfsec"] == "passed"
    assert by_name["trivy"] == "passed"
    # prowler isn't in the deploy flake → honest not_run.
    assert by_name["cloud-prowler"] == "not_run"
    # Exactly one Job ran every step.
    assert len(sandbox.calls) == 1


def test_run_deploy_lane_via_nix_no_sandbox_returns_none(
    tmp_path: Path, monkeypatch
) -> None:
    """Absent the Nix sandbox the lane returns None so the caller falls back."""
    from agents.nix_env import run_deploy_lane_via_nix

    monkeypatch.delenv("TFACTORY_NIX_RUNNER_IMAGE", raising=False)
    project = tmp_path / "project"
    project.mkdir()
    (project / "main.tf").write_text("")
    assert run_deploy_lane_via_nix(project, files=["main.tf"]) is None


def test_run_deploy_lane_via_nix_failed_scan_is_not_a_silent_pass(
    tmp_path: Path,
) -> None:
    """A scanner that exits non-zero in the Job is recorded as failed (the verdict
    can never overclaim past a real failure)."""
    from agents.nix_env import run_deploy_lane_via_nix

    project = tmp_path / "project"
    project.mkdir()
    (project / "main.tf").write_text('resource "null_resource" "x" {}')
    # trivy (the strict gate) exits non-zero on a HIGH/CRITICAL misconfig.
    sandbox = _FakeSandbox(_deploy_stdout(trivy=1))

    result = run_deploy_lane_via_nix(project, files=["main.tf"], sandbox=sandbox)

    assert result is not None
    assert result.ok is False
    assert {s.name: s.status for s in result.steps}["trivy"] == "failed"


def test_maybe_run_deploy_lane_prefers_nix_when_configured(
    tmp_path: Path, monkeypatch
) -> None:
    """End-to-end wire: a high-risk contract + a configured Nix sandbox routes the
    live (run_fn=None) path through the Nix Job and persists the real proof."""
    import agents.nix_env as nx

    spec_dir = tmp_path / "spec"
    project = tmp_path / "project"
    project.mkdir()
    (project / "main.tf").write_text('resource "null_resource" "x" {}')
    _write_contract(spec_dir, {"risk_class": "high"})
    sandbox = _FakeSandbox(_deploy_stdout())
    monkeypatch.setattr(nx, "nix_runner_from_env", lambda: sandbox)

    result = maybe_run_deploy_lane(spec_dir, project)  # run_fn=None → live Nix path

    assert result is not None
    assert result["achieved_level"] == "VAL-2"
    proof = json.loads((spec_dir / _PROOF).read_text())
    assert proof["achieved_level"] == "VAL-2"
    assert len(sandbox.calls) == 1


def test_medium_risk_triggers_deploy_lane(tmp_path: Path) -> None:
    """risk_class=medium now triggers the dry-run lane (RFC-0013 §3, #608).

    Not #252 — that number is a merged Backstage TechInsights PR in this repo.
    The parent implementation is #447 (high/production); this is its extension.
    """
    spec_dir = tmp_path / "spec"
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / "main.tf").write_text('resource "null_resource" "x" {}')
    _write_contract(spec_dir, {"risk_class": "medium"})

    result = maybe_run_deploy_lane(
        spec_dir, project_dir, run_fn=_ok, tool_available=lambda _t: True
    )

    assert result is not None
    assert result["achieved_level"] == "VAL-2"
    assert (spec_dir / _PROOF).exists()


def test_low_risk_is_still_noop_after_medium_change(tmp_path: Path) -> None:
    """low risk must still produce no dispatch after the medium-trigger change."""
    spec_dir = tmp_path / "spec"
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    (project_dir / "main.tf").write_text('resource "null_resource" "x" {}')
    _write_contract(
        spec_dir, {"risk_class": "low", "production_classification": "internal"}
    )

    result = maybe_run_deploy_lane(
        spec_dir, project_dir, run_fn=_ok, tool_available=lambda _t: True
    )

    assert result is None
    assert not (spec_dir / _PROOF).exists()


def test_medium_risk_dry_run_still_code_guarded_in_runner() -> None:
    """Widening the trigger cannot cause an effectful apply — the production guard
    (assert_dry_run / ProductionApplyError) lives in deploy_runner, not here.

    Passes an effectful command (terraform apply — no dry-run flag) to assert_dry_run
    and confirms it raises ProductionApplyError regardless of which risk_class
    triggered the lane.
    """
    from tools.runners.deploy_runner import ProductionApplyError, assert_dry_run

    with pytest.raises(ProductionApplyError, match="effectful"):
        assert_dry_run(("terraform", "apply"))


def test_discover_deploy_files_matches_iac(tmp_path: Path) -> None:
    """Discovery finds terraform, helm, and k8s manifests; ignores plain code."""
    project = tmp_path / "p"
    (project / "k8s").mkdir(parents=True)
    (project / "chart").mkdir(parents=True)
    (project / "main.tf").write_text("")
    (project / "chart" / "Chart.yaml").write_text("")
    (project / "k8s" / "deploy.yaml").write_text("")
    (project / "app.py").write_text("print('hi')")

    found = set(_discover_deploy_files(project))

    assert "main.tf" in found
    assert "chart/Chart.yaml" in found
    assert "k8s/deploy.yaml" in found
    assert "app.py" not in found


def test_local_run_does_not_build_a_kustomize_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without the Nix runner the build could read files outside the checkout."""
    monkeypatch.delenv("TFACTORY_NIX_RUNNER_IMAGE", raising=False)
    spec_dir, project = tmp_path / "spec", tmp_path / "project"
    _write_contract(spec_dir, {"risk_class": "high"})
    _found(project, {"app/kustomization.yaml": "", "k8s/web.yaml": ""})
    ran: list[list[str]] = []

    def run(argv: list[str], **_kw: object) -> subprocess.CompletedProcess[str]:
        ran.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr("agents.deploy_lane.subprocess.run", run)
    result = maybe_run_deploy_lane(spec_dir, project, tool_available=lambda _t: True)

    kubectl = [argv[3:] for argv in ran if argv[0] == "kubectl"]
    assert kubectl == [["-f", "k8s/web.yaml"]]
    val2 = next(lv for lv in result["levels"] if lv["level"] == "VAL-2")
    assert val2["status"] == "not_run"
    assert "needs the isolated runner" in val2["reason"]


# ── which files are manifests (#2015) ───────────────────────────────────


def _found(root: Path, files: dict[str, str]) -> set[str]:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    return set(_discover_deploy_files(root))


def _kubectl(files: set[str]) -> set[tuple[str, ...]]:
    return {s.argv[3:] for s in plan_deploy_steps(sorted(files)) if s.tool == "kubectl"}


@pytest.mark.parametrize("name", ["kustomization.yaml", "kustomization.yml"])
@pytest.mark.parametrize("field", ["resources", "bases", "components"])
def test_only_the_overlay_is_built(tmp_path: Path, name: str, field: str) -> None:
    found = _found(
        tmp_path,
        {
            f"k8s/overlays/prod/{name}": f"{field}: [../../base/, web.yaml]",
            "k8s/overlays/prod/patch.yaml": "kind: Deployment",
            "k8s/base/Kustomization": "resources: [deploy.yaml]",
            "k8s/base/deploy.yaml": "kind: Deployment",
            "k8s/base/more/app.k8s.yaml": "kind: Deployment",
        },
    )
    assert found == {f"k8s/overlays/prod/{name}"}
    assert _kubectl(found) == {("-k", "./k8s/overlays/prod")}


def test_base_of_a_base_is_left_out_and_a_component_too(tmp_path: Path) -> None:
    found = _found(
        tmp_path,
        {
            "a/kustomization.yaml": "resources: [../b]",
            "b/kustomization.yaml": "resources: [../c]",
            "c/kustomization.yaml": "",
            "d/kustomization.yaml": "kind: Component\nresources: [../e]",
            "e/kustomization.yaml": "",
        },
    )
    # Nothing builds the component, so nothing else covers e.
    assert found == {"a/kustomization.yaml", "e/kustomization.yaml"}


def test_base_behind_a_folder_link_is_left_out(tmp_path: Path) -> None:
    (tmp_path / "shared").symlink_to("bases", target_is_directory=True)
    found = _found(
        tmp_path,
        {
            "a/kustomization.yaml": "resources: [../shared/b]",
            "bases/b/kustomization.yaml": "",
        },
    )
    assert found == {"a/kustomization.yaml"}


def test_kustomizations_that_name_each_other_are_all_built(tmp_path: Path) -> None:
    found = _found(
        tmp_path,
        {
            "a/kustomization.yaml": "resources: [../b]",
            "b/kustomization.yaml": "resources: [../a]",
        },
    )
    assert _kubectl(found) == {("-k", "./a"), ("-k", "./b")}


@pytest.mark.parametrize(
    "text",
    [
        "resources: [",
        "- ../b",
        "resources: ../b",
        "\x00",
        "resources: [!!bool maybe]",  # KeyError in PyYAML
        "resources: [!!timestamp x]",  # AttributeError
        'resources: ["\\0"]',  # no path at all
    ],
)
def test_unreadable_kustomization_names_nothing(tmp_path: Path, text: str) -> None:
    files = {"a/kustomization.yaml": text, "b/kustomization.yaml": ""}
    assert _found(tmp_path, files) == set(files)


def test_kustomization_linked_out_of_the_checkout_is_not_read(tmp_path: Path) -> None:
    root = tmp_path / "checkout"
    (root / "a").mkdir(parents=True)
    (tmp_path / "outside.yaml").write_text("resources: [../b]")
    (root / "a/kustomization.yaml").symlink_to(tmp_path / "outside.yaml")
    assert "b/kustomization.yaml" in _found(root, {"b/kustomization.yaml": ""})


_CHART = {
    "Chart.yaml": "name: app",
    "values.yaml": "",
    "values-prod.yaml": "",
    "values.dev.yml": "",
    "templates/deploy.yaml": "{{ x }}",
    "templates/web.k8s.yaml": "{{ x }}",
    "templates/kustomization.yaml": "",
    "crds/crd.yml": "",
    "charts/sub/Chart.yaml": "name: sub",
    "charts/sub/values.yaml": "",
    "charts/sub/templates/svc.yaml": "{{ x }}",
    "ci/test-values.yaml": "",
}


@pytest.mark.parametrize("folder", ["", "k8s/", "k8s/app/"])
def test_chart_alone_has_no_kubectl_step(tmp_path: Path, folder: str) -> None:
    found = _found(tmp_path, {folder + name: text for name, text in _CHART.items()})
    assert found == {
        folder + name
        for name in _CHART
        if name.endswith(("Chart.yaml", "values.yaml")) and not name.startswith("ci/")
    }
    assert _kubectl(found) == set()


def test_manifests_beside_a_root_chart_keep_their_steps(tmp_path: Path) -> None:
    found = _found(
        tmp_path,
        {
            **_CHART,
            "k8s/deploy.yaml": "kind: Deployment",
            "deploy/web.k8s.yaml": "kind: Deployment",
            "overlay/kustomization.yaml": "",
        },
    )
    assert _kubectl(found) == {
        ("-f", "deploy/web.k8s.yaml", "-f", "k8s/deploy.yaml"),
        ("-k", "./overlay"),
    }


def test_chart_below_a_kustomization_keeps_the_helm_step(tmp_path: Path) -> None:
    found = _found(tmp_path, {"kustomization.yaml": "", "app/Chart.yaml": ""})
    assert found == {"kustomization.yaml", "app/Chart.yaml"}


# ── an evaluation uses only its own result (#2094) ───────────────────────


def _old_proof(tmp_path: Path, deployment: dict | None) -> tuple[Path, Path]:
    """A spec with a passing result of an earlier evaluation, and its project."""
    spec_dir, project_dir = tmp_path / "spec", tmp_path / "project"
    project_dir.mkdir()
    (project_dir / "main.tf").write_text('resource "null_resource" "x" {}')
    _write_contract(spec_dir, deployment)
    (spec_dir / "findings").mkdir()
    (spec_dir / _PROOF).write_text(
        json.dumps({"achieved_level": "VAL-2", "levels": [{"level": "VAL-2"}]})
    )
    return spec_dir, project_dir


def _gate(spec_dir: Path) -> dict:
    from agents.deploy_policy import deploy_gate_for_spec
    from agents.task_contract import read_task_contract

    return deploy_gate_for_spec(read_task_contract(spec_dir), spec_dir)


def test_a_failed_lane_does_not_use_the_old_result(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    spec_dir, project_dir = _old_proof(tmp_path, {"risk_class": "high"})

    def _broken(_argv: tuple[str, ...]) -> StepResult:
        raise RuntimeError("--token=s3cret")

    result = maybe_run_deploy_lane(
        spec_dir, project_dir, run_fn=_broken, tool_available=lambda _t: True
    )

    assert result is None
    gate = _gate(spec_dir)
    assert gate["blocks_merge"] is True
    assert gate["achieved_level"] == "VAL-0"
    assert "RuntimeError" in gate["reason"]
    assert "s3cret" not in (spec_dir / _PROOF).read_text()
    assert "deploy lane failed" in caplog.text


def test_a_result_that_cannot_be_written_leaves_no_old_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agents import nix_env
    from agents.deploy_lane import _persist_deploy_verification

    spec_dir, project_dir = _old_proof(tmp_path, {"risk_class": "high"})

    class _Result:
        verification = {"levels": [{"level": "VAL-2"}], "achieved_level": "VAL-2"}

    def _no_space(*_a: object, **_k: object) -> None:
        raise OSError("disk full")

    def _lane(*_a: object, **_k: object) -> _Result:
        monkeypatch.setattr(Path, "write_text", _no_space)
        return _Result()

    monkeypatch.setattr(nix_env, "run_deploy_lane_via_nix", _lane)
    maybe_run_deploy_lane(spec_dir, project_dir)
    monkeypatch.undo()

    assert _gate(spec_dir)["blocks_merge"] is True
    _persist_deploy_verification(spec_dir, _Result.verification)
    assert _gate(spec_dir)["blocks_merge"] is False


def test_a_lane_that_is_not_required_any_more_leaves_no_file(tmp_path: Path) -> None:
    spec_dir, project_dir = _old_proof(tmp_path, {"risk_class": "low"})
    assert maybe_run_deploy_lane(spec_dir, project_dir, run_fn=_ok) is None
    assert not (spec_dir / _PROOF).exists()


@pytest.mark.parametrize("stop", ["identity", "services"])
async def test_an_evaluator_that_stops_early_drops_the_old_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    """No deploy lane follows: an early stop, or the run without a Job."""
    from agents import services_gate, source_identity
    from agents.evaluator import run_evaluator

    spec_dir, project_dir = _old_proof(tmp_path, {"risk_class": "high"})
    monkeypatch.setattr(source_identity, "halt", lambda *_: stop == "identity")
    monkeypatch.setattr(services_gate, "halt_if_services_declared", lambda *_: True)

    assert await run_evaluator(spec_dir, project_dir) is (stop == "services")

    gate = _gate(spec_dir)
    assert gate["blocks_merge"] is True
    assert "no result from this evaluation" in gate["reason"]
    # A record, not a missing file: a Job's files are copied over the old ones.
    assert (spec_dir / _PROOF).is_file()
