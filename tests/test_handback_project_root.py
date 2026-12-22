"""A handback or rerun without a known base clone is refused (#1798).

``_project_root`` used to fall back to the server's current directory when
``projects.json`` was unreadable or did not list the project. Every test here
changes into ``tmp_path`` first, so a run against the old code cannot run git
in the real checkout.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from agents.handback.rerun import (
    NoBaseCloneError,
    _project_root,
    _rerun_sut_dir,
    advance_to_fix,
    rerun_pipeline,
    spec_dir_for,
)
from fastapi import HTTPException

from tests.test_handback_webhook import (
    _call,
    _env,  # noqa: F401 - autouse fixture: workspace root, AUTO_PLAN=0, route settings
)
from tests.test_handback_webhook import (
    _seed as _seed_route_task,
)

CASES = ("unreadable", "not-utf8", "unlisted", "no-path")
REASON = "no base clone for project"


def _write_registry(root: Path, case: str, project_id: str) -> None:
    if case in ("unreadable", "not-utf8"):
        text = "{not json"
    elif case == "unlisted":
        text = json.dumps({"other": {"name": "other", "path": str(root / "other")}})
    else:
        text = json.dumps({project_id: {"name": project_id}})
    (root / "projects.json").write_text(text, encoding="utf-8")
    if case == "not-utf8":
        (root / "projects.json").write_bytes(b"\xff\xfe")


def _seed(root: Path, *, worktree: bool) -> Path:
    sd = spec_dir_for("proj", "001-x", root)
    (sd / "context").mkdir(parents=True)
    (sd / "status.json").write_text(
        json.dumps({"status": "triaged", "lane_progress": {"unit": "complete"}}),
        encoding="utf-8",
    )
    (sd / "context" / "source.json").write_text(
        json.dumps({"source_sha": "0" * 40}), encoding="utf-8"
    )
    if worktree:
        (sd / ".worktree").mkdir()
    return sd


def _snapshot(sd: Path) -> tuple[bytes, bytes]:
    return (
        (sd / "status.json").read_bytes(),
        (sd / "context" / "source.json").read_bytes(),
    )


def _forbid(name: str) -> Any:
    def _fail(*_a: Any, **_k: Any) -> Any:
        pytest.fail(f"{name} must not be called")

    return _fail


@pytest.mark.parametrize("case", CASES)
def test_project_root_is_none_without_a_base_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_registry(tmp_path, case, "proj")

    assert _project_root("proj", tmp_path) is None


@pytest.mark.parametrize("case", CASES)
def test_advance_to_fix_refuses_without_a_base_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_registry(tmp_path, case, "proj")
    sd = _seed(tmp_path, worktree=True)
    before = _snapshot(sd)
    monkeypatch.setattr(
        "agents.tools_pkg.tools.task_control._add_spec_worktree",
        _forbid("_add_spec_worktree"),
    )

    reason = advance_to_fix(sd, "proj", "a" * 40, "feature/x", root=tmp_path)

    assert reason is not None and f"{REASON} 'proj'" in reason
    assert _snapshot(sd) == before


@pytest.mark.parametrize("case", CASES)
def test_rerun_refuses_before_writing_without_a_base_clone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    monkeypatch.chdir(tmp_path)
    _write_registry(tmp_path, case, "proj")
    sd = _seed(tmp_path, worktree=False)
    before = _snapshot(sd)
    monkeypatch.setattr("agents.planner.schedule_planner", _forbid("schedule_planner"))

    with pytest.raises(NoBaseCloneError, match=REASON):
        rerun_pipeline("proj", "001-x", root=tmp_path)

    assert _snapshot(sd) == before


def test_spec_with_its_own_worktree_reruns_without_the_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "agents.tools_pkg.tools.task_control._load_projects",
        _forbid("_load_projects"),
    )
    sd = _seed(tmp_path, worktree=True)

    assert _rerun_sut_dir(sd, "proj", tmp_path) == sd / ".worktree"
    assert rerun_pipeline("proj", "001-x", root=tmp_path)["status"] == "pending"


@pytest.mark.parametrize("case", CASES)
async def test_handback_with_a_fix_commit_is_refused_409(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    monkeypatch.chdir(tmp_path)
    sd = _seed_route_task(tmp_path)
    (sd / ".worktree").mkdir()
    _write_registry(tmp_path, case, "demo")
    before = _snapshot(sd)
    monkeypatch.setattr(
        "agents.tools_pkg.tools.task_control._add_spec_worktree",
        _forbid("_add_spec_worktree"),
    )

    with pytest.raises(HTTPException) as exc:
        await _call(head_sha="a" * 40, source_branch="feature/x")

    assert exc.value.status_code == 409
    assert exc.value.detail["action"] == "checkout_failed"
    assert f"{REASON} 'demo'" in exc.value.detail["reason"]
    assert _snapshot(sd) == before


@pytest.mark.parametrize("case", CASES)
async def test_handback_without_a_fix_commit_is_refused_409(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    monkeypatch.chdir(tmp_path)
    sd = _seed_route_task(tmp_path)  # no .worktree
    _write_registry(tmp_path, case, "demo")
    before = _snapshot(sd)

    with pytest.raises(HTTPException) as exc:
        await _call()

    assert exc.value.status_code == 409
    assert exc.value.detail["action"] == "checkout_failed"
    assert f"{REASON} 'demo'" in exc.value.detail["reason"]
    assert _snapshot(sd) == before
