"""Tests for the shared pipeline-rerun core (epic #182).

``rerun_pipeline`` is used by both the ``task_rerun`` MCP tool and the inbound
AIFactory completion webhook. It must reset a task's status + bump rerun_count,
and honor ``TFACTORY_AUTO_PLAN=0`` (no Planner fired in tests).
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from agents.handback.rerun import advance_to_fix, rerun_pipeline, spec_dir_for
from agents.tools_pkg.tools.task_control import _add_spec_worktree


def _seed(root, project_id="proj", spec_id="001-x", status="triaged"):
    sd = spec_dir_for(project_id, spec_id, root)
    sd.mkdir(parents=True)
    (sd / "status.json").write_text(
        json.dumps(
            {
                "status": status,
                "phase": "triager_complete",
                "lane_progress": {"unit": "complete"},
                "rerun_count": 0,
            }
        )
    )
    return sd


def test_rerun_resets_status_and_bumps_count(tmp_path, monkeypatch):
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "0")  # don't fire the Planner
    sd = _seed(tmp_path)
    result = rerun_pipeline("proj", "001-x", lane="unit", root=tmp_path)

    assert result["task_id"] == "proj:001-x"
    assert result["rerun_count"] == 1
    assert result["status"] == "pending"
    assert result["planner_scheduled"] is False  # AUTO_PLAN=0

    status = json.loads((sd / "status.json").read_text())
    assert status["status"] == "pending"
    assert status["phase"] == "created"
    assert status["rerun_count"] == 1
    assert status["lane_progress"]["unit"] == "pending"


def test_rerun_clears_stop_marks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A rerun attempt must not look stopped to a later re-ingest (#1785).
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "0")
    sd = _seed(tmp_path, status="planner_failed")
    status = json.loads((sd / "status.json").read_text())
    status.update(stopped_at="2026-12-12T10:00:00Z", stop_state="cancel_pending")
    (sd / "status.json").write_text(json.dumps(status))
    rerun_pipeline("proj", "001-x", lane="unit", root=tmp_path)
    after = json.loads((sd / "status.json").read_text())
    assert "stopped_at" not in after
    assert "stop_state" not in after


def test_rerun_missing_status_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        rerun_pipeline("nope", "404", root=tmp_path)


def test_rerun_creates_lane_progress_when_absent(tmp_path, monkeypatch):
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "0")
    sd = spec_dir_for("proj", "002-y", tmp_path)
    sd.mkdir(parents=True)
    (sd / "status.json").write_text(
        json.dumps({"status": "triaged"})
    )  # no lane_progress
    rerun_pipeline("proj", "002-y", lane="browser", root=tmp_path)
    status = json.loads((sd / "status.json").read_text())
    assert status["lane_progress"]["browser"] == "pending"


def test_rerun_sut_dir_prefers_worktree(tmp_path):
    """A rerun resolves to the spec's own #742 worktree when present, not the
    shared project clone whose HEAD another spec may now own."""
    from agents.handback.rerun import _rerun_sut_dir

    sd = spec_dir_for("proj", "001-x", tmp_path)
    (sd / ".worktree").mkdir(parents=True)
    assert _rerun_sut_dir(sd, "proj", tmp_path) == sd / ".worktree"


def test_rerun_sut_dir_falls_back_to_shared_clone(tmp_path):
    """No worktree (target-mode / GC'd / lost to a roll) → the shared project
    clone from projects.json — no worse than pre-#742."""
    from agents.handback.rerun import _rerun_sut_dir

    (tmp_path / "projects.json").write_text(
        json.dumps({"projects": [{"id": "proj", "root_path": str(tmp_path / "clone")}]})
    )
    sd = spec_dir_for("proj", "001-x", tmp_path)
    sd.mkdir(parents=True)  # no .worktree
    assert _rerun_sut_dir(sd, "proj", tmp_path) == tmp_path / "clone"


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
    return subprocess.run(  # noqa: S603
        ["git", "-C", str(cwd), *args],  # noqa: S607
        capture_output=True,
        text=True,
        env=_git_env(),
        check=False,
    )


def _seed_fix_repo(
    tmp_path: Path,
    *,
    with_worktree: bool = True,
    branch: str = "aifactory/1767",
) -> tuple[Path, Path, str, str]:
    """Create origin + base_clone (commit A cloned, commit B added to origin
    afterwards), register base_clone in projects.json, and seed a spec dir."""
    origin = tmp_path / "origin"
    origin.mkdir()
    assert _git(origin, "-c", "init.defaultBranch=main", "init", "-q").returncode == 0
    assert _git(origin, "config", "user.email", "t@t").returncode == 0
    assert _git(origin, "config", "user.name", "t").returncode == 0
    (origin / "README.md").write_text("base\n", encoding="utf-8")
    assert _git(origin, "add", ".").returncode == 0
    assert _git(origin, "commit", "-qm", "base").returncode == 0

    assert _git(origin, "checkout", "-qb", branch).returncode == 0
    (origin / "app.txt").write_text("build A\n", encoding="utf-8")
    assert _git(origin, "add", ".").returncode == 0
    assert _git(origin, "commit", "-qm", "initial build A").returncode == 0
    sha_a = _git(origin, "rev-parse", "HEAD").stdout.strip()
    assert _git(origin, "checkout", "-q", "main").returncode == 0

    base_clone = tmp_path / "base-clone"
    clone = subprocess.run(  # noqa: S603
        ["git", "clone", "-q", str(origin), str(base_clone)],  # noqa: S607
        capture_output=True,
        text=True,
        env=_git_env(),
        check=False,
    )
    assert clone.returncode == 0, clone.stderr

    # Push fix commit B to origin after base_clone was cloned so advance_to_fix
    # must fetch it from origin.
    assert _git(origin, "checkout", "-q", branch).returncode == 0
    (origin / "app.txt").write_text("fix B\n", encoding="utf-8")
    assert _git(origin, "add", ".").returncode == 0
    assert _git(origin, "commit", "-qm", "fix commit B").returncode == 0
    sha_b = _git(origin, "rev-parse", "HEAD").stdout.strip()
    assert _git(origin, "checkout", "-q", "main").returncode == 0

    (tmp_path / "projects.json").write_text(
        json.dumps({"projects": [{"id": "proj", "root_path": str(base_clone)}]}),
        encoding="utf-8",
    )

    sd = _seed(tmp_path, project_id="proj", spec_id="001-x")
    ctx_dir = sd / "context"
    ctx_dir.mkdir(parents=True, exist_ok=True)
    (ctx_dir / "source.json").write_text(
        json.dumps(
            {
                "source_sha": sha_a,
                "source_branch": branch,
                "aifactory": {"issue": 1767},
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    if with_worktree:
        warn, landed = _add_spec_worktree(
            base_clone, sd / ".worktree", branch, sd.name, sha=sha_a
        )
        assert warn is None, warn
        assert landed == sha_a

    return sd, base_clone, sha_a, sha_b


def test_advance_to_fix_fetches_and_updates_worktree_and_metadata(
    tmp_path: Path,
) -> None:
    """Advancing a spec worktree to fixer commit B moves .worktree to B,
    updates source.json and status.json fix_shas, and leaves base_clone untouched."""
    branch = "aifactory/1767"
    sd, base_clone, sha_a, sha_b = _seed_fix_repo(tmp_path, branch=branch)
    clone_head_before = _git(base_clone, "rev-parse", "HEAD").stdout.strip()
    assert _git(base_clone, "cat-file", "-e", f"{sha_b}^{{commit}}").returncode != 0

    err = advance_to_fix(sd, "proj", sha_b, branch, root=tmp_path)

    assert err is None
    assert _git(sd / ".worktree", "rev-parse", "HEAD").stdout.strip() == sha_b
    assert (sd / ".worktree" / "app.txt").read_text(encoding="utf-8") == "fix B\n"

    source = json.loads((sd / "context" / "source.json").read_text(encoding="utf-8"))
    assert source["source_sha"] == sha_b
    assert source["source_branch"] == branch
    assert source["aifactory"] == {"issue": 1767}

    status = json.loads((sd / "status.json").read_text(encoding="utf-8"))
    assert status["fix_shas"] == {"from": sha_a, "to": sha_b}
    assert status["status"] == "triaged"

    assert _git(base_clone, "rev-parse", "HEAD").stdout.strip() == clone_head_before


def test_advance_to_fix_unknown_sha_preserves_worktree_and_files(
    tmp_path: Path,
) -> None:
    """An unknown 40-hex commit returns a failure reason and leaves .worktree
    at A plus source.json and status.json untouched."""
    branch = "aifactory/1767"
    sd, base_clone, sha_a, _ = _seed_fix_repo(tmp_path, branch=branch)
    clone_head_before = _git(base_clone, "rev-parse", "HEAD").stdout.strip()
    source_before = (sd / "context" / "source.json").read_text(encoding="utf-8")
    status_before = (sd / "status.json").read_text(encoding="utf-8")

    unknown_sha = "f" * 40
    err = advance_to_fix(sd, "proj", unknown_sha, branch, root=tmp_path)

    assert err is not None
    assert unknown_sha[:12] in err
    assert _git(sd / ".worktree", "rev-parse", "HEAD").stdout.strip() == sha_a
    assert (sd / "context" / "source.json").read_text(encoding="utf-8") == source_before
    assert (sd / "status.json").read_text(encoding="utf-8") == status_before
    assert _git(base_clone, "rev-parse", "HEAD").stdout.strip() == clone_head_before


def test_advance_to_fix_no_worktree_returns_reason_without_writing(
    tmp_path: Path,
) -> None:
    """Without a per-spec .worktree directory, advance_to_fix refuses cleanly
    without touching the shared clone or writing metadata."""
    branch = "aifactory/1767"
    sd, base_clone, _, sha_b = _seed_fix_repo(
        tmp_path, with_worktree=False, branch=branch
    )
    clone_head_before = _git(base_clone, "rev-parse", "HEAD").stdout.strip()
    source_before = (sd / "context" / "source.json").read_text(encoding="utf-8")
    status_before = (sd / "status.json").read_text(encoding="utf-8")

    err = advance_to_fix(sd, "proj", sha_b, branch, root=tmp_path)

    assert err == "no per-spec worktree to move"
    assert not (sd / ".worktree").exists()
    assert (sd / "context" / "source.json").read_text(encoding="utf-8") == source_before
    assert (sd / "status.json").read_text(encoding="utf-8") == status_before
    assert _git(base_clone, "rev-parse", "HEAD").stdout.strip() == clone_head_before
