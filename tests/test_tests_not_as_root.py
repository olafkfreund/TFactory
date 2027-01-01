"""#2058: the project's tests do not run as root; a missing step is not a flag."""

import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from agents import evaluator, nix_env, nix_rust_lane, nix_shell_lane
from prompts_pkg.prompts import get_tfactory_evaluator_prompt

PROMPT = Path(__file__).parent.parent / "apps/backend/prompts/evaluator.md"


def _fake(bin_dir: Path, name: str, body: str) -> None:
    path = bin_dir / name
    path.write_text(f"#!/bin/sh\n{body}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _start(tmp_path: Path, uid: str, *, owner: str = "1234", broken: str = "") -> str:
    """Run a job script starting with the preamble, with root's tools faked."""
    bin_dir, work, store = tmp_path / "bin", tmp_path / "work", tmp_path / "store"
    for folder in (bin_dir, work, store / "bin"):
        folder.mkdir(parents=True)
    _fake(bin_dir, "id", f'echo "${{FAKE_UID:-{uid}}}"')
    _fake(bin_dir, "nix", "exit 1" if broken == "nix" else f"echo {store}")
    _fake(bin_dir, "stat", f'echo "$4" >> {tmp_path}/asked\necho {owner}')
    _fake(bin_dir, "chown", f'echo "$@" >> {tmp_path}/owned')
    if broken == "mkdir":
        _fake(bin_dir, "mkdir", "exit 1")
    if broken == "find":
        _fake(bin_dir, "find", "exit 1")
    if broken != "find":
        _fake(bin_dir, "find", f'echo "$@" >> {tmp_path}/handed')
    # Takes the uid it is given, drops its other flags and runs the rest.
    _fake(
        store / "bin",
        "setpriv",
        'export FAKE_UID="${1#--reuid=}"\n'
        'while [ "${1#--}" != "$1" ]; do shift; done\n'
        'exec "$@"',
    )
    preamble = nix_env.TEST_USER_PREAMBLE.replace("/tmp/tf_", f"{tmp_path}/tf_")
    preamble = preamble.replace("/etc/passwd", f"{tmp_path}/passwd")
    (tmp_path / "passwd").write_text("root:x:0:0::/root:/bin/sh\n")
    script = work / "job.sh"
    script.write_text(
        "set +e\n" + preamble + 'echo "as $(id -u) HOME=$HOME TMPDIR=$TMPDIR"\n'
    )
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "TMPDIR": "/tmp/nix-shell.x"}
    done = subprocess.run(
        ["bash", str(script)], env=env, capture_output=True, text=True, timeout=30
    )
    return done.stdout


@pytest.mark.parametrize(("owner", "runs_as"), [("1234", "1234"), ("0", "65532")])
def test_root_starts_the_script_again_as_its_owner(tmp_path, owner, runs_as):
    out = _start(tmp_path, "0", owner=owner)
    assert out == f"as {runs_as} HOME={tmp_path / 'tf_home'} TMPDIR=/tmp/nix-shell.x\n"
    # nix's own temporary folder goes to the user, /tmp itself does not.
    owned = (tmp_path / "owned").read_text().split()
    assert "/tmp/nix-shell.x" in owned and "/tmp" not in owned
    assert f":{runs_as}:" in (tmp_path / "passwd").read_text()
    # The script's owner, not the folder's: a packed job's /work is root's.
    asked = (tmp_path / "asked").read_text().split()
    assert set(asked) == {str(tmp_path / "work" / "job.sh")}
    # Only what root left in the worktree changes hands.
    handed = (tmp_path / "handed").read_text()
    assert handed.startswith(f"-H {tmp_path / 'work'} -user 0 -exec chown -h ")


@pytest.mark.parametrize(
    ("broken", "why"),
    [
        ("nix", "setpriv is not available"),
        ("mkdir", "no temporary HOME could be made"),
        ("find", "root's files could not be handed to 1234:1234"),
    ],
)
def test_it_runs_as_before_and_says_what_failed(tmp_path, broken, why):
    out = _start(tmp_path, "0", broken=broken)
    assert f"tfactory: {why}: the test runs as root" in out
    assert "as 0 " in out


def test_a_job_that_is_not_root_is_left_alone(tmp_path):
    assert _start(tmp_path, "1000") == "as 1000 HOME= TMPDIR=/tmp/nix-shell.x\n"


class _Capture:
    def __init__(self):
        self.scripts = []

    def run(self, _commands, *, workdir=None, timeout=900):
        self.scripts.append((Path(workdir) / nix_env._JOB_SCRIPT).read_text())
        return SimpleNamespace(stdout="", stderr="", returncode=1)


def _project(tmp_path: Path) -> tuple[Path, Path, Path]:
    spec, proj = tmp_path / "spec", tmp_path / "proj"
    (spec / "tests").mkdir(parents=True)
    proj.mkdir()
    (proj / "flake.nix").write_text("{}")  # the pytest lane needs a Nix env
    subprocess.run(["git", "init", "-q", str(proj)], check=True)
    subprocess.run(["git", "-C", str(proj), "add", "flake.nix"], check=True)
    test = spec / "tests" / "test_x.py"
    test.write_text("def test_x():\n    assert True\n")
    return spec, proj, test


LANES = {
    "pytest": lambda s, p, t: nix_env.run_pytest_lane_via_nix(s, p, t),
    "api": lambda s, p, t: nix_env.run_pytest_lane_via_nix(s, p, t, lane="api"),
    "jest": lambda s, p, t: nix_env.run_jest_lane_via_nix(t, p, s),
    "go": lambda s, p, _t: nix_env.run_gotest_lane_via_nix(s, p),
    "rust": lambda s, p, _t: nix_rust_lane.run_cargo_lane_via_nix(s, p),
    "gradle": lambda s, p, _t: nix_env.run_gradle_lane_via_nix(s, p),
    "maven": lambda s, p, _t: nix_env.run_maven_lane_via_nix(s, p),
    "bats": lambda s, p, _t: nix_shell_lane.run_bats_lane_via_nix(s, p),
}


@pytest.mark.parametrize("lane", sorted(LANES))
def test_every_lane_that_runs_project_code_starts_with_the_preamble(
    tmp_path, monkeypatch, lane
):
    sandbox = _Capture()
    monkeypatch.setattr(nix_env, "nix_runner_from_env", lambda: sandbox)
    monkeypatch.setenv("TFACTORY_NIX_LANES", "1")
    LANES[lane](*_project(tmp_path))
    assert sandbox.scripts
    head = "#!/usr/bin/env bash\nset +e\n" + nix_env.TEST_USER_PREAMBLE
    assert all(script.startswith(head) for script in sandbox.scripts)


def test_the_browser_lane_stays_as_it_was(tmp_path, monkeypatch):
    sandbox = _Capture()
    monkeypatch.setattr(nix_env, "nix_runner_from_env", lambda: sandbox)
    spec, proj, test = _project(tmp_path)
    nix_env.run_pytest_lane_via_nix(spec, proj, test, lane="browser")
    assert sandbox.scripts
    assert nix_env.TEST_USER_PREAMBLE not in sandbox.scripts[0]


def _bundle(**fields):
    return evaluator.EvaluatorSignals(
        test_id="s1",
        test_file=Path("tests/x_test.go"),
        target="x",
        rationale="AC#1",
        coverage_delta=None,
        stability=None,
        mutation=None,
        **fields,
    )


def test_the_judge_is_told_the_language_has_no_mutation_step(tmp_path):
    said = get_tfactory_evaluator_prompt(tmp_path, tmp_path, [_bundle()])
    assert "mutation: no such step for this language; not a reason to flag" in said
    assert "mutation: not computed" not in said


def test_a_language_with_the_step_keeps_not_computed(tmp_path):
    said = get_tfactory_evaluator_prompt(
        tmp_path, tmp_path, [_bundle(mutation_step=True)]
    )
    assert "mutation: not computed" in said


def test_the_record_keeps_not_run_and_says_why(tmp_path):
    missing = evaluator._recorded_signals(tmp_path, _bundle())
    assert missing["mutation"] == "not_run"
    assert missing["mutation_reason"] == "no such step for this language"
    assert "mutation_reason" not in evaluator._recorded_signals(
        tmp_path, _bundle(mutation_step=True)
    )


def test_the_report_shows_the_reason():
    from agents.triage_report import _signal_summary_line

    line = _signal_summary_line(
        SimpleNamespace(
            verdict={
                "signals_summary": {
                    "mutation": "not_run",
                    "mutation_reason": "no such step for this language",
                }
            }
        )
    )
    assert "mutation=not_run (no such step for this language)" in line


def test_the_judges_rules_say_the_same():
    rules = PROMPT.read_text()
    assert "no such step for this language" in rules
    assert "not a reason to flag" in rules
