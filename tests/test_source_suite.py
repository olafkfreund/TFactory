"""A required pytest suite uses the pinned checkout and stays outside writeback."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from agents import evaluator, gen_functional, nix_env, planner, triager
from agents.source_suite import pinned_revision, required_suites
from spec_sources import ingest, write_spec_markdown
from test_plan import ImplementationPlan, Lane, Phase, Subtask, SubtaskStatus
from tools.runners.docker_runner import DockerRunResult
from tools.runners.kube_sandbox import JobRunResult

pytestmark = pytest.mark.usefixtures("trust_identity_file")

REL = "checks/nested/test_wordfreq.py"
CRITERION = f"`pytest -q` passes across `{REL}`."
SUITE = """\
from wordfreq import payload

def test_json_words(expected):
    assert payload() == expected
"""


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    root.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", root, *args], text=True).strip()

    git("init", "--quiet", "--template=")
    (root / REL).parent.mkdir(parents=True)
    (root / REL).write_text(SUITE)
    (root / "checks/conftest.py").write_text(
        'import pytest\n@pytest.fixture\ndef expected():\n    return [{"word": "cat", "count": 1}]\n'
    )
    (root / "wordfreq.py").write_text(
        'def payload(): return [{"word": "cat", "count": 1}]\n'
    )
    git("add", ".")
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "core.hooksPath=/dev/null",
        "commit",
        "--no-gpg-sign",
        "-qm",
        "fixture",
    )
    return root, git


def _prepare(tmp_path, git, criterion=CRITERION, phases=()):
    spec = tmp_path / "spec"
    (spec / "context").mkdir(parents=True)
    (spec / "context/source.json").write_text(
        json.dumps(
            {
                "source_sha": git("rev-parse", "HEAD"),
                "source_branch": "feature",
            }
        )
    )
    (spec / "context/aifactory_spec.md").write_text(
        f"# Wordfreq\n\n## Verification\n\n- {criterion}\n"
    )
    ImplementationPlan(feature="Wordfreq", phases=list(phases)).save(
        spec / "test_plan.json"
    )
    return spec


def test_source_binding_preserves_other_criteria(tmp_path, project):
    root, git = project
    other = Subtask(
        id="other",
        description="Other criterion",
        files_to_create=["tests/test_other.py"],
    )
    spec = _prepare(
        tmp_path, git, phases=[Phase(1, "Other criterion", subtasks=[other])]
    )
    assert planner._validate_emitted_plan(spec, root)[:2] == (True, "")
    plan = ImplementationPlan.load(spec / "test_plan.json")
    assert plan.phases[0].subtasks == [other]
    assert "source_suite" not in other.to_dict()
    suite = plan.phases[1].subtasks[0]
    assert suite.source_suite == {
        "ac_id": "AC#1",
        "criterion": CRITERION,
        "path": REL,
        "source_sha": git("rev-parse", "HEAD"),
    }
    assert suite.files_to_create == []
    assert suite.status.value == "completed"


def test_normalized_ingest_retains_nested_verification_suite(tmp_path, project):
    root, git = project
    spec = _prepare(tmp_path, git)
    document = (
        "# Wordfreq\n\n## Verification\n\n### Automated tests\n\n"
        f"- Run pytest on [the suite]({REL}).\n\n"
        "## Acceptance Criteria\n\n- Emit JSON objects.\n"
    )
    write_spec_markdown(ingest(document), spec / "context")
    ok, _, plan = planner._validate_emitted_plan(spec, root)
    assert ok
    [suite] = [task.source_suite for phase in plan.phases for task in phase.subtasks]
    assert suite["path"] == REL


@pytest.mark.parametrize(
    "left, warning",
    [
        ({"status": SubtaskStatus.STUCK}, "remaining subtasks are stuck"),
        # rejected by a replan, nothing replaced it (#1910): named as lost (#1911)
        (
            {"status": SubtaskStatus.FAILED, "replan_reason": "r"},
            "subtask other produced no test",
        ),
    ],
)
async def test_stuck_generation_is_reported_with_a_source_suite(
    tmp_path, project, monkeypatch, left, warning
):
    root, git = project
    stuck = Subtask(id="other", description="Other", **left)
    spec = _prepare(tmp_path, git, phases=[Phase(1, "Other", subtasks=[stuck])])
    assert planner._validate_emitted_plan(spec, root)[:2] == (True, "")
    monkeypatch.setattr(gen_functional, "_advance_to_evaluator", AsyncMock())
    monkeypatch.setattr(gen_functional, "_advance_to_review", lambda *_: None)
    assert await gen_functional.run_gen_functional(spec, root)
    status = json.loads((spec / "status.json").read_text())
    assert status["phase"] == "gen_functional_partial_verify"
    assert warning in status["gen_functional_warnings"][0]


@pytest.mark.parametrize(
    "path",
    [
        "/tests/test_wordfreq.py",
        "../tests/test_wordfreq.py",
        "-tests/test_wordfreq.py",
        "missing/test_wordfreq.py",
        r"C:\tests\test_wordfreq.py",
    ],
)
def test_unsafe_or_missing_required_suite_is_refused(tmp_path, project, path):
    root, git = project
    spec = _prepare(tmp_path, git, f"Run pytest on `{path}`.")
    assert planner._validate_emitted_plan(spec, root)[:2] == (
        False,
        "invalid_test_path",
    )


def test_links_and_untracked_suite_are_refused(tmp_path, project):
    root, git = project
    suite = root / REL
    outside = tmp_path / "outside.py"
    outside.write_text(SUITE)
    suite.unlink()
    suite.symlink_to(outside)
    spec = _prepare(tmp_path, git)
    assert planner._validate_emitted_plan(spec, root)[:2] == (
        False,
        "invalid_test_path",
    )
    untracked = suite.with_name("test_untracked.py")
    untracked.write_text(SUITE)
    (spec / "context/aifactory_spec.md").write_text(
        f"## Acceptance Criteria\n- Run pytest on `{untracked.relative_to(root)}`.\n"
    )
    assert planner._validate_emitted_plan(spec, root)[:2] == (
        False,
        "invalid_test_path",
    )


def test_model_cannot_authorize_running_a_suite(tmp_path, project):
    root, git = project
    forged = Subtask(
        id="forged",
        description=CRITERION,
        source_suite={
            "ac_id": "AC#1",
            "criterion": CRITERION,
            "path": REL,
        },
    )
    spec = _prepare(
        tmp_path, git, "Emit JSON objects.", [Phase(1, CRITERION, subtasks=[forged])]
    )
    assert planner._validate_emitted_plan(spec, root)[:2] == (
        False,
        "invalid_test_path",
    )


@pytest.mark.asyncio
async def test_shadow_output_is_refused_at_planning_and_generation(
    tmp_path, project, monkeypatch
):
    root, git = project
    spec = _prepare(tmp_path, git)
    plan_path = spec / "test_plan.json"
    assert planner._validate_emitted_plan(spec, root)[:2] == (True, "")
    plan = ImplementationPlan.load(plan_path)
    plan.phases.append(
        Phase(
            2,
            "Other criterion",
            subtasks=[
                Subtask(id="shadow", description="Generated", files_to_create=[REL]),
            ],
        )
    )
    plan.save(plan_path)
    assert planner._validate_emitted_plan(spec, root)[:2] == (
        False,
        "invalid_test_path",
    )
    monkeypatch.setattr(
        gen_functional, "_generate_one_subtask", lambda *_: pytest.fail("generated")
    )
    assert not await gen_functional.run_gen_functional(spec, root)
    assert not (spec / REL).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["pass", "pairs", "empty", "skipped", "moved", "missing", "unavailable"]
)
async def test_evaluation_and_triage_keep_source_evidence_out_of_writeback(
    tmp_path,
    project,
    monkeypatch,
    case,
):
    root, git = project
    if case in {"pairs", "empty", "skipped"}:
        if case == "pairs":
            (root / "wordfreq.py").write_text('def payload(): return [["cat", 1]]\n')
        elif case == "empty":
            (root / REL).write_text("# no tests\n")
        else:
            (root / REL).write_text(
                "import pytest\n@pytest.mark.skip\ndef test_skipped(): pass\n"
            )
        git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "core.hooksPath=/dev/null",
            "commit",
            "--no-gpg-sign",
            "-qam",
            case,
        )
    spec = _prepare(tmp_path, git)
    assert planner._validate_emitted_plan(spec, root)[:2] == (True, "")
    if case == "moved":
        source = spec / "context/source.json"
        source.write_text(json.dumps({"source_sha": "a" * 40}))
    elif case == "missing":
        (root / REL).unlink()
    elif case == "unavailable":
        monkeypatch.setattr(evaluator, "_resolve_runner_fn", lambda *a, **kw: None)
    shadow = spec / REL
    shadow.parent.mkdir(parents=True)
    shadow.write_text("raise AssertionError('generated namesake executed')\n")
    status_before = git("status", "--porcelain")
    blob_before = git("rev-parse", f"HEAD:{REL}")
    dispatched = []
    monkeypatch.setattr(
        gen_functional,
        "_advance_to_evaluator",
        AsyncMock(side_effect=lambda *_: dispatched.append(True)),
    )
    monkeypatch.setattr(gen_functional, "_advance_to_review", lambda *_: None)
    monkeypatch.setattr(evaluator, "_advance_to_triager", lambda *_: None)
    monkeypatch.setattr(evaluator, "_ensure_host_venv", lambda _: Path(sys.prefix))
    monkeypatch.setattr(
        evaluator, "_run_evaluator_session", lambda *_: pytest.fail("judge invoked")
    )
    monkeypatch.setenv("TFACTORY_VERIFY_BACKEND", "host")
    monkeypatch.setenv("TFACTORY_RUNNER_MODE", "host")
    monkeypatch.setenv("TFACTORY_TRIAGER_GIT_WRITE", "0")
    monkeypatch.setattr(
        "tools.git_writer.write_tests_to_branch",
        lambda *_a, **_kw: pytest.fail("writeback"),
    )
    assert await gen_functional.run_gen_functional(spec, root)
    assert dispatched == [True]
    assert await evaluator.run_evaluator(spec, root)
    [row] = json.loads((spec / "findings/verdicts.json").read_text())["verdicts"]
    assert row["verdict"] == ("accept" if case == "pass" else "reject")
    assert row["reasons_source"] == ["system"]
    if case in {"pass", "pairs"}:
        assert row["source_suite"]["executed"] == 1
        assert row["source_suite"]["source_sha"] == git("rev-parse", "HEAD")
        assert (spec / row["source_suite"]["junit"]).is_file()
    assert await triager.run_triager(spec, root)
    report = json.loads((spec / "findings/triage_report.json").read_text())
    assert report["source_suites"] == [row]
    assert report["committed"] == report["flagged"] == []
    summary = json.loads((spec / "findings/ac_fidelity.json").read_text())
    assert summary["acceptance"][0]["status"] == (
        "verified" if case == "pass" else "unverified"
    )
    status = json.loads((spec / "status.json").read_text())
    envelope = triager._build_completion_envelope(spec, status)
    assert envelope["outcome"] == ("success" if case == "pass" else "failure")
    assert git("status", "--porcelain") == status_before
    assert git("rev-parse", f"HEAD:{REL}") == blob_before
    assert "generated namesake" in shadow.read_text()


def test_nix_runner_preserves_source_path_and_ignores_generated_namesake(
    tmp_path, project, monkeypatch
):
    root, git = project
    spec = _prepare(tmp_path, git)
    monkeypatch.setattr(nix_env, "has_nix_env", lambda *_: True)
    monkeypatch.setattr(nix_env, "materialize_flake", lambda *a, **kw: True)

    class Sandbox:
        def run(self, commands, *, workdir=None, timeout=300):
            scratch = Path(workdir)
            assert (scratch / REL).read_text() == SUITE
            assert (scratch / "checks/conftest.py").is_file()
            assert not (scratch / "tests/test_wordfreq.py").exists()
            assert (
                f"python -m pytest '{REL}' " in (scratch / "_tf_nix_job.sh").read_text()
            )
            return JobRunResult(ok=True, exit_code=0, output="__PYTEST_EXIT=0\n")

    monkeypatch.setattr(nix_env, "nix_runner_from_env", Sandbox)
    (spec / "tests").mkdir()
    (spec / "tests/test_wordfreq.py").write_text("assert False")
    result = nix_env.run_pytest_lane_via_nix(
        spec,
        root,
        root / REL,
        source_revision=git("rev-parse", "HEAD"),
    )
    assert result is not None and result.returncode == 0
    assert git("status", "--porcelain") == ""


def test_nix_suite_verdict_uses_durably_copied_junit(tmp_path, project, monkeypatch):
    root, git = project
    spec = _prepare(tmp_path, git)
    ok, _, plan = planner._validate_emitted_plan(spec, root)
    assert ok
    [task] = evaluator._completed_functional_subtasks(plan.to_dict())
    junit = tmp_path / "nix-junit.xml"
    junit.write_text(
        '<testsuite tests="1" failures="0" errors="0">'
        '<testcase name="test_json_words" />'
        "</testsuite>"
    )
    monkeypatch.setattr(
        evaluator,
        "_maybe_nix_verify",
        lambda *a, **kw: DockerRunResult(0, junit_xml_path=junit),
    )
    verdict = evaluator._build_source_suite_bundle(spec, root, task).source_verdict
    assert verdict["verdict"] == "accept"
    assert (spec / verdict["source_suite"]["junit"]).read_text() == junit.read_text()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("broken", "planned"),
    [
        (False, None),
        (True, None),
        # #2100: planned for another criterion than the one it contradicts
        (False, "Every refused option exits with 2 and prints no rows at all."),
    ],
)
async def test_split_top_zero_repair_executes_the_negative_boundary(
    tmp_path,
    project,
    monkeypatch,
    broken,
    planned,
):
    approved = "`--top 0` succeeds with no rows; a negative `--top` exits 2."
    project, _ = project
    spec = tmp_path / "ws/specs/001"  # keeps the flaky history inside tmp_path
    (spec / "findings").mkdir(parents=True)
    (spec / "tests").mkdir()
    verdicts = spec / "findings/verdicts.json"
    (spec / "context").mkdir()
    (spec / "context/aifactory_spec.md").write_text(
        f"## Acceptance Criteria\n- {approved}\n"
        + (f"- {planned}\n" if planned else "")
    )
    product = project / "product.py"
    product.write_text(
        "def status(top):\n"
        + ("    return 0\n" if broken else "    return 2 if top < 0 else 0\n")
    )
    st = {
        "id": "original",
        "lane": "unit",
        "status": "completed",
        "language": "python",
        "rationale": approved,
        "files_to_create": ["tests/test_original.py"],
    }
    (spec / "test_plan.json").write_text(
        json.dumps(
            {
                "phases": [
                    {
                        "name": "AC#2: refused" if planned else f"AC#1: {approved}",
                        "subtasks": [st],
                    }
                ],
            }
        )
    )
    original = spec / st["files_to_create"][0]
    original.write_text(
        "from product import status\n"
        "def test_top():\n"
        "    assert status(0) == 2\n"
        "    assert status(-1) == 2\n"
    )
    calls = []

    async def judge(spec_dir, project_dir, prompt, verbose):
        calls.append(prompt)
        pass2 = len(calls) > 3
        if pass2:
            assert "requires_criterion_quote" in prompt
            assert '"quoted_ac"' not in prompt
            # Even a fresh majority accept cannot override failed execution.
            row = {
                "test_id": "original-regen1",
                "verdict": "accept",
                "acceptance_criterion": planned or approved,
            }
        else:
            row = {
                "test_id": "original",
                "test_file": "tests/test_original.py",
                "verdict": "flag" if len(calls) == 2 else "reject",
            }
            if len(calls) == 3:
                row["spec_contradiction"] = {"criterion": approved}
        doc = {"verdicts": [row]}
        verdicts.write_text(json.dumps(doc))
        return doc, "", ""

    async def generate(spec_dir, subtask, brief, *, project_dir, verbose):
        assert f"Quoted AC: {approved}" in brief
        relative = "tests/test_original_regen1.py"
        (spec_dir / relative).write_text(
            original.read_text().replace("status(0) == 2", "status(0) == 0")
        )
        return gen_functional.GeneratedTest(
            "original-regen1",
            relative,
            dict(subtask, id="original-regen1", files_to_create=[relative]),
        )

    monkeypatch.setenv("TFACTORY_AUTO_TRIAGE", "0")
    monkeypatch.setenv("TFACTORY_VERDICT_VOTES", "3")
    monkeypatch.setenv("TFACTORY_VERIFY_BACKEND", "host")
    monkeypatch.setenv("TFACTORY_RUNNER_MODE", "host")
    monkeypatch.setattr(evaluator, "_ensure_host_venv", lambda _: Path(sys.prefix))
    monkeypatch.setattr(evaluator, "_judge_once", judge)
    judge_replacements = evaluator._judge_replacements

    async def remove_merged_quotes(*args, **kwargs):
        merged, votes = await judge_replacements(*args, **kwargs)
        for row in merged["verdicts"]:
            row.pop("acceptance_criterion", None)
        return merged, votes

    monkeypatch.setattr(evaluator, "_judge_replacements", remove_merged_quotes)
    monkeypatch.setattr(gen_functional, "regenerate_test", generate)
    assert await evaluator.run_evaluator(spec, project)
    doc = json.loads(verdicts.read_text())
    [row] = doc["verdicts"]
    [audit] = doc["regenerated"]
    assert len(calls) == 6
    assert audit["split_evidence"]
    assert audit["quoted_ac"] == approved
    if broken:
        assert row["test_id"] == "original"
        assert row["verdict"] == "reject"
        assert audit["outcome"] == "kept_reject"
    else:
        assert row["test_id"] == "original-regen1"
        assert row["verdict"] == "accept"
        assert audit["outcome"] == "replaced"
        assert audit["replacement_quote"] == (planned or approved)


@pytest.mark.asyncio
async def test_mixed_run_writes_generated_tests_and_required_red_still_blocks(
    tmp_path,
    project,
    monkeypatch,
):
    root, git = project
    generated = Subtask(
        id="generated",
        description="other criterion",
        lane=Lane.UNIT,
        language="python",
        framework="pytest",
        files_to_create=["tests/test_generated.py"],
    )
    generated.complete()
    spec = _prepare(
        tmp_path, git, phases=[Phase(1, "Other criterion", subtasks=[generated])]
    )
    assert planner._validate_emitted_plan(spec, root)[:2] == (True, "")
    (root / REL).unlink()
    (spec / "tests").mkdir()
    (spec / generated.files_to_create[0]).write_text("def test_other(): assert True\n")
    monkeypatch.setenv("TFACTORY_AUTO_TRIAGE", "0")
    monkeypatch.setenv("TFACTORY_VERDICT_VOTES", "1")
    monkeypatch.setenv("TFACTORY_VERIFY_BACKEND", "host")
    monkeypatch.setenv("TFACTORY_TRIAGER_GIT_WRITE", "0")
    monkeypatch.setattr(
        evaluator,
        "_build_signal_bundle",
        lambda *_: evaluator.EvaluatorSignals(
            "generated",
            spec / generated.files_to_create[0],
            "other",
            "other",
        ),
    )

    async def judge(spec_dir, project_dir, prompt, verbose):
        doc = {
            "verdicts": [
                {
                    "test_id": "generated",
                    "test_file": generated.files_to_create[0],
                    "verdict": "accept",
                }
            ]
        }
        path = spec_dir / "findings/verdicts.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(doc))
        return doc, "", ""

    monkeypatch.setattr(evaluator, "_judge_once", judge)
    assert await evaluator.run_evaluator(spec, root)
    assert await triager.run_triager(spec, root)
    status = json.loads((spec / "status.json").read_text())
    assert status["git_writer"]["committed_paths"] == generated.files_to_create
    assert status["source_suites_failed"] == 1
    assert triager._build_completion_envelope(spec, status)["outcome"] == "failure"


@pytest.mark.asyncio
async def test_required_suite_that_never_ran_is_not_run_not_a_reject(
    tmp_path, project, monkeypatch
):
    root, git = project
    spec = _prepare(tmp_path, git)
    assert planner._validate_emitted_plan(spec, root)[:2] == (True, "")
    lost = "[kube-sandbox] lane pack failed: no S3\n__TF_LANE_NOT_COLLECTED__"
    monkeypatch.setattr(
        evaluator, "_maybe_nix_verify", lambda *a, **kw: DockerRunResult(1, lost)
    )
    monkeypatch.setenv("TFACTORY_AUTO_TRIAGE", "0")
    monkeypatch.setenv("TFACTORY_TRIAGER_GIT_WRITE", "0")

    assert await evaluator.run_evaluator(spec, root)
    assert await triager.run_triager(spec, root)

    [row] = json.loads((spec / "findings/verdicts.json").read_text())["verdicts"]
    assert row["verdict"] == "not_run"
    status = json.loads((spec / "status.json").read_text())
    assert status["rejected_count"] == 0
    # "triaged", or the portal shows this failed run as an empty one.
    assert status["status"] == "triaged"
    # A required suite that did not run still cannot end the run as a success.
    assert triager._build_completion_envelope(spec, status)["outcome"] == "failure"
    report = (spec / "findings/triage_report.md").read_text()
    assert "**not_run**" in report


_CARGO_OK = "test result: ok. 2 passed; 0 failed; 0 ignored;\n__CARGO_EXIT=0\n"
_CARGO_RED = "test result: FAILED. 1 passed; 1 failed; 0 ignored;\n__CARGO_EXIT=101\n"
_CARGO_NONE = "test result: ok. 0 passed; 0 failed; 0 ignored;\n__CARGO_EXIT=0\n"
_CARGO_LOST = "[kube-sandbox] lane pack failed: no S3\n__TF_LANE_NOT_COLLECTED__"


@pytest.mark.parametrize(
    "output,verdict",
    [
        (_CARGO_OK, "accept"),
        (_CARGO_RED, "reject"),
        (_CARGO_NONE, "reject"),
        (_CARGO_LOST, "not_run"),
    ],
)
async def test_the_apps_own_cargo_test_has_its_own_verdict(
    tmp_path, project, monkeypatch, output, verdict
):
    """#2059: "`cargo test` passes" had no deterministic check."""
    root, git = project
    (root / "Cargo.toml").write_text('[package]\nname = "tally"\n')
    (root / "flake.nix").write_text("{ the app's own }")
    git("add", "Cargo.toml", "flake.nix")
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "core.hooksPath=/dev/null",
        "commit",
        "--no-gpg-sign",
        "-qm",
        "rust",
    )
    (root / "tests").mkdir()
    (root / "tests/generated.rs").write_text("generated")
    spec = _prepare(tmp_path, git, criterion="`cargo test` passes.")
    assert planner._validate_emitted_plan(spec, root)[:2] == (True, "")
    ran: list[Path] = []

    class Sandbox:
        def run(self, commands, *, workdir=None, timeout=300):
            copy = Path(workdir)
            ran.append(copy)
            assert (copy / "Cargo.toml").is_file()
            assert (copy / "flake.nix").read_text() == "{ the app's own }"
            assert not (copy / "tests/generated.rs").exists()
            return JobRunResult(ok=True, exit_code=0, output=output)

    monkeypatch.setattr(nix_env, "nix_runner_from_env", Sandbox)
    monkeypatch.setattr(evaluator, "_advance_to_triager", lambda *_: None)
    monkeypatch.setenv("TFACTORY_TRIAGER_GIT_WRITE", "0")

    assert await evaluator.run_evaluator(spec, root)
    [row] = json.loads((spec / "findings/verdicts.json").read_text())["verdicts"]
    assert row["verdict"] == verdict
    assert ran and ran[0] != root and not ran[0].exists()
    assert await triager.run_triager(spec, root)
    report = json.loads((spec / "findings/triage_report.json").read_text())
    assert report["source_suites"] == [row]
    status = json.loads((spec / "status.json").read_text())
    envelope = triager._build_completion_envelope(spec, status)
    assert envelope["outcome"] == ("success" if verdict == "accept" else "failure")


@pytest.mark.parametrize(
    "criterion,bound",
    [
        ("`cargo test` passes.", True),
        ("`cargo test --workspace` passes.", True),
        ("cargo test passes.", True),
        ("Run cargo test and confirm all tests pass.", True),
        ("Run rustup run nightly cargo test.", False),
        ("Run `rustup run nightly cargo test`.", False),
        ("RUSTFLAGS=-Dwarnings cargo test passes.", False),
        ("`cargo test --all-features` passes.", False),
        ("cargo test --release passes.", False),
        ("`cargo test tally` passes.", False),
        ("cargo test -p tally succeeds.", False),
    ],
)
def test_only_the_invocation_the_lane_runs_is_bound(
    tmp_path, project, criterion, bound
):
    """The lane runs `cargo test --workspace`; other flags are another check."""
    _, git = project
    spec = _prepare(tmp_path, git, criterion=criterion)

    paths = [ref["path"] for ref in required_suites(spec).values()]

    assert paths == (["Cargo.toml"] if bound else [])


@pytest.mark.parametrize("image", [False, True])
def test_a_cargo_suite_says_why_it_did_not_pass(tmp_path, project, monkeypatch, image):
    root, git = project
    (root / "Cargo.toml").write_text('[package]\nname = "tally"\n')
    git("add", "Cargo.toml")
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "-c",
        "core.hooksPath=/dev/null",
        "commit",
        "--no-gpg-sign",
        "-qm",
        "rust",
    )
    spec = _prepare(tmp_path, git, criterion="`cargo test` passes.")
    [(key, ref)] = required_suites(spec).items()
    sha = pinned_revision(spec)

    class Sandbox:
        def run(self, commands, *, workdir=None, timeout=300):
            out = "x" * 5000 + "\nbash: cargo: command not found\n__CARGO_EXIT=127\n"
            return JobRunResult(ok=False, exit_code=127, output=out)

    monkeypatch.setattr(
        nix_env, "nix_runner_from_env", Sandbox if image else lambda: None
    )

    row = evaluator._build_source_suite_bundle(
        spec, root, {"id": key, "source_suite": {**ref, "source_sha": sha}}
    ).source_verdict

    evidence = row["source_suite"]
    if image:
        assert row["verdict"] == "reject"
        assert "cargo: command not found" in evidence["diagnostic"]
        assert len(evidence["diagnostic"]) <= 600
    else:
        assert row["verdict"] == "not_run"


def test_the_cargo_scratch_directory_is_made_before_it_is_used(tmp_path, monkeypatch):
    """A name only chosen, not created, could be taken by somebody else (#2059)."""
    project = tmp_path / "project"
    project.mkdir()
    seen: list[tuple[bool, Path]] = []

    def _stage(_root, scratch, *_a, **_k):
        seen.append((scratch.is_dir(), scratch.parent))
        raise ValueError("stop here")

    monkeypatch.setattr(evaluator, "stage_pinned_checkout", _stage)

    with pytest.raises(ValueError, match="stop here"):
        evaluator._run_cargo_suite(tmp_path, project, "0" * 40)

    assert seen == [(True, tmp_path)]
    assert list(tmp_path.glob("_nixrun-*")) == []
