"""A committed test never breaks the project (#2057)."""

from __future__ import annotations

import json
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


def _runs(*codes: int) -> StabilityResult:
    return StabilityResult(
        verdict=StabilityVerdict.FLAKY,
        runs=tuple(StabilityRun(returncode=c, stdout_tail="boom") for c in codes),
        seed=0,
        rerun_count=len(codes),
    )


@pytest.mark.parametrize(
    ("stability", "expected"),
    [
        (_stability("consistent_fail", code=127), "not_run"),  # environment
        (_stability("consistent_fail", out=_APP_NOT_HEALTHY_MARKER), None),
        (_runs(1, 0, 1), "flag"),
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
    assert "--noEmit" in scripts[0]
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


# ─── review round 1 ───

_VITE_ROOT = """{
  // Vite's own root: it checks nothing itself
  "files": [],
  "references": [{ "path": "./tsconfig.app.json" }, { "path": "./tsconfig.node.json" },],
}
"""


def _script(tmp_path, monkeypatch, rel: str, configs: dict[str, str]) -> str:
    spec, proj = tmp_path / "spec", tmp_path / "proj"
    subprocess.run(["git", "init", "-q", str(proj)], check=True)
    _write(proj, "package.json", '{"devDependencies": {"vitest": "1"}}')
    for name, text in configs.items():
        _write(proj, name, text)
    _write(spec, rel, _TYPED)
    seen: list[str] = []

    class _Sandbox:
        def run(self, _cmds, **kw):
            seen.append((proj / nix_env._JOB_SCRIPT).read_text())
            return SimpleNamespace(
                stdout="__PYTEST_RUN=1\n      Tests  1 passed (1)\n__PYTEST_EXIT=0\n",
                returncode=0,
            )

    monkeypatch.setattr(
        nix_env, "materialize_flake", lambda *a, **k: SimpleNamespace(generated=False)
    )
    monkeypatch.setattr(nix_env, "nix_runner_from_env", _Sandbox)
    nix_env.run_jest_lane_via_nix(spec / rel, proj, spec, framework="vitest")
    return seen[0]


def test_a_solution_tsconfig_checks_its_projects(tmp_path, monkeypatch):
    configs = {
        "tsconfig.json": _VITE_ROOT,
        "tsconfig.app.json": '{"include": ["src"]}',
        "tsconfig.node.json": '{"include": ["vite.config.ts"]}',
    }
    script = _script(tmp_path, monkeypatch, "src/a.test.ts", configs)
    assert "-p 'tsconfig.app.json' " in script and "-p 'tsconfig.node.json' " in script
    assert "-p 'tsconfig.json' " not in script
    # nothing is written into the checkout, and no build mode
    assert "--noEmit --incremental --tsBuildInfoFile /tmp/" in script
    assert " -b " not in script


def test_the_nearest_tsconfig_owns_the_test(tmp_path, monkeypatch):
    configs = {"packages/api/tsconfig.json": "{}"}
    rel = "packages/api/tests/a.test.ts"
    script = _script(tmp_path, monkeypatch, rel, configs)
    assert "cd '/work/packages/api' " in script and "-p 'tsconfig.json' " in script
    out = f"__PYTEST_EXIT=0\n__TF_TSC__\ntests/a.test.ts(1,1): error TS1: x\n{_TSC}"
    res = nix_env._jest_result(out, tmp_path / "proj", rel)
    assert res.type_errors.splitlines()[0] == "tests/a.test.ts(1,1): error TS1: x"


def test_an_unbuilt_reference_is_not_a_type_error(tmp_path):
    out = (
        "x\n__TF_TSC__\na.test.ts(1,1): error TS6305: Output file has not been built\n"
    )
    assert not nix_env._jest_result(out, tmp_path, "a.test.ts").type_errors


@pytest.mark.parametrize(
    ("codes", "verdict"),
    [((1, 2, 1), "reject"), ((1, 0, 1), "flag"), ((1, 127, 1), "flag")],
)
def test_runs_that_all_failed_are_not_flaky(tmp_path, codes, verdict):
    assert _stamp(tmp_path, _runs(*codes))["verdict"] == verdict


_NO_LANE = {
    "go": "a_test.go",
    "kotlin": "src/test/kotlin/ATest.kt",
    "java": "src/test/java/ATest.java",
    "shell": "tests/a.bats",
    "rust": "tests/a.rs",
}


@pytest.mark.parametrize("language", _NO_LANE)
def test_a_lane_that_is_not_available_rejects_nothing(tmp_path, monkeypatch, language):
    monkeypatch.delenv("TFACTORY_NIX_RUNNER_IMAGE", raising=False)
    rel = _NO_LANE[language]
    spec, proj = tmp_path / "spec", tmp_path / "proj"
    for name, text in (("go.mod", "module m\n"), ("Cargo.toml", "[package]\n")):
        _write(proj, name, text)
    _write(spec, rel, "func TestA(t *testing.T) {}\n#[test]\nfn a() {}\n")
    lanes = {k: [] for k in _NO_LANE}
    lanes[language] = [_sub(language, rel)]
    bundles = evaluator._build_all_bundles(
        spec,
        proj,
        [],
        [],
        [],
        [],
        lanes["go"],
        lanes["kotlin"],
        lanes["java"],
        lanes["shell"],
        lanes["rust"],
    )
    doc = {"verdicts": [{"test_id": "a", "verdict": "accept"}]}
    evaluator._enrich_evaluator_verdicts(spec, doc, bundles)
    assert doc["verdicts"][0]["verdict"] in ("not_run", "flag")


def test_a_batched_run_that_raised_is_not_a_lane_that_records_none(
    tmp_path, monkeypatch
):
    _write(tmp_path, _REL, "x\n")

    def _boom(*_a, **_k):
        raise RuntimeError("the job was not created")

    monkeypatch.setattr(evaluator, "_nix_verify_mode", lambda *a: True)
    monkeypatch.setattr(evaluator, "_nix_batched_stability", _boom)
    sub = _sub("typescript", _REL) | {"framework": "jest"}
    got = evaluator._stability_for_subtask(tmp_path, tmp_path, sub, None)
    assert got.verdict == StabilityVerdict.ERROR
    row = _stamp(tmp_path, got)
    assert row["signals_summary"]["stability"] == "error"
    assert row["verdict"] == "flag"


def test_of_two_equal_tests_the_one_that_can_be_committed_is_kept():
    from agents.triager import _dedup_and_rank

    keepers = [
        TriageCandidate(t, f"{t}.py", _row(t, "flag", s), "x = 1\n")
        for t, s in (("bad", "flaky"), ("good", "stable"), ("later", "stable"))
    ]
    _, _, flagged = _dedup_and_rank(keepers)
    assert [c.test_id for c in flagged] == ["good"]


def test_a_judge_cannot_hold_a_file_back(tmp_path):
    _write(tmp_path, _REL, "x\n")
    bundle = evaluator.EvaluatorSignals(
        test_id="a",
        test_file=tmp_path / _REL,
        target="x",
        rationale="AC#1: a",
        coverage_delta=None,
        stability=_stability("stable", code=0),
        mutation=None,
        lint_promotion=None,
    )
    doc = {"verdicts": [{"test_id": "a", "verdict": "accept", "not_committed": "no"}]}
    evaluator._stamp_measured_signals(tmp_path, doc, [bundle])
    assert "not_committed" not in doc["verdicts"][0]


# ─── review round 2 ───


def test_a_runner_that_did_not_install_is_not_a_failed_test(tmp_path):
    out = "__JEST_SETUP_FAILED: npm install of the package failed"
    stability = _stability("consistent_fail", out=out)
    assert stability.failure_kind == "environment"
    assert _stamp(tmp_path, stability)["verdict"] == "not_run"


@pytest.mark.parametrize(
    ("cases", "expected"),
    [('<testcase classname="m/a" name="TestGood"/>', True), ("", None)],
)
def test_another_packages_build_failure_does_not_take_a_pass_away(cases, expected):
    report = f"<testsuites><testsuite>{cases}</testsuite></testsuites>"
    output = "FAIL\tm/b [build failed]\n"
    got = evaluator._go_outcome(
        (report, output, 1), "m/a", ["TestGood"], "a/a_test.go", "a/a_test.go"
    )
    assert got is expected


@pytest.mark.parametrize(
    ("keys", "spec", "expected"),
    [
        (
            {"admin/login.spec.ts": False, "user/login.spec.ts": True},
            "tests/user/login.spec.ts",
            "stable",
        ),
        ({"admin/login.spec.ts": True}, "tests/user/login.spec.ts", None),
        ({"login.spec.ts": True}, "tests/e2e/login.spec.ts", "stable"),
    ],
)
def test_a_browser_result_is_matched_by_path(tmp_path, keys, spec, expected):
    _write(tmp_path, "findings/browser_evidence.json", json.dumps(keys))
    got = evaluator._browser_evidence_stability(tmp_path, {"files_to_create": [spec]})
    assert (got and got.verdict.value) == expected


def test_references_that_are_not_a_list_count_as_none(tmp_path):
    _write(tmp_path, "tsconfig.json", '{"files": [], "references": 1}')
    config = tmp_path / "tsconfig.json"
    assert nix_env._ts_projects(config, tmp_path, set()) == [config]


def test_a_test_that_prints_the_type_check_mark_keeps_its_result(tmp_path):
    out = "__PYTEST_RUN=1\n\n__TF_TSC__\nx\n__PYTEST_EXIT=0\n"
    res = nix_env._jest_result(out, tmp_path, "a.test.ts")
    assert res.returncode == 0 and res.stdout == out


# ─── a failed test shows its own output (#2066) ───

_GO_REPORT = """<testsuites>
<testsuite name="m/cmd/tally"><testcase classname="m/cmd/tally" name="TestREADME">
<failure message="Failed">README.md does not mention exit code 0</failure></testcase></testsuite>
<testsuite name="m/filter"><testcase classname="m/filter" name="TestWindow"/>
<testcase classname="m/filter" name="TestWindow/instant">
<failure message="Failed">ac9_test.go:99: 09:59:59Z should match</failure></testcase>
<testcase classname="m/filter" name="TestWindowOther">
<failure message="Failed">a neighbour in the same package</failure></testcase>
</testsuite></testsuites>"""


def test_a_failed_go_test_shows_only_its_own_failure():
    record = (_GO_REPORT, "the whole module", 1)
    got = evaluator._go_own_output(record, "m/filter", ["TestWindow"])
    assert got == "ac9_test.go:99: 09:59:59Z should match"
    assert (
        evaluator._go_outcome(record, "m/filter", ["TestWindow"], "a_test.go", "a")
        is False
    )
    assert evaluator._go_own_output(record, "m/filter", ["TestGone"]) == ""
    assert (
        evaluator._go_own_output(("<broken", "", 1), "m/filter", ["TestWindow"]) == ""
    )


def _cargo(name: str, said: str) -> str:
    return (
        f"     Running tests/{name}.rs (target/debug/deps/{name}-1)\n{said}\n"
        "test result: FAILED. 0 passed; 1 failed; 0 ignored;\n"
    )


def test_a_failed_rust_test_shows_only_its_own_target():
    output = _cargo("first", "panicked: one") + _cargo("second", "panicked: two")
    got = evaluator._rust_own_output(output, "tests/second.rs")
    assert "panicked: two" in got
    assert "panicked: one" not in got
    # Two members of a workspace with one file name: nobody knows whose it is.
    twice = output + _cargo("second", "panicked: three")
    assert evaluator._rust_own_output(twice, "a/tests/second.rs") == ""


def test_the_own_output_is_shown_and_the_run_evidence_stays():
    shared = _stability(
        "consistent_fail", out="1 failed\na_test.go:1: README.md is short"
    )
    records = ["r"] * len(shared.runs)
    got = evaluator._per_test_stability(
        shared, records, lambda _r: False, lambda _r: "x_test.go:9: want 3"
    )
    assert got.failure_messages == "x_test.go:9: want 3"
    assert "1 failed" in got.runs[0].stdout_tail
    assert got.ran_and_failed
    assert evaluator._failing_output_excerpt(got) == "`x_test.go:9: want 3`"
    long = evaluator._per_test_stability(
        shared, records, lambda _r: False, lambda _r: "x" * 99999
    )
    assert len(long.failure_messages) < 4000
    none = evaluator._per_test_stability(
        shared, records, lambda _r: False, lambda _r: ""
    )
    assert none.failure_messages == ""
    assert "README.md" in evaluator._failing_output_excerpt(none)


_JVM_REPORTS = Path(__file__).parent / "fixtures" / "jvm_reports"


def _graded(report: str, name: str) -> StabilityResult:
    run = StabilityRun(returncode=1, stdout_tail="the whole build failed")
    shared = StabilityResult(
        verdict=StabilityVerdict.CONSISTENT_FAIL, runs=(run,), seed=1, rerun_count=1
    )
    return evaluator._per_class_stability(
        shared, [report], {"files_to_create": [f"src/test/java/demo/{name}.java"]}
    )


@pytest.mark.parametrize("build", ["maven", "gradle"])
def test_a_failed_java_class_shows_only_its_own_failures(build):
    report = (_JVM_REPORTS / f"{build}-junit.xml").read_text()
    said = _graded(report, "WidgetTest").failure_messages
    assert "widget & name" in said and "inner boom" in said  # its nested class too
    passed = _graded(report, "WidgetRegen1Test")
    assert passed.verdict == StabilityVerdict.STABLE
    assert passed.failure_messages == ""


def test_a_failed_kotlin_class_shows_its_own_failure():
    report = (_JVM_REPORTS / "gradle-junit.xml").read_text()
    said = _graded(report, "GadgetRegen1Test").failure_messages
    assert "expected: <1> but was: <2>" in said and "inner boom" not in said


def test_two_classes_of_one_name_quote_neither():
    case = '<testcase name="a" classname="{}.XTest"><failure>boom</failure></testcase>'
    report = f"<testsuites>{case.format('a')}{case.format('b')}</testsuites>"
    assert _graded(report, "XTest").failure_messages == ""
