#!/usr/bin/env python3
"""Tests for pinning handover worktrees to a known commit SHA (#1766).

Pure-git unit tests for ``_add_spec_worktree(..., sha=...)`` run without
``claude_agent_sdk`` so they always execute in minimal test environments.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from agents import source_identity

from tests.sdk_stub import SDK_INSTALLED

_BACKEND = Path(__file__).parent.parent / "apps" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from agents.tools_pkg.tools.task_control import _add_spec_worktree  # noqa: E402

_requires_sdk = pytest.mark.skipif(
    not SDK_INSTALLED,
    reason=(
        "claude_agent_sdk not installed in this venv — install with "
        "'npm run install:backend' to exercise the MCP tool handover path."
    ),
)


def _git_env() -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")
    }
    env.update(
        {
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "t@t",
        }
    )
    return env


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        env=_git_env(),
    )


def _clone_state(repo: Path) -> tuple[str, str, str]:
    return (
        _git(repo, "rev-parse", "HEAD").stdout.strip(),
        _git(repo, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip(),
        _git(repo, "status", "--porcelain").stdout,
    )


def _origin_and_clone(tmp_path: Path) -> tuple[Path, Path, str, str, str]:
    """Create a temporary origin with two commits on ``aifactory/1766`` and a
    ``git clone`` of it left on the default branch.

    Returns ``(origin, base_clone, base_branch, older_sha, newer_sha)``.
    """
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "-c", "init.defaultBranch=main", "init", "-q")
    _git(origin, "config", "user.email", "t@t")
    _git(origin, "config", "user.name", "t")
    (origin / "README.md").write_text("base\n")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "base")
    base_branch = (
        _git(origin, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() or "main"
    )

    _git(origin, "checkout", "-qb", "aifactory/1766")
    (origin / "feature.txt").write_text("v1\n")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "older build")
    older_sha = _git(origin, "rev-parse", "HEAD").stdout.strip()

    (origin / "feature.txt").write_text("v2\n")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "newer build")
    newer_sha = _git(origin, "rev-parse", "HEAD").stdout.strip()

    _git(origin, "checkout", "-q", base_branch)

    base_clone = tmp_path / "base-clone"
    res = subprocess.run(
        ["git", "clone", "-q", str(origin), str(base_clone)],
        capture_output=True,
        text=True,
        env=_git_env(),
    )
    assert res.returncode == 0, res.stderr
    return origin, base_clone, base_branch, older_sha, newer_sha


def test_sha_pins_older_commit_while_branch_at_newer(tmp_path: Path) -> None:
    """When ``sha`` names an older commit on a moved branch, the worktree HEAD
    and per-spec ref land on that older commit, not the branch tip."""
    _, base_clone, _, older_sha, newer_sha = _origin_and_clone(tmp_path)
    assert older_sha != newer_sha
    before = _clone_state(base_clone)

    wt = tmp_path / "specs" / "spec-older" / ".worktree"
    warning, returned_sha = _add_spec_worktree(
        base_clone, wt, "aifactory/1766", "spec-older", sha=older_sha
    )

    assert warning is None
    assert returned_sha == older_sha
    assert _git(wt, "rev-parse", "HEAD").stdout.strip() == older_sha
    assert (wt / "feature.txt").read_text() == "v1\n"
    assert (
        _git(base_clone, "rev-parse", "refs/tfactory/specs/spec-older").stdout.strip()
        == older_sha
    )
    assert _clone_state(base_clone) == before


def test_sha_missing_locally_and_on_remote_returns_warning(tmp_path: Path) -> None:
    """A commit absent from both the base clone and origin fails with a warning
    naming the short sha and creates neither a worktree nor a per-spec ref."""
    _, base_clone, _, _, _ = _origin_and_clone(tmp_path)
    before = _clone_state(base_clone)

    missing_sha = "a" * 40
    wt = tmp_path / "specs" / "spec-missing" / ".worktree"
    warning, returned_sha = _add_spec_worktree(
        base_clone, wt, "aifactory/1766", "spec-missing", sha=missing_sha
    )

    assert warning is not None
    assert missing_sha[:12] in warning
    assert returned_sha == ""
    assert not wt.exists()
    assert (
        _git(
            base_clone,
            "show-ref",
            "--verify",
            "--quiet",
            "refs/tfactory/specs/spec-missing",
        ).returncode
        != 0
    )
    assert _clone_state(base_clone) == before


def test_missing_sha_preserves_older_pin(tmp_path: Path) -> None:
    _, base_clone, _, older_sha, newer_sha = _origin_and_clone(tmp_path)
    assert older_sha != newer_sha
    wt = tmp_path / "spec-retry" / ".worktree"
    spec_ref = "refs/tfactory/specs/spec-retry"
    assert _add_spec_worktree(
        base_clone, wt, "aifactory/1766", "spec-retry", sha=older_sha
    ) == (None, older_sha)

    missing_sha = "a" * 40
    warning, returned_sha = _add_spec_worktree(
        base_clone, wt, "aifactory/1766", "spec-retry", sha=missing_sha
    )

    assert warning is not None and missing_sha[:12] in warning
    assert returned_sha == ""
    assert _git(base_clone, "rev-parse", spec_ref).stdout.strip() == older_sha


@pytest.mark.parametrize(
    "bad_sha",
    [
        "",
        "1234567",
        "A" * 40,
        "g" * 40,
        "a" * 39,
        "a" * 41,
        "--upload-pack=id",
        "a" * 40 + "\n",
    ],
)
def test_invalid_sha_returns_warning_without_calling_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_sha: str
) -> None:
    """Any ``sha`` that is not 40 lower-case hex characters is rejected before
    invoking git."""
    _, base_clone, _, _, _ = _origin_and_clone(tmp_path)
    before = _clone_state(base_clone)

    git_calls: list[object] = []

    def fail_run(*args: object, **kwargs: object) -> None:
        git_calls.append((args, kwargs))
        raise AssertionError("git should not be called for an invalid sha")

    monkeypatch.setattr(subprocess, "run", fail_run)

    wt = tmp_path / "specs" / "spec-invalid" / ".worktree"
    warning, returned_sha = _add_spec_worktree(
        base_clone, wt, "aifactory/1766", "spec-invalid", sha=bad_sha
    )

    assert warning is not None
    assert returned_sha == ""
    assert not wt.exists()
    assert git_calls == []
    monkeypatch.undo()
    assert _clone_state(base_clone) == before


def test_sha_absent_from_base_clone_is_fetched_from_origin(tmp_path: Path) -> None:
    """A commit added on origin's branch after the clone is fetched on demand,
    and the worktree lands on that commit even if origin moved further ahead."""
    origin, base_clone, base_branch, _, _ = _origin_and_clone(tmp_path)
    before = _clone_state(base_clone)

    # Advance origin's branch with two commits AFTER base_clone was cloned.
    _git(origin, "checkout", "-q", "aifactory/1766")
    (origin / "feature.txt").write_text("v3-handover\n")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "post-clone handover commit")
    post_clone_sha = _git(origin, "rev-parse", "HEAD").stdout.strip()

    (origin / "feature.txt").write_text("v4-later\n")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "later commit after handover")
    _git(origin, "checkout", "-q", base_branch)

    # Confirm post_clone_sha is genuinely absent from base_clone beforehand.
    assert (
        _git(base_clone, "cat-file", "-e", f"{post_clone_sha}^{{commit}}").returncode
        != 0
    )

    wt = tmp_path / "specs" / "spec-fetched" / ".worktree"
    warning, returned_sha = _add_spec_worktree(
        base_clone, wt, "aifactory/1766", "spec-fetched", sha=post_clone_sha
    )

    assert warning is None
    assert returned_sha == post_clone_sha
    assert _git(wt, "rev-parse", "HEAD").stdout.strip() == post_clone_sha
    assert (wt / "feature.txt").read_text() == "v3-handover\n"
    assert (
        _git(base_clone, "rev-parse", "refs/tfactory/specs/spec-fetched").stdout.strip()
        == post_clone_sha
    )
    assert _clone_state(base_clone) == before


def test_sha_none_preserves_branch_tip_behaviour(tmp_path: Path) -> None:
    """With ``sha=None`` the helper fetches and checks out the branch tip as
    before."""
    _, base_clone, _, _, newer_sha = _origin_and_clone(tmp_path)
    before = _clone_state(base_clone)

    wt = tmp_path / "specs" / "spec-tip" / ".worktree"
    warning, returned_sha = _add_spec_worktree(
        base_clone, wt, "aifactory/1766", "spec-tip", sha=None
    )

    assert warning is None
    assert returned_sha == newer_sha
    assert _git(wt, "rev-parse", "HEAD").stdout.strip() == newer_sha
    assert (wt / "feature.txt").read_text() == "v2\n"
    assert (
        _git(base_clone, "rev-parse", "refs/tfactory/specs/spec-tip").stdout.strip()
        == newer_sha
    )
    assert _clone_state(base_clone) == before


def test_update_ref_failure_returns_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If ``git update-ref`` exits non-zero, a warning is returned and no
    worktree is added."""
    _, base_clone, _, older_sha, _ = _origin_and_clone(tmp_path)
    before = _clone_state(base_clone)

    real_run = subprocess.run

    def intercept_run(cmd: list[str], *args: object, **kwargs: object):
        if isinstance(cmd, list) and "update-ref" in cmd:
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="fatal: cannot lock ref"
            )
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", intercept_run)

    wt = tmp_path / "specs" / "spec-upd-fail" / ".worktree"
    warning, returned_sha = _add_spec_worktree(
        base_clone, wt, "aifactory/1766", "spec-upd-fail", sha=older_sha
    )

    assert warning is not None
    assert "update-ref" in warning
    assert returned_sha == ""
    assert not wt.exists()
    monkeypatch.undo()
    assert _clone_state(base_clone) == before


@pytest.mark.parametrize(
    ("operation", "pin_sha", "fail_delete", "expected_warning"),
    [
        pytest.param(
            ("worktree", "add"), True, False, "git worktree add", id="sha-add"
        ),
        pytest.param(
            ("worktree", "add"), False, False, "git worktree add", id="branch-add"
        ),
        pytest.param(
            ("rev-parse", "refs/tfactory/specs/spec-failed^{commit}"),
            False,
            False,
            "git fetch/resolve",
            id="branch-resolve",
        ),
        pytest.param(
            ("rev-parse", "HEAD"),
            True,
            False,
            "worktree not verified",
            id="head-mismatch",
        ),
        pytest.param(
            ("worktree", "add"), True, True, "git worktree add", id="delete-failed"
        ),
    ],
)
def test_git_failure_after_writing_ref(
    tmp_path: Path,
    operation: tuple[str, str],
    pin_sha: bool,
    fail_delete: bool,
    expected_warning: str,
) -> None:
    _, base_clone, _, older_sha, newer_sha = _origin_and_clone(tmp_path)
    wt = tmp_path / "spec-failed" / ".worktree"
    spec_ref = "refs/tfactory/specs/spec-failed"
    real_run = subprocess.run
    refs_before_failure: list[str] = []

    def intercept_run(cmd: list[str], *args: object, **kwargs: object):
        if cmd[:2] == ["git", "-C"] and tuple(cmd[3:5]) == operation:
            refs_before_failure.append(
                _git(base_clone, "rev-parse", spec_ref).stdout.strip()
            )
            if operation == ("rev-parse", "HEAD"):
                assert cmd[2] == str(wt)
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=f"{newer_sha}\n", stderr=""
                )
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="injected git failure"
            )
        if fail_delete and cmd[3:] == ["update-ref", "-d", spec_ref]:
            return subprocess.CompletedProcess(
                cmd, 1, stdout="", stderr="injected delete failure"
            )
        return real_run(cmd, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(subprocess, "run", intercept_run)
        warning, returned_sha = _add_spec_worktree(
            base_clone,
            wt,
            "aifactory/1766",
            "spec-failed",
            sha=older_sha if pin_sha else None,
        )

    assert refs_before_failure == [older_sha if pin_sha else newer_sha]
    assert warning is not None and expected_warning in warning
    assert returned_sha == ""
    if operation != ("rev-parse", "HEAD"):
        assert "injected git failure" in warning
    if fail_delete:
        assert warning.endswith("; per-spec ref not removed: injected delete failure")
        assert _git(base_clone, "rev-parse", spec_ref).stdout.strip() == older_sha
    else:
        assert (
            _git(base_clone, "show-ref", "--verify", "--quiet", spec_ref).returncode
            != 0
        )


def test_mkdir_error_after_pinning_removes_ref(tmp_path: Path) -> None:
    _, base_clone, _, older_sha, _ = _origin_and_clone(tmp_path)
    parent = tmp_path / "regular-file"
    parent.touch()
    spec_ref = "refs/tfactory/specs/spec-mkdir-error"

    warning, returned_sha = _add_spec_worktree(
        base_clone,
        parent / ".worktree",
        "aifactory/1766",
        "spec-mkdir-error",
        sha=older_sha,
    )

    assert (
        warning is not None and "worktree error" in warning and str(parent) in warning
    )
    assert returned_sha == ""
    assert _git(base_clone, "show-ref", "--verify", "--quiet", spec_ref).returncode != 0


# ── Step 2: task_create_and_run handover worktree wiring (#1766) ─────────


def _init_repo_with_branches(
    repo: Path, branches: dict[str, tuple[str, str]]
) -> dict[str, str]:
    """Create a real git repo with a ``main`` base commit and one commit per
    entry in ``branches`` (``{branch_name: (filename, content)}``).

    Leaves HEAD on ``main`` and returns ``{ref_name: 40-char sha}`` including
    ``"main"``.
    """
    repo.mkdir(parents=True, exist_ok=True)
    assert _git(repo, "-c", "init.defaultBranch=main", "init", "-q").returncode == 0
    assert _git(repo, "config", "user.email", "t@t").returncode == 0
    assert _git(repo, "config", "user.name", "t").returncode == 0
    (repo / "README.md").write_text("base\n")
    assert _git(repo, "add", ".").returncode == 0
    assert _git(repo, "commit", "-qm", "base").returncode == 0
    shas: dict[str, str] = {"main": _git(repo, "rev-parse", "HEAD").stdout.strip()}

    for branch, (filename, content) in branches.items():
        assert _git(repo, "checkout", "-qb", branch, "main").returncode == 0
        (repo / filename).write_text(content)
        assert _git(repo, "add", ".").returncode == 0
        assert _git(repo, "commit", "-qm", f"commit for {branch}").returncode == 0
        shas[branch] = _git(repo, "rev-parse", "HEAD").stdout.strip()

    assert _git(repo, "checkout", "-q", "main").returncode == 0
    return shas


def _scaffold_aifactory_spec(root: Path, project_id: str, spec_id: str) -> Path:
    spec_dir = root / "workspaces" / project_id / "specs" / spec_id
    spec_dir.mkdir(parents=True, exist_ok=True)
    (spec_dir / "spec.md").write_text(f"# spec {spec_id}\n\nAcceptance criteria.\n")
    (spec_dir / "implementation_plan.json").write_text('{"phases": []}')
    return spec_dir


def _tool_text(result: dict) -> str:
    return result["content"][0]["text"]


@pytest.fixture
def handover_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """Isolated workspace + AIFactory root + MCP tools + recorded planner calls."""
    if isinstance(sys.modules.get("claude_agent_sdk"), MagicMock):
        sys.modules.pop("claude_agent_sdk", None)
        sys.modules.pop("claude_agent_sdk.types", None)
        sys.modules.pop("agents.tools_pkg.tools.task_control", None)

    workspace = tmp_path / "tfactory"
    aifactory_root = tmp_path / "aifactory"
    aifactory_root.mkdir()
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(workspace))
    monkeypatch.setenv("TFACTORY_AIFACTORY_ROOT", str(aifactory_root))
    monkeypatch.setenv("TFACTORY_PORTAL_PORT", "3102")
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "1")
    monkeypatch.setenv("TFACTORY_AUTO_GENERATE", "0")
    monkeypatch.setenv("TFACTORY_AUTO_EVALUATE", "0")

    planner_calls: list[dict[str, object]] = []

    def fake_schedule_planner(
        spec_dir: Path, project_dir: Path, mode: str = "initial", **kwargs: object
    ) -> object:
        planner_calls.append(
            {
                "spec_dir": spec_dir,
                "project_dir": project_dir,
                "mode": mode,
                **kwargs,
            }
        )
        return object()

    monkeypatch.setattr("agents.planner.schedule_planner", fake_schedule_planner)

    from agents.tools_pkg.tools.task_control import create_task_control_tools

    raw = create_task_control_tools()
    assert raw, "claude_agent_sdk did not produce tools"
    tools = {t.name: t.handler for t in raw}
    return {
        "workspace": workspace,
        "aifactory_root": aifactory_root,
        "tools": tools,
        "planner_calls": planner_calls,
    }


@_requires_sdk
@pytest.mark.asyncio
async def test_handover_o1_worktree_source_json_planner_dir_and_drift(
    tmp_path: Path, handover_env: dict
) -> None:
    """O1: handover pins .worktree at sha_at_handover, stamps source_sha and
    source_branch in source.json, passes .worktree to schedule_planner, and the
    drift guard detects a moved worktree HEAD."""
    from agents.planner import _checkout_drift

    repo = tmp_path / "sut-repo"
    shas = _init_repo_with_branches(repo, {"feature/o1": ("app.py", "v = 1\n")})
    tools = handover_env["tools"]
    workspace = handover_env["workspace"]
    aifactory_root = handover_env["aifactory_root"]
    planner_calls = handover_env["planner_calls"]

    _scaffold_aifactory_spec(aifactory_root, "demo", "spec-o1")
    await tools["project_create"](
        {"id": "demo", "name": "Demo", "root_path": str(repo)}
    )
    res = await tools["task_create_and_run"](
        {
            "project_id": "demo",
            "spec_id": "spec-o1",
            "branch": "feature/o1",
            "base_ref": "main",
            "confirm": True,
        }
    )
    assert not res.get("isError"), _tool_text(res)

    spec_dir = workspace / "workspaces" / "demo" / "specs" / "spec-o1"
    worktree = spec_dir / ".worktree"
    assert worktree.is_dir()
    assert _git(worktree, "rev-parse", "HEAD").stdout.strip() == shas["feature/o1"]

    src = json.loads((spec_dir / "context" / "source.json").read_text())
    assert src["sha_at_handover"] == shas["feature/o1"]
    assert src["source_sha"] == shas["feature/o1"]
    assert src["source_branch"] == "feature/o1"
    recorded = source_identity.load(spec_dir)  # #1825
    assert recorded["source_sha"] == shas["feature/o1"]
    assert recorded["source_branch"] == "feature/o1"

    assert len(planner_calls) == 1
    assert planner_calls[0]["spec_dir"] == spec_dir
    assert planner_calls[0]["project_dir"] == worktree
    assert _checkout_drift(spec_dir, worktree) is None

    # Moving the worktree HEAD triggers the drift guard.
    assert _git(worktree, "checkout", "--detach", shas["main"]).returncode == 0
    assert _checkout_drift(spec_dir, worktree) is not None


@_requires_sdk
@pytest.mark.asyncio
async def test_handover_o2_head_sha_matches_sha_at_handover(
    tmp_path: Path, handover_env: dict
) -> None:
    """O2: planner._head_sha on the scheduled project_dir equals sha_at_handover."""
    from agents.planner import _head_sha

    repo = tmp_path / "sut-repo"
    shas = _init_repo_with_branches(repo, {"feature/o2": ("mod.py", "ok = True\n")})
    tools = handover_env["tools"]
    workspace = handover_env["workspace"]
    aifactory_root = handover_env["aifactory_root"]
    planner_calls = handover_env["planner_calls"]

    _scaffold_aifactory_spec(aifactory_root, "demo", "spec-o2")
    await tools["project_create"](
        {"id": "demo", "name": "Demo", "root_path": str(repo)}
    )
    res = await tools["task_create_and_run"](
        {
            "project_id": "demo",
            "spec_id": "spec-o2",
            "branch": "feature/o2",
            "base_ref": "main",
            "confirm": True,
        }
    )
    assert not res.get("isError"), _tool_text(res)
    assert len(planner_calls) == 1

    spec_dir = workspace / "workspaces" / "demo" / "specs" / "spec-o2"
    src = json.loads((spec_dir / "context" / "source.json").read_text())
    scheduled_dir = planner_calls[0]["project_dir"]
    assert isinstance(scheduled_dir, Path)
    assert _head_sha(scheduled_dir) == src["sha_at_handover"] == shas["feature/o2"]


@_requires_sdk
@pytest.mark.asyncio
async def test_handover_o3_concurrent_handovers_isolated_and_base_clone_untouched(
    tmp_path: Path, handover_env: dict
) -> None:
    """O3: two handovers on the same repo at different commits get isolated
    worktrees and leave the base clone HEAD untouched."""
    repo = tmp_path / "sut-repo"
    shas = _init_repo_with_branches(
        repo,
        {
            "feature/first": ("one.txt", "first\n"),
            "feature/second": ("two.txt", "second\n"),
        },
    )
    assert shas["feature/first"] != shas["feature/second"]
    before = _clone_state(repo)

    tools = handover_env["tools"]
    workspace = handover_env["workspace"]
    aifactory_root = handover_env["aifactory_root"]
    planner_calls = handover_env["planner_calls"]

    _scaffold_aifactory_spec(aifactory_root, "demo", "spec-1")
    _scaffold_aifactory_spec(aifactory_root, "demo", "spec-2")
    await tools["project_create"](
        {"id": "demo", "name": "Demo", "root_path": str(repo)}
    )

    r1 = await tools["task_create_and_run"](
        {
            "project_id": "demo",
            "spec_id": "spec-1",
            "branch": "feature/first",
            "base_ref": "main",
            "confirm": True,
        }
    )
    r2 = await tools["task_create_and_run"](
        {
            "project_id": "demo",
            "spec_id": "spec-2",
            "branch": "feature/second",
            "base_ref": "main",
            "confirm": True,
        }
    )
    assert not r1.get("isError"), _tool_text(r1)
    assert not r2.get("isError"), _tool_text(r2)

    wt1 = workspace / "workspaces" / "demo" / "specs" / "spec-1" / ".worktree"
    wt2 = workspace / "workspaces" / "demo" / "specs" / "spec-2" / ".worktree"
    assert _git(wt1, "rev-parse", "HEAD").stdout.strip() == shas["feature/first"]
    assert _git(wt2, "rev-parse", "HEAD").stdout.strip() == shas["feature/second"]
    assert [c["project_dir"] for c in planner_calls] == [wt1, wt2]
    assert _git(repo, "rev-parse", "HEAD").stdout.strip() == shas["main"]
    assert _clone_state(repo) == before


@_requires_sdk
@pytest.mark.asyncio
async def test_handover_o4_missing_branch_fails_and_unwinds(
    tmp_path: Path, handover_env: dict
) -> None:
    """O4: an unresolvable branch fails the task before planning, unwinds
    spec_dir, and does not schedule the planner."""
    repo = tmp_path / "sut-repo"
    _init_repo_with_branches(repo, {})
    tools = handover_env["tools"]
    workspace = handover_env["workspace"]
    aifactory_root = handover_env["aifactory_root"]
    planner_calls = handover_env["planner_calls"]

    _scaffold_aifactory_spec(aifactory_root, "demo", "spec-missing-branch")
    await tools["project_create"](
        {"id": "demo", "name": "Demo", "root_path": str(repo)}
    )
    res = await tools["task_create_and_run"](
        {
            "project_id": "demo",
            "spec_id": "spec-missing-branch",
            "branch": "feature/no-such-branch",
            "base_ref": "main",
            "confirm": True,
        }
    )
    assert res.get("isError") is True
    assert "feature/no-such-branch" in _tool_text(res)
    spec_dir = workspace / "workspaces" / "demo" / "specs" / "spec-missing-branch"
    assert not spec_dir.exists()
    assert planner_calls == []


@_requires_sdk
@pytest.mark.asyncio
async def test_handover_o4_worktree_warning_fails_and_unwinds(
    tmp_path: Path, handover_env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """O4: a warning from _add_spec_worktree fails the task with no fallback,
    unwinds spec_dir, and does not schedule the planner."""
    repo = tmp_path / "sut-repo"
    _init_repo_with_branches(repo, {"feature/wt-err": ("x.py", "x = 1\n")})
    tools = handover_env["tools"]
    workspace = handover_env["workspace"]
    aifactory_root = handover_env["aifactory_root"]
    planner_calls = handover_env["planner_calls"]

    monkeypatch.setattr(
        "agents.tools_pkg.tools.task_control._add_spec_worktree",
        lambda *a, **kw: ("simulated worktree failure", ""),
    )

    _scaffold_aifactory_spec(aifactory_root, "demo", "spec-wt-err")
    await tools["project_create"](
        {"id": "demo", "name": "Demo", "root_path": str(repo)}
    )
    res = await tools["task_create_and_run"](
        {
            "project_id": "demo",
            "spec_id": "spec-wt-err",
            "branch": "feature/wt-err",
            "base_ref": "main",
            "confirm": True,
        }
    )
    assert res.get("isError") is True
    assert "simulated worktree failure" in _tool_text(res)
    spec_dir = workspace / "workspaces" / "demo" / "specs" / "spec-wt-err"
    assert not spec_dir.exists()
    assert planner_calls == []


@_requires_sdk
@pytest.mark.asyncio
async def test_handover_o4_unimportable_snapshotter_fails_and_unwinds(
    tmp_path: Path, handover_env: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """O4: when snapshot_aifactory_spec is None, no sha_at_handover exists so
    the task fails, unwinds spec_dir, and does not schedule the planner."""
    repo = tmp_path / "sut-repo"
    _init_repo_with_branches(repo, {"feature/no-snap": ("x.py", "x = 1\n")})
    tools = handover_env["tools"]
    workspace = handover_env["workspace"]
    aifactory_root = handover_env["aifactory_root"]
    planner_calls = handover_env["planner_calls"]

    monkeypatch.setattr(
        "agents.tools_pkg.tools.task_control.snapshot_aifactory_spec",
        None,
    )

    _scaffold_aifactory_spec(aifactory_root, "demo", "spec-no-snap")
    await tools["project_create"](
        {"id": "demo", "name": "Demo", "root_path": str(repo)}
    )
    res = await tools["task_create_and_run"](
        {
            "project_id": "demo",
            "spec_id": "spec-no-snap",
            "branch": "feature/no-snap",
            "base_ref": "main",
            "confirm": True,
        }
    )
    assert res.get("isError") is True
    spec_dir = workspace / "workspaces" / "demo" / "specs" / "spec-no-snap"
    assert not spec_dir.exists()
    assert planner_calls == []


@_requires_sdk
@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["corrupt", "missing"])
async def test_handover_unreadable_source_json_fails_and_unwinds(
    tmp_path: Path, handover_env: dict, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """#1789: an unreadable context/source.json after the pin is an error result,
    and the spec dir, the registered worktree and the per-spec ref are unwound."""
    import agents.tools_pkg.tools.task_control as tc

    repo = tmp_path / "sut-repo"
    _init_repo_with_branches(repo, {"feature/x": ("mod.py", "ok = True\n")})
    tools = handover_env["tools"]
    planner_calls = handover_env["planner_calls"]
    _scaffold_aifactory_spec(handover_env["aifactory_root"], "demo", "spec-x")
    await tools["project_create"](
        {"id": "demo", "name": "Demo", "root_path": str(repo)}
    )

    real_snapshot = tc.snapshot_aifactory_spec

    def faulty(**kwargs: Any) -> Any:
        snap = real_snapshot(**kwargs)
        source = Path(kwargs["dest_spec_dir"]) / "context" / "source.json"
        if fault == "corrupt":
            source.write_text("{", encoding="utf-8")
        else:
            source.unlink()
        return snap

    monkeypatch.setattr(tc, "snapshot_aifactory_spec", faulty)
    args = {
        "project_id": "demo",
        "spec_id": "spec-x",
        "branch": "feature/x",
        "base_ref": "main",
        "confirm": True,
    }
    spec_dir = handover_env["workspace"] / "workspaces" / "demo" / "specs" / "spec-x"

    res = await tools["task_create_and_run"](args)
    assert res.get("isError") is True
    assert "handover setup failed" in _tool_text(res)
    assert not spec_dir.exists()
    worktrees = _git(repo, "worktree", "list", "--porcelain").stdout
    assert str(spec_dir.resolve()) not in worktrees
    ref = _git(repo, "rev-parse", "--verify", "refs/tfactory/specs/spec-x")
    assert ref.returncode != 0
    assert planner_calls == []

    monkeypatch.setattr(tc, "snapshot_aifactory_spec", real_snapshot)
    retry = await tools["task_create_and_run"](args)
    assert not retry.get("isError"), _tool_text(retry)
    assert (spec_dir / ".worktree").is_dir()
