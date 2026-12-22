"""Red proof (#1647): a temporary git repository and a fake runner, no Docker."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from agents import evaluator, red_proof

PASS = SimpleNamespace(returncode=0, stdout="1 passed in 0.01s", stderr="")
ASSERT_FAIL = SimpleNamespace(
    returncode=1,
    stdout=(
        "    def test_a():\n>       assert add(1, 2) == 3\nE       assert 4 == 3\n"
        "FAILED tests/test_t1.py::test_a - assert 4 == 3\n1 failed in 0.02s"
    ),
    stderr="",
)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """Base commit on ``main``, candidate commit on ``feature`` (checked out)."""
    sut = tmp_path / "sut"
    sut.mkdir()
    _git(sut, "init", "-q", "-b", "main")
    (sut / "mod.py").write_text("def add(a, b):\n    return a + b + 1\n")
    _git(sut, "add", ".")
    _git(sut, "commit", "-q", "-m", "base")
    _git(sut, "checkout", "-q", "-b", "feature")
    (sut / "mod.py").write_text("def add(a, b):\n    return a + b\n")
    _git(sut, "commit", "-q", "-am", "candidate")
    return sut


@pytest.fixture
def spec(tmp_path: Path) -> Path:
    spec_dir = tmp_path / "spec"
    (spec_dir / "tests").mkdir(parents=True)
    (spec_dir / "tests" / "test_t1.py").write_text("def test_a():\n    assert True\n")
    return spec_dir


def _plan(lane: str = "unit") -> dict:
    return {
        "phases": [
            {
                "subtasks": [
                    {"id": "t1", "lane": lane, "files_to_create": ["tests/test_t1.py"]}
                ]
            }
        ]
    }


def _row(test_id: str = "t1", **extra) -> dict:
    return {
        "test_id": test_id,
        "test_file": "tests/test_t1.py",
        "verdict": "accept",
        "reasons": ["judge said so"],
        **extra,
    }


def _bundle(spec_dir: Path, verdict: str = "stable", tail: str = "1 passed in 0.01s"):
    return SimpleNamespace(
        test_id="t1",
        test_file=spec_dir / "tests" / "test_t1.py",
        stability=SimpleNamespace(
            verdict=verdict,
            runs=(SimpleNamespace(returncode=0, stdout_tail=tail, stderr_tail=""),),
        ),
    )


class FakeRunner:
    """Answers by the checkout it is called with: the candidate, or the base."""

    def __init__(self, sut: Path, base, candidate=PASS):
        self.sut, self.base, self.candidate = sut.resolve(), base, candidate
        self.calls: list[str] = []
        self.base_dirs: list[Path] = []

    def __call__(self, test_file, project_dir, seed):
        on_candidate = Path(project_dir).resolve() == self.sut
        self.calls.append("candidate" if on_candidate else "base")
        if not on_candidate:
            self.base_dirs.append(Path(project_dir))
            assert (Path(project_dir) / "mod.py").read_text().endswith("+ 1\n")
        answer = self.candidate if on_candidate else self.base
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _worktrees(sut: Path) -> int:
    return len(_git(sut, "worktree", "list").splitlines())


def _prove(spec, repo, base, rows=None, plan=None, bundles=None, **kwargs):
    rows = rows if rows is not None else [_row()]
    runner = FakeRunner(repo, base)
    doc = red_proof.run_red_proof(
        spec,
        repo,
        rows,
        plan or _plan(),
        [_bundle(spec)] if bundles is None else bundles,
        runner,
        **kwargs,
    )
    assert _worktrees(repo) == 1  # the base checkout is gone
    assert all(row["verdict"] == "accept" for row in rows)  # never changes a verdict
    return rows, runner, doc


def test_fails_on_base_and_passes_on_candidate(spec, repo):
    rows, runner, doc = _prove(spec, repo, ASSERT_FAIL)
    proof = rows[0]["red_proof"]
    assert (proof["label"], proof["base"], proof["candidate"]) == (
        "fails_before",
        "failed",
        "passed",
    )
    assert "reason" not in proof
    assert proof["base_sha"] == _git(repo, "rev-parse", "main") == doc["base_sha"]
    assert doc["base_ref"] == "main"
    assert len(proof["test_sha256"]) == 64
    assert runner.calls == ["base"]  # candidate outcome came from the bundle
    assert rows[0]["reasons"] == ["judge said so"]


def test_pass_on_both_proves_nothing(spec, repo):
    rows, _, _ = _prove(spec, repo, PASS)
    assert rows[0]["red_proof"]["label"] == "passes_on_nothing"
    assert rows[0]["red_proof"]["base"] == "passed"
    assert "also passes on base" in rows[0]["reasons"][-1]
    assert rows[0]["reasons_source"][-1] == "system"


@pytest.mark.parametrize(
    ("base", "reason"),
    [
        (subprocess.TimeoutExpired("pytest", 1), "timeout"),
        (RuntimeError("boom"), "runner_error"),
        (SimpleNamespace(returncode=127, stdout="sh: pytest: not found", stderr=""), "environment"),
        (
            SimpleNamespace(returncode=2, stdout="", stderr="ModuleNotFoundError: No module named 'mod'"),
            "import",
        ),
        (
            SimpleNamespace(
                returncode=1,
                stdout="FAILED tests/test_x.py::test_a - ValueError: invalid configuration\n1 failed",
                stderr="",
            ),
            "error",
        ),
        (SimpleNamespace(returncode=125, stdout="1 skipped in 0.01s", stderr=""), "skipped"),
        (
            SimpleNamespace(
                returncode=1,
                stdout="E   AssertionError: fixture broke\nERROR tests/test_t1.py::test_a\n1 error in 0.02s",
                stderr="",
            ),
            "setup_error",
        ),
        (SimpleNamespace(returncode=0, stdout="1 xfailed in 0.01s", stderr=""), "no_pass"),
    ],
)  # fmt: skip
def test_base_run_that_is_not_an_assertion_failure_is_not_red(spec, repo, base, reason):
    rows, _, _ = _prove(spec, repo, base)
    proof = rows[0]["red_proof"]
    assert (proof["label"], proof["base"], proof["reason"]) == (
        "could_not_compare",
        "not_run",
        reason,
    )


def test_xfail_only_candidate_is_not_a_pass(spec, repo):
    rows, runner, _ = _prove(
        spec, repo, ASSERT_FAIL, bundles=[_bundle(spec, tail="1 xfailed in 0.01s")]
    )
    assert rows[0]["red_proof"]["reason"] == "candidate_not_passing"
    assert runner.calls == []


def test_failing_candidate_never_runs_base(spec, repo):
    rows, runner, _ = _prove(
        spec, repo, ASSERT_FAIL, bundles=[_bundle(spec, "consistent_fail")]
    )
    assert rows[0]["red_proof"] == {
        "label": "could_not_compare",
        "base": "not_run",
        "candidate": "failed",
        "reason": "candidate_not_passing",
        "base_sha": _git(repo, "rev-parse", "main"),
        "test_sha256": rows[0]["red_proof"]["test_sha256"],
    }
    assert runner.calls == []


@pytest.mark.parametrize("base", [ASSERT_FAIL, RuntimeError("boom")])
def test_cleanup_gets_the_base_directory_once(spec, repo, base):
    seen: list[Path] = []
    _, runner, _ = _prove(spec, repo, base, cleanup=seen.append)
    assert seen == runner.base_dirs
    assert len(seen) == 1
    assert not seen[0].exists()


def test_regenerated_row_gets_a_candidate_run(spec, repo):
    rows = [_row("t1-regen1", regenerated_from="t1")]
    rows, runner, _ = _prove(spec, repo, ASSERT_FAIL, rows=rows, bundles=[])
    assert runner.calls == ["candidate", "base"]
    assert rows[0]["red_proof"]["label"] == "fails_before"


def test_no_base_ref(spec, repo):
    _git(repo, "branch", "-D", "main")
    rows, runner, doc = _prove(spec, repo, ASSERT_FAIL)
    assert rows[0]["red_proof"]["reason"] == "base_ref_missing"
    assert doc == {"base_ref": None, "base_sha": None}
    assert runner.calls == []


def test_head_on_base(spec, repo):
    _git(repo, "checkout", "-q", "main")
    rows, runner, _ = _prove(spec, repo, ASSERT_FAIL)
    assert rows[0]["red_proof"]["reason"] == "base_equals_candidate"
    assert runner.calls == []


def test_base_ref_from_status_is_untrusted(spec, repo):
    (spec / "status.json").write_text(json.dumps({"base_ref": "--output=/tmp/x"}))
    rows, _, doc = _prove(spec, repo, ASSERT_FAIL)
    assert doc["base_ref"] == "main"  # fell through to the detected base
    assert rows[0]["red_proof"]["label"] == "fails_before"


def test_other_lane_is_not_supported(spec, repo):
    rows, runner, _ = _prove(spec, repo, ASSERT_FAIL, plan=_plan("api"))
    assert rows[0]["red_proof"]["reason"] == "lane_not_supported"
    assert runner.calls == []


def test_test_file_outside_the_spec_is_not_run(spec, repo):
    rows = [_row(test_file="../sut/mod.py")]
    rows, runner, _ = _prove(spec, repo, ASSERT_FAIL, rows=rows)
    assert rows[0]["red_proof"]["reason"] == "test_file_missing"
    assert runner.calls == []


def test_base_run_keeps_the_candidate_artifacts(spec, repo):
    artifacts = spec / "findings" / "_run_artifacts" / "test_t1"
    artifacts.mkdir(parents=True)
    (artifacts / "coverage.xml").write_text("candidate")

    class Writing(FakeRunner):
        def __call__(self, test_file, project_dir, seed):
            artifacts.mkdir(parents=True, exist_ok=True)
            (artifacts / "coverage.xml").write_text("base")
            return super().__call__(test_file, project_dir, seed)

    rows = [_row()]
    red_proof.run_red_proof(
        spec, repo, rows, _plan(), [_bundle(spec)], Writing(repo, ASSERT_FAIL)
    )
    assert rows[0]["red_proof"]["label"] == "fails_before"
    assert (artifacts / "coverage.xml").read_text() == "candidate"
    assert not artifacts.with_name("test_t1.candidate").exists()


# ─── Evaluator wiring (plan step 2) ─────────────────────────────────────


def _verdicts(spec: Path) -> Path:
    path = spec / "findings" / "verdicts.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"verdicts": [_row()]}, indent=2))
    (spec / "test_plan.json").write_text(json.dumps(_plan()))
    return path


def test_evaluator_writes_nothing_when_switched_off(spec, repo, monkeypatch):
    monkeypatch.delenv("TFACTORY_RED_PROOF", raising=False)
    monkeypatch.setattr(evaluator, "_resolve_runner_fn", pytest.fail)
    path = _verdicts(spec)
    before = path.read_bytes()
    evaluator._maybe_stamp_red_proof(spec, repo, [_bundle(spec)], path)
    assert path.read_bytes() == before


def test_evaluator_stamps_rows_and_drops_the_base_venv(
    spec, repo, monkeypatch, tmp_path
):
    venv = tmp_path / "tf-hostvenv-base"

    class Seeding(FakeRunner):
        def __call__(self, test_file, project_dir, seed):
            venv.mkdir(exist_ok=True)
            evaluator._HOST_VENVS[str(Path(project_dir).resolve())] = venv
            return super().__call__(test_file, project_dir, seed)

    runner = Seeding(repo, ASSERT_FAIL)
    monkeypatch.setenv("TFACTORY_RED_PROOF", "1")
    monkeypatch.setattr(evaluator, "_resolve_runner_fn", lambda *_: runner)
    path = _verdicts(spec)
    evaluator._maybe_stamp_red_proof(spec, repo, [_bundle(spec)], path)
    doc = json.loads(path.read_text())
    assert doc["verdicts"][0]["red_proof"]["label"] == "fails_before"
    assert doc["red_proof"]["base_ref"] == "main"
    assert str(runner.base_dirs[0].resolve()) not in evaluator._HOST_VENVS
    assert not venv.exists()
    assert _worktrees(repo) == 1


def test_evaluator_keeps_the_verdicts_when_red_proof_raises(spec, repo, monkeypatch):
    def _boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setenv("TFACTORY_RED_PROOF", "true")
    monkeypatch.setattr(evaluator, "_resolve_runner_fn", lambda *_: None)
    monkeypatch.setattr(red_proof, "run_red_proof", _boom)
    path = _verdicts(spec)
    before = path.read_bytes()
    evaluator._maybe_stamp_red_proof(spec, repo, [_bundle(spec)], path)
    assert path.read_bytes() == before


# ── test_changes stamping (#1647 step 4) ──────────────────────────────


def test_accepted_guard_file_reaches_verdicts_and_report(tmp_path):
    from agents import evaluator
    from agents.triage_report import build_report, render_markdown

    sd = tmp_path / "spec"
    (sd / "findings").mkdir(parents=True)
    declared = [{"file": "tests/a.py", "why": "renamed fixture"}]
    (sd / "findings" / "test_change_guard.json").write_text(
        json.dumps({"status": "accepted", "declared": declared})
    )
    evaluator._write_deterministic_verdicts(sd, "initial", [])
    vp = sd / "findings" / "verdicts.json"
    assert json.loads(vp.read_text())["test_changes"] == declared
    vp.write_text(json.dumps({"verdicts": []}))
    evaluator._apply_lane_attribution(sd, vp)
    doc = json.loads(vp.read_text())
    assert doc["test_changes"] == declared
    report = build_report(
        mode="initial", generated_at="t", committed=[], flagged=[], rejected=[],
        collisions=[], dedup_input_count=0, test_changes=doc["test_changes"],
    )  # fmt: skip
    assert "`tests/a.py` — renamed fixture" in render_markdown(report)
    (sd / "findings" / "test_change_guard.json").write_text(
        json.dumps({"status": "rejected"})
    )
    evaluator._write_deterministic_verdicts(sd, "initial", [])
    assert "test_changes" not in json.loads(vp.read_text())
