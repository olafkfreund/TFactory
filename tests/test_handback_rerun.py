"""Tests for the shared pipeline-rerun core (epic #182).

``rerun_pipeline`` is used by both the ``task_rerun`` MCP tool and the inbound
AIFactory completion webhook. It must reset a task's status + bump rerun_count,
and honor ``TFACTORY_AUTO_PLAN=0`` (no Planner fired in tests).
"""

from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import threading
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest
from agents import source_identity, task_lock
from agents.handback.rerun import (
    NoSourceRevisionError,
    advance_to_fix,
    rerun_pipeline,
    spec_dir_for,
)
from agents.tools_pkg.tools import task_control
from agents.tools_pkg.tools.task_control import _add_spec_worktree


def _register(root, project_id="proj"):
    """List the project in projects.json: a rerun needs a base clone (#1798)."""
    (root / "projects.json").write_text(
        json.dumps({project_id: {"name": project_id, "path": str(root / project_id)}})
    )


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


def test_rerun_drops_the_old_deploy_result(tmp_path, monkeypatch):
    """A rerun that ends before its evaluator has no deploy result (#2094)."""
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "0")
    _register(tmp_path)
    sd = _seed(tmp_path)
    for folder in ("context", "findings"):
        (sd / folder).mkdir()
    (sd / "context" / "task_contract.json").write_text(
        json.dumps({"contract_version": "2", "deployment": {"risk_class": "high"}})
    )
    proof = sd / "findings" / "deploy_verification.json"
    proof.write_text(json.dumps({"achieved_level": "VAL-2", "levels": [{}]}))

    rerun_pipeline("proj", "001-x", lane="unit", root=tmp_path)

    assert list(json.loads(proof.read_text())) == ["reason"]


def test_a_fix_commit_drops_the_old_deploy_result(tmp_path, monkeypatch):
    """A correction that is then refused sends its event without a rerun (#2094)."""
    from agents.handback import rerun
    from agents.tools_pkg.tools import task_control

    sd = _seed(tmp_path)
    for folder in ("context", "findings"):
        (sd / folder).mkdir()
    (sd / "context" / "task_contract.json").write_text(
        json.dumps({"contract_version": "2", "deployment": {"risk_class": "high"}})
    )
    proof = sd / "findings" / "deploy_verification.json"
    proof.write_text(json.dumps({"achieved_level": "VAL-2", "levels": [{}]}))
    monkeypatch.setattr(rerun, "_revision_refusal", lambda *_a, **_k: None)
    monkeypatch.setattr(rerun, "_project_root", lambda *_a: tmp_path)
    monkeypatch.setattr(
        task_control, "_add_spec_worktree", lambda *_a, **_k: (None, None)
    )

    assert rerun.advance_to_fix(sd, "proj", "a" * 40, "feature/x") is None

    assert list(json.loads(proof.read_text())) == ["reason"]


def test_rerun_resets_status_and_bumps_count(tmp_path, monkeypatch):
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "0")  # don't fire the Planner
    _register(tmp_path)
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
    _register(tmp_path)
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
    _register(tmp_path)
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


NAMES_A_TEST = "## Acceptance Criteria\n\n- `pytest tests/test_x.py` passes.\n"
NAMES_NO_TEST = "## Acceptance Criteria\n\n- It returns `1st`.\n"


@pytest.mark.parametrize(
    ("criteria", "record", "refused"),
    [
        (NAMES_A_TEST, None, True),
        (NAMES_A_TEST, {}, True),
        (NAMES_A_TEST, {"source_sha": "a" * 40}, False),
        (NAMES_NO_TEST, None, False),
    ],
)
def test_rerun_without_a_source_revision_is_refused_before_the_planner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    criteria: str,
    record: dict[str, str] | None,
    refused: bool,
) -> None:
    # The planner found this out only after a paid model call (#1849).
    planned: list[object] = []
    monkeypatch.setattr(
        "agents.planner.schedule_planner", lambda **kw: planned.append(kw)
    )
    _register(tmp_path)
    sd = _seed(tmp_path)
    (sd / "context").mkdir()
    (sd / "context" / "aifactory_spec.md").write_text(criteria)
    if record is not None:
        source_identity.record(sd, record)
    before = (sd / "status.json").read_bytes()

    if refused:
        with pytest.raises(NoSourceRevisionError, match="create a new task"):
            rerun_pipeline("proj", "001-x", root=tmp_path)
        assert (sd / "status.json").read_bytes() == before
        assert planned == []
    else:
        assert rerun_pipeline("proj", "001-x", root=tmp_path)["rerun_count"] == 1
        assert len(planned) == 1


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
    source_identity.record(sd, json.loads((ctx_dir / "source.json").read_text()))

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


def test_advance_to_fix_without_a_record_changes_nothing(tmp_path: Path) -> None:
    sd, _, sha_a, sha_b = _seed_fix_repo(tmp_path)
    (sd / "context" / "aifactory_spec.md").write_text(NAMES_A_TEST)
    source_identity.record_path(sd).unlink()
    files = [sd / "status.json", sd / "context" / "source.json"]
    before = [f.read_bytes() for f in files]

    reason = advance_to_fix(sd, "proj", sha_b, "aifactory/1767", root=tmp_path)

    assert reason is not None
    assert "create a new task" in reason
    assert _git(sd / ".worktree", "rev-parse", "HEAD").stdout.strip() == sha_a
    assert [f.read_bytes() for f in files] == before


def test_unreadable_criteria_are_refused_before_anything_changes(
    tmp_path: Path,
) -> None:
    sd, _, sha_a, sha_b = _seed_fix_repo(tmp_path)
    (sd / "context" / "aifactory_spec.md").write_bytes(b"\xff\xfe")
    before = (sd / "status.json").read_bytes()

    reason = advance_to_fix(sd, "proj", sha_b, "aifactory/1767", root=tmp_path)
    with pytest.raises(NoSourceRevisionError, match="cannot be read"):
        rerun_pipeline("proj", "001-x", root=tmp_path)

    assert reason is not None
    assert "cannot be read" in reason
    assert _git(sd / ".worktree", "rev-parse", "HEAD").stdout.strip() == sha_a
    assert (sd / "status.json").read_bytes() == before


def test_advance_to_fix_supplies_a_missing_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "0")
    sd, _, _, sha_b = _seed_fix_repo(tmp_path)
    (sd / "context" / "aifactory_spec.md").write_text(NAMES_A_TEST)
    source_identity.record(sd, {})

    assert advance_to_fix(sd, "proj", sha_b, "aifactory/1767", root=tmp_path) is None
    assert rerun_pipeline("proj", "001-x", root=tmp_path)["rerun_count"] == 1


@pytest.mark.parametrize("content", ["{not json", "[]"])
def test_advance_to_fix_keeps_an_unreadable_source_file(
    tmp_path: Path, content: str
) -> None:
    """Refused before the checkout moves, so it still matches the record."""
    branch = "aifactory/1767"
    sd, _, sha_a, sha_b = _seed_fix_repo(tmp_path, branch=branch)
    source = sd / "context" / "source.json"
    source.write_text(content, encoding="utf-8")

    err = advance_to_fix(sd, "proj", sha_b, branch, root=tmp_path)

    assert err == "identity_mismatch: source.json"
    assert source.read_text(encoding="utf-8") == content
    assert _git(sd / ".worktree", "rev-parse", "HEAD").stdout.strip() == sha_a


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


# --- #1788: a failed replacement must not strand the spec -------------------

_BRANCH = "aifactory/1767"


def _inject_git_fault(
    monkeypatch: pytest.MonkeyPatch,
    match: Callable[[Sequence[str]], bool],
    *,
    run_first: bool = False,
) -> list[list[str]]:
    """Make the first ``subprocess.run`` call that ``match`` accepts report exit
    128; every other call is real git. ``run_first`` runs the real command before
    reporting the failure, so its side effects exist."""
    real_run = subprocess.run
    hits: list[list[str]] = []

    def fake_run(
        cmd: Sequence[str], *args: object, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        if not hits and match(cmd):
            hits.append(list(cmd))
            if run_first:
                real_run(cmd, *args, **kwargs)  # type: ignore[call-overload]
            return subprocess.CompletedProcess(
                list(cmd), 128, "", "fatal: unable to write new index file"
            )
        result: subprocess.CompletedProcess[str] = real_run(  # type: ignore[call-overload]
            cmd, *args, **kwargs
        )
        return result

    monkeypatch.setattr(task_control.subprocess, "run", fake_run)
    return hits


def _worktree_count(base_clone: Path) -> int:
    listing = _git(base_clone, "worktree", "list", "--porcelain").stdout
    return sum(line.startswith("worktree ") for line in listing.splitlines())


def _assert_no_side_paths(sd: Path) -> None:
    assert not (sd / ".worktree.next").exists()
    assert not (sd / ".worktree.stale").exists()


def _head(worktree: Path) -> str:
    return _git(worktree, "rev-parse", "HEAD").stdout.strip()


def test_advance_to_fix_failed_add_keeps_worktree_and_retry_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transient ``git worktree add`` failure leaves .worktree on A, usable by
    a rerun, and the retry lands on B (#1788)."""
    from agents.handback.rerun import _rerun_sut_dir

    sd, base_clone, sha_a, sha_b = _seed_fix_repo(tmp_path, branch=_BRANCH)
    source_before = (sd / "context" / "source.json").read_text(encoding="utf-8")
    status_before = (sd / "status.json").read_text(encoding="utf-8")
    hits = _inject_git_fault(
        monkeypatch, lambda cmd: "worktree" in cmd and "add" in cmd, run_first=True
    )

    first = advance_to_fix(sd, "proj", sha_b, _BRANCH, root=tmp_path)

    assert hits
    assert first is not None and "worktree add" in first
    assert (sd / ".worktree").is_dir()
    assert _head(sd / ".worktree") == sha_a
    assert (sd / ".worktree" / "app.txt").read_text(encoding="utf-8") == "build A\n"
    assert _rerun_sut_dir(sd, "proj", tmp_path) == sd / ".worktree"
    assert (sd / "context" / "source.json").read_text(encoding="utf-8") == source_before
    assert (sd / "status.json").read_text(encoding="utf-8") == status_before
    ref = _git(base_clone, "rev-parse", f"refs/tfactory/specs/{sd.name}")
    assert ref.stdout.strip() == sha_a
    _assert_no_side_paths(sd)
    assert _worktree_count(base_clone) == 2

    second = advance_to_fix(sd, "proj", sha_b, _BRANCH, root=tmp_path)

    assert second is None
    assert _head(sd / ".worktree") == sha_b
    assert (sd / ".worktree" / "app.txt").read_text(encoding="utf-8") == "fix B\n"
    _assert_no_side_paths(sd)
    assert _worktree_count(base_clone) == 2


def test_advance_to_fix_failed_move_leaves_no_staging_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed ``git worktree move`` names the move and leaves no staging tree
    or registry entry behind. The spec has no .worktree then: the accepted
    window of #1788."""
    sd, base_clone, _, sha_b = _seed_fix_repo(tmp_path, branch=_BRANCH)
    _inject_git_fault(monkeypatch, lambda cmd: "worktree" in cmd and "move" in cmd)

    err = advance_to_fix(sd, "proj", sha_b, _BRANCH, root=tmp_path)

    assert err is not None and "worktree move" in err
    _assert_no_side_paths(sd)
    assert _worktree_count(base_clone) == 1


def test_advance_to_fix_replaces_a_tree_git_cannot_remove(tmp_path: Path) -> None:
    """Git refuses to remove the old tree but its directory can be deleted: the
    entry git still lists must not block the move (#1802)."""
    sd, base_clone, _, sha_b = _seed_fix_repo(tmp_path, branch=_BRANCH)
    (sd / ".worktree" / ".git").write_text("gitdir: /nonexistent\n", encoding="utf-8")

    assert advance_to_fix(sd, "proj", sha_b, _BRANCH, root=tmp_path) is None

    assert _head(sd / ".worktree") == sha_b
    assert (sd / ".worktree" / "app.txt").read_text(encoding="utf-8") == "fix B\n"
    _assert_no_side_paths(sd)
    assert _worktree_count(base_clone) == 2


def test_advance_to_fix_partial_delete_parks_residue(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An old tree that cannot be deleted is parked at .worktree.stale, so
    .worktree is the new tree and never a gutted directory."""
    sd, base_clone, _, sha_b = _seed_fix_repo(tmp_path, branch=_BRANCH)
    _inject_git_fault(
        monkeypatch,
        lambda cmd: "remove" in cmd and Path(cmd[-1]).name == ".worktree",
    )
    real_rmtree = shutil.rmtree

    def keep_old_tree(path: Path, **kwargs: object) -> None:
        if Path(path).name != ".worktree":
            real_rmtree(path, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(task_control.shutil, "rmtree", keep_old_tree)

    assert advance_to_fix(sd, "proj", sha_b, _BRANCH, root=tmp_path) is None

    assert _head(sd / ".worktree") == sha_b
    stale = sd / ".worktree.stale"
    assert (stale / "app.txt").read_text(encoding="utf-8") == "build A\n"
    assert _worktree_count(base_clone) == 2

    monkeypatch.undo()
    assert advance_to_fix(sd, "proj", sha_b, _BRANCH, root=tmp_path) is None
    assert not stale.exists()
    assert _worktree_count(base_clone) == 2


def test_advance_to_fix_occupied_stale_parks_residue_inside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#1804: when .worktree.stale already holds residue that cannot be deleted,
    a partly deleted old tree is parked inside it and the swap still succeeds."""
    sd, base_clone, _, sha_b = _seed_fix_repo(tmp_path, branch=_BRANCH)
    stale = sd / ".worktree.stale"
    stale.mkdir()
    (stale / "old.txt").write_text("earlier residue\n", encoding="utf-8")
    _inject_git_fault(
        monkeypatch,
        lambda cmd: "remove" in cmd and Path(cmd[-1]).name == ".worktree",
    )
    real_rmtree = shutil.rmtree

    def keep_residue(path: Path, **kwargs: object) -> None:
        if Path(path).name not in (".worktree", ".worktree.stale"):
            real_rmtree(path, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(task_control.shutil, "rmtree", keep_residue)

    assert advance_to_fix(sd, "proj", sha_b, _BRANCH, root=tmp_path) is None

    assert _head(sd / ".worktree") == sha_b
    assert not (sd / ".worktree.next").exists()
    assert _worktree_count(base_clone) == 2
    assert (stale / "old.txt").is_file()
    parked = list(stale.glob("residue-*"))
    assert len(parked) == 1
    assert (parked[0] / "app.txt").read_text(encoding="utf-8") == "build A\n"

    monkeypatch.undo()
    assert advance_to_fix(sd, "proj", sha_b, _BRANCH, root=tmp_path) is None
    assert not stale.exists()
    assert _worktree_count(base_clone) == 2


def test_park_residue_does_not_follow_a_symlinked_stale(tmp_path: Path) -> None:
    """#1804: a .worktree.stale that is a symlink is never followed, so the
    residue cannot leave the spec dir."""
    worktree = tmp_path / "spec" / ".worktree"
    worktree.mkdir(parents=True)
    (worktree / "left.txt").write_text("residue\n", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "theirs.txt").write_text("x\n", encoding="utf-8")
    (tmp_path / "spec" / ".worktree.stale").symlink_to(outside)

    with pytest.raises(OSError):
        task_control._park_residue(worktree)

    assert (worktree / "left.txt").is_file()
    assert sorted(p.name for p in outside.iterdir()) == ["theirs.txt"]


def test_advance_to_fix_clears_locked_staging_and_stale_dirs(tmp_path: Path) -> None:
    """A staging entry left locked by a killed ``worktree add`` and a stale
    residue are cleared before the add."""
    sd, base_clone, sha_a, sha_b = _seed_fix_repo(tmp_path, branch=_BRANCH)
    staged = sd / ".worktree.next"
    added = _git(base_clone, "worktree", "add", "--detach", str(staged), sha_a)
    assert added.returncode == 0, added.stderr
    locked = _git(
        base_clone, "worktree", "lock", "--reason", "initializing", str(staged)
    )
    assert locked.returncode == 0, locked.stderr
    (sd / ".worktree.stale").mkdir()
    (sd / ".worktree.stale" / "pom.xml").write_text("<x/>", encoding="utf-8")

    assert advance_to_fix(sd, "proj", sha_b, _BRANCH, root=tmp_path) is None

    assert _head(sd / ".worktree") == sha_b
    _assert_no_side_paths(sd)
    assert _worktree_count(base_clone) == 2


@pytest.mark.parametrize(
    ("name", "link"),
    [(".worktree.next", False), (".worktree.stale", False), (".worktree.next", True)],
    ids=["file-at-next", "file-at-stale", "dangling-link-at-next"],
)
def test_advance_to_fix_clears_a_file_or_link_at_a_side_path(
    tmp_path: Path, name: str, link: bool
) -> None:
    """rmtree skips a file or a link, which then blocked every add (#1808)."""
    sd, base_clone, _, sha_b = _seed_fix_repo(tmp_path, branch=_BRANCH)
    if link:
        (sd / name).symlink_to(tmp_path / "nowhere")
    else:
        (sd / name).write_text("junk", encoding="utf-8")

    assert advance_to_fix(sd, "proj", sha_b, _BRANCH, root=tmp_path) is None

    assert _head(sd / ".worktree") == sha_b
    _assert_no_side_paths(sd)
    assert not (sd / name).is_symlink()
    assert _worktree_count(base_clone) == 2


@pytest.mark.parametrize("name", [".worktree.next", ".worktree.stale"])
def test_advance_to_fix_keeps_the_worktree_behind_a_link_at_a_side_path(
    tmp_path: Path, name: str
) -> None:
    """``git worktree remove`` follows a link, so the link goes first (#1808)."""
    sd, base_clone, sha_a, sha_b = _seed_fix_repo(tmp_path, branch=_BRANCH)
    other = tmp_path / "other"
    added = _git(base_clone, "worktree", "add", "--detach", str(other), sha_a)
    assert added.returncode == 0, added.stderr
    (other / "uncommitted.txt").write_text("theirs\n", encoding="utf-8")
    (sd / name).symlink_to(other)

    assert advance_to_fix(sd, "proj", sha_b, _BRANCH, root=tmp_path) is None

    assert (other / "uncommitted.txt").is_file()
    assert _head(other) == sha_a
    assert _head(sd / ".worktree") == sha_b
    _assert_no_side_paths(sd)
    assert not (sd / name).is_symlink()
    assert _worktree_count(base_clone) == 3


def test_advance_to_fix_waits_for_the_spec_lock(tmp_path: Path) -> None:
    """Replacing a spec's worktree waits for .worktree.lock."""
    sd, _, sha_a, sha_b = _seed_fix_repo(tmp_path, branch=_BRANCH)
    results: list[str | None] = []
    worker = threading.Thread(
        target=lambda: results.append(
            advance_to_fix(sd, "proj", sha_b, _BRANCH, root=tmp_path)
        )
    )
    with (sd / ".worktree.lock").open("w") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        worker.start()
        worker.join(timeout=1)
        assert worker.is_alive()
        assert _head(sd / ".worktree") == sha_a
    worker.join(timeout=30)

    assert results == [None]
    assert _head(sd / ".worktree") == sha_b


def test_advance_to_fix_two_concurrent_calls_leave_one_tree(tmp_path: Path) -> None:
    """Two moves of one spec at once both succeed and leave one tree on B."""
    sd, base_clone, _, sha_b = _seed_fix_repo(tmp_path, branch=_BRANCH)
    results: list[str | None] = []
    workers = [
        threading.Thread(
            target=lambda: results.append(
                advance_to_fix(sd, "proj", sha_b, _BRANCH, root=tmp_path)
            )
        )
        for _ in range(2)
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(timeout=60)

    assert results == [None, None]
    assert _head(sd / ".worktree") == sha_b
    _assert_no_side_paths(sd)
    assert _worktree_count(base_clone) == 2


def test_advance_to_fix_passes_git_env_to_the_fetch(tmp_path: Path) -> None:
    """The fix commit is only fetchable with the environment the caller passes
    (#1797): without it the move fails and .worktree stays on A."""
    sd, base_clone, sha_a, sha_b = _seed_fix_repo(tmp_path, branch=_BRANCH)
    private = "file:///nonexistent-1797/o/r.git"
    assert _git(base_clone, "remote", "set-url", "origin", private).returncode == 0
    git_env = {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"url.{tmp_path / 'origin'}.insteadOf",
        "GIT_CONFIG_VALUE_0": private,
    }

    without = advance_to_fix(sd, "proj", sha_b, _BRANCH, root=tmp_path)

    assert without is not None
    assert _head(sd / ".worktree") == sha_a

    with_env = advance_to_fix(
        sd, "proj", sha_b, _BRANCH, root=tmp_path, git_env=git_env
    )

    assert with_env is None
    assert _head(sd / ".worktree") == sha_b


def _set_status(sd: Path, **fields: object) -> None:
    path = sd / "status.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data.update(fields)
    path.write_text(json.dumps(data), encoding="utf-8")


def test_advance_to_fix_rebuilds_a_missing_worktree(tmp_path: Path) -> None:
    """#1795: without a per-spec .worktree (startup GC), advance_to_fix builds it
    on the fix commit; fix_shas.from falls back to tested_sha."""
    sd, base_clone, sha_a, sha_b = _seed_fix_repo(
        tmp_path, with_worktree=False, branch=_BRANCH
    )
    _set_status(sd, tested_sha=sha_a)
    clone_head_before = _git(base_clone, "rev-parse", "HEAD").stdout.strip()

    err = advance_to_fix(sd, "proj", sha_b, _BRANCH, root=tmp_path)

    assert err is None
    assert _head(sd / ".worktree") == sha_b
    source = json.loads((sd / "context" / "source.json").read_text(encoding="utf-8"))
    assert source["source_sha"] == sha_b
    status = json.loads((sd / "status.json").read_text(encoding="utf-8"))
    assert status["fix_shas"] == {"from": sha_a, "to": sha_b}
    assert _git(base_clone, "rev-parse", "HEAD").stdout.strip() == clone_head_before


def test_advance_to_fix_without_tested_sha_records_null(tmp_path: Path) -> None:
    """#1795: an unknown previous commit is null in fix_shas, never ""."""
    sd, _, _, sha_b = _seed_fix_repo(tmp_path, with_worktree=False, branch=_BRANCH)

    err = advance_to_fix(sd, "proj", sha_b, _BRANCH, root=tmp_path)

    assert err is None
    assert _head(sd / ".worktree") == sha_b
    status = json.loads((sd / "status.json").read_text(encoding="utf-8"))
    assert status["fix_shas"] == {"from": None, "to": sha_b}


def test_advance_to_fix_after_startup_gc(tmp_path: Path) -> None:
    """#1795: the startup GC removes a triaged spec's worktree and ref; the
    handback's advance rebuilds the tree on the fix commit."""
    from agents.liveness_sweep import gc_terminal_worktrees

    sd, base_clone, sha_a, sha_b = _seed_fix_repo(tmp_path, branch=_BRANCH)
    _set_status(sd, tested_sha=sha_a)

    assert gc_terminal_worktrees(tmp_path) == [sd]
    assert not (sd / ".worktree").exists()
    ref = _git(base_clone, "rev-parse", "--verify", f"refs/tfactory/specs/{sd.name}")
    assert ref.returncode != 0

    err = advance_to_fix(sd, "proj", sha_b, _BRANCH, root=tmp_path)

    assert err is None
    assert _head(sd / ".worktree") == sha_b
    assert (sd / ".worktree" / "app.txt").read_text(encoding="utf-8") == "fix B\n"
    status = json.loads((sd / "status.json").read_text(encoding="utf-8"))
    assert status["fix_shas"] == {"from": sha_a, "to": sha_b}
    _assert_no_side_paths(sd)
    assert _worktree_count(base_clone) == 2


def test_rerun_is_refused_while_the_task_is_locked(tmp_path, monkeypatch):
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "0")
    _register(tmp_path)
    sd = _seed(tmp_path)
    before = (sd / "status.json").read_bytes()
    with task_lock.task_lock(sd):
        with pytest.raises(task_lock.TaskBusyError, match="being created or changed"):
            rerun_pipeline("proj", "001-x", root=tmp_path)
    assert (sd / "status.json").read_bytes() == before


@pytest.mark.parametrize("first_status", ["triaged", "triager_failed"])
def test_earlier_verdict_survives_a_failed_rerun(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_status: str
) -> None:
    from agents import evaluator

    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "0")
    monkeypatch.setenv("TFACTORY_AUTO_TRIAGE", "0")
    _register(tmp_path)
    sd = _seed(tmp_path, status=first_status)
    findings = sd / "findings"
    findings.mkdir()
    first = {"verdicts": [{"test_id": "t1", "verdict": "accept"}]}
    (findings / "verdicts.json").write_text(json.dumps(first))
    (findings / "triage_report.md").write_text("first report")
    others = (
        "triage_report.json",
        "pr_comment_body.md",
        "ac_fidelity.json",
        "ac_fidelity.md",
    )
    for name in others:
        (findings / name).write_text(name)
    seeded = json.loads((sd / "status.json").read_text())
    seeded["updated_at"] = "2026-01-01T00:00:00Z"
    (sd / "status.json").write_text(json.dumps(seeded))

    rerun_pipeline("proj", "001-x", root=tmp_path)

    # The rerun's Evaluator finds nothing it can run: the real failure path.
    monkeypatch.setattr(
        evaluator,
        "_filter_completed_subtasks",
        lambda *a: [{"language": "x", "framework": "y", "lane": "z"}],
    )
    assert evaluator._finish_without_completed(sd, {}, "initial") is False

    kept = findings / "previous_run"
    assert not (findings / "verdicts.json").exists()
    assert not (findings / "triage_report.md").exists()
    assert json.loads((kept / "verdicts.json").read_text()) == first
    assert (kept / "triage_report.md").read_text() == "first report"
    status = json.loads((sd / "status.json").read_text())
    assert status["previous_run"]["status"] == first_status
    assert status["previous_run"]["rerun_count"] == 0
    assert status["previous_run"]["finished_at"] == "2026-01-01T00:00:00Z"
    for name in others:
        assert not (findings / name).exists()
        assert (kept / name).read_text() == name

    # A rerun of the failed run, with an empty result, keeps the older copy.
    (findings / "verdicts.json").write_text(json.dumps({"verdicts": []}))
    (findings / "triage_report.md").write_text("empty report")
    rerun_pipeline("proj", "001-x", root=tmp_path)

    assert json.loads((kept / "verdicts.json").read_text()) == first
    assert (kept / "triage_report.md").read_text() == "first report"
    assert not (findings / "triage_report.md").exists()
    assert (findings / "triage_report.md.superseded").read_text() == "empty report"
    status = json.loads((sd / "status.json").read_text())
    assert status["previous_run"]["rerun_count"] == 0


def test_rerun_after_an_early_failure_keeps_the_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "0")
    _register(tmp_path)
    sd = _seed(tmp_path, status="triaged")
    findings = sd / "findings"
    findings.mkdir()
    verdicts = findings / "verdicts.json"
    first = {"verdicts": [{"test_id": "t1", "verdict": "accept"}]}
    verdicts.write_text(json.dumps(first))
    (findings / "triage_report.md").write_text("first report")
    kept = findings / "previous_run"

    def fail_and_rerun() -> dict:
        status = json.loads((sd / "status.json").read_text())
        status["status"] = "planner_failed"
        (sd / "status.json").write_text(json.dumps(status))
        rerun_pipeline("proj", "001-x", root=tmp_path)
        return json.loads((sd / "status.json").read_text())

    rerun_pipeline("proj", "001-x", root=tmp_path)
    # The Planner fails: verdicts.json stays and no report is written.
    status = fail_and_rerun()
    assert (kept / "triage_report.md").read_text() == "first report"
    assert status["previous_run"]["status"] == "triaged"
    assert status["previous_run"]["rerun_count"] == 0

    # A later run with its own verdicts replaces the copy, but only once the
    # new copy is written.
    second = {"verdicts": [{"test_id": "t2", "verdict": "reject"}]}
    verdicts.write_text(json.dumps(second))
    (findings / "triage_report.md").write_text("second report")
    with monkeypatch.context() as m:

        def full_disk(*_args: object) -> None:
            raise OSError("disk full")

        m.setattr("shutil.copy2", full_disk)
        with pytest.raises(OSError, match="disk full"):
            fail_and_rerun()
    assert json.loads((kept / "verdicts.json").read_text()) == first
    assert (kept / "triage_report.md").read_text() == "first report"

    status = fail_and_rerun()
    assert json.loads((kept / "verdicts.json").read_text()) == second
    assert (kept / "triage_report.md").read_text() == "second report"
    assert status["previous_run"]["rerun_count"] == 2
