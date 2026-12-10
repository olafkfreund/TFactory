#!/usr/bin/env python3
"""Tests for pinning handover worktrees to a known commit SHA (#1766).

Pure-git unit tests for ``_add_spec_worktree(..., sha=...)`` run without
``claude_agent_sdk`` so they always execute in minimal test environments.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_BACKEND = Path(__file__).parent.parent / "apps" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from agents.tools_pkg.tools.task_control import _add_spec_worktree  # noqa: E402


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
    naming the short sha and creates no worktree."""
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
    assert _clone_state(base_clone) == before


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
