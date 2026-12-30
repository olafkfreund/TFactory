"""The kubectl dry run has its own Job: only it gets the account, and only manifests (#2014)."""

from __future__ import annotations

import re
import tempfile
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
            for folder, out in re.findall(r"'kustomize' '(.+?)' '-o' '(.+?)'", script):
                (root / out).write_text(f"built {folder}")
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


_EXIT = "__DEPLOY_STEP_0_EXIT="


@pytest.mark.parametrize(
    ("exits", "returncode", "status"),
    [
        ([f"{_EXIT}1"], 1, "not_run"),
        ([], None, "failed"),  # a cut log
        ([_EXIT], None, "failed"),  # cut inside the marker
        ([f"{_EXIT}1", f"{_EXIT}1"], None, "failed"),  # one is forged
    ],
)
def test_answer_counts_only_with_one_exit_line(
    project: Path, exits: list[str], returncode: int | None, status: str
) -> None:
    answer = 'Error from server (AlreadyExists): configmaps "a" already exists'
    log = "\n".join(["__DEPLOY_STEP_0_BEGIN", answer, *exits])

    scripts: list[str] = []

    class Sandbox(_Sandbox):
        def with_manifest_kw(self, **_kw):
            return self

        def run(self, _commands, *, workdir: str, timeout: int) -> DockerRunResult:
            scripts.append((Path(workdir) / "_tf_nix_job.sh").read_text())
            return DockerRunResult(0, log, "", [])

    result = run_deploy_lane_via_nix(
        project, files=["k8s/web.yaml"], sandbox=Sandbox([])
    )

    step = next(s for s in result.steps if s.name == "kubectl-create-dry-run")
    assert (step.returncode, step.status) == (returncode, status)
    assert f" 2>&1; echo {_EXIT}$?" in scripts[0]  # the errors stay in the step


_KUSTOMIZED = ["k8s/web.yaml", "app/kustomization.yaml", "patch/Kustomization"]


@pytest.fixture
def kustomized(project: Path) -> Path:
    for name in ("app/kustomization.yaml", "app/secret.env", "patch/Kustomization"):
        (project / name).parent.mkdir(exist_ok=True)
        (project / name).write_text("")
    return project


def test_kustomize_folder_is_built_without_the_account(kustomized: Path) -> None:
    jobs: list[dict] = []
    result = run_deploy_lane_via_nix(
        kustomized, files=_KUSTOMIZED, sandbox=_Sandbox(jobs)
    )

    build, dry_run, _scans = jobs
    assert (build["account"], dry_run["account"]) == (None, "dry-run")
    builds = re.findall(r"'kubectl' 'kustomize' '(.+?)' '-o' '(.+?)'", build["script"])
    assert [folder for folder, _out in builds] == ["./app", "./patch"]
    app, patch = (out for _folder, out in builds)
    # Nix copies the flake folder into its store: a built Secret must not be in it.
    assert not {".tf_deploy"} & {*Path(app).parts, *Path(patch).parts}
    assert "create" not in build["script"] and "kubectl" in build["flake"]

    # The account sees the built files and the plain ones, as they were before any Job.
    assert dry_run["files"] == {
        "k8s/web.yaml": "kind: ConfigMap",
        app: "built ./app",
        patch: "built ./patch",
    }
    create = "'kubectl' 'create' '--dry-run=server' '-f'"
    for name in dry_run["files"]:
        assert f"{create} '{name}' 2>&1" in dry_run["script"]
    assert "'-k'" not in dry_run["script"] and "kustomize" not in dry_run["script"]

    ran = [s.output for s in result.steps if s.name == "kubectl-create-dry-run"]
    assert ran == ["out dry-run 0", "out dry-run 1", "out dry-run 2"]


def test_built_files_are_not_left_for_the_scan(kustomized: Path) -> None:
    own = kustomized / ".tf_deploy/built-0.yaml"  # a file of the project stays as it is
    own.write_text("own")
    jobs: list[dict] = []
    run_deploy_lane_via_nix(kustomized, files=_KUSTOMIZED, sandbox=_Sandbox(jobs))

    assert "trivy" in jobs[-1]["script"]
    built = [name for name in jobs[-1]["files"] if "built-" in name]
    assert built == [".tf_deploy/built-0.yaml"]
    assert own.read_text() == "own"
    assert not list(kustomized.glob(".tf_built-*"))


def test_build_runs_on_a_private_copy_of_the_checkout(kustomized: Path) -> None:
    (kustomized / ".git").mkdir()
    (kustomized / ".git/config").write_text("own")
    (kustomized / "app/secret.env").chmod(0o444)
    kustomized.chmod(0o755)
    before = {p: p.lstat().st_mtime_ns for p in kustomized.rglob("*")}
    built: list[Path] = []

    class Sandbox(_Sandbox):
        def with_manifest_kw(self, **_kw):
            return _Sandbox(self.jobs, "dry-run")

        def run(self, commands, *, workdir: str, timeout: int) -> DockerRunResult:
            root = Path(workdir)
            if "kustomize" in (root / "_tf_nix_job.sh").read_text():
                built.append(root)
                assert {p: p.lstat().st_mtime_ns for p in kustomized.rglob("*")} == (
                    before
                )
                assert root.parent.stat().st_mode & 0o777 == 0o700
                # The Job's files are unpacked over the folder, read-only ones too.
                (root / "app/secret.env").write_text("collected")
            return super().run(commands, workdir=workdir, timeout=timeout)

    jobs: list[dict] = []
    run_deploy_lane_via_nix(kustomized, files=_KUSTOMIZED, sandbox=Sandbox(jobs))

    assert "app/secret.env" in jobs[0]["files"]
    assert ".git/config" not in jobs[0]["files"]
    assert (kustomized / "app/secret.env").read_text() == ""
    assert built[0].is_relative_to(tempfile.gettempdir())
    assert not built[0].parent.exists()


@pytest.mark.parametrize(
    ("log", "status", "reason"),
    [
        (
            "__DEPLOY_STEP_0_BEGIN\nUnable to connect to the server: x\n"
            "__DEPLOY_STEP_0_EXIT=1\n__DEPLOY_STEP_1_BEGIN\n__DEPLOY_STEP_1_EXIT=0\n",
            "failed",
            "kustomize build: exit 1",
        ),
        ("__TF_LANE_NOT_COLLECTED__", "not_run", "lane not collected"),
    ],
)
def test_folder_without_a_build_gets_no_dry_run(
    kustomized: Path, log: str, status: str, reason: str
) -> None:
    class Sandbox(_Sandbox):
        def with_manifest_kw(self, **_kw):
            return _Sandbox(self.jobs, "dry-run")

        def run(self, commands, *, workdir: str, timeout: int) -> DockerRunResult:
            super().run(commands, workdir=workdir, timeout=timeout)
            is_build = "kustomize" in self.jobs[-1]["script"]
            return DockerRunResult(0, log if is_build else "", "", [])

    jobs: list[dict] = []
    result = run_deploy_lane_via_nix(
        kustomized, files=_KUSTOMIZED, sandbox=Sandbox(jobs)
    )

    kubectl = [s for s in result.steps if s.name == "kubectl-create-dry-run"]
    _plain, app, _patch = kubectl
    assert (app.status, app.reason, app.returncode) == (status, reason, None)
    assert "'k8s/web.yaml'" in jobs[1]["script"]
    assert "/built-0.yaml" not in jobs[1]["script"]
    assert not [name for name in jobs[1]["files"] if name.endswith("built-0.yaml")]


def test_no_dry_run_job_when_no_build_passed(kustomized: Path) -> None:
    class Sandbox(_Sandbox):
        def run(self, commands, *, workdir: str, timeout: int) -> DockerRunResult:
            super().run(commands, workdir=workdir, timeout=timeout)
            return DockerRunResult(0, "", "", [])

    jobs: list[dict] = []
    result = run_deploy_lane_via_nix(
        kustomized, files=["app/kustomization.yaml"], sandbox=Sandbox(jobs)
    )

    assert {job["account"] for job in jobs} == {None}
    step = next(s for s in result.steps if s.name == "kubectl-create-dry-run")
    assert step.status == "failed"
