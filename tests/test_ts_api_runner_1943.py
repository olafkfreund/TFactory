"""TFactory#1943: a TypeScript suite is never run by the wrong runner."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "backend"))

from agents import evaluator, nix_env
from tools.runners import docker_runner

JEST = "tfactory-runner-jest:latest"
VITEST = "tfactory-runner-vitest:latest"
RAN = "      Tests  1 passed (1)\n"


def _tree(tmp_path: Path, deps: list[str], pkg_dir: str, source: str):
    """As in the evaluator: the project and the generated test are separate trees."""
    project, spec = tmp_path / "project", tmp_path / "spec"
    pkg = project / pkg_dir
    pkg.mkdir(parents=True)
    (pkg / "package.json").write_text(
        json.dumps({"devDependencies": dict.fromkeys(deps, "1")})
    )
    test_file = spec / pkg_dir / "tests" / "a.test.ts"
    test_file.parent.mkdir(parents=True)
    test_file.write_text(source)
    return project, spec, test_file


def _docker(
    monkeypatch: pytest.MonkeyPatch,
    stdout: str,
    returncode: int = 0,
    error: Exception | None = None,
) -> dict[str, Any]:
    used: dict[str, Any] = {}

    class FakeRunner:
        def __init__(self, **kw: Any) -> None:
            used.update(kw)

        def run(self, **kw: Any) -> SimpleNamespace:
            if error:
                raise error
            scratch = kw["scratch_path"]
            used["staged"] = [
                p.relative_to(scratch).as_posix() for p in scratch.rglob("*.test.ts")
            ]
            used["cmd"] = kw["command"][-1]
            return SimpleNamespace(
                returncode=returncode, stdout=stdout, stderr="", argv=[]
            )

    monkeypatch.setattr(docker_runner, "DockerRunner", FakeRunner)
    monkeypatch.setattr(evaluator, "run_jest_lane_via_nix", lambda *a, **k: None)
    return used


VT = "vitest run --no-color --reporter=default tests/a.test.ts "


@pytest.mark.parametrize(
    "framework, deps, pkg_dir, source, image, run, staged",
    [
        # A Jest suite: the Jest image, staged where it was staged before.
        ("jest", ["jest", "vitest"], ".", "", JEST,
         "npx jest --ci --forceExit a.test.ts ", "a.test.ts"),
        (None, ["jest"], "ts/sub", "", JEST,
         "npx jest --ci --forceExit a.test.ts ", "a.test.ts"),
        # Unlabelled with both declared: this lane ran Jest and still does.
        (None, ["jest", "vitest"], ".", "", JEST,
         "npx jest --ci --forceExit a.test.ts ", "a.test.ts"),
        (None, ["vitest"], ".", "jest.fn()", JEST,
         "npx jest --ci --forceExit a.test.ts ", "a.test.ts"),
        # Look-alikes are not Vitest code.
        ("jest", ["jest"], ".", "import { vi } from 'date-fns/locale'\n"
         "vi.formatDistance('x', 1)", JEST,
         "npx jest --ci --forceExit a.test.ts ", "a.test.ts"),
        ("jest", ["jest"], ".", "// ported: was vi.fn()\n"
         "/*\n * from 'vitest'\n */\ntest('a', () => 1) // was vi.mock('x')", JEST,
         "npx jest --ci --forceExit a.test.ts ", "a.test.ts"),
        ("jest", ["jest"], ".", "const vi = jest.fn()\nvi.mock('x')", JEST,
         "npx jest --ci --forceExit a.test.ts ", "a.test.ts"),
        # Labelled jest, Vitest globals: only Vitest has `vi`.
        ("jest", ["vitest"], ".", "const f = vi.fn<() => void>()", VITEST,
         "cd /scratch/. && " + VT, "tests/a.test.ts"),
        # The subtask says vitest, with or without a declared dependency.
        ("vitest", ["jest", "vitest"], ".", "", VITEST,
         "cd /scratch/. && " + VT, "tests/a.test.ts"),
        ("vitest", [], ".", "", VITEST,
         "cd /scratch/. && " + VT, "tests/a.test.ts"),
        # It says nothing: package.json decides.
        (None, ["vitest"], "ts/sub", "", VITEST,
         "cd /scratch/ts/sub && " + VT, "ts/sub/tests/a.test.ts"),
        # Labelled jest, but the file is Vitest code: Jest cannot run it.
        ("jest", ["vitest"], "ts/sub", "import { it } from 'vitest'", VITEST,
         "cd /scratch/ts/sub && " + VT, "ts/sub/tests/a.test.ts"),
    ],
)  # fmt: skip
def test_docker_fallback_uses_the_suites_runner(
    framework: str | None,
    deps: list[str],
    pkg_dir: str,
    source: str,
    image: str,
    run: str,
    staged: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    used = _docker(monkeypatch, RAN + "__JEST_EXIT=0")
    project, spec, test_file = _tree(tmp_path, deps, pkg_dir, source)

    runner = evaluator._resolve_jest_runner_fn(spec_dir=spec, framework=framework)
    assert runner(test_file, project, 0).returncode == 0

    assert used["image"] == image
    # Vite's files must be removable by the host.
    assert ("chmod -R a+rwX /scratch/node_modules" in used["cmd"]) is (image == VITEST)
    assert run in used["cmd"]
    assert used["staged"] == [staged]


def _bundle(spec: Path, project: Path):
    subtask = {
        "id": "a1",
        "framework": "vitest",
        "files_to_create": ["tests/a.test.ts"],
    }
    runner = evaluator._resolve_jest_runner_fn(spec_dir=spec, framework="vitest")
    return evaluator._build_jest_signal_bundle(spec, project, subtask, runner)


@pytest.mark.parametrize(
    "stdout, returncode, error",
    [
        ("", 125, None),  # the image is not on this host
        ("Startup Error\n__JEST_EXIT=1", 0, None),
        (" Test Files  1 failed (1)\n      Tests  no tests\n__JEST_EXIT=1", 0, None),
        ("", 0, docker_runner.DockerRunnerError("'docker' binary not found")),
    ],
)
def test_a_vitest_suite_that_did_not_run_is_not_a_failure(
    stdout: str,
    returncode: int,
    error: Exception | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _docker(monkeypatch, stdout, returncode, error)
    project, spec, _ = _tree(tmp_path, ["vitest"], ".", "")

    signals = _bundle(spec, project)

    assert signals.stability.verdict.value == "error"
    assert signals.stability.error_message.startswith("not run: ")
    assert signals.flaky_history is None


def test_a_vitest_test_that_ran_and_failed_still_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _docker(monkeypatch, "      Tests  1 failed (1)\n__JEST_EXIT=1")
    project, spec, _ = _tree(tmp_path, ["vitest"], ".", "")

    assert _bundle(spec, project).stability.verdict.value == "consistent_fail"


def _nix(monkeypatch: pytest.MonkeyPatch, stdout: str) -> dict[str, str]:
    seen: dict[str, str] = {}

    class Sandbox:
        def run(self, cmds: list[str], **kw: Any) -> SimpleNamespace:
            seen["script"] = (Path(kw["workdir"]) / nix_env._JOB_SCRIPT).read_text()
            return SimpleNamespace(returncode=0, stdout=stdout)

    monkeypatch.setattr(
        nix_env, "materialize_flake", lambda *a, **k: SimpleNamespace(generated=False)
    )
    monkeypatch.setattr(nix_env, "nix_runner_from_env", Sandbox)
    return seen


@pytest.mark.parametrize(
    "framework, deps, vitest",
    [
        ("jest", ["jest", "vitest"], False),
        ("vitest", [], True),
        ("jest", ["vitest"], False),  # the label decides, the file says nothing
    ],
)
def test_nix_lane_follows_the_subtasks_framework(
    framework: str,
    deps: list[str],
    vitest: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _nix(monkeypatch, RAN + "__PYTEST_EXIT=0\n")
    project, spec, test_file = _tree(tmp_path, deps, ".", "")

    nix_env.run_jest_lane_via_nix(test_file, project, spec, framework=framework)

    assert ("vitest run" in seen["script"]) is vitest
    assert ("--forceExit" in seen["script"]) is not vitest


@pytest.mark.parametrize("framework", ["vitest", "jest"])  # jest: the batched path
def test_nix_vitest_setup_failure_is_not_run(
    framework: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _nix(monkeypatch, "__JEST_SETUP_FAILED: vitest missing after install\n")
    project, spec, _ = _tree(tmp_path, ["vitest"], ".", "import 'x'; vi.fn()")
    monkeypatch.setattr(evaluator, "_nix_verify_mode", lambda *a: True)
    subtask = {
        "id": "a1",
        "framework": framework,
        "files_to_create": ["tests/a.test.ts"],
    }
    runner = evaluator._resolve_jest_runner_fn(spec_dir=spec, framework=framework)

    stability = evaluator._stability_for_subtask(spec, project, subtask, runner)

    assert stability.verdict.value == "error"
    assert stability.error_message.startswith("not run: ")
    assert "vitest missing after install" in stability.error_message


def test_planner_prompt_does_not_offer_typescript_on_the_api_lane() -> None:
    prompt = (
        Path(evaluator.__file__).parents[1] / "prompts" / "planner.md"
    ).read_text()
    # Step 2: the http target rule.
    assert "Only pytest, junit and karate serve the api\n  lane." in prompt
    # The subtask example.
    assert '"framework": "jest", "lane": "api"' not in prompt
