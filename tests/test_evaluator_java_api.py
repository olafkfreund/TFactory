"""api-lane Java suites run with mvn/gradle or say why they did not (#1929)."""

from __future__ import annotations

from pathlib import Path

import pytest
from agents.evaluator import _build_all_bundles, _class_outcome, _stamp_measured_signals
from tools.runners.docker_runner import DockerRunResult

_CASE = '<testsuites><testcase classname="com.x.OrderApiTest" name="t">{}</testcase></testsuites>'


def _subtask(framework: str, name: str) -> dict:
    return {
        "id": "st-api",
        "status": "completed",
        "lane": "api",
        "language": "java",
        "framework": framework,
        "files_to_create": [f"src/test/java/com/x/{name}"],
    }


def _build(
    tmp_path: Path,
    monkeypatch,
    st: dict,
    sandbox=object(),
    case: str = "",
    maven=None,
    before=(),
    unit=(),
    staged=None,
    gradle=False,
):
    spec_dir, project_dir = tmp_path / "spec", tmp_path / "project"
    for sub in (st, *unit):
        test_file = spec_dir / sub["files_to_create"][0]
        test_file.parent.mkdir(parents=True, exist_ok=True)
        test_file.write_text("x\n")
    project_dir.mkdir()
    if gradle:
        (project_dir / "build.gradle").write_text("")
    junit = tmp_path / "junit.xml"
    junit.write_text(_CASE.format(case))
    calls: list[str] = []

    def _maven(*_a, **_k):
        calls.append("mvn")
        return DockerRunResult(
            returncode=0, stdout="", junit_xml_path=junit, argv=["mvn"]
        )

    def _pytest_runner(*_a, **_k):
        def _run(*_args):
            calls.append("pytest")
            return DockerRunResult(returncode=4, stdout="", argv=["pytest"])

        return _run

    def _pytest_nix(*_a, **_k):
        calls.append("pytest-nix")
        return DockerRunResult(returncode=4, stdout="", argv=["pytest"])

    monkeypatch.setattr("agents.evaluator.run_pytest_lane_via_nix", _pytest_nix)
    monkeypatch.setattr("agents.nix_env.run_maven_lane_via_nix", maven or _maven)

    def _gradle(*_a, **_k):
        calls.append("gradle")
        return DockerRunResult(
            returncode=0, stdout="", junit_xml_path=junit, argv=["gradle"]
        )

    monkeypatch.setattr("agents.nix_env.run_gradle_lane_via_nix", _gradle)
    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", lambda: sandbox)
    monkeypatch.setattr("agents.evaluator._resolve_runner_fn", _pytest_runner)
    bundles = _build_all_bundles(
        spec_dir,
        project_dir,
        [],
        [],
        [*before, st],
        [],
        [],
        java=list(unit),
        staged_tests=staged,
    )
    return spec_dir, bundles, calls


@pytest.mark.parametrize(
    ("tool", "language"), [("mvn", "java"), ("gradle", "Java"), ("mvn", None)]
)
def test_junit_api_suite_runs_with_the_build_tool(
    tmp_path: Path, monkeypatch, tool, language
) -> None:
    # Nix verify mode batches a subtask with no language into a pytest Job.
    monkeypatch.setenv("TFACTORY_VERIFY_BACKEND", "nixjob")
    st = _subtask("junit", "OrderApiTest.java") | {"language": language}
    _spec, bundles, calls = _build(tmp_path, monkeypatch, st, gradle=tool == "gradle")
    assert calls == [tool] * 3
    assert bundles[0].stability.verdict.value == "stable"
    assert bundles[0].coverage_na_reason == "api lane — no line coverage"


@pytest.mark.parametrize(
    ("framework", "name", "sandbox", "reason"),
    [
        ("karate", "orders.feature", object(), "does not run Karate"),
        ("junit", "OrderApiTest.java", None, "TFACTORY_NIX_RUNNER_IMAGE unset"),
    ],
)
def test_unrunnable_suite_is_flagged_with_the_reason(
    tmp_path: Path, monkeypatch, framework, name, sandbox, reason
) -> None:
    st = _subtask(framework, name)
    spec_dir, bundles, calls = _build(tmp_path, monkeypatch, st, sandbox)
    assert calls == []
    for judged in ("accept", "reject"):
        doc = {"verdicts": [{"test_id": "st-api", "verdict": judged}]}
        _stamp_measured_signals(spec_dir, doc, bundles)
        (row,) = doc["verdicts"]
        assert row["verdict"] == "flag"
        assert any("not run: " in r and reason in r for r in row["reasons"])


def test_skipped_suite_did_not_run(tmp_path: Path, monkeypatch) -> None:
    st = _subtask("junit", "OrderApiTest.java")
    _spec, bundles, _calls = _build(tmp_path, monkeypatch, st, case="<skipped/>")
    assert bundles[0].stability.verdict.value == "error"
    assert bundles[0].stability.error_message.startswith("not run: ")


@pytest.mark.parametrize("lane_result", ["empty report", "no lane result"])
def test_build_with_no_test_results_did_not_run(
    tmp_path: Path, monkeypatch, lane_result
) -> None:
    st = _subtask("junit", "OrderApiTest.java")
    report = tmp_path / "empty.xml"
    report.write_text("<testsuites></testsuites>")
    res = DockerRunResult(
        returncode=1, stdout="BUILD FAILURE", junit_xml_path=report, argv=["mvn"]
    )
    spec_dir, bundles, _calls = _build(
        tmp_path,
        monkeypatch,
        st,
        maven=lambda *_a, **_k: res if lane_result == "empty report" else None,
    )
    doc = {"verdicts": [{"test_id": "st-api", "verdict": "reject"}]}
    _stamp_measured_signals(spec_dir, doc, bundles)
    (row,) = doc["verdicts"]
    assert row["verdict"] == "flag"
    assert any(r.startswith("not run: the build produced no") for r in row["reasons"])


def test_one_run_without_a_report_did_not_run(tmp_path: Path, monkeypatch) -> None:
    st = _subtask("junit", "OrderApiTest.java")
    report = tmp_path / "ok.xml"
    report.write_text(_CASE.format(""))
    ok = DockerRunResult(returncode=0, stdout="", junit_xml_path=report, argv=["mvn"])
    lost = DockerRunResult(returncode=1, stdout="JOB LOST", argv=["mvn"])
    results = iter([ok, lost, ok])
    _spec, bundles, _calls = _build(
        tmp_path, monkeypatch, st, maven=lambda *_a, **_k: next(results)
    )
    assert bundles[0].stability.verdict.value == "error"
    assert bundles[0].stability.error_message.startswith("not run: ")
    assert "JOB LOST" in bundles[0].stability.error_message


def test_missing_first_file_does_not_hide_a_skipped_second_suite(
    tmp_path: Path, monkeypatch
) -> None:
    gone = _subtask("junit", "GoneApiTest.java") | {"id": "st-gone"}
    st = _subtask("junit", "OrderApiTest.java")
    _spec, bundles, _calls = _build(
        tmp_path, monkeypatch, st, case="<skipped/>", before=[gone]
    )
    assert {b.test_id: b.stability.verdict.value for b in bundles} == {
        "st-gone": "error",
        "st-api": "error",
    }


def test_api_suite_is_staged_after_the_unit_run(tmp_path: Path, monkeypatch) -> None:
    st = _subtask("junit", "OrderApiTest.java")
    unit = _subtask("junit", "OrderTest.java") | {"id": "st-unit", "lane": "unit"}
    api_file = tmp_path / "project" / st["files_to_create"][0]
    seen: list[bool] = []
    staged: set[Path] = set()

    def _maven(*_a, **_k):
        seen.append(api_file.exists())
        return DockerRunResult(returncode=0, stdout="", argv=["mvn"])

    _build(tmp_path, monkeypatch, st, maven=_maven, unit=[unit], staged=staged)
    assert seen == [False] * 3 + [True] * 3
    assert api_file in staged


def test_one_skipped_case_does_not_hide_a_passing_one() -> None:
    report = (
        '<testcase classname="A" name="a"><skipped/></testcase>'
        '<testcase classname="A" name="b"/>'
    )
    assert _class_outcome(report, "A") is True
