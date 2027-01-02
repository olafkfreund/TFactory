"""RFC-0005 Tier A: materialize a per-task flake from the contract environment."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from agents.nix_env import (
    _NIX_JOB_LOCK,
    _nix_dispatch_gate,
    _parse_pytest_exit,
    build_browser_job_command,
    collect_screenshots,
    detect_serve_command,
    environment_from_contract,
    has_nix_env,
    is_nix_environment,
    materialize_flake,
    parse_pytest_exits,
    run_browser_evidence,
    run_pytest_lane_via_nix,
)
from tools.runners.kube_sandbox import JobRunResult
from tools.runners.nix_provisioner import generate_flake

_UNIT_ENV = {
    "language": "python",
    "system_packages": [],
    "verify_commands": ["pytest -q"],
    "provisioning": {"method": "nix", "ref": "flake.nix", "generated": True},
    "network": "none",
}

_BROWSER_ENV = {
    "language": "python",
    "system_packages": ["chromium"],
    "verify_commands": ["pytest -q", "playwright test"],
    "proof": {"verify": ["python --version", "playwright --version"]},
    "provisioning": {"method": "nix", "ref": "flake.nix", "generated": True},
    "network": "restricted",
}


def _commit_flake(project: Path, text: str) -> None:
    """Write ``flake.nix`` and COMMIT it: only a tracked flake is repo-owned (#1400)."""
    (project / "flake.nix").write_text(text, encoding="utf-8")
    git = [
        "git",
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "-c",
        "commit.gpgsign=false",
    ]
    subprocess.run([*git, "init", "-q", str(project)], check=True)
    subprocess.run([*git, "-C", str(project), "add", "flake.nix"], check=True)
    subprocess.run([*git, "-C", str(project), "commit", "-qm", "flake"], check=True)


def _write_contract(spec_dir: Path, env: dict | None) -> None:
    ctx = spec_dir / "context"
    ctx.mkdir(parents=True, exist_ok=True)
    contract = {"contract_version": "2", "tfactory": {"lanes": ["unit"]}}
    if env is not None:
        contract["environment"] = env
    (ctx / "task_contract.json").write_text(json.dumps(contract))


def test_is_nix_environment():
    assert is_nix_environment(_BROWSER_ENV)
    assert not is_nix_environment(None)
    assert not is_nix_environment({"provisioning": {"method": "image"}})


def test_environment_from_contract(tmp_path):
    spec = tmp_path / "specs" / "027"
    spec.mkdir(parents=True)
    _write_contract(spec, _BROWSER_ENV)
    env = environment_from_contract(spec)
    assert env is not None and env["network"] == "restricted"


def test_materialize_writes_generated_flake(tmp_path):
    spec = tmp_path / "specs" / "027"
    spec.mkdir(parents=True)
    _write_contract(spec, _BROWSER_ENV)
    project = tmp_path / "proj"
    project.mkdir()

    plan = materialize_flake(spec, project, env=_BROWSER_ENV)
    assert plan is not None
    flake = (project / "flake.nix").read_text()
    assert "playwright-test" in flake and "FONTCONFIG_FILE" in flake, flake
    assert plan.verify_commands == ["pytest -q", "playwright test"]
    assert plan.network == "restricted"
    argv = plan.develop_argv()
    assert argv[:3] == ["nix", "develop", f"path:{project}#default"], argv
    assert "pytest -q && playwright test" == argv[-1], argv


def test_build_browser_job_command_with_serve():
    cmds = build_browser_job_command(
        ["playwright test"], serve_command="python -m uvicorn app:app --port 8099"
    )
    assert cmds[0] == "mkdir -p shots"
    assert "uvicorn app:app" in cmds[1] and cmds[1].endswith("&")
    assert any("curl" in c and "8099" in c for c in cmds)
    assert cmds[-1] == "playwright test"


def test_build_browser_job_command_no_serve():
    cmds = build_browser_job_command(["playwright test"])
    assert cmds == ["mkdir -p shots", "playwright test"]  # no app-start steps


def test_collect_screenshots(tmp_path):
    proj = tmp_path / "proj"
    (proj / "shots").mkdir(parents=True)
    (proj / "shots" / "01.png").write_bytes(b"\x89PNG\r\n")
    (proj / "shots" / "junit.xml").write_text("<testsuites/>")
    (proj / "shots" / "ignore.txt").write_text("x")
    findings = tmp_path / "findings"
    out = collect_screenshots(proj, findings)
    names = sorted(p.name for p in out)
    assert names == ["01.png", "junit.xml"]  # .txt skipped
    assert (findings / "screenshots" / "01.png").exists()


def test_collect_screenshots_noop_when_absent(tmp_path):
    assert collect_screenshots(tmp_path / "proj", tmp_path / "findings") == []


def test_detect_serve_command_env_override(tmp_path):
    assert (
        detect_serve_command(tmp_path, {"serve_command": "custom serve"})
        == "custom serve"
    )


def test_detect_serve_command_root_app(tmp_path):
    (tmp_path / "app.py").write_text("from fastapi import FastAPI\napp = FastAPI()\n")
    cmd = detect_serve_command(tmp_path, None, port=8099)
    assert cmd == "python -m uvicorn app:app --host 127.0.0.1 --port 8099"


def test_detect_serve_command_src_layout(tmp_path):
    (tmp_path / "src" / "app").mkdir(parents=True)
    (tmp_path / "src" / "app" / "main.py").write_text("app = 1\n")
    assert detect_serve_command(tmp_path, None) == (
        "python -m uvicorn app.main:app --host 127.0.0.1 --port 8099"
    )


def test_detect_serve_command_node(tmp_path):
    (tmp_path / "package.json").write_text('{"scripts": {"start": "node server.js"}}')
    assert detect_serve_command(tmp_path, None) == "npm start"


def test_detect_serve_command_none(tmp_path):
    assert detect_serve_command(tmp_path, None) is None


def test_run_browser_evidence_noop_without_nix_env(tmp_path, monkeypatch):
    spec = tmp_path / "specs" / "027"
    spec.mkdir(parents=True)
    _write_contract(spec, {"provisioning": {"method": "image"}})  # not nix
    assert run_browser_evidence(spec, tmp_path) is None


def test_run_browser_evidence_noop_when_sandbox_unconfigured(tmp_path, monkeypatch):
    spec = tmp_path / "specs" / "027"
    spec.mkdir(parents=True)
    _write_contract(spec, _BROWSER_ENV)
    project = tmp_path / "proj"
    project.mkdir()
    monkeypatch.delenv("TFACTORY_NIX_RUNNER_IMAGE", raising=False)
    # nix env present but no runner image configured -> graceful skip (None)
    assert run_browser_evidence(spec, project) is None


# ── run_pytest_lane_via_nix (RFC-0016 #469) ──────────────────────────────


def test_run_pytest_lane_via_nix_noop_without_nix_env(tmp_path):
    spec = tmp_path / "specs" / "027"
    spec.mkdir(parents=True)
    _write_contract(spec, {"provisioning": {"method": "image"}})  # not nix
    project = tmp_path / "proj"
    project.mkdir()
    test_file = project / "tests" / "test_x.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_x(): assert True\n")
    assert run_pytest_lane_via_nix(spec, project, test_file) is None


def test_run_pytest_lane_via_nix_uses_repo_flake_without_contract_env(
    tmp_path, monkeypatch
):
    spec = tmp_path / "specs" / "027"
    spec.mkdir(parents=True)
    project = tmp_path / "proj"
    project.mkdir()
    _commit_flake(project, "{ outputs = _: {}; }\n")
    test_file = project / "test_x.py"
    test_file.write_text("def test_x(): assert True\n")
    commands_seen = []

    class _FakeSandbox:
        def run(self, commands, *, workdir=None, timeout=300):
            commands_seen.extend(commands)
            return JobRunResult(ok=True, exit_code=0, output="__PYTEST_EXIT=0\n")

    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", lambda: _FakeSandbox())
    assert has_nix_env(spec, project) is True
    assert run_pytest_lane_via_nix(spec, project, test_file) is not None
    assert commands_seen[0].startswith("nix develop path:/work#default")


def test_run_pytest_lane_via_nix_skips_untracked_flake_without_contract_env(
    tmp_path, monkeypatch
):
    spec = tmp_path / "specs" / "027"
    spec.mkdir(parents=True)
    project = tmp_path / "proj"
    project.mkdir()
    subprocess.run(["git", "init", "-q", str(project)], check=True)
    (project / "flake.nix").write_text("{ outputs = _: {}; }\n")
    test_file = project / "test_x.py"
    test_file.write_text("def test_x(): assert True\n")

    def _unexpected_sandbox():
        raise AssertionError("sandbox must not be called")

    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", _unexpected_sandbox)
    assert has_nix_env(spec, project) is False
    assert run_pytest_lane_via_nix(spec, project, test_file) is None


def test_run_pytest_lane_via_nix_noop_when_sandbox_unconfigured(tmp_path, monkeypatch):
    spec = tmp_path / "specs" / "027"
    spec.mkdir(parents=True)
    _write_contract(spec, _UNIT_ENV)
    project = tmp_path / "proj"
    project.mkdir()
    test_file = project / "test_x.py"
    test_file.write_text("def test_x(): assert True\n")
    monkeypatch.delenv("TFACTORY_NIX_RUNNER_IMAGE", raising=False)
    # nix env present but no runner image -> graceful skip (caller falls back)
    assert run_pytest_lane_via_nix(spec, project, test_file) is None


def test_run_pytest_lane_via_nix_result_shape(tmp_path, monkeypatch):
    """With a fake sandbox + junit, returns a DockerRunResult-shaped green result."""
    spec = tmp_path / "specs" / "027"
    spec.mkdir(parents=True)
    _write_contract(spec, _UNIT_ENV)
    project = tmp_path / "proj"
    project.mkdir()
    test_file = project / "src_test.py"
    test_file.write_text("def test_ok(): assert True\n")

    captured = {}

    class _FakeSandbox:
        def run(self, commands, *, workdir=None, timeout=300):
            captured["commands"] = commands
            captured["workdir"] = workdir
            # Simulate the Job writing junit + coverage into the staging dir.
            stage = Path(workdir) / ".tf_pytest"
            stage.mkdir(parents=True, exist_ok=True)
            (stage / "junit.xml").write_text("<testsuites/>")
            (stage / "coverage.xml").write_text("<coverage/>")
            # Return the real seam-conforming result the Nix engine produces.
            return JobRunResult(
                ok=True, exit_code=0, output="1 passed\n__PYTEST_EXIT=0\n"
            )

    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", lambda: _FakeSandbox())
    res = run_pytest_lane_via_nix(
        spec, project, test_file, extra_env={"PYTHONHASHSEED": "7"}
    )
    assert res is not None
    assert res.returncode == 0 and res.ok is True
    assert res.junit_xml_path is not None and res.junit_xml_path.is_file()
    assert res.coverage_xml_path is not None and res.coverage_xml_path.is_file()
    # The Job ran the proven `nix develop path:/work#default` recipe.
    assert captured["commands"][0].startswith("nix develop path:/work#default")
    # The seed env was exported into the in-shell job script.
    script = project / "_tf_nix_job.sh"
    assert not script.exists()  # cleaned up after the run


def test_run_pytest_lane_via_nix_exports_src_pythonpath(tmp_path, monkeypatch):
    """The Job script puts <work>/src on PYTHONPATH so a src-layout package
    imports inside the hermetic Nix Job (#615)."""
    spec = tmp_path / "specs" / "027"
    spec.mkdir(parents=True)
    _write_contract(spec, _UNIT_ENV)
    project = tmp_path / "proj"
    project.mkdir()
    test_file = project / "src_test.py"
    test_file.write_text("def test_ok(): assert True\n")

    captured = {}

    class _FakeSandbox:
        def run(self, commands, *, workdir=None, timeout=300):
            # The job script still exists during run (cleaned up afterwards).
            captured["script"] = (Path(workdir) / "_tf_nix_job.sh").read_text()
            stage = Path(workdir) / ".tf_pytest"
            stage.mkdir(parents=True, exist_ok=True)
            (stage / "junit.xml").write_text("<testsuites/>")
            return JobRunResult(ok=True, exit_code=0, output="__PYTEST_EXIT=0\n")

    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", lambda: _FakeSandbox())
    run_pytest_lane_via_nix(spec, project, test_file)
    assert 'export PYTHONPATH="/work/src:/work' in captured["script"]
    # exported before the pytest invocation so the test process inherits it
    assert captured["script"].index("PYTHONPATH") < captured["script"].index("pytest")


def test_run_pytest_lane_via_nix_retries_on_missing_marker(tmp_path, monkeypatch):
    """A Nix build that produces no __PYTEST_EXIT marker (transient build failure)
    is retried once; the recovered result is used (#623)."""
    spec = tmp_path / "specs" / "027"
    spec.mkdir(parents=True)
    _write_contract(spec, _UNIT_ENV)
    project = tmp_path / "proj"
    project.mkdir()
    test_file = project / "src_test.py"
    test_file.write_text("def test_ok(): assert True\n")

    calls = {"n": 0}

    class _FlakySandbox:
        def run(self, commands, *, workdir=None, timeout=300):
            calls["n"] += 1
            stage = Path(workdir) / ".tf_pytest"
            stage.mkdir(parents=True, exist_ok=True)
            if calls["n"] == 1:  # transient build failure — no marker
                return JobRunResult(
                    ok=False, exit_code=1, output="[kube-sandbox] empty lane log"
                )
            (stage / "junit.xml").write_text("<testsuites/>")
            return JobRunResult(
                ok=True, exit_code=0, output="1 passed\n__PYTEST_EXIT=0\n"
            )

    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", lambda: _FlakySandbox())
    res = run_pytest_lane_via_nix(spec, project, test_file)
    assert calls["n"] == 2  # retried once
    assert res is not None and res.returncode == 0


def test_run_pytest_lane_via_nix_no_retry_on_real_result(tmp_path, monkeypatch):
    """A real pytest result (marker present) is NOT retried, even on failure —
    a caught bug (e.g. the hardcode) must never be masked by a retry (#623)."""
    spec = tmp_path / "specs" / "027"
    spec.mkdir(parents=True)
    _write_contract(spec, _UNIT_ENV)
    project = tmp_path / "proj"
    project.mkdir()
    test_file = project / "src_test.py"
    test_file.write_text("def test_ok(): assert True\n")

    calls = {"n": 0}

    class _FailSandbox:
        def run(self, commands, *, workdir=None, timeout=300):
            calls["n"] += 1
            stage = Path(workdir) / ".tf_pytest"
            stage.mkdir(parents=True, exist_ok=True)
            return JobRunResult(
                ok=False, exit_code=1, output="1 failed\n__PYTEST_EXIT=1\n"
            )

    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", lambda: _FailSandbox())
    res = run_pytest_lane_via_nix(spec, project, test_file)
    assert calls["n"] == 1  # real failure -> no retry
    assert res is not None and res.returncode == 1


def test_run_pytest_lane_via_nix_missing_marker_is_failure(tmp_path, monkeypatch):
    spec = tmp_path / "specs" / "027"
    spec.mkdir(parents=True)
    _write_contract(spec, _UNIT_ENV)
    project = tmp_path / "proj"
    project.mkdir()
    test_file = project / "src_test.py"
    test_file.write_text("def test_ok(): assert True\n")

    class _FakeSandbox:
        def run(self, commands, *, workdir=None, timeout=300):
            return JobRunResult(ok=False, exit_code=1, output="boom (no marker line)\n")

    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", lambda: _FakeSandbox())
    res = run_pytest_lane_via_nix(spec, project, test_file)
    # No __PYTEST_EXIT marker -> treated as failure (never a false pass).
    assert res is not None and res.returncode == 1 and res.ok is False


def test_run_pytest_lane_via_nix_api_lane_boots_sut_and_sets_target_url(
    tmp_path, monkeypatch
):
    """api lane (#612): a serve_command makes the Job boot the SUT in-pod at
    127.0.0.1:port and export TFACTORY_TARGET_URL BEFORE pytest, so the endpoint
    test reaches the running app instead of KeyError-ing on an unset URL."""
    spec = tmp_path / "specs" / "041"
    spec.mkdir(parents=True)
    _write_contract(spec, _UNIT_ENV)
    project = tmp_path / "proj"
    project.mkdir()
    test_file = project / "api_test.py"
    test_file.write_text("def test_ok(): assert True\n")

    captured = {}

    class _FakeSandbox:
        def run(self, commands, *, workdir=None, timeout=300):
            captured["script"] = (Path(workdir) / "_tf_nix_job.sh").read_text()
            stage = Path(workdir) / ".tf_pytest"
            stage.mkdir(parents=True, exist_ok=True)
            (stage / "junit.xml").write_text("<testsuites/>")
            return JobRunResult(ok=True, exit_code=0, output="__PYTEST_EXIT=0\n")

    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", lambda: _FakeSandbox())
    run_pytest_lane_via_nix(
        spec,
        project,
        test_file,
        serve_command="python -m uvicorn app.main:app --host 127.0.0.1 --port 8200",
        serve_port=8200,
    )
    script = captured["script"]
    assert "export TFACTORY_TARGET_URL=http://127.0.0.1:8200" in script
    assert "export APP_URL=http://127.0.0.1:8200" in script
    # app booted (backgrounded) + a readiness poll, both BEFORE pytest runs.
    assert "uvicorn app.main:app" in script and "&" in script
    assert script.index("TFACTORY_TARGET_URL") < script.index("pytest")
    assert script.index("uvicorn") < script.index("pytest")


def test_run_pytest_lane_via_nix_unit_lane_never_boots_an_app(tmp_path, monkeypatch):
    """No serve_command (unit lane) -> hermetic: no app boot, no target URL."""
    spec = tmp_path / "specs" / "027"
    spec.mkdir(parents=True)
    _write_contract(spec, _UNIT_ENV)
    project = tmp_path / "proj"
    project.mkdir()
    test_file = project / "src_test.py"
    test_file.write_text("def test_ok(): assert True\n")

    captured = {}

    class _FakeSandbox:
        def run(self, commands, *, workdir=None, timeout=300):
            captured["script"] = (Path(workdir) / "_tf_nix_job.sh").read_text()
            stage = Path(workdir) / ".tf_pytest"
            stage.mkdir(parents=True, exist_ok=True)
            (stage / "junit.xml").write_text("<testsuites/>")
            return JobRunResult(ok=True, exit_code=0, output="__PYTEST_EXIT=0\n")

    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", lambda: _FakeSandbox())
    run_pytest_lane_via_nix(spec, project, test_file)
    assert "TFACTORY_TARGET_URL" not in captured["script"]
    assert "uvicorn" not in captured["script"]


# ── run_gotest_lane_via_nix (Go test-execution lane, TFactory#443) ──────────

_GO_CONTRACT_ENV = {
    "language": "go",
    "toolchain": {"go": "1.22"},
    "system_packages": ["gotestsum", "gocover-cobertura"],
    "verify_commands": ["go test ./..."],
    "provisioning": {"method": "nix", "ref": "flake.nix", "generated": True},
    "network": "none",
}


def test_go_environment_prefers_contract_then_synthesizes(tmp_path):
    from agents.nix_env import go_environment

    spec = tmp_path / "specs" / "g1"
    spec.mkdir(parents=True)
    # No contract -> synthesized bare-go env carrying the JUnit/coverage tools.
    syn = go_environment(spec)
    assert syn["language"] == "go" and syn["toolchain"] == {}
    assert "gotestsum" in syn["system_packages"]
    assert syn["provisioning"]["method"] == "nix"
    # A contract declaring a go nix env wins (authoritative toolchain).
    _write_contract(spec, _GO_CONTRACT_ENV)
    assert go_environment(spec)["toolchain"] == {"go": "1.22"}
    # A non-go contract env is ignored for the go lane -> synthesize instead.
    _write_contract(spec, _UNIT_ENV)  # python
    assert go_environment(spec)["toolchain"] == {}


def test_go_module_dir_walks_up_to_go_mod(tmp_path):
    from agents.nix_env import _go_module_dir

    proj = tmp_path / "proj"
    mod = proj / "scenarios" / "go-hello"
    pkg = mod / "greeting"
    pkg.mkdir(parents=True)
    (mod / "go.mod").write_text("module example.com/hello\n")
    test_file = pkg / "greet_test.go"
    test_file.write_text("package greeting\n")
    # hint inside a nested package -> walk up to the enclosing module root.
    assert _go_module_dir(proj, test_file) == mod.resolve()
    # no hint -> shallowest go.mod under the project.
    assert _go_module_dir(proj, None) == mod.resolve()
    # no go.mod anywhere -> project root.
    bare = tmp_path / "bare"
    bare.mkdir()
    assert _go_module_dir(bare, None) == bare.resolve()


def test_run_gotest_lane_via_nix_noop_when_sandbox_unconfigured(tmp_path, monkeypatch):
    from agents.nix_env import run_gotest_lane_via_nix

    spec = tmp_path / "specs" / "g1"
    spec.mkdir(parents=True)
    project = tmp_path / "proj"
    mod = project / "scenarios" / "go-hello"
    mod.mkdir(parents=True)
    (mod / "go.mod").write_text("module x\n")
    monkeypatch.delenv("TFACTORY_NIX_RUNNER_IMAGE", raising=False)
    # synthesized nix env present but no runner image -> graceful skip (None).
    assert run_gotest_lane_via_nix(spec, project) is None


def test_run_gotest_lane_via_nix_result_shape(tmp_path, monkeypatch):
    """With a fake sandbox + reports, returns a DockerRunResult-shaped green result."""
    from agents.nix_env import run_gotest_lane_via_nix

    spec = tmp_path / "specs" / "g1"
    spec.mkdir(parents=True)  # no contract -> synthesized go env
    project = tmp_path / "proj"
    mod = project / "scenarios" / "go-hello"
    mod.mkdir(parents=True)
    (mod / "go.mod").write_text("module example.com/hello\n")
    (mod / "greet_test.go").write_text("package main\n")

    captured = {}

    class _FakeSandbox:
        def run(self, commands, *, workdir=None, timeout=600):
            captured["commands"] = commands
            captured["timeout"] = timeout
            captured["script"] = (Path(workdir) / "_tf_nix_job.sh").read_text()
            captured["flake"] = (Path(workdir) / "flake.nix").read_text()
            # Simulate the Job writing JUnit + Cobertura into the staging dir.
            stage = Path(workdir) / ".tf_gotest"
            stage.mkdir(parents=True, exist_ok=True)
            (stage / "junit.xml").write_text("<testsuites/>")
            (stage / "coverage.xml").write_text("<coverage/>")
            return JobRunResult(ok=True, exit_code=0, output="ok\n__GOTEST_EXIT=0\n")

    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", lambda: _FakeSandbox())
    res = run_gotest_lane_via_nix(
        spec, project, hint=mod / "greet_test.go", extra_env={"CGO_ENABLED": "0"}
    )
    assert res is not None
    assert res.returncode == 0 and res.ok is True
    assert res.junit_xml_path is not None and res.junit_xml_path.is_file()
    assert res.coverage_xml_path is not None and res.coverage_xml_path.is_file()
    # The Job ran the proven `nix develop path:/work#default` recipe.
    assert captured["commands"][0].startswith("nix develop path:/work#default")
    # The synthesized flake carries the go toolchain + tools (PR-A).
    flake = captured["flake"]
    assert "pkgs.go" in flake and "gotestsum" in flake, flake
    # The job cd'd into the module subdir and ran gotestsum over ./... + cobertura.
    script = captured["script"]
    assert "cd /work/scenarios/go-hello" in script, script
    assert "gotestsum --junitfile=/work/.tf_gotest/junit.xml" in script, script
    assert "./..." in script and "gocover-cobertura" in script, script
    assert "export CGO_ENABLED='0'" in script, script
    assert not (project / "_tf_nix_job.sh").exists()  # cleaned up after the run


def test_run_gotest_lane_via_nix_missing_marker_is_failure(tmp_path, monkeypatch):
    from agents.nix_env import run_gotest_lane_via_nix

    spec = tmp_path / "specs" / "g1"
    spec.mkdir(parents=True)
    project = tmp_path / "proj"
    mod = project / "m"
    mod.mkdir(parents=True)
    (mod / "go.mod").write_text("module x\n")

    class _FakeSandbox:
        def run(self, commands, *, workdir=None, timeout=600):
            return JobRunResult(ok=False, exit_code=1, output="boom (no marker)\n")

    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", lambda: _FakeSandbox())
    res = run_gotest_lane_via_nix(spec, project)
    # No __GOTEST_EXIT marker -> treated as failure (never a false pass).
    assert res is not None and res.returncode == 1 and res.ok is False


def test_non_nix_env_returns_none(tmp_path):
    spec = tmp_path / "specs" / "027"
    spec.mkdir(parents=True)
    _write_contract(spec, {"provisioning": {"method": "image"}})
    assert materialize_flake(spec, tmp_path) is None


def test_repo_owned_flake_respected_when_not_generated(tmp_path):
    spec = tmp_path / "specs" / "027"
    spec.mkdir(parents=True)
    env = dict(_BROWSER_ENV, provisioning={"method": "nix", "generated": False})
    _write_contract(spec, env)
    project = tmp_path / "proj"
    project.mkdir()
    _commit_flake(project, "# repo-owned, hand-written\n")

    plan = materialize_flake(spec, project, env=env)
    assert plan is not None and plan.generated is False
    # not overwritten
    assert (project / "flake.nix").read_text() == "# repo-owned, hand-written\n"


def test_run_pytest_lane_via_nix_holds_nix_lock_during_dispatch(tmp_path, monkeypatch):
    """The Nix Job dispatch runs under the process-wide _NIX_JOB_LOCK so
    concurrent lane Jobs don't contend on the RWO /nix-store (#623)."""
    from agents.nix_env import _NIX_JOB_LOCK

    spec = tmp_path / "specs" / "027"
    spec.mkdir(parents=True)
    _write_contract(spec, _UNIT_ENV)
    project = tmp_path / "proj"
    project.mkdir()
    test_file = project / "src_test.py"
    test_file.write_text("def test_ok(): assert True\n")

    seen = {}

    class _LockSensingSandbox:
        def run(self, commands, *, workdir=None, timeout=300):
            # The lock must be held while a dispatch is in flight.
            seen["locked"] = _NIX_JOB_LOCK.locked()
            stage = Path(workdir) / ".tf_pytest"
            stage.mkdir(parents=True, exist_ok=True)
            (stage / "junit.xml").write_text("<testsuites/>")
            return JobRunResult(ok=True, exit_code=0, output="__PYTEST_EXIT=0\n")

    monkeypatch.setattr(
        "agents.nix_env.nix_runner_from_env", lambda: _LockSensingSandbox()
    )
    run_pytest_lane_via_nix(spec, project, test_file)
    assert seen.get("locked") is True  # dispatch happened under the lock
    assert not _NIX_JOB_LOCK.locked()  # and released afterwards


def test_run_pytest_lane_via_nix_isolates_shared_checkout(tmp_path, monkeypatch):
    """The lane runs against a per-run scratch COPY, never mutating the shared
    project checkout, and cleans the scratch up afterwards (#623)."""
    spec = tmp_path / "specs" / "027"
    spec.mkdir(parents=True)
    _write_contract(spec, _UNIT_ENV)
    project = tmp_path / "proj"
    (project / "src").mkdir(parents=True)
    (project / "src" / "pkg.py").write_text("x = 1\n")
    test_file = project / "src_test.py"
    test_file.write_text("def test_ok(): assert True\n")

    captured = {}

    class _FakeSandbox:
        def run(self, commands, *, workdir=None, timeout=300):
            captured["is_scratch"] = Path(workdir).resolve() != project.resolve()
            stage = Path(workdir) / ".tf_pytest"
            stage.mkdir(parents=True, exist_ok=True)
            (stage / "junit.xml").write_text("<testsuites/>")
            return JobRunResult(ok=True, exit_code=0, output="__PYTEST_EXIT=0\n")

    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", lambda: _FakeSandbox())
    res = run_pytest_lane_via_nix(spec, project, test_file)
    assert res is not None and res.returncode == 0
    assert captured["is_scratch"] is True  # ran against a scratch, not the checkout
    # the shared checkout is never written to
    assert not (project / "flake.nix").exists()
    assert not (project / "_tf_nix_job.sh").exists()
    assert not (project / "tests").exists()
    # no scratch sibling is left behind
    assert not list(project.parent.glob("_nixrun-*"))
    # junit survives the scratch cleanup (copied off it)
    assert res.junit_xml_path is not None and res.junit_xml_path.is_file()


def test_nix_runner_from_env_honors_data_root(monkeypatch):
    """nix_runner_from_env preserves the root for relative workspace paths."""
    from agents.nix_env import nix_runner_from_env

    monkeypatch.setenv("TFACTORY_NIX_RUNNER_IMAGE", "img:latest")
    monkeypatch.setenv("TFACTORY_DATA_ROOT", "/work")
    sb = nix_runner_from_env()
    assert sb is not None and sb.data_root == "/work"


def test_nested_lane_ignores_stale_workspace_pvc(monkeypatch):
    from agents.nix_env import nix_runner_from_env
    from tools.runners.kube_sandbox import build_job_manifest

    monkeypatch.setenv("TFACTORY_NIX_RUNNER_IMAGE", "img:latest")
    monkeypatch.setenv("TFACTORY_WORKSPACES_PVC", "tfactory-data")
    monkeypatch.setenv("TFACTORY_NIX_STORE_PVC", "tfactory-nix-store")
    monkeypatch.delenv("TFACTORY_NIX_IN_IMAGE", raising=False)
    sb = nix_runner_from_env()
    assert sb is not None
    manifest = build_job_manifest(
        "nested",
        sb.image,
        ["true"],
        workspace_uri="s3://bucket/lane.tar.gz",
        **sb.manifest_kw,
    )
    pod = manifest["spec"]["template"]["spec"]
    claims = {
        v["persistentVolumeClaim"]["claimName"]
        for v in pod["volumes"]
        if "persistentVolumeClaim" in v
    }
    assert claims == {"tfactory-nix-store"}
    assert {"name": "repo", "emptyDir": {}} in pod["volumes"]


def test_nix_runner_from_env_default_data_root(monkeypatch):
    """Absent TFACTORY_DATA_ROOT, the sandbox keeps its control-plane default."""
    from agents.nix_env import nix_runner_from_env

    monkeypatch.setenv("TFACTORY_NIX_RUNNER_IMAGE", "img:latest")
    monkeypatch.delenv("TFACTORY_DATA_ROOT", raising=False)
    sb = nix_runner_from_env()
    assert sb is not None and sb.data_root == "/home/nonroot/.tfactory"


def _mounted_pvcs(monkeypatch) -> set[str]:
    """The PVCs the nix Job manifest would actually mount, via nix_runner_from_env."""
    from agents.nix_env import nix_runner_from_env
    from tools.runners.kube_sandbox import build_job_manifest

    sb = nix_runner_from_env()
    assert sb is not None
    m = build_job_manifest("t", sb.image, ["true"], **sb.manifest_kw)
    vols = m["spec"]["template"]["spec"].get("volumes", [])
    return {
        v["persistentVolumeClaim"]["claimName"]
        for v in vols
        if "persistentVolumeClaim" in v
    }


def test_nix_in_image_drops_the_rwo_warm_store(monkeypatch):
    """#623: the warm PVC is RWO, so it is the mutex concurrent nix Jobs
    serialise on. With nix in the image the Job must not mount it at all."""
    monkeypatch.setenv("TFACTORY_NIX_RUNNER_IMAGE", "img:latest")
    monkeypatch.setenv("TFACTORY_NIX_STORE_PVC", "tfactory-nix-store")
    monkeypatch.setenv("TFACTORY_NIX_IN_IMAGE", "true")
    assert "tfactory-nix-store" not in _mounted_pvcs(monkeypatch)


def test_warm_store_kept_when_flag_off(monkeypatch):
    """Default OFF stays warm — the de-pin must not silently drop the cache."""
    monkeypatch.setenv("TFACTORY_NIX_RUNNER_IMAGE", "img:latest")
    monkeypatch.setenv("TFACTORY_NIX_STORE_PVC", "tfactory-nix-store")
    monkeypatch.delenv("TFACTORY_NIX_IN_IMAGE", raising=False)
    assert "tfactory-nix-store" in _mounted_pvcs(monkeypatch)


def test_nix_in_image_flag_parsing(monkeypatch):
    from agents.nix_env import nix_in_image

    monkeypatch.delenv("TFACTORY_NIX_IN_IMAGE", raising=False)
    assert nix_in_image() is False
    for on in ("1", "true", "TRUE", " yes ", "on"):
        monkeypatch.setenv("TFACTORY_NIX_IN_IMAGE", on)
        assert nix_in_image() is True, on
    for off in ("", "0", "false", "no"):
        monkeypatch.setenv("TFACTORY_NIX_IN_IMAGE", off)
        assert nix_in_image() is False, off


def test_dispatch_gate_is_bounded_semaphore_when_nix_in_image(monkeypatch):
    """In-image regime has no shared PVC → gate must allow concurrency, not serialise.

    The whole point of nix-in-image is "speed for concurrency": each Job's /nix is
    image-local, so there is nothing to co-mount and nothing to serialise. If the
    gate here were the strict lock, the S x (3 + mutants) fan-out would run one Job
    at a time — the regression this guards.
    """
    import threading

    monkeypatch.setenv("TFACTORY_NIX_IN_IMAGE", "true")
    gate = _nix_dispatch_gate()
    assert gate is not _NIX_JOB_LOCK
    assert isinstance(gate, threading.BoundedSemaphore().__class__)

    # It genuinely admits more than one holder at once (a Lock would deadlock on
    # the second acquire). Hold two slots simultaneously without blocking.
    assert gate.acquire(blocking=False) is True
    assert gate.acquire(blocking=False) is True
    gate.release()
    gate.release()


def test_dispatch_gate_is_strict_lock_with_shared_pvc(monkeypatch):
    """Shared warm-store PVC is RWO → keep the one-at-a-time lock (#623)."""
    monkeypatch.delenv("TFACTORY_NIX_IN_IMAGE", raising=False)
    assert _nix_dispatch_gate() is _NIX_JOB_LOCK


# ── #776 batched stability: parse per-run codes + one-Job loop ────────────


def test_parse_pytest_exits_recovers_each_runs_code():
    """Flake detection depends on getting EVERY run's real exit code, in order."""
    out = (
        "__PYTEST_RUN=1\n1 passed\n__PYTEST_EXIT=0\n"
        "__PYTEST_RUN=2\n1 failed\n__PYTEST_EXIT=1\n"
        "__PYTEST_RUN=3\n1 passed\n__PYTEST_EXIT=0\n"
    )
    pairs = parse_pytest_exits(out)
    assert [c for c, _ in pairs] == [0, 1, 0]  # a 0/1 mix -> the run WAS flaky
    assert "1 failed" in pairs[1][1]


def test_parse_pytest_exits_missing_marker_is_failure_not_pass():
    """A run whose EXIT marker never printed (shell died mid-pass) must count as
    a failure, never a silent pass — same rule as the single-run parser."""
    out = "__PYTEST_RUN=1\nok\n__PYTEST_EXIT=0\n__PYTEST_RUN=2\nkilled\n"
    assert [c for c, _ in parse_pytest_exits(out)] == [0, 1]


def test_parse_pytest_exits_legacy_single_run_round_trips():
    """No RUN markers (the reruns=1 shape) -> one pair from the last EXIT."""
    assert parse_pytest_exits("2 passed\n__PYTEST_EXIT=0\n") == [
        (0, "2 passed\n__PYTEST_EXIT=0\n")
    ]
    assert parse_pytest_exits("boom\n__PYTEST_EXIT=1\n")[0][0] == 1


def test_all_skipped_pytest_exits_are_not_run():
    output = "1 skipped in 0.01s\n__PYTEST_EXIT=0\n"
    assert _parse_pytest_exit(output) == 125
    assert _parse_pytest_exit("1 passed\n__PYTEST_EXIT=0\n") == 0
    assert _parse_pytest_exit("1 skipped\n__PYTEST_EXIT=1\n") == 1
    assert parse_pytest_exits(output)[0][0] == 125
    batched = (
        "__PYTEST_RUN=1\n1 skipped in 0.01s\n__PYTEST_EXIT=0\n"
        "__PYTEST_RUN=2\n1 passed, 1 skipped in 0.01s\n__PYTEST_EXIT=0\n"
    )
    assert [code for code, _ in parse_pytest_exits(batched)] == [125, 0]


def _fake_sandbox_capturing_script(captured, output):
    class _FS:
        def run(self, commands, *, workdir=None, timeout=300):
            captured["script"] = (Path(workdir) / "_tf_nix_job.sh").read_text()
            stage = Path(workdir) / ".tf_pytest"
            stage.mkdir(parents=True, exist_ok=True)
            (stage / "junit.xml").write_text("<testsuites/>")
            return JobRunResult(ok=True, exit_code=0, output=output)

    return _FS()


def test_reruns_gt_1_writes_one_loop_with_n_pytest_passes(tmp_path, monkeypatch):
    """reruns=3 must run pytest 3x IN ONE Job (3 RUN markers, one dev-shell)."""
    spec = tmp_path / "specs" / "027"
    spec.mkdir(parents=True)
    _write_contract(spec, _UNIT_ENV)
    project = tmp_path / "proj"
    project.mkdir()
    test_file = project / "t_test.py"
    test_file.write_text("def test_ok(): assert True\n")

    cap = {}
    monkeypatch.setattr(
        "agents.nix_env.nix_runner_from_env",
        lambda: _fake_sandbox_capturing_script(
            cap,
            "__PYTEST_RUN=1\n__PYTEST_EXIT=0\n__PYTEST_RUN=2\n__PYTEST_EXIT=0\n__PYTEST_RUN=3\n__PYTEST_EXIT=0\n",
        ),
    )
    res = run_pytest_lane_via_nix(spec, project, test_file, reruns=3)
    assert res is not None
    assert cap["script"].count("__PYTEST_RUN=") == 3
    assert cap["script"].count("python -m pytest") == 3
    # Still a SINGLE dispatch (one Job), not three.
    assert parse_pytest_exits(res.stdout) == [(0, ""), (0, ""), (0, "")]


def test_reruns_1_is_byte_identical_single_run(tmp_path, monkeypatch):
    """The default reruns=1 must not change the generated script at all."""
    spec = tmp_path / "specs" / "027"
    spec.mkdir(parents=True)
    _write_contract(spec, _UNIT_ENV)
    project = tmp_path / "proj"
    project.mkdir()
    test_file = project / "t_test.py"
    test_file.write_text("def test_ok(): assert True\n")

    cap = {}
    monkeypatch.setattr(
        "agents.nix_env.nix_runner_from_env",
        lambda: _fake_sandbox_capturing_script(cap, "1 passed\n__PYTEST_EXIT=0\n"),
    )
    run_pytest_lane_via_nix(spec, project, test_file)  # reruns defaults to 1
    assert "__PYTEST_RUN=" not in cap["script"]  # no loop
    assert cap["script"].count("python -m pytest") == 1
    assert "cd /work && python -m pytest" in cap["script"]


def test_materialize_writes_flake_lock_alongside_generated_flake(tmp_path):
    """#778: a generated flake ships its lock so verify Jobs skip the re-lock."""
    import json as _json

    spec = tmp_path / "specs" / "027"
    spec.mkdir(parents=True)
    _write_contract(spec, _UNIT_ENV)
    project = tmp_path / "proj"
    project.mkdir()

    materialize_flake(spec, project, env=_UNIT_ENV)
    lock = project / "flake.lock"
    assert lock.is_file(), "generated flake must ship flake.lock"
    doc = _json.loads(lock.read_text())
    from tools.runners.nix_provisioner import DEFAULT_NIXPKGS

    assert (
        doc["nodes"]["nixpkgs"]["locked"]["rev"] == DEFAULT_NIXPKGS.rsplit("/", 1)[-1]
    )


def test_materialize_does_not_write_lock_for_repo_owned_flake(tmp_path):
    """A repo that owns its flake (manifest not generated) owns its lock too."""
    spec = tmp_path / "specs" / "027"
    spec.mkdir(parents=True)
    env = {**_UNIT_ENV, "provisioning": {"method": "nix", "generated": False}}
    _write_contract(spec, env)
    project = tmp_path / "proj"
    project.mkdir()
    _commit_flake(project, "{ outputs = _: {}; }\n")  # repo-owned

    materialize_flake(spec, project, env=env)
    assert not (project / "flake.lock").exists()  # we didn't clobber/invent one


# ─── #776 Stage 1b: batched mutation markers ────────────────────────────────


def test_parse_mut_exits_recovers_each_mutants_code():
    from agents.nix_env import parse_mut_exits

    out = (
        "__MUT_RUN=1\nfailed\n__MUT_EXIT=1\n"
        "__MUT_RUN=2\npassed\n__MUT_EXIT=0\n"
        "__MUT_RUN=3\nfailed\n__MUT_EXIT=1\n"
    )
    assert parse_mut_exits(out) == [1, 0, 1]


def test_parse_mut_exits_checks_each_mutants_body():
    from agents.nix_env import parse_mut_exits

    output = (
        "__MUT_RUN=1\n1 skipped in 0.01s\n__MUT_EXIT=0\n"
        "__MUT_RUN=2\n1 passed, 1 skipped in 0.01s\n__MUT_EXIT=0\n"
        "__MUT_RUN=3\n1 skipped in 0.01s\n__MUT_EXIT=1\n"
    )
    assert parse_mut_exits(output) == [125, 0, 1]


def test_parse_mut_exits_missing_marker_is_failure():
    """A mutant whose EXIT marker never printed (shell died) counts as 1, never a
    false 0 (which would read as SURVIVED)."""
    from agents.nix_env import parse_mut_exits

    out = "__MUT_RUN=1\n__MUT_EXIT=0\n__MUT_RUN=2\n(shell died before exit)\n"
    assert parse_mut_exits(out) == [0, 1]


def test_parse_mut_exits_empty_when_no_mutants():
    from agents.nix_env import parse_mut_exits

    assert parse_mut_exits("__PYTEST_RUN=1\n__PYTEST_EXIT=0\n") == []
    assert parse_mut_exits("") == []


def test_mut_markers_do_not_pollute_stability_parse():
    """The stability parser (keyed on __PYTEST_RUN/__PYTEST_EXIT) must ignore the
    trailing __MUT_* markers, so batching mutation into the same Job leaves the
    stability codes byte-identical."""
    from agents.nix_env import parse_mut_exits, parse_pytest_exits

    out = (
        "__PYTEST_RUN=1\n.\n__PYTEST_EXIT=0\n"
        "__PYTEST_RUN=2\n.\n__PYTEST_EXIT=0\n"
        "__PYTEST_RUN=3\n.\n__PYTEST_EXIT=0\n"
        "__MUT_RUN=1\nF\n__MUT_EXIT=1\n"
    )
    assert [c for c, _ in parse_pytest_exits(out)] == [0, 0, 0]  # stability untouched
    assert parse_mut_exits(out) == [1]


def test_build_mutants_cmd_shape():
    from agents.nix_env import _build_mutants_cmd

    cmd = _build_mutants_cmd(["m__c1.py", "m__c2.py"])
    assert "echo __MUT_RUN=1" in cmd and "echo __MUT_RUN=2" in cmd
    assert "pytest tests/m__c1.py" in cmd and "pytest tests/m__c2.py" in cmd
    assert cmd.count("echo __MUT_EXIT=$?") == 2
    assert _build_mutants_cmd([]) == ""


def test_deploy_lane_kubectl_gated_on_dryrun_sa(tmp_path, monkeypatch):
    """kubectl apply --dry-run=server (VAL-2) only runs when the deploy dry-run SA
    is configured (#603); without it kubectl is dropped (honest not_run) and no SA
    is attached, with it the deploy Job gets the scoped SA + API network."""
    from agents.nix_env import run_deploy_lane_via_nix

    project = tmp_path / "proj"
    (project / "k8s" / "base").mkdir(parents=True)
    (project / "k8s" / "base" / "deploy.yaml").write_text(
        "apiVersion: apps/v1\nkind: Deployment\n"
    )
    files = ["k8s/base/deploy.yaml"]

    calls = {"with_kw": None}

    class _FakeSandbox:
        def with_manifest_kw(self, **kw):
            calls["with_kw"] = kw
            return self

        def run(self, commands, *, workdir=None, timeout=600):
            out = "".join(
                f"__DEPLOY_STEP_{i}_BEGIN\nok\n__DEPLOY_STEP_{i}_EXIT=0\n"
                for i in range(6)
            )
            return JobRunResult(ok=True, exit_code=0, output=out)

    # No SA configured → kubectl dropped, sandbox NOT augmented with an SA.
    monkeypatch.delenv("TFACTORY_DEPLOY_DRYRUN_SA", raising=False)
    res = run_deploy_lane_via_nix(project, files=files, sandbox=_FakeSandbox())
    assert calls["with_kw"] is None

    # SA configured → deploy Job gets the SA + API network for the dry-run.
    calls["with_kw"] = None
    monkeypatch.setenv("TFACTORY_DEPLOY_DRYRUN_SA", "tfactory-deploy-dryrun")
    run_deploy_lane_via_nix(project, files=files, sandbox=_FakeSandbox())
    assert calls["with_kw"] == {
        "service_account": "tfactory-deploy-dryrun",
        "network_none": False,
    }
    _ = res  # first-call result unused beyond the SA assertion


# ── TFactory#1152: a repo-committed flake is a nix environment ────────────────
#
# skip_planning (every low- and medium-tier card) means no planner writes an
# `environment` block, so the contract says `environment: null`. materialize_flake
# used to return None on that alone, so run_browser_evidence no-opped and the
# browser lane produced nothing — while a perfectly good flake.nix sat unread in
# the worktree. RFC-0005 calls the flake the deliverable; these pin that it is
# treated as one.


def test_repo_owned_flake_without_contract_env_is_honoured(tmp_path):
    spec = tmp_path / "specs" / "147"
    spec.mkdir(parents=True)
    _write_contract(spec, None)  # environment: null — the skip_planning shape
    project = tmp_path / "proj"
    project.mkdir()
    committed = '{ description = "repo-owned"; }\n'
    _commit_flake(project, committed)

    plan = materialize_flake(spec, project, env=None)
    assert plan is not None, "a committed flake.nix must count as a nix environment"
    assert plan.flake_dir == project
    assert plan.generated is False
    # The repo's own flake must NOT be overwritten by a generated one.
    assert (project / "flake.nix").read_text() == committed


def test_no_contract_env_and_no_flake_still_returns_none(tmp_path):
    """The fallback must not fire on nothing — that would claim a nix env that
    does not exist and send the lane to a Job with no flake to evaluate."""
    spec = tmp_path / "specs" / "148"
    spec.mkdir(parents=True)
    _write_contract(spec, None)
    project = tmp_path / "proj2"
    project.mkdir()

    assert materialize_flake(spec, project, env=None) is None


# ── TFactory#1152 part 2: no contract env AND no repo flake ────────────────────
#
# The repo-owned-flake fallback above only helps a repo that committed one. A
# skip_planning card against a repo with neither had no path at all: `nix develop
# /work#default` with no flake to evaluate, three stability attempts all erroring,
# every test flagged, and a verdict reading "sandbox/browser-lane failure" — which
# reads as a flaky lane rather than one that was never reachable.


def test_browser_fallback_generates_a_flake_when_there_is_nothing_else(tmp_path):
    from agents.nix_env import _BROWSER_FALLBACK_ENV

    spec = tmp_path / "specs" / "155"
    spec.mkdir(parents=True)
    _write_contract(spec, None)  # environment: null — the skip_planning shape
    project = tmp_path / "proj"
    project.mkdir()

    plan = materialize_flake(
        spec, project, env=None, fallback_env=_BROWSER_FALLBACK_ENV
    )
    assert plan is not None, "the lane must have a flake to develop against"
    assert plan.generated is True
    assert (project / "flake.nix").exists()


def test_the_fallback_flake_actually_carries_the_browser_toolchain(tmp_path):
    """The point is a RUNNABLE browser lane, not merely a file called flake.nix.

    One token does it: the provisioner sees "chromium", drops the bare attr and
    substitutes the version-matched playwright stack. Asserting on the rendered
    flake rather than on the manifest is deliberate — it is the flake that has to
    be right, and a manifest assertion would pass even if that mapping broke.
    """
    from agents.nix_env import _BROWSER_FALLBACK_ENV

    spec = tmp_path / "specs" / "156"
    spec.mkdir(parents=True)
    _write_contract(spec, None)
    project = tmp_path / "proj"
    project.mkdir()

    materialize_flake(spec, project, env=None, fallback_env=_BROWSER_FALLBACK_ENV)
    flake = (project / "flake.nix").read_text()
    assert "playwright-test" in flake
    assert "PLAYWRIGHT_BROWSERS_PATH" in flake
    assert "nodejs" in flake


def test_a_repo_owned_flake_still_beats_the_fallback(tmp_path):
    """Precedence, and the reason it matters: the fallback is OUR guess at a
    minimum, the committed flake is what the repo actually declared. Overwriting
    it would silently replace a project's real environment with a browser stub —
    a failure that leaves a green-looking generated flake behind and no sign that
    anything was lost.
    """
    from agents.nix_env import _BROWSER_FALLBACK_ENV

    spec = tmp_path / "specs" / "157"
    spec.mkdir(parents=True)
    _write_contract(spec, None)
    project = tmp_path / "proj"
    project.mkdir()
    committed = '{ description = "repo-owned"; }\n'
    _commit_flake(project, committed)

    plan = materialize_flake(
        spec, project, env=None, fallback_env=_BROWSER_FALLBACK_ENV
    )
    assert plan is not None
    assert plan.generated is False
    assert (project / "flake.nix").read_text() == committed


def test_a_real_contract_env_still_beats_the_fallback(tmp_path):
    """The fallback is last, not first. A card that DID plan must get the
    environment its planner declared, not our minimum."""
    from agents.nix_env import _BROWSER_FALLBACK_ENV

    spec = tmp_path / "specs" / "158"
    spec.mkdir(parents=True)
    env = {
        "language": "go",
        "provisioning": {"method": "nix", "generated": True},
    }
    _write_contract(spec, env)
    project = tmp_path / "proj"
    project.mkdir()

    materialize_flake(spec, project, env=env, fallback_env=_BROWSER_FALLBACK_ENV)
    flake = (project / "flake.nix").read_text()
    assert "go" in flake
    assert "playwright-test" not in flake, (
        "the fallback must not leak into a planned env"
    )


# ── e2e staging flattened the path, so every relative fixture 404'd ───────────
#
# Generated browser specs resolve fixtures relatively:
#     path.resolve(__dirname, '..', '..', 'games', 'tictactoe', 'index.html')
# which is correct from tests/e2e. Staging copied them FLAT into .tf_e2e, one
# level too shallow, so with the worktree co-mounted at /work the two `..` steps
# went /work/.tf_e2e -> /work -> / and Playwright reported
#     net::ERR_FILE_NOT_FOUND at file:///games/tictactoe/index.html
#
# Three e2e tests failed that way on spec 160 while the page under test was
# correct. The evaluator recorded it as "brittle path resolution" in the
# generated tests. The tests were right; the staging moved them.


def _spec_with_e2e(tmp_path):
    spec = tmp_path / "spec"
    (spec / "tests" / "e2e").mkdir(parents=True)
    (spec / "tests" / "e2e" / "tictactoe-playable.spec.ts").write_text("x")
    project = tmp_path / "work"
    (project / "games" / "tictactoe").mkdir(parents=True)
    (project / "games" / "tictactoe" / "index.html").write_text("<html>")
    return spec, project


def test_staging_keeps_the_path_below_tests(tmp_path):
    from agents.nix_env import _E2E_STAGE, _stage_browser_specs

    spec, project = _spec_with_e2e(tmp_path)
    assert _stage_browser_specs(spec, project) == 1

    staged = next((project / _E2E_STAGE).rglob("*.spec.ts"))
    assert (
        staged.relative_to(project)
        == Path(_E2E_STAGE) / "e2e" / "tictactoe-playable.spec.ts"
    )


def test_a_relative_fixture_resolves_from_the_staged_location(tmp_path):
    """The property that actually matters, asserted the way the spec computes it.

    Checking the staged filename alone would pass with the old flattening too --
    it is the DEPTH that was wrong, and only resolving the path catches that.
    """
    from agents.nix_env import _E2E_STAGE, _stage_browser_specs

    spec, project = _spec_with_e2e(tmp_path)
    _stage_browser_specs(spec, project)
    staged = next((project / _E2E_STAGE).rglob("*.spec.ts"))

    resolved = (
        staged.parent / ".." / ".." / "games" / "tictactoe" / "index.html"
    ).resolve()
    assert resolved.is_file(), f"{resolved} does not exist -- the staged depth is wrong"


def test_nested_spec_dirs_keep_their_shape(tmp_path):
    from agents.nix_env import _E2E_STAGE, _stage_browser_specs

    spec = tmp_path / "spec"
    (spec / "tests" / "e2e" / "deep").mkdir(parents=True)
    (spec / "tests" / "e2e" / "deep" / "a.spec.ts").write_text("x")
    project = tmp_path / "work"
    project.mkdir()

    _stage_browser_specs(spec, project)

    assert (project / _E2E_STAGE / "e2e" / "deep" / "a.spec.ts").is_file()


def test_stale_repo_specs_are_still_excluded(tmp_path):
    """The reason .tf_e2e exists: a leftover spec in the repo once pointed the
    Job at the wrong port. Staging must still isolate from those."""
    from agents.nix_env import _E2E_STAGE, _stage_browser_specs

    spec, project = _spec_with_e2e(tmp_path)
    (project / "tests").mkdir(parents=True, exist_ok=True)
    (project / "tests" / "stale.spec.ts").write_text("stale")

    _stage_browser_specs(spec, project)
    staged = {p.name for p in (project / _E2E_STAGE).rglob("*.spec.ts")}

    assert staged == {"tictactoe-playable.spec.ts"}


# ── Kotlin / Gradle lane (Factory#1712) ─────────────────────────────────────


def test_kotlin_environment_synthesizes_language_only(tmp_path):
    from agents.nix_env import kotlin_environment

    spec = tmp_path / "specs" / "k1"
    spec.mkdir(parents=True)
    env = kotlin_environment(spec)
    assert env["language"] == "kotlin"
    # No package literals: the descriptor supplies the toolchain via generate_flake.
    assert env["system_packages"] == []
    assert env["provisioning"]["method"] == "nix"


def test_kotlin_flake_takes_the_toolchain_from_the_vendored_descriptor(tmp_path):
    from agents.nix_env import kotlin_environment
    from tools.runners.language_descriptors import nix_attrs_for_language

    spec = tmp_path / "specs" / "k1"
    spec.mkdir(parents=True)
    flake = generate_flake(kotlin_environment(spec))
    attrs = nix_attrs_for_language("kotlin")
    assert attrs, "vendored kotlin descriptor must declare nix packages"
    for attr in attrs:
        assert f"pkgs.{attr}" in flake


def test_kotlin_flake_follows_the_descriptor_not_a_literal(tmp_path, monkeypatch):
    """Swap the descriptor: the flake must change with it (no hard-coded list)."""
    from agents.nix_env import kotlin_environment
    from tools.runners import nix_provisioner

    class _FakeDescriptor:
        nix_packages = ("zulu17", "gradle_7")
        nix_shell_env: dict[str, str] = {}

    monkeypatch.setattr(
        nix_provisioner, "_descriptor_for_language", lambda _lang: _FakeDescriptor()
    )
    spec = tmp_path / "specs" / "k1"
    spec.mkdir(parents=True)
    flake = generate_flake(kotlin_environment(spec))
    assert "pkgs.zulu17" in flake
    assert "pkgs.jdk21" not in flake


def _kotlin_project(tmp_path: Path) -> tuple[Path, Path, Path]:
    spec = tmp_path / "specs" / "k1"
    spec.mkdir(parents=True)
    project = tmp_path / "proj"
    mod = project / "lanes" / "kotlin-core"
    (mod / "src" / "test" / "kotlin").mkdir(parents=True)
    (mod / "settings.gradle.kts").write_text('rootProject.name = "k"\n')
    (mod / "build.gradle.kts").write_text("plugins {}\n")
    test_file = mod / "src" / "test" / "kotlin" / "CalcTest.kt"
    test_file.write_text("class CalcTest\n")
    return spec, project, test_file


def test_run_gradle_lane_via_nix_noop_when_sandbox_unconfigured(tmp_path, monkeypatch):
    from agents.nix_env import run_gradle_lane_via_nix

    spec, project, _ = _kotlin_project(tmp_path)
    monkeypatch.delenv("TFACTORY_NIX_RUNNER_IMAGE", raising=False)
    assert run_gradle_lane_via_nix(spec, project) is None


def test_run_gradle_lane_via_nix_result_shape(tmp_path, monkeypatch):
    from agents.nix_env import run_gradle_lane_via_nix

    spec, project, test_file = _kotlin_project(tmp_path)
    captured = {}

    class _FakeSandbox:
        def run(self, commands, *, workdir=None, timeout=600):
            captured["commands"] = commands
            captured["timeout"] = timeout
            captured["script"] = (Path(workdir) / "_tf_nix_job.sh").read_text()
            captured["flake"] = (Path(workdir) / "flake.nix").read_text()
            stage = Path(workdir) / ".tf_gradle"
            (stage / "junit.xml").write_text(
                '<testsuites><testsuite name="CalcTest" tests="3" failures="0" '
                'errors="0"/></testsuites>'
            )
            return JobRunResult(ok=True, exit_code=0, output="BUILD\n__GRADLE_EXIT=0\n")

    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", lambda: _FakeSandbox())
    res = run_gradle_lane_via_nix(spec, project, hint=test_file, extra_env={"CI": "1"})
    assert res is not None and res.returncode == 0
    assert res.junit_xml_path is not None and res.junit_xml_path.is_file()
    assert res.coverage_xml_path is None
    assert captured["commands"][0].startswith("nix develop path:/work#default")
    assert captured["timeout"] == 900
    flake = captured["flake"]
    assert "pkgs.gradle" in flake and "pkgs.jdk21" in flake, flake
    script = captured["script"]
    # Built from a writable copy: /work is read-only to the Job's uid.
    assert "cp -r '/work/lanes/kotlin-core' '/tmp/tf_gradle_src'" in script, script
    assert "export GRADLE_USER_HOME='/tmp/tf_gradle_home'" in script, script
    assert "gradle test --no-daemon --console=plain" in script, script
    assert "echo __GRADLE_EXIT=$?" in script, script
    assert "export CI='1'" in script, script
    assert not (project / "_tf_nix_job.sh").exists()


def test_run_gradle_lane_via_nix_missing_marker_is_failure(tmp_path, monkeypatch):
    from agents.nix_env import run_gradle_lane_via_nix

    spec, project, _ = _kotlin_project(tmp_path)

    class _FakeSandbox:
        def run(self, commands, *, workdir=None, timeout=600):
            return JobRunResult(
                ok=True, exit_code=0, output="killed before the marker\n"
            )

    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", lambda: _FakeSandbox())
    res = run_gradle_lane_via_nix(spec, project)
    assert res is not None and res.returncode == 1


def test_gradle_module_dir_prefers_the_settings_root(tmp_path):
    from agents.nix_env import _gradle_module_dir

    pd = tmp_path / "proj"
    sub = pd / "app" / "core"
    (sub / "src").mkdir(parents=True)
    (pd / "app" / "settings.gradle.kts").write_text("")
    (sub / "build.gradle.kts").write_text("")
    # A subproject's own build file does not win over the enclosing build root.
    assert _gradle_module_dir(pd, sub / "src" / "X.kt") == (pd / "app").resolve()
    # No hint: the shallowest settings file under the project.
    assert _gradle_module_dir(pd, None) == (pd / "app").resolve()
    # Nothing Gradle at all: the project root.
    empty = tmp_path / "empty"
    empty.mkdir()
    assert _gradle_module_dir(empty, None) == empty.resolve()


def test_gradle_module_dir_falls_back_to_a_build_file_without_a_hint(tmp_path):
    """A single-project build with no settings file still runs from its module."""
    from agents.nix_env import _gradle_module_dir

    pd = tmp_path / "proj"
    (pd / "svc" / "src").mkdir(parents=True)
    (pd / "svc" / "build.gradle.kts").write_text("")
    assert _gradle_module_dir(pd, None) == (pd / "svc").resolve()


def test_gradle_job_script_runs_and_merges_junit(tmp_path, monkeypatch):
    """Execute the REAL generated script with a fake `gradle` on PATH."""
    import os
    import subprocess

    from agents import nix_env

    monkeypatch.setattr(nix_env, "_GRADLE_BUILD_DIR", str(tmp_path / "build-src"))
    monkeypatch.setattr(nix_env, "_GRADLE_USER_HOME", str(tmp_path / "gh"))
    module = tmp_path / "module"
    module.mkdir()
    stage = tmp_path / "stage"
    stage.mkdir()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    gradle = fake_bin / "gradle"
    gradle.write_text(
        "#!/usr/bin/env bash\n"
        "mkdir -p build/test-results/test\n"
        "for c in A B; do printf '%s\\n' '<?xml version=\"1.0\"?>' "
        '"<testsuite name=\\"$c\\" tests=\\"1\\" failures=\\"0\\"/>" '
        "> build/test-results/test/TEST-$c.xml; done\n"
        "exit 1\n"
    )
    gradle.chmod(0o755)
    script = tmp_path / "job.sh"
    # Without the switch from root (#2058): on a root host it would edit /etc/passwd.
    script.write_text(
        nix_env.gradle_job_script(str(module), str(stage), {}).replace(
            nix_env.TEST_USER_PREAMBLE, ""
        )
    )
    env = {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"}
    out = subprocess.run(
        ["bash", str(script)], capture_output=True, text=True, env=env, check=False
    ).stdout
    assert nix_env._parse_exit_marker(out, "__GRADLE_EXIT=") == 1
    # Checked textually: no XML parser needed (S314) for our own generated file.
    import re

    merged = (stage / "junit.xml").read_text()
    body = merged.split("\n", 1)[1].strip()  # after the single XML declaration
    assert merged.count("<?xml") == 1, merged
    assert body.startswith("<testsuites>") and body.endswith("</testsuites>"), merged
    assert re.findall(r'<testsuite name="([^"]+)"', merged) == ["A", "B"], merged


def _gradle_run_with_report(tmp_path, monkeypatch, report: str | None, marker: int):
    from agents.nix_env import run_gradle_lane_via_nix

    spec, project, _ = _kotlin_project(tmp_path)

    class _FakeSandbox:
        def run(self, commands, *, workdir=None, timeout=600):
            if report is not None:
                (Path(workdir) / ".tf_gradle" / "junit.xml").write_text(report)
            return JobRunResult(
                ok=True, exit_code=0, output=f"__GRADLE_EXIT={marker}\n"
            )

    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", lambda: _FakeSandbox())
    return run_gradle_lane_via_nix(spec, project)


def test_gradle_exit_zero_with_zero_tests_is_a_failure(tmp_path, monkeypatch):
    """Gradle exits 0 when it discovers no tests: that is not evidence."""
    res = _gradle_run_with_report(
        tmp_path, monkeypatch, '<testsuites><testsuite tests="0"/></testsuites>', 0
    )
    assert res is not None and res.returncode == 1
    assert "zero tests" in res.stderr


def test_gradle_exit_zero_with_recorded_failures_is_a_failure(tmp_path, monkeypatch):
    """ignoreFailures=true: exit 0 while the report records failures."""
    report = (
        '<testsuites><testsuite tests="3" failures="1" errors="0"/>'
        '<testsuite tests="2" failures="0" errors="1"/></testsuites>'
    )
    res = _gradle_run_with_report(tmp_path, monkeypatch, report, 0)
    assert res is not None and res.returncode == 1
    assert "2 failure(s)/error(s)" in res.stderr


def test_gradle_exit_zero_without_a_report_is_a_failure(tmp_path, monkeypatch):
    res = _gradle_run_with_report(tmp_path, monkeypatch, None, 0)
    assert res is not None and res.returncode == 1
    assert "no JUnit report" in res.stderr


def test_gradle_job_script_quotes_a_path_with_a_space(tmp_path, monkeypatch):
    """A module path with a space must stay ONE argument to cp/cd."""
    import os
    import subprocess

    from agents import nix_env

    monkeypatch.setattr(nix_env, "_GRADLE_BUILD_DIR", str(tmp_path / "build src"))
    monkeypatch.setattr(nix_env, "_GRADLE_USER_HOME", str(tmp_path / "g h"))
    module = tmp_path / "mobile app"
    module.mkdir()
    (module / "marker.txt").write_text("x")
    stage = tmp_path / "st age"
    stage.mkdir()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    gradle = fake_bin / "gradle"
    gradle.write_text("#!/usr/bin/env bash\ntest -f marker.txt\n")
    gradle.chmod(0o755)
    script = tmp_path / "job.sh"
    # Without the switch from root (#2058): on a root host it would edit /etc/passwd.
    script.write_text(
        nix_env.gradle_job_script(str(module), str(stage), {}).replace(
            nix_env.TEST_USER_PREAMBLE, ""
        )
    )
    env = {**os.environ, "PATH": f"{fake_bin}:{os.environ['PATH']}"}
    out = subprocess.run(
        ["bash", str(script)], capture_output=True, text=True, env=env, check=False
    ).stdout
    # gradle ran inside the copied module (marker found) and the report landed.
    assert nix_env._parse_exit_marker(out, "__GRADLE_EXIT=") == 0, out
    assert (stage / "junit.xml").is_file()


# ── Java / Maven verify lane (#1321) ─────────────────────────────────────────


def _maven_project(tmp_path: Path) -> tuple[Path, Path, Path]:
    spec = tmp_path / "specs" / "j1"
    spec.mkdir(parents=True)
    project = tmp_path / "proj"
    mod = project / "services" / "java-core"
    (mod / "src" / "test" / "java").mkdir(parents=True)
    (mod / "pom.xml").write_text("<project/>\n")
    test_file = mod / "src" / "test" / "java" / "CalcTest.java"
    test_file.write_text("class CalcTest {}\n")
    return spec, project, test_file


def test_java_environment_synthesizes_language_only(tmp_path):
    """The toolchain comes from the provisioner's table, not from literals here."""
    from agents.nix_env import java_environment

    env = java_environment(tmp_path / "nope")
    assert env["language"] == "java"
    assert env["system_packages"] == []
    assert env["network"] == "restricted"


def test_java_flake_takes_the_toolchain_from_the_provisioner(tmp_path, monkeypatch):
    """java -> [jdk21, maven] is declared in nix_provisioner, and must arrive here.

    This is why #1321 needed no hub language descriptor: the builtin table
    already owns Java.
    """
    from agents.nix_env import run_maven_lane_via_nix

    spec, project, _ = _maven_project(tmp_path)
    captured = {}

    class _FakeSandbox:
        def run(self, commands, *, workdir=None, timeout=600):
            captured["flake"] = (Path(workdir) / "flake.nix").read_text()
            stage = Path(workdir) / ".tf_maven"
            (stage / "junit.xml").write_text(
                '<testsuites><testsuite name="CalcTest" tests="3" failures="0" '
                'errors="0"/></testsuites>'
            )
            return JobRunResult(ok=True, exit_code=0, output="__MAVEN_EXIT=0\n")

    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", lambda: _FakeSandbox())
    assert run_maven_lane_via_nix(spec, project) is not None
    flake = captured["flake"]
    assert "pkgs.maven" in flake and "pkgs.jdk21" in flake, flake


def test_run_maven_lane_via_nix_noop_when_sandbox_unconfigured(tmp_path, monkeypatch):
    from agents.nix_env import run_maven_lane_via_nix

    spec, project, _ = _maven_project(tmp_path)
    monkeypatch.delenv("TFACTORY_NIX_RUNNER_IMAGE", raising=False)
    assert run_maven_lane_via_nix(spec, project) is None


def test_run_maven_lane_via_nix_result_shape(tmp_path, monkeypatch):
    from agents.nix_env import run_maven_lane_via_nix

    spec, project, test_file = _maven_project(tmp_path)
    captured = {}

    class _FakeSandbox:
        def run(self, commands, *, workdir=None, timeout=600):
            captured["commands"] = commands
            captured["timeout"] = timeout
            captured["script"] = (Path(workdir) / "_tf_nix_job.sh").read_text()
            stage = Path(workdir) / ".tf_maven"
            (stage / "junit.xml").write_text(
                '<testsuites><testsuite name="CalcTest" tests="3" failures="0" '
                'errors="0"/></testsuites>'
            )
            return JobRunResult(ok=True, exit_code=0, output="BUILD\n__MAVEN_EXIT=0\n")

    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", lambda: _FakeSandbox())
    res = run_maven_lane_via_nix(spec, project, hint=test_file, extra_env={"CI": "1"})
    assert res is not None and res.returncode == 0
    assert res.junit_xml_path is not None and res.junit_xml_path.is_file()
    assert res.coverage_xml_path is None
    assert captured["commands"][0].startswith("nix develop path:/work#default")
    assert captured["timeout"] == 900
    script = captured["script"]
    # Built from a writable copy, with the local repo off a read-only $HOME.
    assert "cp -r '/work/services/java-core' '/tmp/tf_maven_src'" in script, script
    assert "-Dmaven.repo.local='/tmp/tf_maven_repo'" in script, script
    assert "mvn -B " in script and " test 2>&1" in script, script
    assert "echo __MAVEN_EXIT=$?" in script, script
    assert "export CI='1'" in script, script
    assert not (project / "_tf_nix_job.sh").exists()


def test_run_maven_lane_via_nix_missing_marker_is_failure(tmp_path, monkeypatch):
    """A Job killed before the marker must not read as a pass."""
    from agents.nix_env import run_maven_lane_via_nix

    spec, project, _ = _maven_project(tmp_path)

    class _FakeSandbox:
        def run(self, commands, *, workdir=None, timeout=600):
            return JobRunResult(ok=True, exit_code=0, output="killed early\n")

    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", lambda: _FakeSandbox())
    res = run_maven_lane_via_nix(spec, project)
    assert res is not None and res.returncode == 1


def test_maven_exit_zero_with_no_report_is_a_failure(tmp_path, monkeypatch):
    """The Gradle evidence rule applies unchanged: no report is not a pass."""
    from agents.nix_env import run_maven_lane_via_nix

    spec, project, _ = _maven_project(tmp_path)

    class _FakeSandbox:
        def run(self, commands, *, workdir=None, timeout=600):
            return JobRunResult(ok=True, exit_code=0, output="__MAVEN_EXIT=0\n")

    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", lambda: _FakeSandbox())
    res = run_maven_lane_via_nix(spec, project)
    assert res is not None and res.returncode == 1
    assert "maven exited 0 but" in res.stderr


def test_maven_module_dir_prefers_the_pom_enclosing_the_hint(tmp_path):
    from agents.nix_env import _maven_module_dir

    pd = tmp_path / "proj"
    sub = pd / "svc" / "core"
    (sub / "src").mkdir(parents=True)
    (pd / "svc" / "pom.xml").write_text("<project/>\n")
    assert _maven_module_dir(pd, sub / "src" / "X.java") == (pd / "svc").resolve()
    # No hint: the shallowest pom.xml under the project.
    assert _maven_module_dir(pd, None) == (pd / "svc").resolve()
    # Nothing Maven at all: the project root.
    empty = tmp_path / "empty"
    empty.mkdir()
    assert _maven_module_dir(empty, None) == empty.resolve()


def test_maven_job_script_merges_surefire_reports(tmp_path):
    """Run the script's merge line over real Surefire-shaped files.

    Surefire writes one TEST-*.xml per class to target/surefire-reports/, the
    same per-class JUnit shape Gradle writes elsewhere — verified against a real
    `mvn -B test` run before this lane was written.
    """
    import subprocess

    from agents.nix_env import maven_job_script

    src = tmp_path / "src"
    reports = src / "target" / "surefire-reports"
    reports.mkdir(parents=True)
    for name in ("ATest", "BTest"):
        (reports / f"TEST-{name}.xml").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            f'<testsuite name="{name}" tests="2" failures="0" errors="0"/>\n'
        )
    stage = tmp_path / "stage"
    stage.mkdir()

    merge = next(
        line
        for line in maven_job_script(str(src), str(stage), {}).splitlines()
        if line.startswith("{ echo")
    )
    subprocess.run(  # noqa: S602 - the line under test is the point
        ["bash", "-c", f"set -e\ncd {src}\n{merge}"], check=True, capture_output=True
    )
    merged = (stage / "junit.xml").read_text()
    assert merged.count("<testsuite ") == 2, merged
    assert merged.count("<testsuites>") == 1, merged
    assert merged.count("<?xml") == 1, merged  # the inner declarations are stripped


# --- Gradle-built Java (#3151) ----------------------------------------------


def test_java_environment_default_is_maven_unchanged(tmp_path):
    from agents.nix_env import java_environment

    env = java_environment(tmp_path / "nope")
    assert "gradle" not in env["system_packages"]
    assert env["verify_commands"] == ["mvn -B test"]


def test_java_environment_gradle_lists_gradle_once(tmp_path):
    from agents.nix_env import java_environment

    env = java_environment(tmp_path / "nope", gradle=True)
    assert env["language"] == "java"
    assert env["system_packages"].count("gradle") == 1
    assert env["verify_commands"][0].startswith("gradle test")


def test_java_environment_gradle_no_duplicate_and_contract_not_mutated(
    tmp_path, monkeypatch
):
    from agents.nix_env import java_environment

    contract_env = {
        "language": "java",
        "system_packages": ["Gradle"],
        "verify_commands": ["x"],
        "provisioning": {"method": "nix"},
    }
    snapshot = json.loads(json.dumps(contract_env))
    monkeypatch.setattr(
        "agents.nix_env.environment_from_contract", lambda _spec: contract_env
    )
    env = java_environment(tmp_path, gradle=True)
    assert env["system_packages"] == ["gradle"]
    assert env["verify_commands"][0].startswith("gradle test")
    assert contract_env == snapshot


def test_java_flake_has_gradle_only_when_asked(tmp_path):
    from agents.nix_env import java_environment

    spec = tmp_path / "nope"
    with_gradle = generate_flake(java_environment(spec, gradle=True))
    assert all(t in with_gradle for t in ("jdk21", "maven", "gradle"))
    assert "gradle" not in generate_flake(java_environment(spec))


def test_run_gradle_lane_via_nix_passes_env_to_materialize_flake(tmp_path, monkeypatch):
    from agents.nix_env import run_gradle_lane_via_nix

    spec, project, _ = _kotlin_project(tmp_path)
    seen = {}

    def _capture(spec_dir, project_dir, **kw):
        seen.update(kw)

    monkeypatch.setattr("agents.nix_env.materialize_flake", _capture)
    # materialize_flake runs only once a runner exists (#1405).
    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", object)
    marker = {"language": "java"}
    assert run_gradle_lane_via_nix(spec, project, env=marker) is None
    assert seen["env"] is marker
    # No env: Kotlin's default, unchanged (#1712).
    run_gradle_lane_via_nix(spec, project)
    assert seen["env"]["language"] == "kotlin"


# ─── TFactory#1400: repo-owned means git-TRACKED ─────────────────────────────


def _git_checkout(project: Path) -> None:
    """A real checkout with one committed file and no flake."""
    git = [
        "git",
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "-c",
        "commit.gpgsign=false",
    ]
    project.mkdir(parents=True, exist_ok=True)
    (project / "README.md").write_text("x\n")
    subprocess.run([*git, "init", "-q", str(project)], check=True)
    subprocess.run([*git, "-C", str(project), "add", "README.md"], check=True)
    subprocess.run([*git, "-C", str(project), "commit", "-qm", "init"], check=True)


def test_an_untracked_generated_flake_is_not_honoured_as_repo_owned(tmp_path):
    """The live bug: a Node-only fallback flake left untracked in the checkout was
    read as the repo's committed flake, so the pytest lane had no python (exit 127)."""
    from agents.nix_env import _JEST_FALLBACK_ENV

    spec = tmp_path / "specs" / "1400"
    spec.mkdir(parents=True)
    env = {**_UNIT_ENV, "provisioning": {"method": "nix", "generated": False}}
    project = tmp_path / "proj"
    _git_checkout(project)
    node_only = generate_flake(_JEST_FALLBACK_ENV)
    (project / "flake.nix").write_text(node_only)  # untracked leftover

    plan = materialize_flake(spec, project, env=env)
    assert plan is not None and plan.generated is True
    assert (project / "flake.nix").read_text() != node_only
    assert "python" in (project / "flake.nix").read_text()
    # Without a contract env it is not a nix env at all.
    (project / "flake.nix").write_text(node_only)
    assert materialize_flake(spec, project, env=None) is None


def test_a_flake_tracked_in_the_source_is_honoured_in_a_gitless_scratch(tmp_path):
    """The pytest lane materialises into a .git-less scratch copy: ask the source."""
    spec = tmp_path / "specs" / "1400"
    spec.mkdir(parents=True)
    env = {**_UNIT_ENV, "provisioning": {"method": "nix", "generated": False}}
    project = tmp_path / "proj"
    project.mkdir()
    _commit_flake(project, "# committed\n")
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "flake.nix").write_text("# committed\n")

    plan = materialize_flake(spec, scratch, env=env, owner_dir=project)
    assert plan is not None and plan.generated is False
    assert (scratch / "flake.nix").read_text() == "# committed\n"


def test_the_jest_fallback_leaves_the_checkout_git_status_clean(tmp_path, monkeypatch):
    """Generated flakes are lane-transient: present for the Job, gone afterwards."""
    from agents.nix_env import run_jest_lane_via_nix

    spec = tmp_path / "specs" / "1400"
    (spec / "tests").mkdir(parents=True)
    _write_contract(spec, None)
    test_file = spec / "tests" / "x.test.js"
    test_file.write_text("// t")
    project = tmp_path / "proj"
    _git_checkout(project)
    seen = {}

    class _FakeSandbox:
        def run(self, commands, *, workdir=None, timeout=600):
            seen["flake"] = (Path(workdir) / "flake.nix").read_text()
            return JobRunResult(ok=True, exit_code=0, output="__PYTEST_EXIT=0\n")

    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", lambda: _FakeSandbox())
    assert run_jest_lane_via_nix(test_file, project, spec) is not None
    assert "nodejs" in seen["flake"]  # the Job saw the generated flake
    status = subprocess.run(
        ["git", "-C", str(project), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert status == "", status


# --- #1405: a generated flake never outlives the lane, on any exit path ------


def _git_checkout(project: Path) -> None:
    """A committed checkout, so ``git status --porcelain`` starts clean."""
    project.mkdir(parents=True, exist_ok=True)
    (project / "README.md").write_text("x\n")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, "init", "-q", str(project)], check=True)
    subprocess.run([*git, "-C", str(project), "add", "."], check=True)
    subprocess.run(
        [*git, "-c", "commit.gpgsign=false", "-C", str(project), "commit", "-qm", "i"],
        check=True,
    )


def _porcelain(project: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(project), "status", "--porcelain"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _lane_calls(tmp_path: Path):
    from agents import nix_env as ne

    spec = tmp_path / "spec"
    spec.mkdir()
    proj = tmp_path / "proj"
    outside = tmp_path / "elsewhere" / "a.test.ts"  # under neither proj nor spec
    outside.parent.mkdir()
    outside.write_text("test('x', () => {});\n")
    # (name, call, attribute to make raise during module lookup / staging)
    return proj, [
        ("go", lambda: ne.run_gotest_lane_via_nix(spec, proj), "_go_module_dir"),
        (
            "gradle",
            lambda: ne.run_gradle_lane_via_nix(spec, proj),
            "_gradle_module_dir",
        ),
        ("maven", lambda: ne.run_maven_lane_via_nix(spec, proj), "_maven_module_dir"),
        ("jest", lambda: ne.run_jest_lane_via_nix(outside, proj, spec), None),
        (
            "browser",
            lambda: ne.run_browser_evidence(spec, proj),
            "_stage_browser_specs",
        ),
    ]


def _boom(*_a, **_k):
    raise RuntimeError("lookup failed")


def test_lanes_leave_checkout_clean_without_runner_image(tmp_path, monkeypatch):
    monkeypatch.delenv("TFACTORY_NIX_RUNNER_IMAGE", raising=False)
    proj, lanes = _lane_calls(tmp_path)
    _git_checkout(proj)
    for name, call, _ in lanes:
        assert call() is None, name
        assert _porcelain(proj) == "", (name, _porcelain(proj))


def test_lanes_drop_generated_flake_when_staging_raises(tmp_path, monkeypatch):
    import pytest

    proj, lanes = _lane_calls(tmp_path)
    _git_checkout(proj)
    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", object)
    for name, call, attr in lanes:
        if attr:
            monkeypatch.setattr(f"agents.nix_env.{attr}", _boom)
        # jest: a test file under neither root makes relative_to raise ValueError
        with pytest.raises((RuntimeError, ValueError)):
            call()
        assert not (proj / "flake.nix").exists(), name
        assert not (proj / "flake.lock").exists(), name


def test_tracked_flake_survives_a_raising_lane(tmp_path, monkeypatch):
    import pytest
    from agents.nix_env import run_gotest_lane_via_nix

    proj = tmp_path / "proj"
    proj.mkdir()
    _commit_flake(proj, "{ outputs = _: {}; }\n")
    spec = tmp_path / "spec"
    spec.mkdir()
    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", object)
    monkeypatch.setattr("agents.nix_env._go_module_dir", _boom)
    with pytest.raises(RuntimeError):
        run_gotest_lane_via_nix(spec, proj)
    assert (proj / "flake.nix").exists()


def test_a_refused_python_version_ends_each_lane_with_the_message(
    tmp_path, monkeypatch
):
    """#2077: no crash of the run, and no fall back to another Python."""
    from agents import evaluator
    from agents.stability_runner import StabilityVerdict

    spec, project = tmp_path / "spec", tmp_path / "project"
    (spec / "tests").mkdir(parents=True)
    project.mkdir()
    (project / "app.py").write_text("def one():\n    return 1\n")
    _write_contract(
        spec,
        {
            "language": "python",
            "toolchain": {"python": "3.9"},
            "provisioning": {"method": "nix", "generated": True},
        },
    )
    monkeypatch.setenv("TFACTORY_NIX_RUNNER_IMAGE", "img:latest")
    monkeypatch.delenv("TFACTORY_VERIFY_BACKEND", raising=False)
    ran_elsewhere = []
    monkeypatch.setattr(evaluator, "_host_runner_mode", lambda: True)
    monkeypatch.setattr(
        evaluator, "_run_pytest_on_host", lambda *a, **k: ran_elsewhere.append(a)
    )
    subtasks = [
        {"id": name, "lane": "unit", "files_to_create": [f"tests/test_{name}.py"]}
        for name in ("a", "b")
    ]
    for st in subtasks:
        (spec / st["files_to_create"][0]).write_text(
            "from app import one\n\n\ndef test_one():\n    assert one() == 1\n"
        )
    runner = evaluator._resolve_runner_fn(spec, project)

    for st in subtasks:
        bundle = evaluator._build_signal_bundle(spec, project, st, runner)

        assert bundle.stability.verdict == StabilityVerdict.ERROR
        assert "3.11, 3.12" in bundle.stability.error_message
    assert not ran_elsewhere


def _refused_python(spec: Path, project: Path, monkeypatch) -> list:
    """A Python 3.9 contract with a Nix runner; returns what ran elsewhere."""
    from agents import evaluator

    (spec / "tests").mkdir(parents=True)
    project.mkdir()
    (project / "app.py").write_text("def one():\n    return 1\n")
    _write_contract(
        spec,
        {
            "language": "python",
            "toolchain": {"python": "3.9"},
            "provisioning": {"method": "nix", "generated": True},
        },
    )
    monkeypatch.setenv("TFACTORY_NIX_RUNNER_IMAGE", "img:latest")
    monkeypatch.delenv("TFACTORY_VERIFY_BACKEND", raising=False)
    ran: list = []

    def _elsewhere(*args, **_kwargs):
        ran.append(args)
        raise AssertionError("fell back to another runner")

    monkeypatch.setattr(evaluator, "_host_runner_mode", lambda: True)
    monkeypatch.setattr(evaluator, "_run_pytest_on_host", _elsewhere)
    monkeypatch.setattr(
        evaluator, "_resolve_browser_runner_fn", lambda *a, **k: _elsewhere
    )
    return ran


@pytest.mark.parametrize("lane", ["unit", "api", "browser"])
async def test_the_saved_verdict_names_the_refused_python(tmp_path, monkeypatch, lane):
    """#2077 review: not earlier evidence, not another runner, and say why."""
    from agents import evaluator

    spec, project = tmp_path / "spec", tmp_path / "project"
    ran = _refused_python(spec, project, monkeypatch)
    name = "tests/app.spec.ts" if lane == "browser" else "tests/test_a.py"
    (spec / name).write_text("def test_one():\n    assert True\n")
    (spec / "findings").mkdir()
    (spec / "findings" / "browser_evidence.json").write_text('{"app.spec.ts": true}')
    subtask = {
        "id": "a",
        "lane": lane,
        "status": "completed",
        "files_to_create": [name],
    }
    plan = {"phases": [{"phase": 1, "name": "p", "subtasks": [subtask]}]}
    (spec / "test_plan.json").write_text(json.dumps(plan))
    row = {"test_id": "a", "test_file": name, "verdict": "accept", "reasons": ["ok"]}

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

    async def _resolve(*_a, **_k):
        return _Client()

    async def _judge(_client, _prompt, spec_dir, _verbose):
        doc = {"verdicts": [{**row, "signals_summary": {}}]}
        (spec_dir / "findings" / "verdicts.json").write_text(json.dumps(doc))
        return "complete", "ok", {}

    monkeypatch.setattr(evaluator, "_resolve_evaluator_client", _resolve)
    monkeypatch.setattr(evaluator, "_invoke_session", _judge)
    monkeypatch.setattr(evaluator, "_advance_to_triager", lambda *_: None)

    assert await evaluator.run_evaluator(spec, project)

    [saved] = json.loads((spec / "findings" / "verdicts.json").read_text())["verdicts"]
    assert saved["verdict"] != "accept"
    assert any("3.11, 3.12" in reason for reason in saved["reasons"]), saved
    assert not ran


def test_a_browser_rerun_of_a_refused_python_carries_the_message(tmp_path, monkeypatch):
    from agents import evaluator
    from agents.stability_runner import StabilityVerdict

    spec, project = tmp_path / "spec", tmp_path / "project"
    ran = _refused_python(spec, project, monkeypatch)
    (spec / "tests" / "app.spec.ts").write_text("// rewritten\n")
    subtask = {"id": "a", "lane": "browser", "files_to_create": ["tests/app.spec.ts"]}

    [bundle] = evaluator._rerun_browser_lane(spec, project, [subtask], set())

    assert bundle.stability.verdict == StabilityVerdict.ERROR
    assert "3.11, 3.12" in bundle.stability.error_message
    assert not ran
