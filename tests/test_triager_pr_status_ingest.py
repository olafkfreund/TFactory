"""The quality-gate status from a real ingest to the posted commit (#1908).

Each workspace is written by the real ingest writer and git runs against a local
origin. Only ``gh`` is faked: its argv is recorded.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import tools.pr_status
from agents import source_identity
from agents.tools_pkg.tools import task_control
from agents.tools_pkg.tools.task_control import create_spec_ingest_workspace
from agents.triager import _load_quality_gate_policy, run_triager

sys.path.insert(0, str(Path(__file__).parent))  # the shared handover fixture
from test_handover_worktree import (  # noqa: F401 - handover_env is a fixture
    DEMO,
    _requires_sdk,
    _scaffold_aifactory_spec,
    handover_env,
)

_GATE_ON = "version: 1\ntargets: []\nquality_gate:\n  enabled: true\n"
_SPEC = "# Feature\n\n## Acceptance Criteria\n\n- the greeting says hello\n"
_BRANCH = "aifactory/1"
_GITHUB = "https://github.com/acme/widgets.git"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def ingest_warnings(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    warnings: list[str] = []
    real = create_spec_ingest_workspace

    def ingest(**kwargs: object) -> None:
        warnings.extend(real(**kwargs).get("warnings") or [])

    monkeypatch.setitem(globals(), "create_spec_ingest_workspace", ingest)
    return warnings


def _origin(tmp_path: Path, config: str | None) -> Path:
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    _git(origin, "config", "user.email", "t@t")
    _git(origin, "config", "user.name", "t")
    (origin / "README.md").write_text("base")
    if config is not None:
        (origin / ".tfactory.yml").write_text(config)
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "base")
    _git(origin, "checkout", "-qb", _BRANCH)
    (origin / "built.py").write_text("x = 1\n")
    # The commit under test must not choose its own policy.
    (origin / ".tfactory.yml").write_text(_GATE_ON + "  min_accepted: 0\n")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "build")
    _git(origin, "checkout", "-q", "main")
    return origin


def _spec_ingest(
    tmp_path: Path,
    config: str | None,
    *,
    cloned_from: str = _GITHUB,
    main_moves_to: str | None = None,
    other_ingest: bool = False,
) -> tuple[Path, Path]:
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(_origin(tmp_path, config)), str(clone))
    _git(clone, "config", "user.email", "t@t")
    _git(clone, "config", "user.name", "t")
    if main_moves_to:  # only a fetch of origin's default branch sees this
        origin = tmp_path / "origin"
        (origin / ".tfactory.yml").write_text(main_moves_to)
        _git(origin, "commit", "-qam", "new policy")
    if other_ingest:  # another git process holds the shared tracking ref
        (clone / ".git/refs/remotes/origin/main.lock").touch()
    create_spec_ingest_workspace(
        project_id="proj",
        spec_id="spec1",
        spec_text=_SPEC,
        root=tmp_path,
        schedule=False,
        project_root=str(clone),
        source_branch=_BRANCH,
        repo_ref="acme/widgets",
        clone_url=cloned_from,  # what the origin is recorded from
    )
    spec = tmp_path / "workspaces" / "proj" / "specs" / "spec1"
    return spec, spec / ".worktree"


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake(argv: list[str], **_: object) -> SimpleNamespace:
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(tools.pr_status, "_default_runner_fn", fake)
    # git moves objects through a local origin; its recorded address is GitHub's.
    monkeypatch.setattr(source_identity, "_remote_urls", lambda *_: [_GITHUB])
    monkeypatch.setenv("TFACTORY_PR_STATUS", "1")
    for env in ("PLAN", "GENERATE", "EVALUATE", "TRIAGE"):
        monkeypatch.setenv(f"TFACTORY_AUTO_{env}", "0")
    monkeypatch.delenv("TFACTORY_TRIAGER_PR_COMMENT", raising=False)
    monkeypatch.delenv("TFACTORY_TRIAGER_GIT_WRITE", raising=False)
    return calls


def _evaluated(spec: Path, verdict: str = "accept") -> None:
    """What the Evaluator leaves for the Triager."""
    for sub in ("tests", "findings", "logs"):
        (spec / sub).mkdir(exist_ok=True)
    status = json.loads((spec / "status.json").read_text())
    status.update(status="evaluated", verdicts_count=1)
    (spec / "status.json").write_text(json.dumps(status))
    (spec / "tests" / "test_new.py").write_text("def test_new():\n    assert True\n")
    signals = {"stability": "stable", "mutation": "killed", "ci_parity": "yes"}
    row = {
        "test_id": "t1",
        "test_file": "tests/test_new.py",
        "verdict": verdict,
        "reasons": ["r"],
        "signals_summary": signals,
        "semantic_relevance": "high",
    }
    (spec / "findings" / "verdicts.json").write_text(
        json.dumps({"mode": "initial", "verdicts": [row]})
    )


async def _triage(spec: Path, project: Path, verdict: str = "accept") -> dict:
    _evaluated(spec, verdict)
    assert await run_triager(spec, project) is True
    return json.loads((spec / "status.json").read_text())["pr_status"]


def _posted(calls: list[list[str]]) -> list[tuple[str, str]]:
    """``(endpoint, state)`` of every status sent."""
    return [(argv[4], argv[6].removeprefix("state=")) for argv in calls]


def _status(sha: str) -> str:
    return f"repos/acme/widgets/statuses/{sha}"


@pytest.mark.asyncio
async def test_spec_ingest_posts_on_the_verified_commit(tmp_path, gh) -> None:
    spec, tree = _spec_ingest(
        tmp_path, _GATE_ON, main_moves_to=_GATE_ON + "  max_flag_rate: 0.5\n"
    )
    verified = _git(tree, "rev-parse", "HEAD")
    # The ingest policy wins over a file that appears under the other name.
    (spec / "context" / "tfactory_yml.json").write_text('{"quality_gate": {}}')

    out = await _triage(spec, tree)

    assert out["skipped"] is False, out
    assert _posted(gh) == [(_status(verified), "success")]
    policy = _load_quality_gate_policy(spec)
    assert (policy.min_accepted, policy.max_flag_rate) == (1, 0.5)  # main's, today


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("verdict", "old_state", "new_state"),
    [("accept", "success", "pending"), ("flag", "failure", "failure")],
)
async def test_write_back_head_never_gets_success(
    tmp_path, gh, monkeypatch, verdict, old_state, new_state
) -> None:
    spec, tree = _spec_ingest(tmp_path, _GATE_ON)
    verified = _git(tree, "rev-parse", "HEAD")
    monkeypatch.setenv("TFACTORY_TRIAGER_GIT_WRITE", "1")

    out = await _triage(spec, tree, verdict)

    head = _git(tmp_path / "origin", "rev-parse", _BRANCH)
    assert head != verified
    assert _posted(gh) == [(_status(verified), old_state), (_status(head), new_state)]
    assert out["written_head"]["sha"] == head


@pytest.mark.asyncio
async def test_a_branch_that_moved_is_not_claimed_and_a_rerun_posts_nothing(
    tmp_path, gh, monkeypatch
) -> None:
    spec, tree = _spec_ingest(tmp_path, _GATE_ON)
    verified = _git(tree, "rev-parse", "HEAD")
    origin = tmp_path / "origin"
    _git(origin, "checkout", "-q", _BRANCH)
    (origin / "later.py").write_text("y = 2\n")  # pushed during the run
    _git(origin, "add", "later.py")
    _git(origin, "commit", "-qm", "later")
    _git(origin, "checkout", "-q", "main")
    monkeypatch.setenv("TFACTORY_TRIAGER_GIT_WRITE", "1")

    await _triage(spec, tree, "accept")

    assert f"description=Not verified. Tests passed on {verified[:7]}" in gh[1]

    gh.clear()
    monkeypatch.delenv("TFACTORY_TRIAGER_GIT_WRITE")
    out = await _triage(spec, tree)  # the tree now holds the later commit

    assert out == {"skipped": True, "reason": "the checkout was not at source_sha"}
    assert gh == []


@pytest.mark.asyncio
async def test_a_repository_the_caller_only_named_gets_nothing(tmp_path, gh) -> None:
    spec, tree = _spec_ingest(
        tmp_path, _GATE_ON, cloned_from="https://github.com/someone/fork.git"
    )

    out = await _triage(spec, tree)

    assert "not the checked-out repository" in out["reason"]
    assert gh == []


@pytest.mark.asyncio
@pytest.mark.parametrize("config", [None, "", "# later\n", "version: 1\ntargets: []\n"])
async def test_no_policy_on_the_default_branch_posts_nothing(
    tmp_path, gh, config, ingest_warnings
) -> None:
    spec, tree = _spec_ingest(tmp_path, config)
    assert "quality gate" not in str(ingest_warnings)

    out = await _triage(spec, tree)

    assert out == {"skipped": True, "reason": "quality_gate not enabled"}
    assert gh == []
    assert not (spec / "context" / "quality_gate.json").exists()


def test_ingests_of_one_project_do_not_fight_over_the_policy(tmp_path) -> None:
    spec, _ = _spec_ingest(
        tmp_path,
        _GATE_ON,
        main_moves_to=_GATE_ON + "  max_flag_rate: 0.5\n",
        other_ingest=True,
    )

    assert _load_quality_gate_policy(spec).max_flag_rate == 0.5
    assert _git(tmp_path / "clone", "for-each-ref", "refs/tfactory/gate") == ""


def test_a_failed_fetch_is_reported_and_leaves_the_gate_off(
    tmp_path, monkeypatch, ingest_warnings
) -> None:
    monkeypatch.setattr(task_control, "_default_branch", lambda *_a, **_k: ("", "gone"))
    spec, _ = _spec_ingest(tmp_path, _GATE_ON)

    assert _load_quality_gate_policy(spec).enabled is False
    assert "quality gate policy not read" in str(ingest_warnings)


def test_an_unreadable_policy_is_reported_and_leaves_the_gate_off(
    tmp_path, ingest_warnings
) -> None:
    spec, _ = _spec_ingest(tmp_path, "quality_gate: [\n")

    assert _load_quality_gate_policy(spec).enabled is False
    assert "quality gate policy not read" in str(ingest_warnings)


@pytest.mark.asyncio
async def test_gitlab_work_is_never_posted_to_github(tmp_path, gh) -> None:
    spec, tree = _spec_ingest(tmp_path, _GATE_ON)
    # As ingest records it for ``gitlab:`` repo_refs.
    source_identity.update(spec, {"provider": "gitlab"})

    out = await _triage(spec, tree)

    assert "not GitHub" in out["reason"]
    assert gh == []


@_requires_sdk
@pytest.mark.asyncio
async def test_handover_posts_on_the_handed_over_commit(
    tmp_path, handover_env, gh
) -> None:  # noqa: F811
    repo = _origin(tmp_path, None)
    (repo / ".tfactory.yml").write_text(_GATE_ON)  # the project root's working copy
    _git(repo, "remote", "add", "origin", "https://github.com/acme/widgets.git")
    verified = _git(repo, "rev-parse", _BRANCH)
    tools_ = handover_env["tools"]
    _scaffold_aifactory_spec(handover_env["aifactory_root"], DEMO, "spec-h")
    await tools_["project_create"]({"id": DEMO, "name": "D", "root_path": str(repo)})
    res = await tools_["task_create_and_run"](
        {
            "project_id": DEMO,
            "spec_id": "spec-h",
            "branch": _BRANCH,
            "base_ref": "main",
            "confirm": True,
        }
    )
    assert not res.get("isError"), res
    spec = handover_env["workspace"] / "workspaces" / DEMO / "specs" / "spec-h"

    out = await _triage(spec, spec / ".worktree")

    assert out["skipped"] is False, out
    assert _posted(gh) == [(_status(verified), "success")]
