"""TFactory adds formatted Rust and Go tests, and says so when it cannot (#2072)."""

from __future__ import annotations

import base64
import json
import re
from pathlib import Path

import pytest
from agents import format_tests, nix_env
from agents.evaluator import _build_all_bundles
from agents.format_tests import format_staged, report_section
from agents.triager import _render_and_write_report
from tools.runners.docker_runner import DockerRunResult


class _Sandbox:
    """Answers the format Job; "formats" by adding a line to each file it names."""

    def __init__(self, project: Path, *, exit_code: int = 0, answer: bool = True):
        self.project, self.exit_code, self.answer = project, exit_code, answer
        self.scripts: list[str] = []

    def run(self, commands, *, workdir, timeout):
        script = (self.project / nix_env._JOB_SCRIPT).read_text()
        self.scripts.append(script)
        out = [f"__TF_FMT_EXIT={self.exit_code}"]
        named = re.findall(r"'/(?:tmp/tf_fmt|work)/([^']+\.(?:rs|go))'", script)
        for n, rel in enumerate(named):
            source = (self.project / rel).read_bytes()
            if self.answer:
                done = base64.b64encode(source + b"// formatted\n").decode()
                out.append(f"__TF_FMT_FILE={n} {done}")
        return DockerRunResult(
            returncode=0,
            stdout="\n".join(out) + "\n",
            stderr="",
            junit_xml_path=None,
            coverage_xml_path=None,
            argv=[],
        )


def _setup(tmp_path: Path, monkeypatch, language: str, **sandbox):
    spec, project = tmp_path / "spec", tmp_path / "project"
    spec.mkdir()
    project.mkdir()
    (project / "Cargo.toml").write_text('[package]\nname = "x"\n')
    (project / "go.mod").write_text("module x\n")
    rel = "tests/a.rs" if language == "rust" else "a_test.go"
    for root in (spec, project):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("source\n")
    box = _Sandbox(project, **sandbox)
    monkeypatch.setattr(nix_env, "nix_runner_from_env", lambda: box)
    return spec, project, rel, box, [{"id": "t", "files_to_create": [rel]}]


def _unformatted(spec: Path) -> dict:
    path = spec / "status.json"
    return (
        json.loads(path.read_text()).get("unformatted_tests", {})
        if path.exists()
        else {}
    )


@pytest.mark.parametrize("language", ["rust", "go"])
def test_run_and_commit_copies_get_the_same_bytes(tmp_path, monkeypatch, language):
    spec, project, rel, box, subs = _setup(tmp_path, monkeypatch, language)
    (project / "keep.txt").write_text("project file\n")

    format_staged(spec, project, language, subs, {rel: rel})

    assert (spec / rel).read_text() == "source\n// formatted\n"
    assert (project / rel).read_bytes() == (spec / rel).read_bytes()
    assert (project / "keep.txt").read_text() == "project file\n"
    assert not (project / nix_env._JOB_SCRIPT).exists()
    assert not (project / "flake.nix").exists()
    assert ("cargo fmt" in box.scripts[0]) is (language == "rust")
    assert ("gofmt" in box.scripts[0]) is (language == "go")
    assert not _unformatted(spec)


def test_renamed_go_file_and_its_source_match(tmp_path, monkeypatch):
    spec, project, rel, _box, subs = _setup(tmp_path, monkeypatch, "go")
    (project / rel).write_text("the project's own\n")
    (project / "a_tfgen0_test.go").write_text("source\n")

    format_staged(spec, project, "go", subs, {rel: "a_tfgen0_test.go"})

    assert (project / rel).read_text() == "the project's own\n"
    assert (project / "a_tfgen0_test.go").read_bytes() == (spec / rel).read_bytes()


def test_nothing_placed_for_the_language_starts_no_job(tmp_path, monkeypatch):
    spec, project, _rel, box, subs = _setup(tmp_path, monkeypatch, "go")

    format_staged(spec, project, "go", subs, {"other_test.go": "other_test.go"})

    assert box.scripts == []


@pytest.mark.parametrize("sandbox", [{"answer": False}, {"exit_code": 101}])
def test_a_failing_formatter_is_recorded(tmp_path, monkeypatch, sandbox):
    spec, project, rel, box, subs = _setup(tmp_path, monkeypatch, "rust", **sandbox)
    if "exit_code" in sandbox:  # cargo fmt that changes nothing and fails
        box.run = lambda *_a, **_k: DockerRunResult(
            0,
            "__TF_FMT_EXIT=101\n__TF_FMT_FILE=0 "
            + base64.b64encode(b"source\n").decode(),
            "",
            None,
            None,
            [],
        )

    format_staged(spec, project, "rust", subs, {rel: rel})

    assert (spec / rel).read_text() == "source\n"
    assert rel in _unformatted(spec)
    assert f"`{rel}`" in report_section(spec, [rel])
    assert report_section(spec, ["tests/other.rs"]) == ""


def test_no_sandbox_is_recorded_and_a_later_success_clears_it(tmp_path, monkeypatch):
    spec, project, rel, box, subs = _setup(tmp_path, monkeypatch, "go")
    monkeypatch.setattr(nix_env, "nix_runner_from_env", lambda: None)
    format_staged(spec, project, "go", subs, {rel: rel})
    assert rel in _unformatted(spec)

    monkeypatch.setattr(nix_env, "nix_runner_from_env", lambda: box)
    format_staged(spec, project, "go", subs, {rel: rel})
    assert not _unformatted(spec)


def test_a_symlinked_test_is_left_alone(tmp_path, monkeypatch):
    spec, project, rel, box, subs = _setup(tmp_path, monkeypatch, "go")
    target = tmp_path / "outside"
    target.write_text("source\n")
    (project / rel).unlink()
    (project / rel).symlink_to(target)

    format_staged(spec, project, "go", subs, {rel: rel})

    assert target.read_text() == "source\n"
    assert box.scripts == []


def test_the_lane_runs_the_formatted_bytes(tmp_path, monkeypatch):
    spec, project, rel, _box, _subs = _setup(tmp_path, monkeypatch, "rust")
    ran: list[str] = []

    def _lane(*_a, **_k):
        ran.append((project / rel).read_text())
        return None

    monkeypatch.setattr("agents.nix_rust_lane.run_cargo_lane_via_nix", _lane)
    subtask = {"id": "t", "language": "rust", "files_to_create": [rel]}

    _build_all_bundles(spec, project, [], [], [], [], [], rust=[subtask])

    assert ran
    assert set(ran) == {"source\n// formatted\n"}


def test_the_report_names_an_unformatted_test(tmp_path, monkeypatch):
    spec = tmp_path / "spec"
    spec.mkdir()
    (spec / "status.json").write_text(
        json.dumps({"unformatted_tests": {"tests/a.rs": "rustfmt failed"}})
    )

    class _Row:
        test_id = "t"
        test_file = "tests/a.rs"
        verdict = {"verdict": "accept"}
        source = "source\n"
        verdict_label = "accept"

    monkeypatch.setattr(
        format_tests, "report_section", lambda *_a: "## Not formatted\n- x"
    )
    monkeypatch.setattr("agents.triage_report.build_report", lambda **_k: None)
    monkeypatch.setattr("agents.triage_report.render_json", lambda _r: "{}")
    monkeypatch.setattr("agents.triage_report.render_markdown", lambda _r: "# R")

    class _Dedup:
        collisions = ()

    _, report_md = _render_and_write_report(
        spec, "initial", [_Row()], [], [], [], _Dedup(), [], {}
    )

    assert "## Not formatted" in report_md
