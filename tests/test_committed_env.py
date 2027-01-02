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

        script = (Path(workdir) / nix_env._JOB_SCRIPT).read_text()
        if committed_env._ENTERED not in script:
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
        script = work / nix_env._JOB_SCRIPT
        self.scripts.append(script.read_text())
        if self.lane and committed_env._ENTERED not in self.scripts[-1]:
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


async def test_a_checkout_that_cannot_be_made_stops(tmp_path, job, monkeypatch):
    spec, app = make_app(tmp_path, "python")
    _plan(spec, "python", "pytest", "tests/test_x.py")
    (app / ".git" / "worktrees").write_text("not a folder")
    assert await run_evaluator(spec, app) is False
    assert _status(spec)["phase"] == "committed_env"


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
    verified = _git(app, "rev-parse", "HEAD")
    (app / "main.tf").write_text("# committed after the check\n")
    _commit(app)
    seen: list[Path] = []

    def lane(project: Path, **_kwargs: object):
        seen.append(project)
        assert _git(project, "rev-parse", "HEAD") == verified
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


def test_a_workspace_named_in_the_lock_is_allowed(tmp_path, job):
    spec, app = make_app(tmp_path, "javascript")
    env = committed_env.verify_files(spec, app)
    committed_env.require_folder(env, app, "javascript", "lib")
    committed_env.require_folder(env, app, "javascript", ".")
    # Another language is not locked, so it is not this rule's business.
    committed_env.require_folder(env, app, "go", "elsewhere")


def test_a_lane_that_cannot_use_the_flake_is_not_a_failed_test(tmp_path, job):
    spec, app = make_app(tmp_path, "python")
    (app / "uv.lock").write_text("x")
    with pytest.raises(ProvisionError, match="^not run: uv.lock differs"):
        nix_env.materialize_flake(spec, app)
