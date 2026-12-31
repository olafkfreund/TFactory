"""A committed test never breaks the project (#2057)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from agents import evaluator, nix_env
from agents.stability_runner import (
    _APP_NOT_HEALTHY_MARKER,
    StabilityResult,
    StabilityRun,
    StabilityVerdict,
)
from agents.triage_dedup import TriageCandidate
from agents.triager import _run_git_side_effect, run_triager
from tools import git_writer
from tools.git_writer import GitWriteResult

from tests.test_repair_uncompilable import _session, _sub, _write

pytestmark = pytest.mark.usefixtures("trust_identity_file")

_REL = "tests/a.test.ts"
_TYPO = 'import { it } from "vitest";\nconst f = (x) => x;\nit("a", () => { f(1); });\n'
_TYPED = _TYPO.replace("(x)", "(x: number)")
_TSC = (
    "tests/a.test.ts(2,12): error TS7006: Parameter 'x' implicitly has an 'any' type.\n"
)


def _stability(verdict: str, code: int = 1, out: str = "boom") -> StabilityResult:
    return StabilityResult(
        verdict=StabilityVerdict(verdict),
        runs=(StabilityRun(returncode=code, stdout_tail=out),),
        seed=0,
        rerun_count=1,
    )


def _stamp(tmp_path: Path, stability, said="accept") -> dict:
    _write(tmp_path, _REL, "x\n")
    bundle = evaluator.EvaluatorSignals(
        test_id="a",
        test_file=tmp_path / _REL,
        target="x",
        rationale="AC#1: a",
        coverage_delta=None,
        stability=stability,
        mutation=None,
        lint_promotion=None,
    )
    doc = {"verdicts": [{"test_id": "a", "verdict": said}]}
    evaluator._enrich_evaluator_verdicts(tmp_path, doc, [bundle])
    return doc["verdicts"][0]


@pytest.mark.parametrize("said", ["accept", "flag"])
@pytest.mark.parametrize(
    "out", ["AssertionError: 1 != 2", "TypeError: no port", "cannot find module 'x'"]
)
def test_a_test_that_failed_every_run_is_rejected(tmp_path, said, out):
    row = _stamp(tmp_path, _stability("consistent_fail", out=out), said)
    assert row["verdict"] == "reject"


@pytest.mark.parametrize(
    ("stability", "expected"),
    [
        (_stability("consistent_fail", code=127), "not_run"),  # environment
        (_stability("consistent_fail", out=_APP_NOT_HEALTHY_MARKER), None),
        (_stability("flaky"), "flag"),
        (_stability("error"), "flag"),
    ],
)
def test_other_failures_keep_their_verdict(tmp_path, stability, expected):
    row = _stamp(tmp_path, stability, "flag")
    if expected is None:  # app never came up: not judged against the test
        assert row["verdict"] != "reject"
    else:
        assert row["verdict"] == expected


def test_a_remaining_type_error_keeps_the_verdict_and_holds_the_file(tmp_path):
    from dataclasses import replace

    stability = replace(_stability("stable", code=0), compiler_output=_TSC)
    row = _stamp(tmp_path, stability)
    assert row["verdict"] == "accept"
    assert row["not_committed"].startswith("type error: tests/a.test.ts(2,12)")


def _row(tid: str, verdict: str, stability: str, **more) -> dict:
    return {
        "test_id": tid,
        "test_file": f"tests/{tid}.test.ts",
        "verdict": verdict,
        "signals_summary": {"stability": stability},
        "framework": "vitest",
        **more,
    }


@pytest.mark.parametrize(
    ("stability", "held"),
    [("stable", False), ("not_run", False), ("flaky", True), ("error", True)],
)
def test_only_a_test_that_passed_every_run_is_committed(
    tmp_path, monkeypatch, stability, held
):
    asked = []

    def _write_tests(request, **_k):
        asked.append(request)
        return GitWriteResult(ok=True, dry_run=True, committed_paths=())

    monkeypatch.setattr(git_writer, "write_tests_to_branch", _write_tests)
    row = _row("a", "flag", stability)
    cand = TriageCandidate("a", row["test_file"], row, "x\n")
    got = _run_git_side_effect(tmp_path, [], [cand], {"branch": "b"})
    assert bool(got.get("not_committed")) is held
    assert bool(asked) is not held


async def test_the_counts_say_what_is_committed(tmp_path, monkeypatch):
    """Every good-looking test left out: 0 committed, and the criterion is not met."""
    import json

    rows = [_row("a", "accept", "stable", not_committed="type error: TS1")]
    _write(tmp_path, rows[0]["test_file"], "x\n")
    _write(tmp_path, "findings/verdicts.json", json.dumps({"verdicts": rows}))
    plan = {"phases": [{"phase": 1, "name": "AC#1: a", "subtasks": [{"id": "a"}]}]}
    _write(tmp_path, "test_plan.json", json.dumps(plan))
    _write(tmp_path, "context/source.json", json.dumps({"branch": "b"}))
    monkeypatch.setenv("TFACTORY_TRIAGER_GIT_WRITE", "1")
    monkeypatch.setattr(
        git_writer,
        "write_tests_to_branch",
        lambda *a, **k: pytest.fail("nothing is fit to commit"),
    )
    assert await run_triager(tmp_path, tmp_path)
    status = json.loads((tmp_path / "status.json").read_text())
    assert status["committed_count"] == 0
    assert status["ac_fidelity"]["verified"] == 0
    report = (tmp_path / "findings" / "triage_report.md").read_text()
    assert "| Committed (accept) | 0 |" in report
    assert "not committed: type error: TS1" in report


def _lane(monkeypatch, proj: Path, spec: Path) -> list[str]:
    """A vitest lane whose tsc complains while the untyped text is staged."""
    scripts: list[str] = []

    class _Sandbox:
        def run(self, _cmds, **kw):
            scripts.append((proj / nix_env._JOB_SCRIPT).read_text())
            out = "".join(
                f"__PYTEST_RUN={i}\n      Tests  1 passed (1)\n__PYTEST_EXIT=0\n"
                for i in (1, 2, 3)
            )
            if (proj / _REL).read_text() == _TYPO:
                out += (
                    f"__TF_TSC__\n{_TSC}  Continued.\nsrc/app.ts(1,1): error TS1: app\n"
                )
            return SimpleNamespace(stdout=out, returncode=0)

    monkeypatch.setattr(
        nix_env, "materialize_flake", lambda *a, **k: SimpleNamespace(generated=False)
    )
    monkeypatch.setattr(nix_env, "nix_runner_from_env", _Sandbox)
    return scripts


def _project(tmp_path: Path, source: str) -> tuple[Path, Path]:
    spec, proj = tmp_path / "spec", tmp_path / "proj"
    subprocess.run(["git", "init", "-q", str(proj)], check=True)
    _write(proj, "package.json", '{"devDependencies": {"vitest": "1"}}')
    _write(proj, "tsconfig.json", "{}")
    _write(spec, _REL, source)
    return spec, proj


def test_only_the_generated_files_type_errors_count(tmp_path, monkeypatch):
    spec, proj = _project(tmp_path, _TYPO)
    scripts = _lane(monkeypatch, proj, spec)
    res = nix_env.run_jest_lane_via_nix(spec / _REL, proj, spec, framework="vitest")
    assert "tsc --noEmit" in scripts[0]
    assert res.type_errors == f"{_TSC}  Continued."
    assert "TS7006" not in res.stdout


def test_no_tsconfig_means_no_check(tmp_path, monkeypatch):
    spec, proj = _project(tmp_path, _TYPO)
    (proj / "tsconfig.json").unlink()
    scripts = _lane(monkeypatch, proj, spec)
    nix_env.run_jest_lane_via_nix(spec / _REL, proj, spec, framework="vitest")
    assert "tsc" not in scripts[0]


@pytest.mark.parametrize("framework", ["vitest", "jest"])
async def test_a_type_error_goes_back_to_the_author(tmp_path, monkeypatch, framework):
    spec, proj = _project(tmp_path, _TYPO)
    _lane(monkeypatch, proj, spec)
    prompts = _session(monkeypatch, _TYPED)
    sub = _sub("typescript", _REL) | {"framework": framework}
    bundles = evaluator._build_all_bundles(spec, proj, [], [], [], [sub], [])
    assert bundles[0].stability.verdict == StabilityVerdict.STABLE
    assert "TS7006" in bundles[0].stability.compiler_output
    (bundle,) = await evaluator._repair_uncompilable(
        spec, proj, bundles, {"jest": [sub]}, {}, verbose=False
    )
    assert "TS7006" in prompts[0]
    assert bundle.repairs == 1 and not bundle.stability.compiler_output
