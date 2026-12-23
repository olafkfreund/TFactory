"""Tests for the liveness sweep driver (#95)."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from agents.liveness_sweep import (
    beat,
    default_workspace_root,
    drain_own_inline_stages,
    iter_spec_dirs,
    main,
    other_instance_alive,
    reconcile_inline_orphans,
    sweep,
)
from agents.workspace_status import INSTANCE_ID, write_status_patch

_NOW = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def _spec(root: Path, project: str, spec: str, **status: object) -> Path:
    d = root / "workspaces" / project / "specs" / spec
    d.mkdir(parents=True, exist_ok=True)
    if status:
        (d / "status.json").write_text(json.dumps(status))
    return d


# ── iter_spec_dirs ──────────────────────────────────────────────────────────


def test_iter_finds_only_dirs_with_status(tmp_path: Path) -> None:
    a = _spec(tmp_path, "p1", "specA", status="generating", updated_at=_iso(_NOW))
    b = _spec(tmp_path, "p1", "specB", status="triaging", updated_at=_iso(_NOW))
    _spec(tmp_path, "p1", "specC")  # no status.json → skipped
    found = set(iter_spec_dirs(tmp_path))
    assert found == {a, b}


def test_iter_missing_tree_is_empty(tmp_path: Path) -> None:
    assert list(iter_spec_dirs(tmp_path / "nope")) == []


# ── sweep ───────────────────────────────────────────────────────────────────


def test_sweep_flips_stalled_and_leaves_others(tmp_path: Path) -> None:
    stale = _spec(
        tmp_path,
        "p1",
        "stalledSpec",
        status="generating",
        updated_at=_iso(_NOW - timedelta(seconds=3600)),
    )
    fresh = _spec(
        tmp_path,
        "p1",
        "freshSpec",
        status="triaging",
        updated_at=_iso(_NOW - timedelta(seconds=10)),
    )
    settled = _spec(
        tmp_path,
        "p2",
        "doneSpec",
        status="triaged",
        updated_at=_iso(_NOW - timedelta(days=1)),
    )

    results = sweep(tmp_path, now=_NOW, deadline_seconds=900)
    by_dir = {d: v for d, v in results}

    assert by_dir[stale].stalled is True
    assert by_dir[fresh].stalled is False
    assert by_dir[settled].stalled is False  # terminal → never flipped

    # An inline `generating` stall is taken terminal `failed` (not `stalled`), so
    # it leaves the cockpit's LIVE AGENTS rather than lingering (#742/#774).
    assert json.loads((stale / "status.json").read_text())["status"] == "failed"
    assert json.loads((fresh / "status.json").read_text())["status"] == "triaging"
    assert json.loads((settled / "status.json").read_text())["status"] == "triaged"


def test_sweep_empty_workspace_returns_empty(tmp_path: Path) -> None:
    assert sweep(tmp_path, now=_NOW) == []


def test_sweep_uses_env_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _spec(
        tmp_path,
        "p1",
        "s",
        status="evaluating",
        updated_at=_iso(_NOW - timedelta(seconds=5000)),
    )
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))
    assert default_workspace_root() == tmp_path
    # No explicit root → resolves from env.
    results = sweep(now=_NOW, deadline_seconds=900)
    assert len(results) == 1 and results[0][1].stalled is True


# ── CLI ─────────────────────────────────────────────────────────────────────


def test_main_reports_and_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # main() uses real wall-clock (no now injection), so pin updated_at far in
    # the past — always older than any deadline regardless of when CI runs.
    _spec(
        tmp_path,
        "p1",
        "s",
        status="planning",
        updated_at="2020-01-01T00:00:00+00:00",
    )
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))
    rc = main(["--deadline", "900"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "STALLED" in out
    assert "flagged 1 stalled" in out


# ── reconcile_inline_orphans (#774) ─────────────────────────────────────────


def test_reconcile_fails_inline_stranded_specs(tmp_path: Path) -> None:
    gen = _spec(
        tmp_path,
        "p1",
        "s-gen",
        status="generating",
        updated_at=_iso(_NOW - timedelta(seconds=901)),
    )
    plan = _spec(
        tmp_path,
        "p1",
        "s-plan",
        status="planning",
        updated_at=_iso(_NOW - timedelta(seconds=901)),
    )

    failed = reconcile_inline_orphans(tmp_path, now=_NOW)

    assert {d for d, _ in failed} == {gen, plan}
    for d, prior in failed:
        st = json.loads((d / "status.json").read_text())
        assert st["status"] == "failed"
        assert st["orphaned_from"] == prior
        assert st["phase"] == "control_plane_restart"
        assert "#774" in st["failed_reason"]


def test_reconcile_leaves_job_backed_and_settled_untouched(tmp_path: Path) -> None:
    """The critical safety property: a control-plane roll does NOT kill a live
    verify Job. evaluating/triaging/reviewing run in (or are reaped as) Jobs and
    must survive; terminal + not-yet-started statuses are none of our business."""
    from agents.liveness_sweep import reconcile_inline_orphans

    untouched = {
        "evaluating": _spec(tmp_path, "p1", "s-eval", status="evaluating"),
        "triaging": _spec(tmp_path, "p1", "s-tri", status="triaging"),
        "reviewing": _spec(tmp_path, "p1", "s-rev", status="reviewing"),
        "generated": _spec(tmp_path, "p1", "s-done", status="generated"),
        "pending": _spec(tmp_path, "p1", "s-pend", status="pending"),
        "triaged": _spec(tmp_path, "p1", "s-fin", status="triaged"),
    }

    failed = reconcile_inline_orphans(tmp_path, now=_NOW)

    assert failed == []
    for status, d in untouched.items():
        assert json.loads((d / "status.json").read_text())["status"] == status


def test_reconcile_skips_missing_or_corrupt_status(tmp_path: Path) -> None:
    from agents.liveness_sweep import reconcile_inline_orphans

    _spec(tmp_path, "p1", "s-nostatus")  # dir, no status.json
    bad = _spec(tmp_path, "p1", "s-bad", status="generating", updated_at=_iso(_NOW))
    (bad / "status.json").write_text("{not json")  # corrupt → skipped, not raised

    assert reconcile_inline_orphans(tmp_path, now=_NOW) == []


@pytest.mark.parametrize("stage", ["planning", "generating"])
def test_reconcile_keeps_other_live_stage(tmp_path: Path, stage: str) -> None:
    spec = _spec(tmp_path, "p", "s", status=stage, owner_instance="A")
    beat(tmp_path, "A")
    os.utime(tmp_path / "instances" / "A", (_NOW.timestamp(), _NOW.timestamp()))
    assert reconcile_inline_orphans(tmp_path, now=_NOW, instance_id="B") == []
    assert json.loads((spec / "status.json").read_text())["status"] == stage


@pytest.mark.parametrize("heartbeat", ["stale", "missing"])
def test_reconcile_fails_dead_owner(tmp_path: Path, heartbeat: str) -> None:
    spec = _spec(tmp_path, "p", "s", status="planning", owner_instance="A")
    if heartbeat == "stale":
        beat(tmp_path, "A")
        old = (_NOW - timedelta(seconds=61)).timestamp()
        os.utime(tmp_path / "instances" / "A", (old, old))
    assert reconcile_inline_orphans(tmp_path, now=_NOW, instance_id="B") == [
        (spec, "planning")
    ]
    status = json.loads((spec / "status.json").read_text())
    assert status["phase"] == "control_plane_restart"


def test_reconcile_keeps_own_and_fresh_legacy_stages(tmp_path: Path) -> None:
    own = _spec(tmp_path, "p", "own", status="planning", owner_instance="A")
    legacy = _spec(tmp_path, "p", "legacy", status="generating", updated_at=_iso(_NOW))
    assert reconcile_inline_orphans(tmp_path, now=_NOW, instance_id="A") == []
    assert json.loads((own / "status.json").read_text())["status"] == "planning"
    assert json.loads((legacy / "status.json").read_text())["status"] == "generating"


def test_reconcile_aborts_when_owner_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agents.liveness_sweep as sweep_module

    spec = _spec(tmp_path, "p", "s", status="planning", owner_instance="A")
    original = sweep_module.instance_alive

    def owner_changed(*args: object, **kwargs: object) -> bool:
        (spec / "status.json").write_text(
            json.dumps({"status": "planning", "owner_instance": "C"})
        )
        return original(*args, **kwargs)

    monkeypatch.setattr(sweep_module, "instance_alive", owner_changed)
    assert reconcile_inline_orphans(tmp_path, now=_NOW, instance_id="B") == []
    assert json.loads((spec / "status.json").read_text())["owner_instance"] == "C"


def test_status_patch_stamps_inline_owner_only(tmp_path: Path) -> None:
    beat(tmp_path)  # only a process with a published heartbeat stamps ownership
    spec = _spec(tmp_path, "p", "s", status="pending")
    write_status_patch(spec, "planner", status="planning")
    assert (
        json.loads((spec / "status.json").read_text())["owner_instance"] == INSTANCE_ID
    )
    other = _spec(tmp_path, "p", "other", status="pending")
    write_status_patch(other, "planner", status="planned")
    assert "owner_instance" not in json.loads((other / "status.json").read_text())


def test_drain_returns_when_own_stage_finishes(tmp_path: Path) -> None:
    spec = _spec(tmp_path, "p", "s", status="planning", owner_instance="A")
    beat(tmp_path, "A")

    def finish(_seconds: float) -> None:
        (spec / "status.json").write_text(
            json.dumps({"status": "planned", "owner_instance": "A"})
        )

    assert (
        drain_own_inline_stages(tmp_path, timeout=10, instance_id="A", sleep=finish)
        == []
    )
    assert not (tmp_path / "instances" / "A").exists()


def test_drain_fails_leftover_after_timeout(tmp_path: Path) -> None:
    spec = _spec(tmp_path, "p", "s", status="generating", owner_instance="A")
    beat(tmp_path, "A")
    ticks = iter([0.0, 0.0, 3.0])
    assert drain_own_inline_stages(
        tmp_path,
        timeout=2,
        instance_id="A",
        sleep=lambda _: None,
        monotonic=lambda: next(ticks),
    ) == [spec]
    status = json.loads((spec / "status.json").read_text())
    assert status["status"] == "failed"
    assert status["phase"] == "control_plane_restart"
    assert "shut down mid-generating" in status["failed_reason"]
    assert not (tmp_path / "instances" / "A").exists()


def test_other_instance_alive(tmp_path: Path) -> None:
    beat(tmp_path, "A")
    os.utime(tmp_path / "instances" / "A", (_NOW.timestamp(), _NOW.timestamp()))
    assert other_instance_alive(tmp_path, now=_NOW, instance_id="B")
    assert not other_instance_alive(tmp_path, now=_NOW, instance_id="A")


def test_blocked_reconcile_does_not_block_beat(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agents.liveness_sweep as sweep_module

    _spec(tmp_path, "p", "s", status="planning", owner_instance="A")
    entered = threading.Event()
    release = threading.Event()

    def slow_alive(*_args: object, **_kwargs: object) -> bool:
        entered.set()
        assert release.wait(2)
        return True

    monkeypatch.setattr(sweep_module, "instance_alive", slow_alive)
    thread = threading.Thread(
        target=reconcile_inline_orphans,
        args=(tmp_path,),
        kwargs={"now": _NOW, "instance_id": "B"},
    )
    thread.start()
    try:
        assert entered.wait(2)
        beat(tmp_path, "B")
        assert (tmp_path / "instances" / "B").is_file()
    finally:
        release.set()
        thread.join(2)
    assert not thread.is_alive()


# ── gc_terminal_worktrees (#742) ────────────────────────────────────────────


def _spec_with_worktree(root, project, spec, status):
    d = _spec(root, project, spec, status=status, updated_at=_iso(_NOW))
    wt = d / ".worktree"
    wt.mkdir(parents=True)
    (wt / "built.py").write_text("x = 1")
    return d, wt


def test_gc_removes_terminal_worktrees(tmp_path: Path) -> None:
    from agents.liveness_sweep import gc_terminal_worktrees

    triaged, wt_t = _spec_with_worktree(tmp_path, "p1", "s-triaged", "triaged")
    failed, wt_f = _spec_with_worktree(tmp_path, "p1", "s-failed", "failed")

    reclaimed = gc_terminal_worktrees(tmp_path)

    assert set(reclaimed) == {triaged, failed}
    assert not wt_t.exists() and not wt_f.exists()
    # The spec dirs + status.json survive — only the worktree is reclaimed.
    assert (triaged / "status.json").exists()


def test_gc_keeps_active_and_worktreeless(tmp_path: Path) -> None:
    """A worktree of a still-active spec must NOT be GC'd (its verify may still
    run); a terminal spec with no worktree is a no-op."""
    from agents.liveness_sweep import gc_terminal_worktrees

    _, wt_gen = _spec_with_worktree(tmp_path, "p1", "s-gen", "generating")
    _, wt_eval = _spec_with_worktree(tmp_path, "p1", "s-eval", "evaluating")
    _spec(tmp_path, "p1", "s-done-nowt", status="triaged", updated_at=_iso(_NOW))

    reclaimed = gc_terminal_worktrees(tmp_path)

    assert reclaimed == []
    assert wt_gen.exists() and wt_eval.exists()


def _run_git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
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
    return subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
        env=env,
    )


def _handover_base_clone(tmp_path: Path) -> tuple[Path, str]:
    """A base clone with branch ``aifactory/1766``; returns it and that branch's sha."""
    base_clone = tmp_path / "base-clone"
    base_clone.mkdir()
    for args in (
        ("-c", "init.defaultBranch=main", "init", "-q"),
        ("config", "user.email", "t@t"),
        ("config", "user.name", "t"),
    ):
        assert _run_git(base_clone, *args).returncode == 0
    (base_clone / "README.md").write_text("base\n")
    assert _run_git(base_clone, "add", ".").returncode == 0
    assert _run_git(base_clone, "commit", "-qm", "base").returncode == 0
    assert _run_git(base_clone, "checkout", "-qb", "aifactory/1766").returncode == 0
    (base_clone / "feature.txt").write_text("handover\n")
    assert _run_git(base_clone, "add", ".").returncode == 0
    assert _run_git(base_clone, "commit", "-qm", "handover").returncode == 0
    handover_sha = _run_git(base_clone, "rev-parse", "HEAD").stdout.strip()
    assert _run_git(base_clone, "checkout", "-q", "main").returncode == 0
    return base_clone, handover_sha


# ── side paths and the per-spec lock (#1793) ────────────────────────────────

_SIDE_PATHS = (".worktree", ".worktree.next", ".worktree.stale")


def _spec_with_paths(root: Path, spec: str, status: str, *names: str) -> Path:
    d = _spec(root, "p1", spec, status=status, updated_at=_iso(_NOW))
    for name in names:
        (d / name).mkdir()
        (d / name / "built.py").write_text("x = 1")
    return d


def test_gc_removes_side_paths_of_a_terminal_spec(tmp_path: Path) -> None:
    from agents.liveness_sweep import gc_terminal_worktrees

    sd = _spec_with_paths(tmp_path, "s-triaged", "triaged", *_SIDE_PATHS)

    assert gc_terminal_worktrees(tmp_path) == [sd]
    assert not any((sd / name).exists() for name in _SIDE_PATHS)
    assert (sd / "status.json").exists()


def test_gc_removes_a_lone_stale_dir(tmp_path: Path) -> None:
    from agents.liveness_sweep import gc_terminal_worktrees

    sd = _spec_with_paths(tmp_path, "s-failed", "failed", ".worktree.stale")

    assert gc_terminal_worktrees(tmp_path) == [sd]
    assert not (sd / ".worktree.stale").exists()


def test_gc_skips_a_spec_whose_worktree_lock_is_held(tmp_path: Path) -> None:
    """A replacement in progress holds .worktree.lock: the sweep leaves the spec
    for a later run, and releases the lock it takes itself."""
    from agents.liveness_sweep import gc_terminal_worktrees

    names = (".worktree", ".worktree.stale")
    sd = _spec_with_paths(tmp_path, "s-busy", "triaged", *names)

    with (sd / ".worktree.lock").open("w") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        assert gc_terminal_worktrees(tmp_path) == []
        assert all((sd / name).is_dir() for name in names)

    assert gc_terminal_worktrees(tmp_path) == [sd]
    assert not any((sd / name).exists() for name in names)
    with (sd / ".worktree.lock").open("w") as again:
        fcntl.flock(again, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises if still held


def test_gc_keeps_side_paths_of_an_active_spec(tmp_path: Path) -> None:
    from agents.liveness_sweep import gc_terminal_worktrees

    sd = _spec_with_paths(tmp_path, "s-gen", "generating", *_SIDE_PATHS)

    assert gc_terminal_worktrees(tmp_path) == []
    assert all((sd / name).is_dir() for name in _SIDE_PATHS)


def test_gc_removes_registered_worktrees_and_their_registry_entries(
    tmp_path: Path,
) -> None:
    """Real git: .worktree and a staging tree left locked by a killed
    ``worktree add`` are removed together with their registry entries."""
    from agents.liveness_sweep import gc_terminal_worktrees
    from agents.tools_pkg.tools.task_control import _add_spec_worktree

    base_clone, sha = _handover_base_clone(tmp_path)
    ws_root = tmp_path / "tfactory"
    sd = _spec(ws_root, "p1", "side-1793", status="triaged", updated_at=_iso(_NOW))
    warning, _ = _add_spec_worktree(
        base_clone, sd / ".worktree", "aifactory/1766", "side-1793", sha=sha
    )
    assert warning is None
    staged = sd / ".worktree.next"
    added = _run_git(base_clone, "worktree", "add", "--detach", str(staged), sha)
    assert added.returncode == 0, added.stderr
    locked = _run_git(
        base_clone, "worktree", "lock", "--reason", "initializing", str(staged)
    )
    assert locked.returncode == 0, locked.stderr

    assert gc_terminal_worktrees(ws_root) == [sd]

    assert not (sd / ".worktree").exists()
    assert not staged.exists()
    ref = "refs/tfactory/specs/side-1793"
    assert _run_git(base_clone, "show-ref", "--verify", "--quiet", ref).returncode != 0
    listing = _run_git(base_clone, "worktree", "list", "--porcelain").stdout
    assert sum(line.startswith("worktree ") for line in listing.splitlines()) == 1


def test_gc_removes_handover_worktree_and_deletes_spec_ref(tmp_path: Path) -> None:
    """O5 (#1766): a terminal spec whose .worktree was created via
    _add_spec_worktree(..., sha=...) is reclaimed and its per-spec ref deleted."""
    from agents.liveness_sweep import gc_terminal_worktrees
    from agents.tools_pkg.tools.task_control import _add_spec_worktree

    base_clone, handover_sha = _handover_base_clone(tmp_path)

    def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return _run_git(cwd, *args)

    ws_root = tmp_path / "tfactory"
    spec_dir = _spec(
        ws_root, "p1", "handover-1766", status="triaged", updated_at=_iso(_NOW)
    )
    worktree = spec_dir / ".worktree"
    warning, returned_sha = _add_spec_worktree(
        base_clone, worktree, "aifactory/1766", "handover-1766", sha=handover_sha
    )
    assert warning is None
    assert returned_sha == handover_sha
    assert worktree.is_dir()
    spec_ref = "refs/tfactory/specs/handover-1766"
    assert _git(base_clone, "show-ref", "--verify", "--quiet", spec_ref).returncode == 0

    reclaimed = gc_terminal_worktrees(ws_root)

    assert reclaimed == [spec_dir]
    assert not worktree.exists()
    assert (spec_dir / "status.json").exists()
    assert _git(base_clone, "show-ref", "--verify", "--quiet", spec_ref).returncode != 0


def test_unregistered_process_stamps_no_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agents.workspace_status as ws

    monkeypatch.setattr(ws, "_registered", False)
    spec = _spec(tmp_path, "p", "s", status="pending", owner_instance="dead-pod-1")
    write_status_patch(spec, "planner", status="planning")
    assert json.loads((spec / "status.json").read_text())["owner_instance"] is None


def test_same_pod_predecessor_is_dead_despite_fresh_heartbeat(tmp_path: Path) -> None:
    from agents.liveness_sweep import other_instance_alive

    beat(tmp_path, "pod-x-aaaaaaaa")  # crashed container, heartbeat still fresh
    spec = _spec(tmp_path, "p", "s", status="planning", owner_instance="pod-x-aaaaaaaa")
    assert not other_instance_alive(tmp_path, instance_id="pod-x-bbbbbbbb")
    failed = reconcile_inline_orphans(tmp_path, instance_id="pod-x-bbbbbbbb")
    assert [d for d, _ in failed] == [spec]


def test_other_pod_heartbeat_counts_and_unreadable_reads_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agents import liveness_sweep as ls

    beat(tmp_path, "pod-y-aaaaaaaa")
    assert ls.other_instance_alive(tmp_path, instance_id="pod-x-bbbbbbbb")

    def boom(self: Path) -> None:
        raise PermissionError

    monkeypatch.setattr(Path, "stat", boom)
    assert ls.instance_alive(tmp_path, "pod-y-aaaaaaaa", now=_NOW)
