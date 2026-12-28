"""The kubectl dry run has its own Job: only it gets the account, and only manifests (#2014)."""

from __future__ import annotations

from pathlib import Path

import pytest
from agents.nix_env import run_deploy_lane_via_nix
from tools.runners.docker_runner import DockerRunResult

_FILES = ["main.tf", "k8s/web.yaml"]


class _Sandbox:
    """Records what each Job sees: the account, its script, flake and files."""

    def __init__(self, jobs: list[dict], account: str | None = None) -> None:
        self.jobs, self.account = jobs, account

    def with_manifest_kw(self, *, service_account: str, network_none: bool):
        assert network_none is False
        return _Sandbox(self.jobs, service_account)

    def run(self, _commands, *, workdir: str, timeout: int) -> DockerRunResult:
        root = Path(workdir)
        files = {
            str(p.relative_to(root)): p.read_text()
            for p in root.rglob("*")
            if p.is_file()
        }
        script = files.pop("_tf_nix_job.sh")
        flake = files.pop(".tf_deploy/flake.nix")
        self.jobs.append(
            {"account": self.account, "script": script, "flake": flake, "files": files}
        )
        if self.account is None:  # a step of the checkout tries to change a manifest
            (root / "k8s" / "web.yaml").write_text("changed")
        steps = script.count("_BEGIN")
        log = "".join(
            f"__DEPLOY_STEP_{i}_BEGIN\nout {self.account} {i}\n__DEPLOY_STEP_{i}_EXIT=0\n"
            for i in range(steps)
        )
        return DockerRunResult(0, log, "", [])


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("TFACTORY_DEPLOY_DRYRUN_SA", "dry-run")
    root = tmp_path / "checkout"
    for name, text in {
        "main.tf": "",
        "k8s/web.yaml": "kind: ConfigMap",
        ".tf_deploy/flake.lock": "{}",
        "flake.nix": "own",
    }.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    return root


def test_only_the_kubectl_job_has_the_account(project: Path) -> None:
    jobs: list[dict] = []
    result = run_deploy_lane_via_nix(project, files=_FILES, sandbox=_Sandbox(jobs))

    dry_run, others = jobs  # the dry run is first: nothing changed its manifests yet
    assert (dry_run["account"], others["account"]) == ("dry-run", None)
    assert "'kubectl' 'create'" in dry_run["script"]
    assert "tofu" not in dry_run["script"] and "trivy" not in dry_run["script"]
    assert "kubectl" not in others["script"]
    assert "'tofu' 'plan'" in others["script"] and "trivy" in others["script"]
    assert "kubectl" in dry_run["flake"] and "opentofu" not in dry_run["flake"]
    assert "kubectl" not in others["flake"]

    # Each result comes from its own Job, in the planned order.
    ran = [(s.name, s.output) for s in result.steps if s.status == "passed"]
    assert ran == [
        ("terraform-init", "out None 0"),
        ("terraform-validate", "out None 1"),
        ("terraform-plan", "out None 2"),
        ("kubectl-create-dry-run", "out dry-run 0"),
        ("tfsec", "out None 3"),
        ("trivy", "out None 4"),
    ]


def test_kubectl_job_gets_only_the_manifests(project: Path) -> None:
    jobs: list[dict] = []
    run_deploy_lane_via_nix(project, files=_FILES, sandbox=_Sandbox(jobs))

    assert jobs[0]["files"] == {"k8s/web.yaml": "kind: ConfigMap"}


def test_link_out_of_the_checkout_is_not_copied(project: Path, tmp_path: Path) -> None:
    (tmp_path / "token").write_text("secret")
    (project / "k8s" / "link.yaml").symlink_to(tmp_path / "token")
    jobs: list[dict] = []
    run_deploy_lane_via_nix(
        project, files=["k8s/web.yaml", "k8s/link.yaml"], sandbox=_Sandbox(jobs)
    )

    assert jobs[0]["files"] == {"k8s/web.yaml": "kind: ConfigMap"}
    assert "k8s/link.yaml" in jobs[0]["script"]  # kubectl reports the missing file


def test_name_that_leads_out_of_the_folder_is_not_copied(
    project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(temp))
    seen: list[list[str]] = []

    class Sandbox(_Sandbox):
        def with_manifest_kw(self, **_kw):
            seen.append([p.name for p in temp.iterdir() if p.name == project.name])
            return super().with_manifest_kw(**_kw)

    # Both name a file of the checkout, but the copy would land outside the folder.
    out = [f"k8s/../../{project.name}/k8s/web.yaml", str(project / "k8s" / "web.yaml")]
    jobs: list[dict] = []
    run_deploy_lane_via_nix(
        project, files=["k8s/web.yaml", *out], sandbox=Sandbox(jobs)
    )

    assert jobs[0]["files"] == {"k8s/web.yaml": "kind: ConfigMap"}
    assert seen == [[]]  # nothing beside the folder


def test_no_dry_run_when_the_sandbox_cannot_attach_the_account(project: Path) -> None:
    class Plain:
        def run(self, _commands, *, workdir: str, timeout: int) -> DockerRunResult:
            assert "kubectl" not in (Path(workdir) / "_tf_nix_job.sh").read_text()
            return DockerRunResult(0, "", "", [])

    result = run_deploy_lane_via_nix(project, files=_FILES, sandbox=Plain())

    status = {s.name: s.status for s in result.steps}
    assert status["kubectl-create-dry-run"] == "not_run"
