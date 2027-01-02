"""The committed environment of an app the Factory built (Factory#4091).

The sandbox here runs the real job script with the real package managers, only without
the Nix shell around it. All packages are local folders, so no test needs a network.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from agents import committed_env, nix_env
from agents.evaluator import run_evaluator
from agents.gen_functional import run_gen_functional
from agents.planner import run_planner
from tools.runners.nix_provisioner import ProvisionError, generate_flake, generate_lock

IMAGE = "registry.example/nix-runner@sha256:" + "a" * 64
MANAGERS = {"python": "uv", "javascript": "npm", "go": "go", "rust": "cargo"}
LOCKS = {
    "python": "uv.lock",
    "javascript": "package-lock.json",
    "go": "go.mod",
    "rust": "Cargo.lock",
}
LANGUAGES = [
    pytest.param(
        lang,
        marks=pytest.mark.skipif(not shutil.which(tool), reason=f"{tool} is missing"),
    )
    for lang, tool in MANAGERS.items()
]

# Each app uses a package from the folder next to it.
APPS = {
    "python": {
        "pyproject.toml": '[project]\nname="app"\nversion="0.1.0"\n'
        'requires-python=">=3.11"\ndependencies=["lib"]\n'
        "[dependency-groups]\ntest=[]\n"
        '[tool.uv.sources]\nlib={path="lib"}\n',
        "app_mod.py": "ANSWER = 42\n",
        "lib/pyproject.toml": '[project]\nname="lib"\nversion="0.1.0"\n'
        'requires-python=">=3.11"\n[tool.uv]\npackage=false\n',
    },
    "javascript": {
        "package.json": '{"name":"app","version":"1.0.0","dependencies":{"lib":"file:./lib"}}',
        "lib/package.json": '{"name":"lib","version":"1.0.0"}',
    },
    "go": {
        "go.mod": "module app\n\ngo 1.21\n\nrequire example.com/lib v0.0.0\n\n"
        "replace example.com/lib => ./.lib\n",
        "app.go": 'package app\n\nimport _ "example.com/lib"\n',
        ".lib/go.mod": "module example.com/lib\n\ngo 1.21\n",
        ".lib/lib.go": "package lib\n",
    },
    "rust": {
        "Cargo.toml": '[package]\nname="app"\nversion="0.1.0"\nedition="2021"\n'
        '[dependencies]\nlib={path="lib"}\n',
        "src/lib.rs": "",
        "lib/Cargo.toml": '[package]\nname="lib"\nversion="0.1.0"\nedition="2021"\n',
        "lib/src/lib.rs": "",
        "new/Cargo.toml": '[package]\nname="new"\nversion="0.1.0"\nedition="2021"\n',
        "new/src/lib.rs": "",
    },
}
LOCK_COMMAND = {
    "python": ["uv", "lock", "--offline", "-q"],
    "javascript": ["npm", "install", "--package-lock-only", "--offline", "--silent"],
    "go": ["go", "mod", "tidy"],
    "rust": ["cargo", "generate-lockfile", "--offline", "-q"],
}
# The project file changes and the lock does not.
OUTDATED = {
    "python": ("pyproject.toml", 'dependencies=["lib"]', "dependencies=[]"),
    "javascript": ("package.json", "file:./lib", "file:./other"),
    "go": ("go.mod", "require example.com/lib v0.0.0\n", ""),
    # cargo accepts an entry too many, it changes no version; one too few it refuses.
    "rust": ("Cargo.toml", 'lib={path="lib"}', 'lib={path="lib"}\nnew={path="new"}'),
}

SAID = {
    "python": "needs to be updated",
    "javascript": "are in sync",
    "go": "diff current/go.mod",
    "rust": "cannot update the lock file",
}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "change", "--allow-empty")
    return _git(repo, "rev-parse", "HEAD")


def _contract(spec: Path, language: str, **provisioning: object) -> dict:
    env = {
        "language": language,
        "provisioning": {"method": "nix", "generated": True, **provisioning},
    }
    (spec / "context").mkdir(parents=True, exist_ok=True)
    (spec / "context" / "task_contract.json").write_text(
        json.dumps({"contract_version": "2", "tfactory": {}, "environment": env})
    )
    return env


def _write(root: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)


def make_app(tmp_path: Path, language: str) -> tuple[Path, Path]:
    """(spec_dir, project_dir) of an app with its flake and locks committed."""
    spec, app = tmp_path / "spec", tmp_path / "app"
    env = _contract(spec, language, committed=True)
    app.mkdir()
    _git(app, "init", "-q")
    _git(app, "config", "user.email", "t@example.com")
    _git(app, "config", "user.name", "t")
    _write(app, APPS[language])
    # AIFactory may put a comment above it: the text is never compared.
    (app / "flake.nix").write_text("# the app's own shell\n" + generate_flake(env))
    (app / "flake.lock").write_text(generate_lock() or "")
    subprocess.run(LOCK_COMMAND[language], cwd=app, check=True, env=_tool_env())
    _commit(app)
    return spec, app


def _tool_env() -> dict[str, str]:
    return {
        **os.environ,
        "UV_PYTHON_DOWNLOADS": "never",
        "UV_OFFLINE": "1",
        "npm_config_offline": "true",
        "CARGO_NET_OFFLINE": "true",
        "GOTOOLCHAIN": "local",
        "GOFLAGS": "",
        "GOPROXY": "off",
    }


class LocalJob:
    """Runs a job's script here. Like the real sandbox it needs a loop of its own."""

    def __init__(self, tmp_path: Path, output: str | None = None):
        self.tmp, self.output = tmp_path, output
        self.jobs: list[str] = []
        self.trees: list[set[str]] = []
        self.scripts: list[str] = []

    def run(self, commands, *, workdir=None, timeout=0):
        async def job() -> SimpleNamespace:
            return self._run(commands, Path(workdir))

        return asyncio.run(job())

    def _run(self, commands: list[str], work: Path) -> SimpleNamespace:
        self.jobs += commands
        self.trees.append(
            {p.relative_to(work).as_posix() for p in work.rglob("*") if p.is_file()}
        )
        script = work / nix_env._JOB_SCRIPT
        self.scripts.append(script.read_text())
        if self.output is not None:
            return SimpleNamespace(stdout=self.output, stderr="", returncode=0)
        text = script.read_text().replace("/work", str(work))
        script.write_text(text.replace("/tmp/tf_", f"{self.tmp}/tf_"))
        res = subprocess.run(
            ["bash", str(script)],
            capture_output=True,
            text=True,
            check=False,
            env=_tool_env(),
        )
        return SimpleNamespace(
            stdout=res.stdout + res.stderr, stderr="", returncode=res.returncode
        )


@pytest.fixture
def job(tmp_path, monkeypatch):
    sandbox = LocalJob(tmp_path)
    monkeypatch.setenv("TFACTORY_NIX_RUNNER_IMAGE", IMAGE)
    monkeypatch.delenv("TFACTORY_VERIFY_BACKEND", raising=False)
    monkeypatch.setattr(nix_env, "nix_runner_from_env", lambda: sandbox)
    return sandbox


def _status(spec: Path) -> dict:
    return json.loads((spec / "status.json").read_text())


def _stopped(spec: Path, app: Path) -> str:
    """The message of a stop; there is no record of a success beside it."""
    assert committed_env.halt_if_not_reproducible(spec, app) is True
    status = _status(spec)
    assert (status["status"], status["phase"]) == ("failed", "committed_env")
    assert committed_env.read_record(spec) is None
    return status["planner_error"]


@pytest.mark.parametrize("language", LANGUAGES)
def test_a_good_app_passes_once_per_commit(tmp_path, job, language):
    spec, app = make_app(tmp_path, language)
    (app / "scratch.txt").write_text("untracked\n")
    assert committed_env.halt_if_not_reproducible(spec, app) is False
    record = committed_env.read_record(spec)
    assert record["commit"] == _git(app, "rev-parse", "HEAD")
    assert record["image"] == IMAGE
    assert {"flake.nix", "flake.lock", LOCKS[language]} <= set(record["files"])
    assert all(len(digest) == 64 for digest in record["files"].values())
    assert "--no-update-lock-file" in job.jobs[0]
    assert "scratch.txt" not in job.trees[0]  # the commit, not the checkout

    assert committed_env.halt_if_not_reproducible(spec, app) is False
    assert len(job.jobs) == 1
    _commit(app)
    assert committed_env.halt_if_not_reproducible(spec, app) is False
    assert len(job.jobs) == 2
    assert not list(tmp_path.glob("_nixrun-*"))


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize("which", ["flake.nix", "flake.lock", "language"])
def test_a_missing_file_stops_before_any_job(tmp_path, job, language, which):
    spec, app = make_app(tmp_path, language)
    name = LOCKS[language] if which == "language" else which
    (app / name).unlink()
    _commit(app)
    message = _stopped(spec, app)
    assert f"{name} is missing" in message
    assert job.jobs == []


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize("which", ["flake.nix", "flake.lock", "language"])
def test_an_untracked_file_stops_before_any_job(tmp_path, job, language, which):
    spec, app = make_app(tmp_path, language)
    name = LOCKS[language] if which == "language" else which
    _git(app, "rm", "-q", "--cached", name)
    _git(app, "commit", "-qm", "untrack")
    message = _stopped(spec, app)
    assert f"{name} is not in git" in message
    assert job.jobs == []


@pytest.mark.parametrize("language", LANGUAGES)
def test_an_outdated_lock_stops_and_installs_nothing(tmp_path, job, language):
    spec, app = make_app(tmp_path, language)
    name, old, new = OUTDATED[language]
    text = (app / name).read_text()
    assert old in text
    (app / name).write_text(text.replace(old, new))
    _commit(app)
    message = _stopped(spec, app)
    assert f"{LOCKS[language]} is out of date" in message
    assert SAID[language] in message  # not the help text after it
    assert not list(tmp_path.glob("tf_app_env/**/*.dist-info"))


def test_a_changed_or_linked_lock_stops(tmp_path, job):
    spec, app = make_app(tmp_path, "python")
    (app / "uv.lock").write_text("# edited\n")
    assert "uv.lock differs from the commit" in _stopped(spec, app)
    (app / "uv.lock").unlink()
    (app / "uv.lock").symlink_to("/etc/hostname")
    assert "uv.lock is a symbolic link" in _stopped(spec, app)
    _commit(app)
    assert "uv.lock is a symbolic link" in _stopped(spec, app)
    assert job.jobs == []


def test_the_shell_itself_can_fail(tmp_path, job):
    spec, app = make_app(tmp_path, "python")
    job.output = "error: cannot update the lock file of flake because --no-update-lock-file was used"
    assert "flake.lock is out of date" in _stopped(spec, app)
    job.output = (
        "error: unable to download 'https://cache.nixos.org/x': Could not resolve host"
    )
    message = _stopped(spec, app)
    assert "could not be reached" in message and "out of date" not in message
    job.output = "error: attribute 'pythn' missing"
    message = _stopped(spec, app)
    assert "flake.nix" in message and "pythn" in message
    job.output = "[kube-sandbox] lane pack failed: x\n__TF_LANE_NOT_COLLECTED__"
    message = _stopped(spec, app)
    assert "did not run" in message and "out of date" not in message


def test_an_index_that_does_not_answer_is_not_an_outdated_lock(tmp_path, job):
    spec, app = make_app(tmp_path, "python")
    job.output = (
        "__TF_ENV_ENTERED__\nerror: Failed to fetch: `https://pypi.org/simple/x/`\n"
        "  Caused by: dns error\n__TF_ENV_EXIT=2\n"
    )
    message = _stopped(spec, app)
    assert "could not be reached" in message and "out of date" not in message


def test_test_groups_of_python_are_installed(tmp_path, job):
    spec, app = make_app(tmp_path, "python")
    assert committed_env.halt_if_not_reproducible(spec, app) is False
    assert "uv sync --locked --all-extras --group test\n" in job.scripts[0]


def test_the_lock_is_beside_the_topmost_project_file(tmp_path, job):
    spec, app = make_app(tmp_path, "javascript")
    lock = (app / "package-lock.json").read_text()
    for folder in ("node_modules/a", "dist", ".hidden", "b/web", "web", "zoo"):
        _write(app, {f"{folder}/package.json": "{}"})
    (app / "package.json").unlink()
    (app / "package-lock.json").unlink()
    shutil.rmtree(app / "lib")
    _git(app, "add", "-Af")
    _commit(app)
    assert "web/package-lock.json is missing" in _stopped(spec, app)
    _write(app, {"web/package-lock.json": lock, "svc/pyproject.toml": "[project]\n"})
    _commit(app)
    env = committed_env.verify_files(spec, app)
    assert env.folder == "web"
    assert env.not_locked == ["svc/pyproject.toml"]


def test_a_go_project_reaches_a_folder_outside_its_own(tmp_path, job):
    spec, app = make_app(tmp_path, "go")
    (app / "svc").mkdir()
    for name in ("go.mod", "app.go"):
        (app / name).rename(app / "svc" / name)
    mod = app / "svc" / "go.mod"
    mod.write_text(mod.read_text().replace("./.lib", "../shared/lib"))
    (app / "shared").mkdir()
    (app / ".lib").rename(app / "shared" / "lib")
    _commit(app)
    assert committed_env.halt_if_not_reproducible(spec, app) is False


def test_a_missing_go_sum_is_named(tmp_path, job):
    spec, app = make_app(tmp_path, "go")
    job.output = (
        "__TF_ENV_ENTERED__\ndiff current/go.sum tidy/go.sum\n--- current/go.sum\n"
        "__TF_ENV_EXIT=1\n"
    )
    assert "go.sum is out of date" in _stopped(spec, app)
    (app / "go.sum").write_text("x\n")
    assert "go.sum is not in git" in _stopped(spec, app)


@pytest.mark.parametrize("step", ["command", "docker"])
def test_a_build_step_is_refused(tmp_path, job, step):
    spec, app = make_app(tmp_path, "python")
    (spec / "context" / "tfactory_yml.json").write_text(
        json.dumps({"build": [{"type": step}]})
    )
    assert ".tfactory.yml" in _stopped(spec, app)
    assert job.jobs == []


@pytest.mark.parametrize("backend", ["host", "docker"])
def test_no_other_runner_takes_over(tmp_path, job, monkeypatch, backend):
    spec, app = make_app(tmp_path, "python")
    monkeypatch.setenv("TFACTORY_VERIFY_BACKEND", backend)
    assert backend in _stopped(spec, app)
    monkeypatch.delenv("TFACTORY_VERIFY_BACKEND")
    monkeypatch.setattr(nix_env, "nix_runner_from_env", lambda: None)
    assert "TFACTORY_NIX_RUNNER_IMAGE" in _stopped(spec, app)


def test_a_language_without_a_lock_is_refused(tmp_path, job):
    spec, app = make_app(tmp_path, "python")
    _contract(spec, "java", committed=True)
    assert "java" in _stopped(spec, app)


def test_a_failure_removes_an_earlier_success(tmp_path, job):
    spec, app = make_app(tmp_path, "python")
    assert committed_env.halt_if_not_reproducible(spec, app) is False
    (app / "uv.lock").unlink()
    _stopped(spec, app)


def test_another_image_is_checked_again(tmp_path, job, monkeypatch):
    spec, app = make_app(tmp_path, "python")
    assert committed_env.halt_if_not_reproducible(spec, app) is False
    monkeypatch.setenv("TFACTORY_NIX_RUNNER_IMAGE", "other:1")
    assert committed_env.halt_if_not_reproducible(spec, app) is False
    assert len(job.jobs) == 2


@pytest.mark.parametrize("stage", [run_planner, run_gen_functional, run_evaluator])
async def test_every_stage_stops_on_its_own(tmp_path, job, stage):
    """Also a stage started without the planner; the sandbox needs its own loop."""
    spec, app = make_app(tmp_path, "python")
    name, old, new = OUTDATED["python"]
    (app / name).write_text((app / name).read_text().replace(old, new))
    _commit(app)
    assert await stage(spec, app) is False
    status = _status(spec)
    assert (status["status"], status["phase"]) == ("failed", "committed_env")
    assert "uv.lock is out of date" in status["planner_error"]
    assert len(job.jobs) == 1


@pytest.mark.parametrize("stage", [run_planner, run_gen_functional, run_evaluator])
@pytest.mark.parametrize(
    "provisioning", [{"method": "nix"}, {"method": "nix", "committed": False}, "nix"]
)
async def test_without_the_switch_no_stage_checks_anything(
    tmp_path, monkeypatch, stage, provisioning
):
    """No Nix runner, no locks: the stage goes on to its own first step."""
    spec, app = tmp_path / "spec", tmp_path / "app"
    app.mkdir()
    _contract(spec, "python")
    contract = spec / "context" / "task_contract.json"
    doc = json.loads(contract.read_text())
    doc["environment"]["provisioning"] = provisioning
    contract.write_text(json.dumps(doc))
    monkeypatch.delenv("TFACTORY_NIX_RUNNER_IMAGE", raising=False)

    def _no_job():
        raise AssertionError("no sandbox may be asked for")

    class ReachedError(Exception):
        pass

    def _reached(*_args: object) -> bool:
        raise ReachedError

    monkeypatch.setattr(nix_env, "nix_runner_from_env", _no_job)
    monkeypatch.setattr("agents.services_gate.halt_if_services_declared", _reached)
    with pytest.raises(ReachedError):
        await stage(spec, app)
    assert not (spec / "context" / "committed_env.json").exists()


def test_no_lane_writes_a_flake(tmp_path, job):
    spec, app = make_app(tmp_path, "python")
    before = {p: (app / p).read_bytes() for p in ("flake.nix", "flake.lock")}
    # Also with another manifest: a lane that brings its own, or a fallback.
    for env in (None, nix_env.go_environment(spec), nix_env._JEST_FALLBACK_ENV):
        plan = nix_env.materialize_flake(spec, app, env=env, regenerate_generated=True)
        assert plan is not None and plan.generated is False
        nix_env._drop_generated_flake(plan)
    assert before == {p: (app / p).read_bytes() for p in before}
    with pytest.raises(ProvisionError, match="java"):
        nix_env.materialize_flake(spec, app, env=nix_env.java_environment(spec))
    (app / "flake.lock").write_text("{}")
    with pytest.raises(ProvisionError, match="flake.lock differs"):
        nix_env.materialize_flake(spec, app)


def test_a_copy_without_git_is_compared_with_its_owner(tmp_path, job):
    spec, app = make_app(tmp_path, "python")
    copy = tmp_path / "copy"
    shutil.copytree(app, copy, ignore=shutil.ignore_patterns(".git"))
    assert nix_env.materialize_flake(spec, copy, owner_dir=app).flake_dir == copy
    (copy / "uv.lock").write_text("x")
    with pytest.raises(ProvisionError, match="uv.lock differs"):
        nix_env.materialize_flake(spec, copy, owner_dir=app)
