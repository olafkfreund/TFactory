#!/usr/bin/env python3
"""Tests for the WS2 generic-ingestion seam — create_spec_ingest_workspace.

Verifies the no-AIFactory front door: a raw markdown / Gherkin / EARS spec
becomes a TFactory workspace (context/aifactory_spec.md + target-mode
source.json + status.json), with parse-before-create failure semantics.
Planner scheduling is disabled (schedule=False) so no SDK is needed.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import pytest

_BACKEND = Path(__file__).parent.parent / "apps" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from agents import task_lock
from agents.tools_pkg.tools import task_control
from agents.tools_pkg.tools.task_control import (
    create_spec_ingest_workspace,  # noqa: E402
)

_TC = "agents.tools_pkg.tools.task_control"
_GHERKIN = """Feature: Login
  Scenario: Successful login
    Given a registered user
    When they submit valid credentials
    Then a session is created
  Scenario: Bad password
    When they submit a wrong password
    Then login is rejected
"""

_MARKDOWN = """# Checkout

Some context.

## Acceptance Criteria
- Cart totals include tax
- Empty cart cannot check out
"""

_EARS = """The system shall reject expired coupons.
When the cart is empty, the system shall disable checkout.
"""


@pytest.fixture(autouse=True)
def _plain_project(tmp_path, monkeypatch):
    """The default project_root is ".", here TFactory itself: it asked GitHub (#2062)."""
    project = tmp_path / "plain-project"
    project.mkdir()
    (project / "app.py").write_text("")
    monkeypatch.chdir(project)


def _ingest(tmp_path: Path, text: str, **kw):
    return create_spec_ingest_workspace(
        project_id="proj",
        spec_id=kw.pop("spec_id", "spec1"),
        spec_text=text,
        root=tmp_path,
        schedule=False,
        **kw,
    )


def _spec_dir(tmp_path: Path, spec_id="spec1") -> Path:
    return tmp_path / "workspaces" / "proj" / "specs" / spec_id


# ─── happy paths per format ───────────────────────────────────────────────


def _git(cwd, *args):
    import subprocess

    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True
    )


def test_unresolvable_source_branch_fails_spec_loudly(tmp_path):
    """A named build branch that can't be checked out fails the spec loudly rather
    than proceeding on whatever tree is checked out — silently verifying the wrong
    code is worse than not verifying (#742/#96). source_branch is still recorded
    for provenance, and the planner is not scheduled."""
    result = _ingest(
        tmp_path,
        _MARKDOWN,
        target_paths=["src/x.py"],
        project_root=str(tmp_path / "not-a-repo"),
        source_branch="aifactory/123",
    )
    assert result["source_format"] == "markdown"
    assert result["status"] == "failed"
    assert result["planner_scheduled"] is False
    assert result["planner_reason"] == "checkout_failed"
    assert any(
        "source_branch" in w or "not a git repo" in w for w in result["warnings"]
    )
    status = json.loads((_spec_dir(tmp_path) / "status.json").read_text())
    assert status["status"] == "failed"
    assert status["phase"] == "source_checkout_failed"
    assert status["source_checkout_error"]
    # source_branch is still recorded even on failure (provenance / re-drive).
    source = json.loads((_spec_dir(tmp_path) / "context" / "source.json").read_text())
    assert source["source_branch"] == "aifactory/123"


def _origin_with_build(tmp_path, *, name="origin"):
    """Build a bare-ish origin with a base branch plus a build branch that adds
    built.rs. Returns (origin_path, base_branch)."""
    origin = tmp_path / name
    origin.mkdir()
    _git(origin, "init", "-q")
    _git(origin, "config", "user.email", "t@t")
    _git(origin, "config", "user.name", "t")
    (origin / "README.md").write_text("base")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "base")
    base_branch = (
        _git(origin, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() or "main"
    )
    _git(origin, "checkout", "-qb", "aifactory/999")
    (origin / "built.rs").write_text('fn greet() -> &str { "Hello" }')
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "build")
    _git(origin, "checkout", "-q", base_branch)
    return origin, base_branch


def test_source_branch_materializes_worktree_not_shared_clone(tmp_path):
    """The build branch is materialized as the spec's OWN git worktree (#742), so
    the SUT is the actual built code (#96) WITHOUT touching the shared clone —
    concurrent specs can't clobber each other's HEAD."""
    import json as _json
    import subprocess

    origin, _ = _origin_with_build(tmp_path)
    # project_root = a shared clone of origin, on the base branch (NO built.rs).
    proj = tmp_path / "proj-clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(proj)], capture_output=True)
    assert not (proj / "built.rs").exists()

    _ingest(
        tmp_path,
        _MARKDOWN,
        target_paths=["built.rs"],
        project_root=str(proj),
        source_branch="aifactory/999",
    )

    sd = _spec_dir(tmp_path)
    source = _json.loads((sd / "context" / "source.json").read_text())
    status = _json.loads((sd / "status.json").read_text())
    assert source["worktree"] is not None, (
        f"worktree not created: {status.get('source_checkout_error')}"
    )
    worktree = Path(source["worktree"])
    # The spec's worktree holds the build...
    assert worktree == sd / ".worktree"
    assert (worktree / "built.rs").exists()
    assert "Hello" in (worktree / "built.rs").read_text()
    assert source["source_sha"]
    # ...and the shared clone's working tree is UNTOUCHED (still on base branch).
    assert not (proj / "built.rs").exists()


def test_concurrent_specs_get_independent_worktrees(tmp_path):
    """Two specs off the SAME shared clone get independent worktrees — the core
    #742 property. Under the old in-place checkout, the second ingest moved the
    shared HEAD and the first spec's tree changed under it."""
    import subprocess

    origin, base_branch = _origin_with_build(tmp_path)
    # A second build branch with different content.
    _git(origin, "checkout", "-q", "aifactory/999")
    _git(origin, "checkout", "-qb", "aifactory/998")
    (origin / "built.rs").write_text('fn greet() -> &str { "Goodbye" }')
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "build2")
    _git(origin, "checkout", "-q", base_branch)

    proj = tmp_path / "proj-clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(proj)], capture_output=True)

    _ingest(
        tmp_path,
        _MARKDOWN,
        spec_id="spec-a",
        target_paths=["built.rs"],
        project_root=str(proj),
        source_branch="aifactory/999",
    )
    _ingest(
        tmp_path,
        _MARKDOWN,
        spec_id="spec-b",
        target_paths=["built.rs"],
        project_root=str(proj),
        source_branch="aifactory/998",
    )

    wt_a = _spec_dir(tmp_path, "spec-a") / ".worktree" / "built.rs"
    wt_b = _spec_dir(tmp_path, "spec-b") / ".worktree" / "built.rs"
    # spec-a still sees its own build after spec-b was ingested — no clobber.
    assert "Hello" in wt_a.read_text()
    assert "Goodbye" in wt_b.read_text()


def test_scheduler_failure_has_reason(tmp_path, monkeypatch):
    def fail_schedule(**_kwargs):
        raise RuntimeError("scheduler unavailable")

    monkeypatch.setattr("agents.planner.schedule_planner", fail_schedule)
    result = create_spec_ingest_workspace(
        project_id="proj",
        spec_id="spec1",
        spec_text=_MARKDOWN,
        root=tmp_path,
        schedule=True,
    )
    assert result["planner_scheduled"] is False
    assert result["planner_reason"] == "scheduler_failed"


def test_gherkin_creates_workspace(tmp_path):
    result = _ingest(tmp_path, _GHERKIN, target_paths=["src/auth.py"])
    assert result["source_format"] == "gherkin"
    assert result["ac_count"] >= 1
    assert result["planner_scheduled"] is False
    assert result["planner_reason"] == "auto_plan_disabled"

    sd = _spec_dir(tmp_path)
    spec_md = (sd / "context" / "aifactory_spec.md").read_text()
    assert "## Acceptance Criteria" in spec_md
    assert "AC#1" in spec_md

    source = json.loads((sd / "context" / "source.json").read_text())
    assert source["mode"] == "spec_ingest"
    assert source["source_format"] == "gherkin"
    assert source["target_paths"] == ["src/auth.py"]

    status = json.loads((sd / "status.json").read_text())
    assert status["mode"] == "spec_ingest" and status["status"] == "pending"


def test_originator_and_agent_identity_land_in_source_json(tmp_path):
    """Factory#1960: handed on when sent, null otherwise."""
    _ingest(
        tmp_path,
        _MARKDOWN,
        originator="github:octocat",
        agent_identity="agent:aifactory/k1",
    )
    source = json.loads((_spec_dir(tmp_path) / "context" / "source.json").read_text())
    assert source["originator"] == "github:octocat"
    assert source["agent_identity"] == "agent:aifactory/k1"
    _ingest(tmp_path, _MARKDOWN, spec_id="spec2")
    source = json.loads(
        (_spec_dir(tmp_path, "spec2") / "context" / "source.json").read_text()
    )
    assert source["originator"] is None and source["agent_identity"] is None


def test_markdown_format(tmp_path):
    result = _ingest(tmp_path, _MARKDOWN)
    assert result["source_format"] == "markdown"
    assert result["ac_count"] == 2


def test_ingested_spec_body_is_on_disk_verbatim(tmp_path):
    """#855: the body was discarded at ingest and unrecoverable from the workspace."""
    text = (
        "## Slug rules\n\n"
        "- truncate to 200 characters BEFORE slugging, never after\n\n"
        "## Acceptance Criteria\n\n"
        "- AC#1: GET /healthz returns 200\n"
    )
    _ingest(tmp_path, text, spec_id="body-spec")
    ctx = _spec_dir(tmp_path, "body-spec") / "context"
    on_disk = (ctx / "aifactory_spec.md").read_text() + (
        ctx / "source.json"
    ).read_text()
    assert "BEFORE slugging" in on_disk


def test_ears_format(tmp_path):
    result = _ingest(tmp_path, _EARS)
    assert result["source_format"] == "ears"
    assert result["ac_count"] >= 1


def test_format_override_respected(tmp_path):
    # Force markdown parsing on Gherkin-looking text.
    result = _ingest(tmp_path, _MARKDOWN, fmt="markdown")
    assert result["source_format"] == "markdown"


# ─── failure semantics ────────────────────────────────────────────────────


def test_tenant_stamped_default(tmp_path):
    """No tenant supplied — 'default' is stamped into both stores (#683)."""
    _ingest(tmp_path, _MARKDOWN)
    sd = _spec_dir(tmp_path)
    source = json.loads((sd / "context" / "source.json").read_text())
    status = json.loads((sd / "status.json").read_text())
    assert source["tenant"] == "default"
    assert status["tenant"] == "default"


def test_tenant_stamped_explicit(tmp_path):
    """An explicit tenant rides into source.json + status.json (#683)."""
    _ingest(tmp_path, _MARKDOWN, tenant="acme")
    sd = _spec_dir(tmp_path)
    source = json.loads((sd / "context" / "source.json").read_text())
    status = json.loads((sd / "status.json").read_text())
    assert source["tenant"] == "acme"
    assert status["tenant"] == "acme"


def test_no_criteria_raises_and_leaves_no_dir(tmp_path):
    with pytest.raises(ValueError):
        _ingest(tmp_path, "# Title only\n\njust prose, no criteria\n")
    # parse-before-create: nothing was left behind
    assert not _spec_dir(tmp_path).exists()


def test_existing_spec_dir_raises(tmp_path):
    _ingest(tmp_path, _MARKDOWN)
    marker = _spec_dir(tmp_path) / "marker.txt"
    marker.write_text("first attempt")
    with pytest.raises(FileExistsError):
        _ingest(tmp_path, _MARKDOWN)  # same spec_id → collision
    assert marker.exists()


# ─── #1785: a stopped attempt can be ingested again ───────────────────────


def _mark(tmp_path: Path, **fields: object) -> Path:
    """Patch the workspace's status.json; returns a marker file dropped in it."""
    status_file = _spec_dir(tmp_path) / "status.json"
    status_file.write_text(
        json.dumps({**json.loads(status_file.read_text()), **fields})
    )
    marker = _spec_dir(tmp_path) / "marker.txt"
    marker.write_text("first attempt")
    return marker


_STOPPED = {
    "status": "planner_failed",
    "phase": "stopped",
    "stopped_at": "2026-12-12T10:00:00Z",
}


def test_reingest_replaces_a_stopped_spec(tmp_path: Path) -> None:
    _ingest(tmp_path, _MARKDOWN)
    marker = _mark(tmp_path, **_STOPPED)
    result = _ingest(tmp_path, _MARKDOWN)
    assert result["spec_dir"] == str(_spec_dir(tmp_path))
    assert not marker.exists()
    status = json.loads((_spec_dir(tmp_path) / "status.json").read_text())
    assert "stopped_at" not in status
    assert status["phase"] != "stopped"
    project = tmp_path / "workspaces" / "proj"
    assert [p.name for p in (project / "specs").iterdir()] == ["spec1"]
    assert list((project / ".replaced").iterdir()) == []


def test_reingest_refused_after_the_stopped_spec_moved_on(tmp_path: Path) -> None:
    # A rerun keeps stopped_at in status.json; the workspace is live again.
    _ingest(tmp_path, _MARKDOWN)
    marker = _mark(tmp_path, **{**_STOPPED, "status": "planning", "phase": "x"})
    with pytest.raises(FileExistsError):
        _ingest(tmp_path, _MARKDOWN)
    assert marker.exists()


def test_reingest_refused_while_the_cancelled_planner_still_runs(
    tmp_path: Path,
) -> None:
    import asyncio

    from agents import planner

    async def _run() -> None:
        _ingest(tmp_path, _MARKDOWN)
        marker = _mark(tmp_path, **_STOPPED, stop_state="cancel_pending")
        live = asyncio.create_task(
            asyncio.sleep(3600), name=f"planner:{_spec_dir(tmp_path)}"
        )
        planner._BG_PLANNER_TASKS.add(live)
        try:
            with pytest.raises(FileExistsError):
                _ingest(tmp_path, _MARKDOWN)
            assert marker.exists()
        finally:
            planner._BG_PLANNER_TASKS.discard(live)
            live.cancel()

    asyncio.run(_run())


def test_reingest_ignores_a_pending_mark_left_by_a_dead_process(
    tmp_path: Path,
) -> None:
    # After a restart no planner task exists; the mark must not block for good.
    _ingest(tmp_path, _MARKDOWN)
    marker = _mark(tmp_path, **_STOPPED, stop_state="cancel_pending")
    _ingest(tmp_path, _MARKDOWN)
    assert not marker.exists()


def test_reingest_puts_back_a_workspace_that_moved_on_during_the_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Another process restarted the attempt between the check and the rename.
    _ingest(tmp_path, _MARKDOWN)
    marker = _mark(tmp_path, **_STOPPED)
    real, calls = Path.rename, []

    def _rename(self: Path, target: Path) -> Path:
        moved = real(self, target)
        if not calls:
            status_file = Path(target) / "status.json"
            status = json.loads(status_file.read_text())
            status_file.write_text(json.dumps({**status, "status": "planning"}))
        calls.append(target)
        return moved

    monkeypatch.setattr(Path, "rename", _rename)
    with pytest.raises(FileExistsError):
        _ingest(tmp_path, _MARKDOWN)
    assert marker.exists()
    status = json.loads((_spec_dir(tmp_path) / "status.json").read_text())
    assert status["status"] == "planning"


def test_unusable_reingest_keeps_the_stopped_spec(tmp_path: Path) -> None:
    _ingest(tmp_path, _MARKDOWN)
    marker = _mark(tmp_path, **_STOPPED)
    with pytest.raises(ValueError):
        _ingest(tmp_path, "# Title only\n\njust prose, no criteria\n")
    assert marker.exists()
    status = json.loads((_spec_dir(tmp_path) / "status.json").read_text())
    assert status["stopped_at"]


def test_failed_write_gives_the_stopped_spec_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ingest(tmp_path, _MARKDOWN)
    marker = _mark(tmp_path, **_STOPPED)

    def _full(*_a: object, **_k: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(
        "agents.tools_pkg.tools.task_control.json.dumps", _full, raising=True
    )
    with pytest.raises(OSError, match="disk full"):
        _ingest(tmp_path, _MARKDOWN)
    monkeypatch.undo()
    assert marker.exists()
    assert _ingest(tmp_path, _MARKDOWN)  # still replaceable


def test_failed_write_gives_a_stopped_git_spec_back_on_its_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    origin, base = _origin_with_build(tmp_path)
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    kw = {"project_root": str(clone), "source_branch": "aifactory/999"}
    _ingest(tmp_path, _MARKDOWN, **kw)
    worktree = _spec_dir(tmp_path) / ".worktree"
    first_head = _git(worktree, "rev-parse", "HEAD").stdout
    _mark(tmp_path, **_STOPPED)
    _git(origin, "checkout", "-q", "aifactory/999")
    _git(origin, "commit", "-q", "--allow-empty", "-m", "moved")

    def _full(*_a: object, **_k: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(
        "agents.tools_pkg.tools.task_control.json.dumps", _full, raising=True
    )
    with pytest.raises(OSError, match="disk full"):
        _ingest(tmp_path, _MARKDOWN, **kw)
    monkeypatch.undo()
    assert first_head
    assert _git(worktree, "rev-parse", "HEAD").stdout == first_head


def _stopped_with_work(tmp_path):
    """A stopped attempt whose worktree holds work that git does not have."""
    origin, sha = _origin_with_build(tmp_path)
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    kw = {"project_root": str(clone), "source_branch": "aifactory/999"}
    _ingest(tmp_path, _MARKDOWN, **kw)
    _mark(tmp_path, **_STOPPED)
    tree = _spec_dir(tmp_path) / ".worktree"
    with (clone / ".git" / "info" / "exclude").open("a") as fh:
        fh.write("*.ignored\n")
    (tree / "built.rs").write_text("modified")
    (tree / "untracked.txt").write_text("untracked")
    (tree / "cache.ignored").write_text("ignored")
    (tree / "staged.txt").write_text("staged")
    _git(tree, "add", "staged.txt")
    return clone, tree, sha, kw


def _work(tree):
    names = ("built.rs", "untracked.txt", "cache.ignored", "staged.txt")
    return (
        {n: (tree / n).read_text() if (tree / n).exists() else None for n in names},
        _git(tree, "status", "--porcelain", "--ignored").stdout,
        _git(tree, "rev-parse", "HEAD").stdout,
    )


def _full_disk(*_a, **_k):
    raise OSError("disk full")


def _failed_reingest(tmp_path, monkeypatch, kw, failing=f"{_TC}._status_file"):
    with monkeypatch.context() as m:
        m.setattr(failing, _full_disk)
        with pytest.raises(OSError, match="disk full"):
            _ingest(tmp_path, _MARKDOWN, **kw)


@pytest.mark.parametrize(
    "failing",
    [
        "spec_sources.write_spec_markdown",
        f"{_TC}._status_file",
        f"{_TC}.source_identity.record",
    ],
)
def test_failed_reingest_keeps_the_work_in_the_old_worktree(
    tmp_path, monkeypatch, failing
):
    """The rollback replaced the tree with a fresh checkout (#1845)."""
    _, tree, _, kw = _stopped_with_work(tmp_path)
    before = _work(tree)

    _failed_reingest(tmp_path, monkeypatch, kw, failing)

    assert _work(tree) == before
    admin = Path((tree / ".git").read_text().split(":", 1)[1].strip())
    assert (admin / "gitdir").read_text().strip() == str(tree / ".git")
    assert not (admin / "locked").exists()
    assert task_lock.read_marker(_spec_dir(tmp_path)) is None


@pytest.mark.parametrize("empty", [False, True])
def test_failed_reingest_checks_out_a_missing_worktree_on_its_commit(
    tmp_path, monkeypatch, empty
):
    clone, tree, _, kw = _stopped_with_work(tmp_path)
    sha = _git(tree, "rev-parse", "HEAD").stdout
    shutil.rmtree(tree)
    if empty:
        tree.mkdir()
    origin = tmp_path / "origin"
    _git(origin, "checkout", "-q", "aifactory/999")
    _git(origin, "commit", "-q", "--allow-empty", "-m", "moved on")
    assert _git(origin, "rev-parse", "HEAD").stdout != sha

    _failed_reingest(tmp_path, monkeypatch, kw)

    assert _git(tree, "rev-parse", "HEAD").stdout == sha
    assert (tree / "built.rs").exists()


def test_unfinished_rollback_keeps_the_marker_and_is_repeated(tmp_path, monkeypatch):
    clone, tree, _, kw = _stopped_with_work(tmp_path)
    before, spec_dir = _work(tree), _spec_dir(tmp_path)
    keep = task_control._keep_registration
    with monkeypatch.context() as m:
        m.setattr(f"{_TC}._keep_registration", lambda d: d != spec_dir and keep(d))
        _failed_reingest(tmp_path, monkeypatch, kw)
    assert task_lock.read_marker(spec_dir)

    task_control._recover(spec_dir, str(clone))

    assert task_lock.read_marker(spec_dir) is None
    assert _work(tree) == before


def test_rollback_that_cannot_judge_the_tree_reports_the_first_error(
    tmp_path, monkeypatch
):
    """The staging path is a link: nothing behind it is touched, and the caller
    still learns why the ingest failed."""
    _, tree, _, kw = _stopped_with_work(tmp_path)
    shutil.rmtree(tree)
    other = tmp_path / "other"
    other.mkdir()
    (other / "keep.txt").write_text("mine")
    staged = _spec_dir(tmp_path) / ".worktree.next"
    staged.symlink_to(other)

    _failed_reingest(tmp_path, monkeypatch, kw)

    assert (other / "keep.txt").read_text() == "mine"
    assert task_lock.read_marker(_spec_dir(tmp_path))
    old = task_lock.old_attempt(_spec_dir(tmp_path))
    assert (old / ".worktree.next").is_symlink()


@pytest.mark.parametrize("failing", ["_status_file", "source_identity.record"])
def test_failed_reingest_keeps_the_stopped_spec_and_its_identity_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    # The record lives outside the workspace, so giving the old workspace back
    # must give its record back too (#1825, #1785).
    from agents import source_identity

    kw, record = _stopped_git_spec(tmp_path)
    marker = _spec_dir(tmp_path) / "marker.txt"
    before = record.read_bytes()

    def _full(*_a: object, **_k: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(f"agents.tools_pkg.tools.task_control.{failing}", _full)
    with pytest.raises(OSError, match="disk full"):
        _ingest(tmp_path, _MARKDOWN, **kw)
    monkeypatch.undo()
    assert marker.exists()
    assert record.read_bytes() == before
    source_identity.check(_spec_dir(tmp_path))
    _ingest(tmp_path, _MARKDOWN, **kw)  # still replaceable, with its own record
    assert record.read_bytes() != before
    source_identity.check(_spec_dir(tmp_path))


def _stopped_git_spec(tmp_path: Path) -> tuple[dict[str, str], Path]:
    """A stopped git-backed spec whose source branch has moved on since."""
    from agents import source_identity

    origin, _ = _origin_with_build(tmp_path)
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    kw = {"project_root": str(clone), "source_branch": "aifactory/999"}
    _ingest(tmp_path, _MARKDOWN, **kw)
    _mark(tmp_path, **_STOPPED)
    _git(origin, "checkout", "-q", "aifactory/999")
    _git(origin, "commit", "-q", "--allow-empty", "-m", "moved")
    return kw, source_identity.record_path(_spec_dir(tmp_path))


@pytest.mark.parametrize("dies_writing", ["source.json", "status.json"])
def test_killed_reingest_is_never_paired_with_the_old_record(
    tmp_path: Path, dies_writing: str
) -> None:
    import os

    kw, record = _stopped_git_spec(tmp_path)
    before = record.read_bytes()
    pid = os.fork()
    if pid == 0:  # no unwinding: the rollback never runs
        write = Path.write_text
        publish = os.replace

        def _die(self: Path, *a: object, **k: object) -> int:
            if self.name == dies_writing:
                os._exit(9)
            return write(self, *a, **k)

        def _die_publishing(src: str, dst: str) -> None:
            # status.json is published atomically, not through write_text.
            if Path(dst).name == dies_writing:
                os._exit(9)
            publish(src, dst)

        Path.write_text = _die
        os.replace = _die_publishing
        try:
            _ingest(tmp_path, _MARKDOWN, **kw)
        finally:
            os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 9
    assert record.read_bytes() != before


def test_stopped_spec_stays_aside_when_its_record_cannot_be_given_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kw, _ = _stopped_git_spec(tmp_path)

    def _fail(*_a: object, **_k: object) -> None:
        raise OSError("read-only")

    monkeypatch.setattr("agents.tools_pkg.tools.task_control._status_file", _fail)
    monkeypatch.setattr(Path, "replace", _fail)
    monkeypatch.setattr(Path, "unlink", _fail)
    with pytest.raises(OSError, match="read-only"):
        _ingest(tmp_path, _MARKDOWN, **kw)
    monkeypatch.undo()
    assert not _spec_dir(tmp_path).exists()
    parked = _spec_dir(tmp_path).parent.parent / ".replaced"
    assert len(list(parked.glob("*/marker.txt"))) == 1
    assert len(list(parked.glob("*.identity.json"))) == 1


@pytest.mark.parametrize("record_state", ["mismatch", "missing"])
def test_giving_back_does_not_check_out_an_unrecorded_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record_state: str
) -> None:
    from agents.tools_pkg.tools import task_control

    kw, record = _stopped_git_spec(tmp_path)
    if record_state == "missing":
        record.unlink()
    else:
        source_file = _spec_dir(tmp_path) / "context" / "source.json"
        source = json.loads(source_file.read_text())
        source_file.write_text(json.dumps({**source, "source_sha": "f" * 40}))
    calls = []
    add = task_control._add_spec_worktree

    def _spy(*a: object, **k: object) -> object:
        calls.append(k.get("sha"))
        return add(*a, **k)

    monkeypatch.setattr(task_control, "_add_spec_worktree", _spy)

    def _full(*_a: object, **_k: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(task_control, "_status_file", _full)
    with pytest.raises(OSError, match="disk full"):
        _ingest(tmp_path, _MARKDOWN, **kw)
    assert len(calls) == 1  # the new attempt's own checkout only
    assert record.exists() is (record_state == "mismatch")


def test_reingest_lost_race_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ingest(tmp_path, _MARKDOWN)
    _mark(tmp_path, **_STOPPED)

    def _gone(*_a: object, **_k: object) -> None:
        raise FileNotFoundError("another ingest moved it first")

    monkeypatch.setattr(Path, "rename", _gone)
    with pytest.raises(FileExistsError):
        _ingest(tmp_path, _MARKDOWN)


def test_reingest_of_a_stopped_git_spec_keeps_one_worktree(tmp_path: Path) -> None:
    origin, base = _origin_with_build(tmp_path)
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(origin), str(clone))
    kw = {"project_root": str(clone), "source_branch": "aifactory/999"}
    first = _ingest(tmp_path, _MARKDOWN, **kw)
    assert first["status"] != "failed", first["warnings"]
    _mark(tmp_path, **_STOPPED)
    second = _ingest(tmp_path, _MARKDOWN, **kw)
    assert second["status"] != "failed", second["warnings"]
    worktree = _spec_dir(tmp_path) / ".worktree"
    assert (worktree / "built.rs").exists()
    listed = _git(clone, "worktree", "list", "--porcelain").stdout.splitlines()
    assert listed.count(f"worktree {worktree}") == 1
    assert sum(line.startswith("worktree ") for line in listed) == 2  # clone + spec


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))


# ─── #71 Phase 3: contract-carrying handoff ────────────────────────────────


def test_contract_persisted_for_authoritative_profile(tmp_path):
    # A signed Task Contract on the handoff is written to
    # context/task_contract.json — exactly where read_task_contract() looks
    # first — so the Planner uses the DECLARED tfactory profile, not inference.
    from agents.task_contract import parse_tfactory_profile, read_task_contract

    contract = {
        **_VALID_CONTRACT,
        "feature": "GET /api/health",
        "tfactory": {
            "lanes": ["unit", "api"],
            "frameworks": {"unit": "pytest", "api": "pytest"},
            "ac_to_code_map": {"AC1": ["app/main.py"]},
        },
    }
    _ingest(tmp_path, _MARKDOWN, target_paths=["app/main.py"], contract=contract)
    sd = _spec_dir(tmp_path)

    assert (sd / "context" / "task_contract.json").exists()
    got = read_task_contract(sd)
    assert got is not None and "tfactory" in got
    prof = parse_tfactory_profile(got)
    assert prof is not None
    assert prof.lanes == ("unit", "api")


def test_contract_phase_models_written_to_task_metadata(tmp_path):
    # The handoff contract's execution.phase_models (the build's model choice,
    # e.g. Ollama) is translated into spec_dir/task_metadata.json so the verify
    # lanes (evaluator/planner/qa via get_phase_model) run on the same provider
    # instead of TFactory's default. Only the get_phase_model keys are kept.
    import json as _json

    contract = {
        **_VALID_CONTRACT,
        "execution": {
            "phase_models": {
                "spec": "openai-compatible:gpt-oss:120b",
                "planning": "openai-compatible:gpt-oss:120b",
                "coding": "openai-compatible:gpt-oss:120b",
                "qa": "openai-compatible:gpt-oss:120b",
                "qa_fixer": "openai-compatible:gpt-oss:120b",
                "test_gen": "openai-compatible:gpt-oss:120b",
            }
        },
    }
    _ingest(tmp_path, _MARKDOWN, target_paths=["app/main.py"], contract=contract)
    meta_path = _spec_dir(tmp_path) / "task_metadata.json"
    assert meta_path.exists()
    meta = _json.loads(meta_path.read_text())
    assert meta["isAutoProfile"] is True
    assert set(meta["phaseModels"]) == {"spec", "planning", "coding", "qa", "qa_fixer"}
    assert meta["phaseModels"]["coding"] == "openai-compatible:gpt-oss:120b"


def test_no_phase_models_no_task_metadata(tmp_path):
    # A contract without execution.phase_models writes no task_metadata.json
    # (verify keeps its default model resolution).
    _ingest(
        tmp_path,
        _MARKDOWN,
        target_paths=["app/main.py"],
        contract=_VALID_CONTRACT,
    )
    assert not (_spec_dir(tmp_path) / "task_metadata.json").exists()


def test_no_contract_means_inference(tmp_path):
    # No contract (or one without RFC-0002 markers) → no task_contract.json,
    # so TFactory falls back to inferring tests from the spec. Backward compatible.
    from agents.task_contract import read_task_contract

    _ingest(tmp_path, _MARKDOWN, target_paths=["app/main.py"])
    sd = _spec_dir(tmp_path)
    assert not (sd / "context" / "task_contract.json").exists()
    assert read_task_contract(sd) is None


# ─── #1404: target-mode verifies a fetched, recorded ref ──────────────────


def _stale_shared_clone(tmp_path):
    """origin on its default branch (with fresh.txt) and a shared clone left on a
    leftover task branch that predates it — the #1404 live shape."""
    import subprocess

    origin, base = _origin_with_build(tmp_path)
    (origin / "fresh.txt").write_text("default head")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "fresh")
    proj = tmp_path / "proj-clone"
    subprocess.run(["git", "clone", "-q", str(origin), str(proj)], capture_output=True)
    _git(proj, "checkout", "-q", "aifactory/999")
    head = _git(origin, "rev-parse", base).stdout.strip()
    return origin, proj, base, head


def _shared_state(proj):
    return (
        _git(proj, "rev-parse", "HEAD").stdout,
        _git(proj, "rev-parse", "--abbrev-ref", "HEAD").stdout,
        _git(proj, "status", "--porcelain").stdout,
    )


def test_stale_checkout_verifies_default_branch_head(tmp_path):
    _, proj, base, head = _stale_shared_clone(tmp_path)
    before = _shared_state(proj)

    result = _ingest(tmp_path, _MARKDOWN, project_root=str(proj))

    sd = _spec_dir(tmp_path)
    source = json.loads((sd / "context" / "source.json").read_text())
    status = json.loads((sd / "status.json").read_text())
    assert result["status"] == "pending", result["warnings"]
    assert source["worktree"] == str(sd / ".worktree")
    assert (sd / ".worktree" / "fresh.txt").exists()
    assert source["source_ref"] == status["source_ref"] == base
    assert source["source_sha"] == status["source_sha"] == head
    # The shared checkout is untouched: same HEAD, same branch, clean.
    assert _shared_state(proj) == before


def test_explicit_ref_branch_and_commit_honoured(tmp_path):
    origin, proj, _, _ = _stale_shared_clone(tmp_path)
    build = _git(origin, "rev-parse", "aifactory/999").stdout.strip()
    # Annotated tag: its object sha differs from the commit; must peel (#1414).
    _git(origin, "tag", "-a", "v1.2.0", "-m", "rel", build)
    before = _shared_state(proj)

    for spec_id, ref in (
        ("by-branch", "aifactory/999"),
        ("by-sha", build),
        ("by-annotated-tag", "v1.2.0"),
    ):
        _ingest(tmp_path, _MARKDOWN, spec_id=spec_id, project_root=str(proj), ref=ref)
        sd = _spec_dir(tmp_path, spec_id)
        status = json.loads((sd / "status.json").read_text())
        assert status["source_ref"] == ref
        assert status["source_sha"] == build, status.get("source_checkout_error")
        assert not (sd / ".worktree" / "fresh.txt").exists()
    assert _shared_state(proj) == before


def test_bad_ref_fails_not_run_environment(tmp_path):
    _, proj, _, _ = _stale_shared_clone(tmp_path)
    before = _shared_state(proj)

    result = _ingest(tmp_path, _MARKDOWN, project_root=str(proj), ref="no/such-ref")

    status = json.loads((_spec_dir(tmp_path) / "status.json").read_text())
    assert result["status"] == "failed"
    assert result["planner_scheduled"] is False
    assert status["verify"] == "not_run"
    assert status["failure_kind"] == "environment"
    assert "no/such-ref" in status["source_checkout_error"]
    assert _shared_state(proj) == before


def test_no_origin_fails_rather_than_verifying_on_disk(tmp_path):
    proj = tmp_path / "local"
    proj.mkdir()
    _git(proj, "init", "-q")
    result = _ingest(tmp_path, _MARKDOWN, project_root=str(proj))
    status = json.loads((_spec_dir(tmp_path) / "status.json").read_text())
    assert result["status"] == "failed"
    assert status["failure_kind"] == "environment"
    assert "default branch" in status["source_checkout_error"]


def test_option_shaped_ref_rejected_before_workspace(tmp_path):
    with pytest.raises(ValueError, match="invalid ref"):
        _ingest(tmp_path, _MARKDOWN, ref="--upload-pack=touch /tmp/x")
    assert not _spec_dir(tmp_path).exists()


def test_target_mode_worktree_reclaimed_when_terminal(tmp_path):
    from agents.liveness_sweep import gc_terminal_worktrees

    _, proj, _, _ = _stale_shared_clone(tmp_path)
    _ingest(tmp_path, _MARKDOWN, project_root=str(proj))
    sd = _spec_dir(tmp_path)
    status = json.loads((sd / "status.json").read_text())
    status["status"] = "triaged"
    (sd / "status.json").write_text(json.dumps(status))

    assert gc_terminal_worktrees(tmp_path) == [sd]
    assert not (sd / ".worktree").exists()


def test_gc_deletes_own_spec_ref_keeps_others(tmp_path):
    """#1416: reclaiming a terminal spec's worktree also deletes its fetch ref
    (so its objects can be collected), and never another spec's ref."""
    from agents.liveness_sweep import gc_terminal_worktrees

    _, proj, _, _ = _stale_shared_clone(tmp_path)
    _ingest(tmp_path, _MARKDOWN, project_root=str(proj), spec_id="done")
    _ingest(tmp_path, _MARKDOWN, project_root=str(proj), spec_id="live")
    sd = _spec_dir(tmp_path, "done")
    status = json.loads((sd / "status.json").read_text())
    status["status"] = "triaged"
    (sd / "status.json").write_text(json.dumps(status))

    def has_ref(spec_id):
        ref = f"refs/tfactory/specs/{spec_id}"
        return _git(proj, "rev-parse", "--verify", "-q", ref).returncode == 0

    assert has_ref("done") and has_ref("live")
    assert gc_terminal_worktrees(tmp_path) == [sd]
    assert not has_ref("done")
    assert has_ref("live")


def test_ref_with_source_branch_rejected_before_workspace(tmp_path):
    with pytest.raises(ValueError, match="either ref or source_branch"):
        _ingest(tmp_path, _MARKDOWN, ref="main", source_branch="aifactory/1")
    assert not _spec_dir(tmp_path).exists()


# --- #1427: contract schema gate at ingest ---------------------------------

_VALID_CONTRACT = {
    "contract_version": "2",
    "feature": "f",
    "workflow_type": "feature",
    "phases": [
        {
            "phase": 1,
            "name": "p",
            "subtasks": [{"id": "1.1", "description": "d", "status": "pending"}],
        }
    ],
    "tfactory": {"lanes": ["unit"]},
}
_MODE = "TFACTORY_CONTRACT_SCHEMA_MODE"


def _invalid_contract():
    # wrong type, so the error path names the field ("<root>: required" would not)
    return {**_VALID_CONTRACT, "phases": "x"}


def test_valid_contract_passes_in_enforce_mode(tmp_path, monkeypatch):
    monkeypatch.setenv(_MODE, "enforce")
    result = _ingest(tmp_path, _MARKDOWN, contract=_VALID_CONTRACT)
    assert (_spec_dir(tmp_path) / "context" / "task_contract.json").exists()
    assert not any(
        w.startswith("task contract fails schema") for w in result["warnings"]
    )


def test_invalid_contract_rejected_in_enforce_mode(tmp_path, monkeypatch):
    monkeypatch.setenv(_MODE, "enforce")
    with pytest.raises(ValueError, match="phases"):
        _ingest(tmp_path, _MARKDOWN, contract=_invalid_contract())
    assert not _spec_dir(tmp_path).exists()


def test_invalid_contract_rejected_by_default(tmp_path, monkeypatch):
    monkeypatch.delenv(_MODE, raising=False)
    with pytest.raises(ValueError, match="phases"):
        _ingest(tmp_path, _MARKDOWN, contract=_invalid_contract())
    assert not _spec_dir(tmp_path).exists()


def test_invalid_contract_warned_in_warn_mode(tmp_path, monkeypatch):
    monkeypatch.setenv(_MODE, "warn")
    result = _ingest(tmp_path, _MARKDOWN, contract=_invalid_contract())
    assert (_spec_dir(tmp_path) / "context" / "task_contract.json").exists()
    assert any("phases" in w for w in result["warnings"])


def test_unknown_mode_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setenv(_MODE, "enforced")
    with pytest.raises(ValueError, match="phases"):
        _ingest(tmp_path, _MARKDOWN, contract=_invalid_contract())


def test_enforce_without_contract_unchanged(tmp_path, monkeypatch):
    monkeypatch.setenv(_MODE, "enforce")
    _ingest(tmp_path, _MARKDOWN)
    assert not (_spec_dir(tmp_path) / "context" / "task_contract.json").exists()


def test_validate_returns_paths_not_values():
    from agents.task_contract import validate_task_contract

    errors = validate_task_contract({"contract_version": "SECRET"})
    assert "contract_version: enum" in errors
    assert not any("SECRET" in e for e in errors)


# --- #1713: correlation_key on spec ingest ---------------------------------


def test_correlation_key_stored_and_read_by_triager(tmp_path):
    from agents.triager import _correlation_key

    _ingest(tmp_path, _MARKDOWN, correlation_key="o/r#42")
    sd = _spec_dir(tmp_path)
    source = json.loads((sd / "context" / "source.json").read_text())
    status = json.loads((sd / "status.json").read_text())
    assert source["correlation_key"] == "o/r#42"
    assert _correlation_key(sd, status, source) == "o/r#42"


def test_contract_correlation_key_wins_without_rfc0002_markers(tmp_path):
    from agents.triager import _correlation_key

    _ingest(
        tmp_path,
        _MARKDOWN,
        contract={"correlation_key": "o/r#99"},
        correlation_key="pf-337-x",
    )
    sd = _spec_dir(tmp_path)
    assert not (sd / "context" / "task_contract.json").exists()
    source = json.loads((sd / "context" / "source.json").read_text())
    status = json.loads((sd / "status.json").read_text())
    assert source["correlation_key"] == "o/r#99"
    assert _correlation_key(sd, status, source) == "o/r#99"


@pytest.mark.parametrize("raw_key", [None, "", "   "])
def test_blank_or_missing_correlation_key_stores_null(tmp_path, raw_key):
    _ingest(tmp_path, _MARKDOWN, correlation_key=raw_key)
    source = json.loads((_spec_dir(tmp_path) / "context" / "source.json").read_text())
    assert source["correlation_key"] is None
