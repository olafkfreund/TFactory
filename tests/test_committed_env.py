"""The committed environment of an app the Factory built (Factory#4091).

The sandbox here runs the real job script with the real package managers, only without
the Nix shell around it. All packages are local folders, so no test needs a network.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
from agents import committed_env, evaluator, nix_env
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


def is_check(script: str) -> bool:
    """The check's own job, not one of a lane."""
    return script.endswith(f"echo {getattr(committed_env, '_EXIT', '?')}$?\n")


def _script(commands: list[str], work: Path) -> Path:
    return work / commands[0].rsplit("bash /work/", 1)[1]


class LocalJob:
    """Runs a job's script here. Like the real sandbox it needs a loop of its own."""

    def __init__(self, tmp_path: Path, output: str | None = None):
        self.tmp, self.output = tmp_path, output
        self.jobs: list[str] = []
        self.trees: list[set[str]] = []
        self.scripts: list[str] = []
        # What a lane's job prints; the check itself always runs for real.
        self.lane: Callable[[Path, str], str] | None = None

    def run(self, commands, *, workdir=None, timeout=0):
        async def job() -> SimpleNamespace:
            return self._run(commands, Path(workdir))

        script = _script(commands, Path(workdir)).read_text()
        if not is_check(script):
            # The evaluator calls its lanes on the loop; the real sandbox takes a
            # thread for those. The check itself gets no such help.
            with ThreadPoolExecutor(1) as pool:
                return pool.submit(asyncio.run, job()).result()
        return asyncio.run(job())

    def _run(self, commands: list[str], work: Path) -> SimpleNamespace:
        self.jobs += commands
        self.trees.append(
            {p.relative_to(work).as_posix() for p in work.rglob("*") if p.is_file()}
        )
        script = _script(commands, work)
        self.scripts.append(script.read_text())
        if self.lane and not is_check(self.scripts[-1]):
            return SimpleNamespace(
                stdout=self.lane(work, self.scripts[-1]), stderr="", returncode=0
            )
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


# ── What is tested: the commit, and nothing beside it ────────────────────

PASSED = "".join(f"__PYTEST_RUN={i}\n1 passed\n__PYTEST_EXIT=0\n" for i in (1, 2, 3))


def _plan(spec: Path, language: str, framework: str, test: str) -> None:
    subtask = {
        "id": "st0",
        "description": "d",
        "status": "completed",
        "lane": "unit",
        "language": language,
        "framework": framework,
        "target": "x",
        "rationale": "AC#1",
        "files_to_create": [test],
    }
    _write(
        spec,
        {
            test: "def test_x():\n    assert 1 == 1\n",
            "findings/.keep": "",
            "test_plan.json": json.dumps(
                {"phases": [{"id": 1, "subtasks": [subtask]}]}
            ),
        },
    )


def _judge(monkeypatch, triaged: list[Path]) -> None:
    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

    async def client(*_args, **_kwargs):
        return Client()

    async def session(_client, _prompt, spec, _verbose):
        row = {"test_id": "st0", "test_file": "t", "verdict": "accept"}
        row |= {"reasons": ["ok"], "signals_summary": {}, "semantic_relevance": "high"}
        doc = {"evaluator_version": "1", "mode": "initial", "verdicts": [row]}
        (spec / "findings" / "verdicts.json").write_text(json.dumps(doc))
        return "complete", "ok", {}

    monkeypatch.setattr(evaluator, "_resolve_evaluator_client", client)
    monkeypatch.setattr(evaluator, "_invoke_session", session)
    monkeypatch.setattr(
        "agents.triager.schedule_triager",
        lambda _spec, project, mode="initial": triaged.append(project),
    )


async def test_the_lanes_test_the_commit_and_triage_keeps_the_worktree(
    tmp_path, job, monkeypatch
):
    spec, app = make_app(tmp_path, "python")
    _plan(spec, "python", "pytest", "tests/test_x.py")
    (app / "app_mod.py").write_text("ANSWER = 0  # never committed\n")
    (app / "scratch.txt").write_text("untracked\n")
    seen: list[str] = []

    def lane(work: Path, _script: str) -> str:
        assert not (work / "scratch.txt").exists()
        seen.append((work / "app_mod.py").read_text())
        return PASSED

    job.lane = lane
    triaged: list[Path] = []
    _judge(monkeypatch, triaged)
    assert await run_evaluator(spec, app) is True, _status(spec)
    assert seen and set(seen) == {"ANSWER = 42\n"}
    assert triaged == [app]
    assert (app / "app_mod.py").read_text().startswith("ANSWER = 0")
    assert _git(app, "worktree", "list").count("\n") == 0
    assert not list(tmp_path.glob("_nixrun-*"))


async def test_a_snapshot_that_cannot_be_made_stops(tmp_path, job):
    spec, app = make_app(tmp_path, "python")
    _plan(spec, "python", "pytest", "tests/test_x.py")
    (app / "outside").symlink_to("/etc/hostname")
    _commit(app)
    assert await run_evaluator(spec, app) is False
    assert "outside" in _status(spec)["planner_error"]
    assert _status(spec)["phase"] == "committed_env"
    assert not list(tmp_path.glob("_nixrun-*"))


def test_without_the_switch_the_lanes_get_the_same_folder(tmp_path):
    spec, app = tmp_path / "spec", tmp_path / "app"
    _contract(spec, "python")
    with committed_env.verified_checkout(spec, app) as folder:
        assert folder is app


def test_the_deploy_lane_does_not_write_in_the_worktree(tmp_path, job, monkeypatch):
    from agents.deploy_lane import maybe_run_deploy_lane

    spec, app = make_app(tmp_path, "python")
    contract = spec / "context" / "task_contract.json"
    doc = json.loads(contract.read_text()) | {"deployment": {"risk_class": "high"}}
    contract.write_text(json.dumps(doc))
    assert committed_env.halt_if_not_reproducible(spec, app) is False
    (app / "main.tf").write_text("# committed after the check\n")
    _commit(app)
    seen: list[Path] = []

    def lane(project: Path, **_kwargs: object):
        seen.append(project)
        assert not (project / "main.tf").exists() and not (project / ".git").exists()
        return SimpleNamespace(verification={"achieved": "VAL-1"})

    monkeypatch.setattr(nix_env, "run_deploy_lane_via_nix", lane)
    assert maybe_run_deploy_lane(spec, app) == {"achieved": "VAL-1"}
    assert seen and seen != [app]
    assert not seen[0].exists()


def test_the_regression_lane_tests_a_commit(tmp_path, job):
    from agents.regression.corpus import CorpusEntry
    from agents.regression.nix_runner import NixJobRunner

    spec, app = make_app(tmp_path, "python")
    _write(app, {"tests/test_old.py": "def test_x(): pass\n"})
    _commit(app)
    (app / "scratch.txt").write_text("untracked\n")
    trees: list[bool] = []

    def lane(work: Path, _script: str) -> str:
        trees.append((work / "scratch.txt").exists())
        return "1 passed\n__PYTEST_EXIT=0\n"

    job.lane = lane
    entry = CorpusEntry("t", "tests/test_old.py", "pytest", "unit", "python")
    assert NixJobRunner(spec, app).run(entry).status.value == "passed"
    assert trees == [False]


# ── No other runner, no other folder ─────────────────────────────────────


@pytest.mark.parametrize("lane", ["pytest", "browser", "jest"])
def test_docker_and_the_host_never_take_over(tmp_path, job, monkeypatch, lane):
    """The refusal starts with "not run", so it is not graded as a failed test."""
    spec, app = make_app(tmp_path, "python")
    test = spec / "tests" / "test_x.py"
    _write(spec, {"tests/test_x.py": "def test_x(): pass\n"})
    monkeypatch.setattr(
        "tools.runners.docker_runner.DockerRunner.run",
        lambda *_a, **_k: pytest.fail("docker ran"),
    )
    monkeypatch.setattr(
        evaluator, "_run_pytest_on_host", lambda *_a: pytest.fail("host")
    )
    monkeypatch.setattr(evaluator, "run_pytest_lane_via_nix", lambda *_a, **_k: None)
    monkeypatch.setattr(evaluator, "run_jest_lane_via_nix", lambda *_a, **_k: None)
    runner = {
        "pytest": lambda: evaluator._resolve_runner_fn(spec, app),
        "browser": lambda: evaluator._resolve_browser_runner_fn(
            "http://x", spec_dir=spec
        ),
        "jest": lambda: evaluator._resolve_jest_runner_fn(spec_dir=spec),
    }[lane]()
    with pytest.raises(committed_env.CommittedEnvError, match="^not run: .*flake.nix"):
        runner(test, app, 0)


def test_the_app_is_not_started_on_the_host(tmp_path, job, monkeypatch):
    spec, app = make_app(tmp_path, "python")
    monkeypatch.setenv("TFACTORY_VERIFY_BACKEND", "host")
    monkeypatch.setattr(
        evaluator, "detect_serve_command", lambda *_a, **_k: pytest.fail("host")
    )
    subtask = {"id": "a", "lane": "api"}
    assert (
        evaluator._maybe_self_serve_api_bundle(spec, app, subtask, None, None) is None
    )


def test_the_equivalence_lane_is_reported_as_not_run(tmp_path, job, monkeypatch):
    spec, app = make_app(tmp_path, "python")
    contract = spec / "context" / "task_contract.json"
    doc = json.loads(contract.read_text())
    doc["tfactory"] = {"equivalence": {"entry": "x"}}
    contract.write_text(json.dumps(doc))
    monkeypatch.setenv("TFACTORY_EQUIVALENCE_LANE", "1")
    monkeypatch.setattr(
        "agents.equivalence_lane.run_from_spec", lambda *_a: pytest.fail("it ran")
    )
    said: list[tuple[str, str]] = []
    monkeypatch.setattr(
        evaluator,
        "_record_equivalence_not_measured",
        lambda _spec, reason, verdict: said.append((verdict, reason)),
    )
    evaluator._maybe_run_equivalence_lane(spec, app)
    assert said[0][0] == "not_run" and "flake.nix" in said[0][1]


@pytest.mark.parametrize("language", ["go", "rust", "javascript"])
def test_a_module_outside_the_folder_of_the_lock_is_refused(tmp_path, job, language):
    from agents.nix_rust_lane import run_cargo_lane_via_nix

    spec, app = make_app(tmp_path, language)
    manifest = committed_env._LANGUAGES[language].manifest
    other = {"go": "module b\n", "rust": '[package]\nname="b"\n', "javascript": "{}"}
    _write(app, {f"tool/{manifest}": other[language], "tool/a.test.js": ""})
    _commit(app)
    job.lane = lambda *_a: pytest.fail("the lane ran")
    with pytest.raises(
        committed_env.CommittedEnvError, match="^not run: .*tool"
    ) as exc:
        if language == "go":
            nix_env.run_gotest_lane_via_nix(spec, app, hint=Path("tool/a_test.go"))
        elif language == "rust":
            run_cargo_lane_via_nix(spec, app, hint=Path("tool/tests/a.rs"))
        else:
            nix_env.run_jest_lane_via_nix(app / "tool/a.test.js", app, spec)
    assert LOCKS[language] in str(exc.value)
    assert not (app / nix_env._JOB_SCRIPT).exists()


WORKSPACES = [
    (["web"], True),
    (["./web/"], True),
    (["pkg/*", "w*"], True),
    ({"packages": ["**"]}, True),
    (["*/web"], False),
    (["*", "!web"], False),
    ([], False),
    (None, False),
]


@pytest.mark.parametrize(("patterns", "allowed"), WORKSPACES)
def test_only_a_real_workspace_is_allowed(tmp_path, job, patterns, allowed):
    """A path in the lock is not enough: the `file:` dependency lib has one as well."""
    spec, app = make_app(tmp_path, "javascript")
    lock = json.loads((app / "package-lock.json").read_text())
    lock["packages"][""]["workspaces"] = patterns
    lock["packages"]["web"] = {"version": "1.0.0"}
    lock["packages"]["node_modules/web"] = {"resolved": "web", "link": True}
    (app / "package-lock.json").write_text(json.dumps(lock))
    _commit(app)
    env = committed_env.verify_files(spec, app)
    committed_env.require_folder(env, app, "javascript", ".")
    # Another language is not locked, so it is not this rule's business.
    committed_env.require_folder(env, app, "go", "elsewhere")
    for folder, good in (
        ("web", allowed),
        ("lib", patterns in ({"packages": ["**"]}, ["*", "!web"])),
    ):
        if good:
            committed_env.require_folder(env, app, "javascript", folder)
        else:
            with pytest.raises(ProvisionError, match="^not run: .*outside"):
                committed_env.require_folder(env, app, "javascript", folder)
    # Under `workspaces`, but npm did not link it.
    lock["packages"].pop("node_modules/web")
    (app / "package-lock.json").write_text(json.dumps(lock))
    with pytest.raises(ProvisionError, match="^not run: .*outside"):
        committed_env.require_folder(env, app, "javascript", "web")


def test_two_npm_locks_are_refused(tmp_path, job):
    """npm reads the other one when both are there."""
    spec, app = make_app(tmp_path, "javascript")
    shutil.copy(app / "package-lock.json", app / "npm-shrinkwrap.json")
    message = _stopped(spec, app)  # also when it is not in git
    assert "npm-shrinkwrap.json" in message and "package-lock.json" in message
    _commit(app)
    message = _stopped(spec, app)
    assert "npm-shrinkwrap.json" in message and "package-lock.json" in message
    assert job.jobs == []


def test_a_lane_that_cannot_use_the_flake_is_not_a_failed_test(tmp_path, job):
    spec, app = make_app(tmp_path, "python")
    (app / "uv.lock").write_text("x")
    with pytest.raises(ProvisionError, match="^not run: uv.lock differs"):
        nix_env.materialize_flake(spec, app)


# ── What each lane installs ──────────────────────────────────────────────

LANES = {
    "pytest": ("python", "tests/test_x.py", "__PYTEST_EXIT=0\n"),
    "browser": ("javascript", "tests/x.spec.ts", "__PYTEST_EXIT=0\n"),
    "evidence": ("javascript", "tests/x.spec.ts", "__TF_ENV_READY__\n"),
    "jest": ("javascript", "tests/x.test.ts", "__PYTEST_EXIT=0\n"),
    "vitest": ("javascript", "tests/x.test.ts", "__PYTEST_EXIT=0\n"),
    "go": ("go", "x_test.go", "__GOTEST_EXIT=0\n"),
    "rust": ("rust", "tests/x.rs", "__CARGO_EXIT=0\n"),
    "bats": ("python", "tests/x.bats", "__TF_JOB_STARTED__\n__BATS_EXIT=0\n"),
}


def run_lane(lane: str, spec: Path, app: Path, job: LocalJob) -> tuple[str, str]:
    """(command, script) of the lane's last job."""
    from agents.nix_rust_lane import run_cargo_lane_via_nix
    from agents.nix_shell_lane import run_bats_lane_via_nix

    _language, name, printed = LANES[lane]
    _write(spec, {name: ""})
    test = spec / name
    if job.lane is None:
        job.lane = lambda *_a: printed
    runs = {
        "pytest": lambda: nix_env.run_pytest_lane_via_nix(spec, app, test),
        "browser": lambda: nix_env.run_pytest_lane_via_nix(
            spec, app, test, lane="browser"
        ),
        "evidence": lambda: nix_env.run_browser_evidence(spec, app),
        "jest": lambda: nix_env.run_jest_lane_via_nix(
            test, app, spec, framework="jest"
        ),
        "vitest": lambda: nix_env.run_jest_lane_via_nix(
            test, app, spec, framework="vitest"
        ),
        "go": lambda: nix_env.run_gotest_lane_via_nix(spec, app),
        "rust": lambda: run_cargo_lane_via_nix(spec, app),
        "bats": lambda: run_bats_lane_via_nix(spec, app),
    }
    runs[lane]()
    return job.jobs[-1], job.scripts[-1]


# SHA-256 of command and script before Factory#4091. A lane that is changed on
# purpose gets a new value here.
BEFORE = {
    "pytest": "a94b06c4a2964e2f",
    "browser": "be5d6025d89fcc41",
    "evidence": "f3a45fe43318323d",
    "jest": "47e1c75533db50aa",
    "vitest": "b722a639591f7d5a",
    "go": "05bb7bc0d33d7018",
    "rust": "f042c0d7377d0ef8",
    "bats": "b57df45afa9a9121",
}


def _fingerprint(lane: str, tmp_path: Path, job: LocalJob) -> str:
    spec, app = tmp_path / "spec", tmp_path / "app"
    _contract(spec, LANES[lane][0])
    files = APPS[LANES[lane][0]] | {"requirements.txt": "x==1\n"}
    _write(app, files)
    command, script = run_lane(lane, spec, app, job)
    script = re.sub(r"shots-[0-9a-f]{8}", "shots", script)  # a new name each run
    return hashlib.sha256(f"{command}\n{script}".encode()).hexdigest()[:16]


@pytest.mark.parametrize("lane", LANES)
def test_without_the_switch_the_job_is_the_same_as_before(tmp_path, job, lane):
    assert _fingerprint(lane, tmp_path, job) == BEFORE[lane]


INSTALL = {
    "python": "uv sync --locked --all-extras --group test",
    "javascript": "npm ci",
    "go": "go mod verify",
    "rust": "cargo fetch --locked",
}


@pytest.mark.parametrize("lane", LANES)
def test_every_lane_installs_from_the_lock(tmp_path, job, lane):
    language = LANES[lane][0]
    spec, app = make_app(tmp_path, language)
    shutil.rmtree(app / "node_modules", ignore_errors=True)
    before = {p: p.read_bytes() for p in app.rglob("*") if p.is_file()}
    command, script = run_lane(lane, spec, app, job)
    assert "nix develop path:/work#default --no-update-lock-file" in command
    assert script.count(INSTALL[language]) == 1
    assert "pip install -q --target" not in script
    after = {p: p.read_bytes() for p in app.rglob("*") if p.is_file()}
    after = {p: text for p, text in after.items() if p.parent.name[:4] != ".tf_"}
    assert before == after


def test_the_tools_of_tfactory_stay_outside_the_app(tmp_path, job):
    spec, app = make_app(tmp_path, "go")
    command, script = run_lane("go", spec, app, job)
    assert command.startswith("nix shell github:NixOS/nixpkgs/")
    assert "#gotestsum" in command and "#gocover-cobertura" in command
    assert "export GOFLAGS=-mod=readonly" in script


def test_bats_gets_its_tools_from_outside(tmp_path, job):
    spec, app = make_app(tmp_path, "python")
    command, _script = run_lane("bats", spec, app, job)
    assert "#bats" in command and "#shellcheck" in command


def test_cargo_tests_with_the_lock(tmp_path, job):
    spec, app = make_app(tmp_path, "rust")
    _command, script = run_lane("rust", spec, app, job)
    assert "cargo test --locked --workspace" in script


def test_python_helpers_never_move_the_apps_versions(tmp_path, job):
    spec, app = make_app(tmp_path, "python")
    _command, script = run_lane("pytest", spec, app, job)
    assert "uv pip freeze" in script
    assert "-c /tmp/tf_app.txt --exclude-newer 20" in script
    # Installed before the project's own folders can shadow a build tool.
    assert script.index("uv sync") < script.index("export PYTHONPATH")


def test_a_second_language_installs_as_today(tmp_path, job):
    """A Python plan: npm packages in the same repository are not locked."""
    spec, app = make_app(tmp_path, "python")
    _write(app, {"package.json": "{}"})
    _commit(app)
    _command, script = run_lane("jest", spec, app, job)
    assert "npm install --no-save" in script
    assert "npm ci" not in script and "uv sync" not in script


@pytest.mark.parametrize("own", [True, False])
def test_jest_is_the_apps_own_or_outside_it(tmp_path, job, own):
    spec, app = make_app(tmp_path, "javascript")
    lock = json.loads((app / "package-lock.json").read_text())
    if own:
        lock["packages"] |= {f"node_modules/{p}": {} for p in ("jest", "ts-jest")}
    (app / "package-lock.json").write_text(json.dumps(lock))
    _commit(app)
    configs: list[str] = []

    def lane(work: Path, _script: str) -> str:
        configs.extend(p.read_text() for p in work.glob("_tf_jest*"))
        return "__PYTEST_EXIT=0\n"

    job.lane = lane
    _command, script = run_lane("jest", spec, app, job)
    assert ("cd /tmp/tf_jest" in script) is not own
    assert ("/tmp/tf_jest/node_modules/ts-jest" in configs[0]) is not own


@pytest.mark.parametrize("lane", LANES)
@pytest.mark.parametrize("broken", ["install", "shell"])
def test_a_failed_install_is_not_a_failed_test(tmp_path, job, lane, broken):
    language = LANES[lane][0]
    spec, app = make_app(tmp_path, language)
    (spec / "findings").mkdir()
    job.lane = lambda *_a: (
        "__TF_JOB_STARTED__\n__TF_ENV_ENTERED__\nno space left\n__TF_ENV_EXIT=1\n"
        if broken == "install"
        else "error: attribute 'x' missing\n"
    )
    said = "no space left" if broken == "install" else "attribute 'x' missing"
    with pytest.raises(committed_env.CommittedEnvError, match=f"^not run: .*{said}"):
        run_lane(lane, spec, app, job)
    if lane == "evidence":
        kept = (spec / "findings" / nix_env.BROWSER_NOT_RUN).read_text()
        assert kept.startswith("not run: ")


@pytest.mark.parametrize("lane", LANES)
def test_only_a_finished_install_makes_a_lost_result_a_failure(tmp_path, job, lane):
    """The job can die in the middle of the install: that says nothing of the app."""
    spec, app = make_app(tmp_path, LANES[lane][0])
    (spec / "findings").mkdir()
    started = "__TF_JOB_STARTED__\n__TF_ENV_ENTERED__\n"
    for lost in ("killed\n", "killed\n__TF_LANE_NOT_COLLECTED__"):
        job.lane = lambda *_a, lost=lost: started + lost
        with pytest.raises(committed_env.CommittedEnvError, match="^not run: "):
            run_lane(lane, spec, app, job)
        job.lane = lambda *_a, lost=lost: started + "__TF_ENV_READY__\n" + lost
        if lane == "vitest":  # says itself that vitest ran no test
            with pytest.raises(RuntimeError, match="vitest ran no test"):
                run_lane(lane, spec, app, job)
        else:
            run_lane(lane, spec, app, job)


def test_a_job_that_never_ran_is_reported_as_today(tmp_path, job):
    spec, app = make_app(tmp_path, "python")
    job.lane = lambda *_a: (
        "[kube-sandbox] lane pack failed: x\n__TF_LANE_NOT_COLLECTED__"
    )
    run_lane("pytest", spec, app, job)


@pytest.mark.parametrize("lane", LANES)
def test_ready_is_said_after_everything_is_installed(tmp_path, job, lane):
    spec, app = make_app(tmp_path, LANES[lane][0])
    _command, script = run_lane(lane, spec, app, job)
    ready = script.index("echo __TF_ENV_READY__")
    assert script.index(INSTALL[LANES[lane][0]]) < ready
    assert script.rfind("/tmp/tf_install.log") < ready


# ── The snapshot: the blobs of the commit, and nothing git does to them ──


def _spoil(app: Path) -> None:
    """Everything that makes a checkout or an archive differ from the commit."""
    _write(
        app,
        {
            ".gitattributes": "app_mod.py export-ignore\nversion.txt export-subst\n"
            "raw.txt filter=shout\neol.txt text eol=crlf\n",
            "version.txt": "$Format:%H$\n",
            "raw.txt": "raw\n",
            "eol.txt": "a\nb\n",
            "run.sh": "#!/bin/sh\n",
            "sub/deep/ö.txt": "x\n",
        },
    )
    (app / "run.sh").chmod(0o755)
    (app / "sub" / "link").symlink_to("../raw.txt")
    _commit(app)
    _git(app, "config", "filter.shout.smudge", "tr a-z A-Z")
    hook = app / ".git" / "hooks" / "post-checkout"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\ntouch hooked.txt\n")
    hook.chmod(0o755)
    other = subprocess.run(
        ["git", "-C", str(app), "hash-object", "-w", "--stdin"],
        input="ANSWER = 0  # replaced\n",
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()
    _git(app, "replace", _git(app, "rev-parse", "HEAD:app_mod.py"), other)


def _is_exact(folder: Path) -> None:
    assert (folder / "app_mod.py").read_text() == "ANSWER = 42\n"
    assert (folder / "version.txt").read_text() == "$Format:%H$\n"
    assert (folder / "raw.txt").read_text() == "raw\n"
    assert (folder / "eol.txt").read_bytes() == b"a\nb\n"
    assert (folder / "sub/deep/ö.txt").read_text() == "x\n"
    assert os.access(folder / "run.sh", os.X_OK)
    assert not os.access(folder / "raw.txt", os.X_OK)
    assert (folder / "sub/link").readlink() == Path("../raw.txt")
    assert not (folder / "hooked.txt").exists() and not (folder / ".git").exists()


def test_a_snapshot_is_exactly_the_commit(tmp_path, job):
    spec, app = make_app(tmp_path, "python")
    _spoil(app)
    with committed_env.verified_checkout(spec, app) as folder:
        _is_exact(folder)
        assert not (app / ".git" / "worktrees").exists()
        assert _git(app, "worktree", "list").count("\n") == 0
        committed_env.lane_env(spec, folder)  # its files are still checked
        (folder / "uv.lock").write_text("x")
        with pytest.raises(ProvisionError, match="^not run: uv.lock differs"):
            committed_env.lane_env(spec, folder)
    assert not folder.exists()


def test_the_check_installs_exactly_the_commit(tmp_path, job, monkeypatch):
    spec, app = make_app(tmp_path, "python")
    _spoil(app)
    run = job._run

    def checked(commands: list[str], work: Path):
        _is_exact(work)
        return run(commands, work)

    monkeypatch.setattr(job, "_run", checked)
    assert committed_env.halt_if_not_reproducible(spec, app) is False, _status(spec)


def test_a_required_suite_runs_on_exactly_the_commit(tmp_path, job):
    spec, app = make_app(tmp_path, "python")
    old = {"tests/test_old.py": "def test_x(): pass\n"}
    _write(app, old | {".tf_pytest/junit.xml": "<testsuites/>"})
    _spoil(app)
    seen: list[Path] = []

    def lane(work: Path, _script: str) -> str:
        _is_exact(work)
        seen.append(work)
        return "1 passed\n__PYTEST_EXIT=0\n"

    job.lane = lane
    result = nix_env.run_pytest_lane_via_nix(
        spec,
        app,
        app / "tests/test_old.py",
        source_revision=_git(app, "rev-parse", "HEAD"),
    )
    assert seen
    assert result.junit_xml_path is None  # the app's own report is not the lane's


def test_a_large_file_is_not_held_in_memory(tmp_path, job):
    import tracemalloc

    spec, app = make_app(tmp_path, "python")
    (app / "big.bin").write_bytes(os.urandom(1 << 20) * 32)
    _commit(app)
    tracemalloc.start()
    try:
        with committed_env.verified_checkout(spec, app) as folder:
            assert (folder / "big.bin").stat().st_size == 32 << 20
        assert tracemalloc.get_traced_memory()[1] < 8 << 20
    finally:
        tracemalloc.stop()


@pytest.mark.parametrize("name", ["../x", ".git/config", "a/.GIT/config", "/x"])
def test_a_path_that_leaves_the_folder_is_refused(tmp_path, monkeypatch, name):
    from agents import source_suite

    monkeypatch.setattr(
        source_suite, "commit_tree", lambda *_a: {name: ("100644", "0" * 40)}
    )
    with pytest.raises(ValueError, match="unsafe path"):
        source_suite.write_commit(tmp_path, "HEAD", tmp_path / "out")


# ── One lane never sees what another one did ─────────────────────────────


@pytest.mark.parametrize("lane", [name for name in LANES if name != "vitest"])
def test_every_run_of_a_lane_gets_its_own_copy(tmp_path, job, lane):
    language, _name, printed = LANES[lane]
    spec, app = make_app(tmp_path, language)
    (spec / "findings").mkdir()
    works: list[Path] = []

    def spoil(work: Path, _script: str) -> str:
        assert not (work / "spoiled").exists()
        assert (work / "flake.nix").read_text().startswith("# the app's own")
        (work / "spoiled").write_text("x")
        (work / "flake.nix").write_text("changed")
        works.append(work)
        return printed

    job.lane = spoil
    with committed_env.verified_checkout(spec, app) as folder:
        before = {p for p in folder.rglob("*") if ".tf_" not in str(p)}
        run_lane(lane, spec, folder, job)
        run_lane(lane, spec, folder, job)
        assert before == {p for p in folder.rglob("*") if ".tf_" not in str(p)}
    assert len(set(works)) == 2
    assert not list(tmp_path.glob("_nixrun-*"))


def test_the_reports_of_go_outlive_the_copy(tmp_path, job):
    spec, app = make_app(tmp_path, "go")

    def lane(work: Path, _script: str) -> str:
        (work / ".tf_gotest" / "junit.xml").write_text("<testsuites/>")
        (work / ".tf_gotest" / "coverage.xml").symlink_to("/etc/hostname")
        return "__GOTEST_EXIT=0\n"

    job.lane = lane
    with committed_env.verified_checkout(spec, app) as folder:
        result = nix_env.run_gotest_lane_via_nix(spec, folder)
        assert result.junit_xml_path.read_text() == "<testsuites/>"
        assert result.coverage_xml_path is None  # a link could lead anywhere


def test_a_generated_test_that_does_not_build_is_still_set_aside(tmp_path, job):
    """Git knows nothing of a snapshot, so the commit says which files are ours."""
    spec, app = make_app(tmp_path, "go")
    _write(app, {"own_test.go": "package app\n"})
    _commit(app)

    def lane(work: Path, _script: str) -> str:
        bad = [n for n in ("gen_test.go", "own_test.go") if (work / n).exists()]
        if "gen_test.go" not in bad:
            return "DONE 1 tests\n__GOTEST_EXIT=0\n"
        lines = "".join(f"./{n}:1:1: undefined: x\n" for n in bad)
        return f"{lines}FAIL app [build failed]\n__GOTEST_EXIT=1\n"

    job.lane = lane
    with committed_env.verified_checkout(spec, app) as folder:
        ours = [folder / "gen_test.go", folder / "own_test.go"]
        ours[0].write_text("package app\n")
        result = nix_env.run_gotest_lane_via_nix(spec, folder, generated=ours)
        assert nix_env._git_tracks(folder, "own_test.go") is True
    assert f"{nix_env._SET_ASIDE}gen_test.go" in result.stdout
    assert f"{nix_env._SET_ASIDE}own_test.go" not in result.stdout


def test_a_change_of_a_snapshot_is_still_noticed(tmp_path, job):
    spec, app = make_app(tmp_path, "python")
    with committed_env.verified_checkout(spec, app) as folder:
        assert evaluator._git_head(folder) == _git(app, "rev-parse", "HEAD")
        before = evaluator._checkout_snapshot(folder)
        assert before is not None and before == evaluator._checkout_snapshot(folder)
        new = folder / "new.txt"
        new.write_text("x")
        assert before != evaluator._checkout_snapshot(folder)
        assert before == evaluator._checkout_snapshot(folder, {new})
        (folder / "app_mod.py").write_text("x")
        assert before != evaluator._checkout_snapshot(folder, {new})


def test_the_red_proof_compares_two_snapshots(tmp_path, job):
    from agents import red_proof

    spec, app = make_app(tmp_path, "python")
    _spoil(app)
    base = _git(app, "rev-parse", "HEAD")
    _git(app, "branch", "base")
    _write(app, {"later.txt": "x"})
    _commit(app)
    (spec / "status.json").write_text(json.dumps({"base_ref": "base"}))
    with committed_env.verified_checkout(spec, app) as folder:
        assert red_proof.resolve_base(spec, folder) == ("base", base, None)
        tmp, checkout = red_proof._checkout_base(folder, base)
        _is_exact(checkout)
        assert not (checkout / "later.txt").exists()
        assert committed_env.lane_env(spec, checkout).commit == base
        assert not (app / ".git" / "worktrees").exists()
        red_proof._cleanup_base_checkout(folder, tmp, checkout, None)
        assert not tmp.exists()


# ── Credentials, and results that are not this run's ─────────────────────


def test_the_check_runs_without_credentials(tmp_path, monkeypatch):
    spec, app = make_app(tmp_path, "python")
    monkeypatch.setenv("TFACTORY_NIX_RUNNER_IMAGE", IMAGE)
    monkeypatch.setenv("TFACTORY_NIX_GITHUB_SECRET", "named")
    seen: list[dict] = []

    def run(self, commands, *, workdir=None, timeout=0):
        seen.append(dict(self.manifest_kw))
        out = "__TF_ENV_ENTERED__\n__TF_ENV_EXIT=0\n"
        return SimpleNamespace(stdout=out, stderr="", returncode=0)

    monkeypatch.setattr("tools.runners.kube_sandbox.KubeJobSandbox.run", run)
    assert committed_env.halt_if_not_reproducible(spec, app) is False
    assert len(seen) == 1 and not seen[0].get("nix_github_secret")


@pytest.mark.parametrize("lane", ["pytest", "go", "bats"])
def test_a_lane_with_credentials_is_not_run(tmp_path, job, lane):
    from agents.nix_shell_lane import run_bats_lane_via_nix

    spec, app = make_app(tmp_path, LANES[lane][0])
    _write(spec, {"tests/test_x.py": ""})
    env = {"TFACTORY_TARGET_URL": "http://x", "TEST_PASSWORD": "hidden-value"}
    runs = {
        "pytest": lambda: nix_env.run_pytest_lane_via_nix(
            spec, app, spec / "tests/test_x.py", extra_env=env
        ),
        "go": lambda: nix_env.run_gotest_lane_via_nix(spec, app, extra_env=env),
        "bats": lambda: run_bats_lane_via_nix(spec, app, extra_env=env),
    }
    with pytest.raises(ProvisionError, match="^not run: .*TEST_PASSWORD") as exc:
        runs[lane]()
    assert "hidden-value" not in str(exc.value)
    assert job.jobs == []


def test_the_report_of_the_app_is_never_the_lanes(tmp_path, job):
    spec, app = make_app(tmp_path, "javascript")
    forged = '<testsuites><testsuite name="x.spec.ts" tests="1"/></testsuites>'
    _write(app, {"shots/junit.xml": forged})
    _commit(app)
    (spec / "findings").mkdir()
    _write(spec, {"tests/x.spec.ts": ""})
    job.lane = lambda *_a: "__TF_ENV_ENTERED__\n__TF_ENV_READY__\ncrashed\n"
    assert nix_env.run_browser_evidence(spec, app)["results"] == {}
    job.lane = lambda *_a: "__TF_ENV_ENTERED__\nkilled\n"
    with pytest.raises(ProvisionError, match="^not run: "):
        nix_env.run_browser_evidence(spec, app)


def test_the_deploy_lane_never_runs_on_the_host(tmp_path, job, monkeypatch):
    from agents import deploy_lane

    spec, app = make_app(tmp_path, "python")
    _write(app, {"main.tf": "# x\n"})
    _commit(app)
    contract = spec / "context" / "task_contract.json"
    doc = json.loads(contract.read_text()) | {"deployment": {"risk_class": "high"}}
    contract.write_text(json.dumps(doc))
    monkeypatch.setattr(nix_env, "run_deploy_lane_via_nix", lambda *_a, **_k: None)
    monkeypatch.setattr(
        deploy_lane, "_project_run_fn", lambda *_a: pytest.fail("the host")
    )
    assert deploy_lane.maybe_run_deploy_lane(spec, app) is not None
    kept = (spec / "findings" / "deploy_verification.json").read_text()
    assert "flake.nix" in kept and "passed" not in kept


# ── The second review ────────────────────────────────────────────────────


def _corpus(name: str):
    from agents.regression.corpus import CorpusEntry

    return CorpusEntry("t", name, "pytest", "unit", "python")


def test_the_regression_test_itself_is_the_commits(tmp_path, job):
    from agents.regression.nix_runner import NixJobRunner

    spec, app = make_app(tmp_path, "python")
    _write(app, {"tests/test_old.py": "def test_x(): assert 1\n"})
    _commit(app)
    _write(app, {"tests/test_old.py": "changed\n", "tests/test_new.py": "new\n"})
    seen: list[str] = []

    def lane(work: Path, _script: str) -> str:
        seen.append((work / "tests/test_old.py").read_text())
        return "1 passed\n__PYTEST_EXIT=0\n"

    job.lane = lane
    runner = NixJobRunner(spec, app)
    assert runner.run(_corpus("tests/test_old.py")).status.value == "passed"
    assert seen == ["def test_x(): assert 1\n"]
    for name in ("tests/test_new.py", "../app/tests/test_old.py", str(app / "x.py")):
        with pytest.raises(ProvisionError, match="^not run: .*not in the commit"):
            runner.run(_corpus(name))
    assert len(seen) == 1


@pytest.mark.parametrize("end", ["no runner", "no copy", "no specs", "job died"])
def test_earlier_browser_evidence_never_counts(tmp_path, job, monkeypatch, end):
    spec, app = make_app(tmp_path, "javascript")
    evidence = spec / "findings" / "browser_evidence.json"
    _write(spec, {"findings/browser_evidence.json": '{"x.spec.ts": true}'})
    if end != "no specs":
        _write(spec, {"tests/x.spec.ts": ""})
    if end == "no runner":
        monkeypatch.setattr(nix_env, "nix_runner_from_env", lambda: None)
    if end == "no copy":
        monkeypatch.setattr(committed_env.shutil, "copytree", lambda *_a, **_k: _full())
    job.lane = lambda *_a: "__TF_ENV_ENTERED__\n__TF_ENV_READY__\ncrashed\n"
    if end == "no copy":
        with pytest.raises(ProvisionError, match="^not run: no copy"):
            nix_env.run_browser_evidence(spec, app)
    else:
        nix_env.run_browser_evidence(spec, app)
    assert not evidence.exists()


def _full() -> None:
    raise OSError("disk full")


def test_without_the_switch_browser_evidence_stays_as_today(tmp_path, job):
    spec, app = tmp_path / "spec", tmp_path / "app"
    _contract(spec, "javascript")
    _write(app, {"package.json": "{}"})
    _write(spec, {"findings/browser_evidence.json": "{}"})
    nix_env.run_browser_evidence(spec, app)
    assert (spec / "findings" / "browser_evidence.json").exists()


def _target(spec: Path, **target: object) -> dict:
    """An api test of a completed plan, with this target in .tfactory.yml."""
    config = {
        "default_target": "t",
        "targets": [{"name": "t", **target}],
        "test_credentials": {
            "login": {
                "ref": "env:SOME_LOGIN",
                "as_secret": "APP_URL",
                "username_ref": "env:SOME_USER",
                "as_username": "PYTHONPATH",
            }
        },
    }
    _write(spec, {"context/tfactory_yml.json": json.dumps(config)})
    _write(spec, {"tests/test_x.py": "def test_x(): pass\n"})
    return {
        "id": "st0",
        "lane": "api",
        "language": "python",
        "framework": "pytest",
        "files_to_create": ["tests/test_x.py"],
    }


LOGIN = {
    "type": "http",
    "base_url": "http://x",
    "auth": {"type": "ref", "ref": "login"},
}
IMAGE_TARGET = {"type": "docker_run", "image": "x", "ports": []}


def _bundle(spec: Path, app: Path, subtask: dict):
    browser = subtask["lane"] == "browser"
    build = evaluator._build_browser_signal_bundle if browser else None
    build = build or evaluator._build_api_signal_bundle
    return evaluator._build_kube_or_static_bundle(
        spec,
        app,
        subtask,
        make_runner=lambda url: evaluator._resolve_runner_fn(
            spec, app, network="host", target_url=url, subtask=subtask
        ),
        make_bundle=lambda runner: build(spec, app, subtask, runner),
    )


@pytest.mark.parametrize("lane", ["api", "browser"])
@pytest.mark.parametrize(
    ("target", "said"), [(LOGIN, "credentials"), (IMAGE_TARGET, "docker_run")]
)
def test_a_target_the_lane_may_not_use_is_not_run(
    tmp_path, job, monkeypatch, lane, target, said
):
    """Decided on what .tfactory.yml declares: the names here are harmless ones."""
    spec, app = make_app(tmp_path, "python")
    subtask = _target(spec, **target) | {"lane": lane}
    _write(spec, {"findings/browser_evidence.json": '{"test_x.py": true}'})
    started = lambda *_a, **_k: pytest.fail("it was started")  # noqa: E731
    monkeypatch.setattr(evaluator, "_docker_run_runtime_for", started)
    monkeypatch.setattr(evaluator, "_gate_target_health", started)
    job.lane = lambda *_a: pytest.fail("the lane ran")
    stability = _bundle(spec, app, subtask).stability
    assert stability.verdict.value == "error"
    assert stability.error_message.startswith("not run: ")
    assert said in stability.error_message


def test_without_the_switch_a_target_is_used_as_today(tmp_path, monkeypatch):
    spec, app = tmp_path / "spec", tmp_path / "app"
    _contract(spec, "python")
    for target in (LOGIN, IMAGE_TARGET):
        assert evaluator._refused_target(spec, _target(spec, **target)) is None


@pytest.mark.parametrize("which", ["cloud", "login"])
def test_what_the_broker_gave_stops_the_lane(tmp_path, job, monkeypatch, which):
    from tools.runners import sandbox_credentials as creds

    spec, app = make_app(tmp_path, "python")
    _write(spec, {"tests/test_x.py": ""})
    wiped: list[str] = []
    broker = SimpleNamespace(close=lambda: wiped.append(which))
    given = creds.SandboxCredentials(env={"APP_URL": "hidden-value"}, broker=broker)
    none = creds.SandboxCredentials()
    for name, at in (("resolve_sandbox_credentials", "cloud"),) + (
        ("resolve_test_target_credentials", "login"),
    ):
        result = given if which == at else none
        monkeypatch.setattr(creds, name, lambda *_a, result=result: result)
    runner = evaluator._resolve_runner_fn(spec, app, network="host", target_url="u")
    with pytest.raises(ProvisionError, match="^not run: .*credentials") as exc:
        runner(spec / "tests/test_x.py", app, 0)
    assert "hidden-value" not in str(exc.value)
    assert wiped == [which] and job.jobs == []


class SecretJob(LocalJob):
    """A runner that has a credential until a lane asks for one without."""

    def __init__(self, tmp_path: Path, log: list[bool]):
        super().__init__(tmp_path)
        self.log, self.kw = log, {"nix_github_secret": ("a", "b")}

    def with_manifest_kw(self, **kw: object) -> SecretJob:
        clone = SecretJob(self.tmp, self.log)
        clone.lane, clone.jobs, clone.scripts = self.lane, self.jobs, self.scripts
        clone.kw = self.kw | kw
        return clone

    def run(self, commands, *, workdir=None, timeout=0):
        self.log.append(bool(self.kw["nix_github_secret"]))
        return super().run(commands, workdir=workdir, timeout=timeout)


@pytest.mark.parametrize("committed", [True, False])
@pytest.mark.parametrize("lane", LANES)
def test_every_lane_runs_without_credentials(
    tmp_path, job, monkeypatch, lane, committed
):
    log: list[bool] = []
    sandbox = SecretJob(tmp_path, log)
    monkeypatch.setattr(nix_env, "nix_runner_from_env", lambda: sandbox)
    spec, app = make_app(tmp_path, LANES[lane][0])
    if not committed:
        _contract(spec, LANES[lane][0])
    run_lane(lane, spec, app, sandbox)
    assert log and set(log) == {not committed}


def test_the_deploy_lane_runs_without_credentials(tmp_path, job, monkeypatch):
    from agents.deploy_lane import maybe_run_deploy_lane

    log: list[bool] = []
    sandbox = SecretJob(tmp_path, log)
    sandbox.lane = lambda *_a: "__DEPLOY_STEP_0_BEGIN\n__DEPLOY_STEP_0_EXIT=0\n"
    monkeypatch.setattr(nix_env, "nix_runner_from_env", lambda: sandbox)
    spec, app = make_app(tmp_path, "python")
    # Names of TFactory's own files in the commit: never used, never followed.
    _write(app, {"main.tf": "# x\n", "keep/flake.nix": "kept\n", "own.sh": "kept\n"})
    (app / ".tf_deploy").symlink_to("keep")
    (app / nix_env._JOB_SCRIPT).symlink_to("own.sh")
    _commit(app)
    contract = spec / "context" / "task_contract.json"
    doc = json.loads(contract.read_text()) | {"deployment": {"risk_class": "high"}}
    contract.write_text(json.dumps(doc))
    seen: list[tuple[str, str]] = []

    def lane(work: Path, _script: str) -> str:
        seen.append(
            ((work / "own.sh").read_text(), (work / "keep/flake.nix").read_text())
        )
        return ""

    sandbox.lane = lane
    maybe_run_deploy_lane(spec, app)
    assert log and not any(log)
    assert set(seen) == {("kept\n", "kept\n")}


def test_no_lane_asks_for_the_plain_runner():
    """A new lane takes `lane_runner`. The others here run no code of an app."""
    root = Path(nix_env.__file__).parent
    found = {
        path.relative_to(root).as_posix(): n
        for path in root.rglob("*.py")
        if (n := path.read_text().count("nix_runner_from_env()"))
    }
    assert found == {
        "nix_env.py": 3,  # itself, lane_runner, and a deploy lane that is given none
        "format_tests.py": 1,  # formats TFactory's own tests
        "evaluator.py": 1,  # only asks whether there is one
        "verify_dispatch.py": 3,  # starts TFactory itself
    }


@pytest.mark.parametrize("lane", LANES)
def test_a_name_of_ours_in_the_commit_is_never_used(tmp_path, job, lane):
    """A commit can hold any name, also as a link to a file of the app."""
    spec, app = make_app(tmp_path, LANES[lane][0])
    _write(app, {"own.sh": "kept\n", "kept/junit.xml": "kept\n"})
    (app / nix_env._JOB_SCRIPT).symlink_to("own.sh")
    for name in (".tf_pytest", ".tf_gotest", ".tf_e2e"):
        (app / name).symlink_to("kept")
    (app / "_tf_pw.config.ts").symlink_to("own.sh")
    _commit(app)
    seen: list[bool] = []
    printed = LANES[lane][2]

    def run(work: Path, _script: str) -> str:
        assert (work / "own.sh").read_text() == "kept\n"
        assert [p.name for p in (work / "kept").iterdir()] == ["junit.xml"]
        assert (work / "kept/junit.xml").read_text() == "kept\n"
        seen.append(True)
        return printed

    job.lane = run
    with committed_env.verified_checkout(spec, app) as folder:
        command, _text = run_lane(lane, spec, folder, job)
        assert not command.endswith(f"/work/{nix_env._JOB_SCRIPT}")
        assert (folder / "own.sh").read_text() == "kept\n"
        assert [p.name for p in (folder / "kept").iterdir()] == ["junit.xml"]
    assert seen


def test_the_script_of_the_check_has_an_unused_name(tmp_path, job):
    spec, app = make_app(tmp_path, "python")
    (app / nix_env._JOB_SCRIPT).symlink_to("app_mod.py")
    _commit(app)
    assert committed_env.halt_if_not_reproducible(spec, app) is False, _status(spec)
    assert not job.jobs[0].endswith(f"/work/{nix_env._JOB_SCRIPT}")


def test_reports_lie_outside_the_snapshot(tmp_path, job):
    spec, app = make_app(tmp_path, "go")
    (app / ".tf_gotest").symlink_to("lib-of-app")
    _write(app, {"lib-of-app/junit.xml": "the app's\n"})
    _commit(app)

    def lane(work: Path, _script: str) -> str:
        (work / ".tf_gotest" / "junit.xml").write_text(f"<r n='{len(job.jobs)}'/>")
        return "__GOTEST_EXIT=0\n"

    job.lane = lane
    with committed_env.verified_checkout(spec, app) as folder:
        first = nix_env.run_gotest_lane_via_nix(spec, folder)
        second = nix_env.run_gotest_lane_via_nix(spec, folder)
        assert (folder / "lib-of-app/junit.xml").read_text() == "the app's\n"
        assert not first.junit_xml_path.is_relative_to(folder)
    assert first.junit_xml_path != second.junit_xml_path
    assert first.junit_xml_path.read_text() == "<r n='1'/>"


@pytest.mark.parametrize(
    ("installed", "expected"),
    [
        ("node_modules/ts-jest", "/work/web/node_modules/ts-jest"),
        ("pkg/node_modules/ts-jest", "/work/web/pkg/node_modules/ts-jest"),
    ],
)
def test_the_apps_own_ts_jest_is_found_in_its_folder(
    tmp_path, job, installed, expected
):
    spec, app = make_app(tmp_path, "javascript")
    (app / "web").mkdir()
    for name in ("package.json", "package-lock.json", "lib"):
        (app / name).rename(app / "web" / name)
    lock = json.loads((app / "web/package-lock.json").read_text())
    lock["packages"][""]["workspaces"] = ["pkg"]
    lock["packages"]["node_modules/pkg"] = {"resolved": "pkg", "link": True}
    lock["packages"] |= {installed: {}, "node_modules/jest": {}}
    (app / "web/package-lock.json").write_text(json.dumps(lock))
    _write(app, {"web/pkg/package.json": "{}"})
    _commit(app)
    _write(spec, {"web/pkg/tests/x.test.ts": ""})
    configs: list[str] = []

    def lane(work: Path, _script: str) -> str:
        configs.extend(p.read_text() for p in work.glob("_tf_jest*"))
        return "__PYTEST_EXIT=0\n"

    job.lane = lane
    test = spec / "web/pkg/tests/x.test.ts"
    nix_env.run_jest_lane_via_nix(test, app, spec, framework="jest")
    assert f"['{expected}'," in configs[0]


def test_a_huge_lock_is_refused_before_it_is_read(tmp_path, job, monkeypatch):
    spec, app = make_app(tmp_path, "python")
    monkeypatch.setattr(committed_env, "_MAX_LOCK", 10, raising=False)
    message = _stopped(spec, app)
    assert "flake.nix" in message and "too large" in message
