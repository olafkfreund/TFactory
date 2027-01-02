"""One writer per task folder, and an interrupted ingest can be retried (#1843).

The races are between processes, so each test forks a child, stops it at a named
point with events (never sleeps) and drives the other side from the parent.
"""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

_BACKEND = Path(__file__).parent.parent / "apps" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from agents import source_identity, task_lock  # noqa: E402
from agents.handback.rerun import rerun_pipeline
from agents.tools_pkg.tools import task_control  # noqa: E402
from agents.tools_pkg.tools.task_control import (  # noqa: E402
    create_spec_ingest_workspace,
)

_CTX = multiprocessing.get_context("fork")
_WAIT = 60
_SPEC = "# S\n\n## Acceptance Criteria\n- it works\n"
_BUSY = "being created or changed by another request"


def _spec_dir(root: Path) -> Path:
    return root / "workspaces" / "proj" / "specs" / "spec1"


def _ingest(root: Path, text: str = _SPEC, **kw: Any) -> dict[str, Any]:
    kw.setdefault("project_root", str(_plain_project(root)))
    return create_spec_ingest_workspace(
        project_id="proj",
        spec_id="spec1",
        spec_text=text,
        root=root,
        schedule=False,
        **kw,
    )


def _plain_project(root: Path) -> Path:
    project = root / "plain"
    project.mkdir(parents=True, exist_ok=True)
    (project / "code.py").write_text("x = 1\n")
    return project


def _status(spec_dir: Path) -> dict[str, Any]:
    return json.loads((spec_dir / "status.json").read_text())


def _stop(spec_dir: Path) -> None:
    status = _status(spec_dir)
    status.update(status="planner_failed", phase="stopped")
    (spec_dir / "status.json").write_text(json.dumps(status))


def _stopped(root: Path) -> Path:
    _ingest(root, target_paths=["old"])
    _stop(_spec_dir(root))
    return _spec_dir(root)


def _tree(root: Path) -> dict[str, bytes]:
    base = root / "workspaces"
    return {
        str(p.relative_to(base)): p.read_bytes()
        for p in sorted(base.rglob("*"))
        if p.is_file() and ".locks" not in p.parts
    }


def _pause_after(
    patch: pytest.MonkeyPatch,
    obj: Any,
    name: str,
    when: Callable[..., bool],
    reached: Any,
    go: Any,
) -> None:
    real = getattr(obj, name)

    def paused(*args: Any, **kwargs: Any) -> Any:
        out = real(*args, **kwargs)
        if when(*args):
            reached.set()
            assert go.wait(_WAIT)
        return out

    patch.setattr(obj, name, paused)


@contextmanager
def _paused_child(run: Callable[[Any, Any], None]) -> Iterator[tuple[Any, Any]]:
    """Fork ``run(reached, go)``, yield once it reached its pause; always reap it.

    Yields ``(resume, child)``; ``resume()`` returns what the child ended with."""
    reached, go, results = _CTX.Event(), _CTX.Event(), _CTX.Queue()

    def child() -> None:
        try:
            run(reached, go)
            results.put("ok")
        except BaseException as exc:  # noqa: BLE001 - reported to the parent
            results.put(f"{type(exc).__name__}: {exc}")

    proc = _CTX.Process(target=child)
    proc.start()

    def resume() -> str:
        go.set()
        out = results.get(timeout=_WAIT)
        proc.join(_WAIT)
        return out

    try:
        assert reached.wait(_WAIT), "child never reached its pause"
        yield resume, proc
    finally:
        go.set()
        proc.join(5)
        if proc.is_alive():
            proc.kill()
            proc.join()


# --- step 1: one writer ------------------------------------------------------


def test_second_first_time_ingest_is_refused(tmp_path: Path) -> None:
    def first(reached: Any, go: Any) -> None:
        import spec_sources

        with pytest.MonkeyPatch.context() as patch:
            _pause_after(patch, spec_sources, "ingest", lambda *_: True, reached, go)
            _ingest(tmp_path, target_paths=["first"])

    _plain_project(tmp_path)
    with _paused_child(first) as (resume, _):
        with pytest.raises(FileExistsError, match=_BUSY):
            _ingest(tmp_path, target_paths=["second"])
        assert not _spec_dir(tmp_path).exists()
        assert resume() == "ok"
    source = _spec_dir(tmp_path) / "context" / "source.json"
    assert json.loads(source.read_text())["target_paths"] == ["first"]


def test_ingest_during_a_failing_replacement_is_refused(tmp_path: Path) -> None:
    spec_dir = _stopped(tmp_path)
    before = _tree(tmp_path)

    def first(reached: Any, go: Any) -> None:
        from agents.tools_pkg.tools import task_control

        def boom(_contract: object) -> None:
            raise OSError("disk full")

        with pytest.MonkeyPatch.context() as patch:
            _pause_after(
                patch, Path, "rename", lambda p, *_: p == spec_dir, reached, go
            )
            patch.setattr(task_control, "_correlation_from_contract", boom)
            _ingest(tmp_path, target_paths=["first"])

    with _paused_child(first) as (resume, _):
        during = _tree(tmp_path)
        with pytest.raises(FileExistsError, match=_BUSY):
            _ingest(tmp_path, target_paths=["second"])
        assert _tree(tmp_path) == during
        assert resume() == "OSError: disk full"
    assert _tree(tmp_path) == before


def test_a_killed_holder_leaves_the_task_free(tmp_path: Path) -> None:
    # Not _paused_child: killing a process that waits on an Event breaks the Event.
    reached = _CTX.Event()

    def holder() -> None:
        import spec_sources

        def hold(*_args: object, **_kwargs: object) -> None:
            reached.set()
            signal.pause()

        spec_sources.ingest = hold  # this process only
        _ingest(tmp_path)

    _plain_project(tmp_path)
    proc = _CTX.Process(target=holder)
    proc.start()
    try:
        assert reached.wait(_WAIT), "child never reached its pause"
        with pytest.raises(FileExistsError, match=_BUSY):
            _ingest(tmp_path)
    finally:
        proc.kill()
        proc.join(_WAIT)
    assert _ingest(tmp_path)["status"] == "pending"


# --- step 2: an interrupted ingest is recovered ------------------------------

Hook = Callable[[pytest.MonkeyPatch, Path], None]


def _marker(root: Path) -> Path:
    return root / "workspaces" / "proj" / ".locks" / "spec1.ingest.json"


def _aside(root: Path) -> list[Path]:
    return sorted((root / "workspaces" / "proj" / ".replaced").glob("*"))


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), *args],  # noqa: S607
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _git_project(root: Path) -> dict[str, str]:
    """A clone of an origin with a build branch: ingest kwargs."""
    origin, clone = root / "origin", root / "clone"
    origin.mkdir(parents=True)
    _git(origin, "init", "-q", "-b", "main")
    _git(origin, "config", "user.email", "t@t")
    _git(origin, "config", "user.name", "t")
    (origin / "built.py").write_text("x = 1\n")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "base")
    _git(origin, "branch", "build")
    _git(root, "clone", "-q", str(origin), str(clone))
    return {"project_root": str(clone), "source_branch": "build"}


def _move_build(root: Path) -> str:
    """Move the build branch on; return its new commit."""
    origin = root / "origin"
    _git(origin, "checkout", "-q", "build")
    _git(origin, "commit", "-q", "--allow-empty", "-m", "moved")
    head = _git(origin, "rev-parse", "HEAD")
    _git(origin, "checkout", "-q", "main")
    return head


def _stopped_git(root: Path) -> tuple[dict[str, str], str]:
    kw = _git_project(root)
    _ingest(root, **kw)
    _stop(_spec_dir(root))
    return kw, _move_build(root)


def _die_after(obj: Any, name: str, when: Callable[..., bool]) -> Hook:
    def hook(patch: pytest.MonkeyPatch, _root: Path) -> None:
        real = getattr(obj, name)

        def die(*args: Any, **kwargs: Any) -> Any:
            out = real(*args, **kwargs)
            if when(*args):
                os._exit(9)
            return out

        patch.setattr(obj, name, die)

    return hook


def _kill_at(root: Path, hook: Hook, run: Callable[[], object]) -> None:
    """Fork ``run`` with ``hook`` in place; it must die there (no unwinding)."""
    pid = os.fork()
    if pid == 0:
        try:
            with pytest.MonkeyPatch.context() as patch:
                hook(patch, root)
                run()
        finally:
            os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 9


def _named(name: str) -> Callable[..., bool]:
    return lambda *args: Path(args[-1]).name == name


def _at_marker(patch: pytest.MonkeyPatch, root: Path) -> None:
    _die_after(os, "replace", _named("spec1.ingest.json"))(patch, root)


def _at_moved(patch: pytest.MonkeyPatch, root: Path) -> None:
    _die_after(Path, "rename", lambda p, *_: p == _spec_dir(root))(patch, root)


def _at_mkdir(patch: pytest.MonkeyPatch, root: Path) -> None:
    _die_after(Path, "mkdir", lambda p, *_: p == _spec_dir(root))(patch, root)


def _at_record_moved(patch: pytest.MonkeyPatch, root: Path) -> None:
    record = source_identity.record_path(_spec_dir(root))
    _die_after(Path, "rename", lambda p, *_: p == record)(patch, root)


def _at_recorded(patch: pytest.MonkeyPatch, root: Path) -> None:
    _die_after(source_identity, "record", lambda *_: True)(patch, root)


def _at_source(patch: pytest.MonkeyPatch, root: Path) -> None:
    _die_after(Path, "write_text", lambda p, *_: p.name == "source.json")(patch, root)


def _at_status_unpublished(patch: pytest.MonkeyPatch, root: Path) -> None:
    real = os.replace

    def die(src: Any, dst: Any) -> None:
        if Path(dst).name == "status.json":
            os._exit(9)
        real(src, dst)

    patch.setattr(os, "replace", die)


def _at_status_published(patch: pytest.MonkeyPatch, root: Path) -> None:
    _die_after(os, "replace", _named("status.json"))(patch, root)


def _done(*args: Any) -> bool:
    path = Path(args[-1])
    return path.name == "spec1.ingest.json" and json.loads(path.read_text())["done"]


def _at_done(patch: pytest.MonkeyPatch, root: Path) -> None:
    _die_after(os, "replace", _done)(patch, root)


def _die_during_rmtree(patch: pytest.MonkeyPatch, inside: str) -> None:
    """Remove one file of the tree being removed under ``inside``, then die."""
    real = shutil.rmtree

    def die(path: Any, *args: Any, **kwargs: Any) -> None:
        if Path(path).parent.name == inside:
            next(p for p in sorted(Path(path).rglob("*")) if p.is_file()).unlink()
            os._exit(9)
        real(path, *args, **kwargs)

    patch.setattr(shutil, "rmtree", die)


def _during_aside_removal(patch: pytest.MonkeyPatch, _root: Path) -> None:
    _die_during_rmtree(patch, ".replaced")


def _assert_clean(root: Path, sha: str) -> None:
    assert not _marker(root).exists()
    assert _aside(root) == []
    record = source_identity.record_path(_spec_dir(root))
    values = json.loads(record.read_text())["values"]
    assert values["source_sha"] == sha
    assert values["origin"] == source_identity.normalize_remote(str(root / "origin"))


_BEFORE_COMMIT = [
    _at_marker,
    _at_mkdir,
    _at_recorded,
    _at_source,
    _at_status_unpublished,
    _at_status_published,
]


@pytest.mark.parametrize("hook", [*_BEFORE_COMMIT, _at_moved, _at_record_moved])
def test_replacement_killed_before_commit_is_repeated(
    tmp_path: Path, hook: Hook
) -> None:
    kw, sha = _stopped_git(tmp_path)
    _kill_at(tmp_path, hook, lambda: _ingest(tmp_path, **kw))
    assert _ingest(tmp_path, **kw)["status"] == "pending"
    assert _status(_spec_dir(tmp_path))["source_sha"] == sha
    _assert_clean(tmp_path, sha)


@pytest.mark.parametrize("hook", _BEFORE_COMMIT)
def test_first_ingest_killed_before_commit_is_repeated(
    tmp_path: Path, hook: Hook
) -> None:
    kw = _git_project(tmp_path)
    sha = _git(tmp_path / "origin", "rev-parse", "build")
    _kill_at(tmp_path, hook, lambda: _ingest(tmp_path, **kw))
    assert _ingest(tmp_path, **kw)["status"] == "pending"
    _assert_clean(tmp_path, sha)


@pytest.mark.parametrize(
    ("replacing", "hook"),
    [(False, _at_done), (True, _at_done), (True, _during_aside_removal)],
)
def test_ingest_killed_after_commit_only_cleans_up(
    tmp_path: Path, replacing: bool, hook: Hook
) -> None:
    if replacing:
        kw, sha = _stopped_git(tmp_path)
    else:
        kw = _git_project(tmp_path)
        sha = _git(tmp_path / "origin", "rev-parse", "build")
    _kill_at(tmp_path, hook, lambda: _ingest(tmp_path, **kw))
    with pytest.raises(FileExistsError, match="already exists"):
        _ingest(tmp_path, **kw)
    assert _status(_spec_dir(tmp_path))["status"] == "pending"
    _assert_clean(tmp_path, sha)


def _boom(*_args: object) -> None:
    raise OSError("disk full")


def test_first_ingest_that_failed_to_write_can_be_repeated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with monkeypatch.context() as patch:
        patch.setattr(task_control, "_correlation_from_contract", _boom)
        with pytest.raises(OSError, match="disk full"):
            _ingest(tmp_path)
    assert _ingest(tmp_path)["status"] == "pending"
    assert not _marker(tmp_path).exists()


@pytest.mark.parametrize("had_record", [True, False])
def test_failing_retry_gives_back_the_old_record_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, had_record: bool
) -> None:
    kw, _ = _stopped_git(tmp_path)
    record = source_identity.record_path(_spec_dir(tmp_path))
    if not had_record:
        record.unlink()
    before = record.read_bytes() if had_record else None
    _kill_at(tmp_path, _at_recorded, lambda: _ingest(tmp_path, **kw))
    monkeypatch.setattr(task_control, "_correlation_from_contract", _boom)
    with pytest.raises(OSError, match="disk full"):
        _ingest(tmp_path, **kw)
    assert (record.read_bytes() if record.exists() else None) == before
    assert _status(_spec_dir(tmp_path))["phase"] == "stopped"
    assert not _marker(tmp_path).exists()
    assert _aside(tmp_path) == []


def test_status_less_folder_of_older_code_is_left_alone(tmp_path: Path) -> None:
    (_spec_dir(tmp_path) / "context").mkdir(parents=True)
    (_spec_dir(tmp_path) / "context" / "half").write_text("x")
    before = _tree(tmp_path)
    with pytest.raises(FileExistsError, match="already exists"):
        _ingest(tmp_path)
    assert _tree(tmp_path) == before


def test_marker_stays_while_the_aside_cannot_be_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kw, sha = _stopped_git(tmp_path)
    real = shutil.rmtree

    def keep(path: Any, *args: Any, **kwargs: Any) -> None:
        if Path(path).parent.name != ".replaced":
            real(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(shutil, "rmtree", keep)
        _ingest(tmp_path, **kw)
    assert json.loads(_marker(tmp_path).read_text())["done"] is True
    with pytest.raises(FileExistsError, match="already exists"):
        _ingest(tmp_path, **kw)
    _assert_clean(tmp_path, sha)


# The old attempt's worktree: recovery never removes or replaces it.


def _dirty(spec_dir: Path) -> dict[str, str]:
    (spec_dir / ".worktree" / "built.py").write_text("uncommitted\n")
    (spec_dir / ".worktree" / "new.txt").write_text("untracked\n")
    return _work(spec_dir)


def _work(spec_dir: Path) -> dict[str, str]:
    tree = spec_dir / ".worktree"
    return {p.name: p.read_text() for p in tree.iterdir() if p.name != ".git"}


def _refused_retry(root: Path, kw: dict[str, str]) -> None:
    """A retry that recovers and then refuses: the old attempt stays."""
    with pytest.raises(ValueError, match="could not parse|no acceptance criteria"):
        _ingest(root, text="# nothing to check\n", **kw)


def _at_aside_back(patch: pytest.MonkeyPatch, root: Path) -> None:
    spec_dir = _spec_dir(root)
    _die_after(Path, "rename", lambda _p, to: to == spec_dir)(patch, root)


def _during_partial_removal(patch: pytest.MonkeyPatch, _root: Path) -> None:
    _die_during_rmtree(patch, "specs")


def _at_checked_out(patch: pytest.MonkeyPatch, root: Path) -> None:
    _die_after(task_control, "_add_spec_worktree", lambda *_: True)(patch, root)


def _at_moved_into_place(patch: pytest.MonkeyPatch, root: Path) -> None:
    _die_after(subprocess, "run", lambda args, *_: "move" in args)(patch, root)


def test_uncommitted_work_survives_a_kill_after_the_marker(tmp_path: Path) -> None:
    kw, _ = _stopped_git(tmp_path)
    before = _dirty(_spec_dir(tmp_path))
    _kill_at(tmp_path, _at_marker, lambda: _ingest(tmp_path, **kw))
    _refused_retry(tmp_path, kw)
    assert _work(_spec_dir(tmp_path)) == before
    assert not _marker(tmp_path).exists()


@pytest.mark.parametrize("second", [_during_partial_removal, _at_aside_back])
def test_uncommitted_work_survives_a_kill_during_recovery(
    tmp_path: Path, second: Hook
) -> None:
    kw, _ = _stopped_git(tmp_path)
    before = _dirty(_spec_dir(tmp_path))
    _kill_at(tmp_path, _at_recorded, lambda: _ingest(tmp_path, **kw))
    _kill_at(tmp_path, second, lambda: _ingest(tmp_path, **kw))
    _refused_retry(tmp_path, kw)
    assert _work(_spec_dir(tmp_path)) == before
    assert not _marker(tmp_path).exists()
    assert _aside(tmp_path) == []


@pytest.mark.parametrize("second", [_at_checked_out, _at_moved_into_place])
def test_missing_worktree_is_checked_out_whole(tmp_path: Path, second: Hook) -> None:
    kw, _ = _stopped_git(tmp_path)
    tree = _spec_dir(tmp_path) / ".worktree"
    old_work = _work(_spec_dir(tmp_path))
    shutil.rmtree(tree)
    _kill_at(tmp_path, _at_recorded, lambda: _ingest(tmp_path, **kw))
    # The killed attempt's own worktree goes with its partial folder.
    _kill_at(tmp_path, second, lambda: _ingest(tmp_path, **kw))
    _refused_retry(tmp_path, kw)
    assert _work(_spec_dir(tmp_path)) == old_work
    assert not _marker(tmp_path).exists()


def test_unreadable_worktree_refuses_and_keeps_everything(tmp_path: Path) -> None:
    kw, _ = _stopped_git(tmp_path)
    tree = _spec_dir(tmp_path) / ".worktree"
    shutil.rmtree(tree)
    tree.symlink_to(tmp_path / "origin")
    _kill_at(tmp_path, _at_moved, lambda: _ingest(tmp_path, **kw))
    before = (_marker(tmp_path).read_bytes(), _aside(tmp_path))
    with pytest.raises(FileExistsError, match="cannot be recovered"):
        _ingest(tmp_path, **kw)
    assert (_marker(tmp_path).read_bytes(), _aside(tmp_path)) == before
    assert (tmp_path / "origin" / "built.py").exists()


def test_symlinked_staging_path_refuses_and_keeps_everything(tmp_path: Path) -> None:
    kw, _ = _stopped_git(tmp_path)
    shutil.rmtree(_spec_dir(tmp_path) / ".worktree")
    other = tmp_path / "other"
    other.mkdir()
    (other / "keep.txt").write_text("mine\n")
    (_spec_dir(tmp_path) / ".worktree.next").symlink_to(other)
    _kill_at(tmp_path, _at_moved, lambda: _ingest(tmp_path, **kw))
    before = (_marker(tmp_path).read_bytes(), _aside(tmp_path))
    with pytest.raises(FileExistsError, match="cannot be recovered"):
        _ingest(tmp_path, **kw)
    assert (_marker(tmp_path).read_bytes(), _aside(tmp_path)) == before
    assert (other / "keep.txt").read_text() == "mine\n"


def test_marker_stays_while_the_sidecar_cannot_be_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kw, _ = _stopped_git(tmp_path)
    real = Path.unlink

    def keep(path: Path, *args: Any, **kwargs: Any) -> None:
        if path.parent.name == ".replaced":
            raise PermissionError(path)
        real(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", keep)
        _ingest(tmp_path, **kw)
    assert json.loads(_marker(tmp_path).read_text())["done"] is True
    with pytest.raises(FileExistsError, match="already exists"):
        _ingest(tmp_path, **kw)
    assert not _marker(tmp_path).exists()
    assert not list((_spec_dir(tmp_path).parent.parent / ".replaced").iterdir())


@pytest.mark.parametrize("deleted", [False, True])
def test_new_creation_is_refused_while_cleanup_is_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, deleted: bool
) -> None:
    kw, _ = _stopped_git(tmp_path)
    real = shutil.rmtree

    def keep(path: Any, *args: Any, **kwargs: Any) -> None:
        if Path(path).parent.name != ".replaced":
            real(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", keep)
    _ingest(tmp_path, **kw)
    marker = _marker(tmp_path).read_bytes()
    if deleted:
        real(_spec_dir(tmp_path))
    else:
        _stop(_spec_dir(tmp_path))
    with pytest.raises(task_lock.TaskBusyError, match=r"\.replaced/spec1-"):
        _ingest(tmp_path, **kw)
    assert _marker(tmp_path).read_bytes() == marker


# The old attempt's Git state: registration, HEAD and index.


def _at_pruned(patch: pytest.MonkeyPatch, root: Path) -> None:
    _die_after(subprocess, "run", lambda args, *_: "prune" in args)(patch, root)


def _at_added(patch: pytest.MonkeyPatch, root: Path) -> None:
    _die_after(subprocess, "run", lambda args, *_: "add" in args)(patch, root)


def _git_state(spec_dir: Path) -> tuple[str, str, str]:
    tree = spec_dir / ".worktree"
    return (
        _git(tree, "rev-parse", "HEAD"),
        _git(tree, "diff", "--cached", "--name-only"),
        _git(tree, "diff", "--name-only"),
    )


def _staged_and_unstaged(root: Path) -> tuple[str, str, str]:
    tree = _spec_dir(root) / ".worktree"
    (tree / "new.txt").write_text("staged\n")
    _git(tree, "add", "new.txt")
    (tree / "built.py").write_text("unstaged\n")
    return _git_state(_spec_dir(root))


@pytest.mark.parametrize(
    "point", [_at_moved, _at_pruned, _at_added, _at_recorded, _at_status_published]
)
@pytest.mark.parametrize("second", [None, _at_aside_back])
def test_git_state_survives_a_kill(
    tmp_path: Path, point: Hook, second: Hook | None
) -> None:
    kw, _ = _stopped_git(tmp_path)
    state = _staged_and_unstaged(tmp_path)
    assert state[1:] == ("new.txt", "built.py")
    base = Path(kw["project_root"])
    _kill_at(tmp_path, point, lambda: _ingest(tmp_path, **kw))
    _git(base, "worktree", "prune")  # another task's ingest, same base clone
    if second:
        _kill_at(tmp_path, second, lambda: _ingest(tmp_path, **kw))
        _git(base, "worktree", "prune")

    _refused_retry(tmp_path, kw)

    assert _git_state(_spec_dir(tmp_path)) == state
    # The registration does not block the next attempt's checkout.
    _ingest(tmp_path, **kw)
    assert _git(_spec_dir(tmp_path) / ".worktree", "status", "--porcelain") == ""
    _git(base, "worktree", "prune")
    assert _git(base, "worktree", "list").count("specs/spec1/.worktree") == 1


def test_a_stray_staging_path_does_not_block_an_intact_tree(tmp_path: Path) -> None:
    kw, _ = _stopped_git(tmp_path)
    old_work = _work(_spec_dir(tmp_path))
    (_spec_dir(tmp_path) / ".worktree.next").symlink_to(tmp_path / "origin")
    _kill_at(tmp_path, _at_moved, lambda: _ingest(tmp_path, **kw))
    _refused_retry(tmp_path, kw)
    assert _work(_spec_dir(tmp_path)) == old_work
    assert not _marker(tmp_path).exists()
    assert (tmp_path / "origin" / "built.py").exists()


def _second_clone(root: Path) -> str:
    _git(root, "clone", "-q", str(root / "origin"), str(root / "clone2"))
    return str(root / "clone2")


def _lock_file(tree: Path) -> Path:
    return Path(_git(tree, "rev-parse", "--git-dir")) / "locked"


def test_a_move_is_locked_in_the_clone_that_owns_the_checkout(tmp_path: Path) -> None:
    kw, _ = _stopped_git(tmp_path)
    state = _staged_and_unstaged(tmp_path)
    other = {**kw, "project_root": _second_clone(tmp_path)}
    _kill_at(tmp_path, _at_moved, lambda: _ingest(tmp_path, **other))
    _git(Path(kw["project_root"]), "worktree", "prune")  # a task of the owner
    _refused_retry(tmp_path, other)
    assert _git_state(_spec_dir(tmp_path)) == state


def test_a_checkout_that_cannot_be_locked_is_not_moved(tmp_path: Path) -> None:
    kw, _ = _stopped_git(tmp_path)
    admin = _lock_file(_spec_dir(tmp_path) / ".worktree").parent
    before = _tree(tmp_path)
    admin.chmod(0o500)
    try:
        with pytest.raises(task_lock.TaskBusyError, match="cannot be locked"):
            _ingest(tmp_path, **kw)
    finally:
        admin.chmod(0o700)
    assert _tree(tmp_path) == before
    assert not _aside(tmp_path) and not _marker(tmp_path).exists()


def test_a_broken_checkout_can_still_be_replaced(tmp_path: Path) -> None:
    kw, sha = _stopped_git(tmp_path)
    shutil.rmtree(_lock_file(_spec_dir(tmp_path) / ".worktree").parent)
    _ingest(tmp_path, **kw)
    _assert_clean(tmp_path, sha)


@pytest.mark.parametrize("point", [_at_marker, _at_moved, _at_recorded])
def test_an_operators_lock_is_kept(tmp_path: Path, point: Hook) -> None:
    kw, _ = _stopped_git(tmp_path)
    tree = _spec_dir(tmp_path) / ".worktree"
    _git(Path(kw["project_root"]), "worktree", "lock", "--reason", "mine", str(tree))
    _kill_at(tmp_path, point, lambda: _ingest(tmp_path, **kw))
    _refused_retry(tmp_path, kw)
    assert _lock_file(tree).read_text().strip() == "mine"


def _at_locked(patch: pytest.MonkeyPatch, root: Path) -> None:
    _die_after(subprocess, "run", lambda args, *_: "lock" in args)(patch, root)


def test_delete_releases_the_lock_of_a_killed_move(tmp_path: Path) -> None:
    sys.path.insert(0, str(_BACKEND.parent / "web-server"))
    from server.routes.tasks import _delete_task_dir

    kw, _ = _stopped_git(tmp_path)
    tree = _spec_dir(tmp_path) / ".worktree"
    locked = _lock_file(tree)
    _kill_at(tmp_path, _at_locked, lambda: _ingest(tmp_path, **kw))
    assert locked.exists()
    asyncio.run(_delete_task_dir(_spec_dir(tmp_path)))
    assert not locked.exists()
    _git(Path(kw["project_root"]), "worktree", "add", "-q", "--detach", str(tree))


def test_an_unreadable_gitfile_refuses_the_move_not_the_delete(
    tmp_path: Path,
) -> None:
    sys.path.insert(0, str(_BACKEND.parent / "web-server"))
    from server.routes.tasks import _delete_task_dir

    kw, _ = _stopped_git(tmp_path)
    link = _spec_dir(tmp_path) / ".worktree" / ".git"
    link.chmod(0)
    with pytest.raises(task_lock.TaskBusyError, match="cannot be locked"):
        _ingest(tmp_path, **kw)
    assert link.exists() and not _aside(tmp_path)
    asyncio.run(_delete_task_dir(_spec_dir(tmp_path)))
    assert not _spec_dir(tmp_path).exists()


def test_a_worktree_that_cannot_be_searched_is_not_moved(tmp_path: Path) -> None:
    kw, _ = _stopped_git(tmp_path)
    tree = _spec_dir(tmp_path) / ".worktree"
    tree.chmod(0o600)
    try:
        with pytest.raises(task_lock.TaskBusyError, match="cannot be locked"):
            _ingest(tmp_path, **kw)
    finally:
        for left in (tree, *(a / ".worktree" for a in _aside(tmp_path))):
            if left.exists():
                left.chmod(0o700)
    assert tree.exists() and not _aside(tmp_path)


def test_a_gitfile_with_a_nul_byte_can_be_deleted(tmp_path: Path) -> None:
    sys.path.insert(0, str(_BACKEND.parent / "web-server"))
    from server.routes.tasks import _delete_task_dir

    kw, _ = _stopped_git(tmp_path)
    (_spec_dir(tmp_path) / ".worktree" / ".git").write_bytes(b"gitdir: a\0b\n")
    asyncio.run(_delete_task_dir(_spec_dir(tmp_path)))
    assert not _spec_dir(tmp_path).exists()


def test_a_replacement_leaves_other_worktrees_alone(tmp_path: Path) -> None:
    # `git worktree repair` rewrites every tree of the clone, also one that
    # another task is deleting at that moment.
    kw, _ = _stopped_git(tmp_path)
    other = tmp_path / "other"
    _git(Path(kw["project_root"]), "worktree", "add", "-q", "--detach", str(other))
    (other / ".git").unlink()
    _ingest(tmp_path, **kw)
    assert not (other / ".git").exists()


def _full_disk(backlink: Path) -> Any:
    """Fail the swap of ``backlink`` after its new text was written."""
    swap = os.replace

    def _replace(src: Any, dst: Any, **kw: Any) -> None:
        if Path(dst) == backlink:
            raise OSError(28, "No space left on device")
        swap(src, dst, **kw)

    return mock.patch("os.replace", _replace)


def test_a_replacement_is_refused_when_repair_fails(tmp_path: Path) -> None:
    kw, _ = _stopped_git(tmp_path)
    state = _staged_and_unstaged(tmp_path)
    backlink = _lock_file(_spec_dir(tmp_path) / ".worktree").parent / "gitdir"
    before = backlink.read_text()
    with (
        _full_disk(backlink),
        pytest.raises(task_lock.TaskBusyError, match="cannot be locked"),
    ):
        _ingest(tmp_path, **kw)
    assert backlink.read_text() == before
    _git(Path(kw["project_root"]), "worktree", "prune")
    assert _git_state(_spec_dir(tmp_path)) == state
    assert not _marker(tmp_path).exists()
    assert not _lock_file(_spec_dir(tmp_path) / ".worktree").exists()


@pytest.mark.parametrize("operator", [False, True])
def test_recovery_keeps_the_lock_when_repair_fails(
    tmp_path: Path, operator: bool
) -> None:
    kw, _ = _stopped_git(tmp_path)
    state = _staged_and_unstaged(tmp_path)
    tree = _spec_dir(tmp_path) / ".worktree"
    base = Path(kw["project_root"])
    if operator:
        _git(base, "worktree", "lock", "--reason", "mine", str(tree))
    locked = _lock_file(tree)
    _kill_at(tmp_path, _at_moved, lambda: _ingest(tmp_path, **kw))
    reason = locked.read_text()
    backlink = locked.parent / "gitdir"
    before = backlink.read_text()
    with (
        _full_disk(backlink),
        pytest.raises(task_lock.TaskBusyError, match="cannot be locked"),
    ):
        _ingest(tmp_path, **kw)
    assert backlink.read_text() == before
    assert locked.read_text() == reason
    _git(base, "worktree", "prune")
    _refused_retry(tmp_path, kw)
    assert _git_state(_spec_dir(tmp_path)) == state
    assert locked.exists() == operator


# --- step 4: the writers that are not creators --------------------------------


def _finished_attempt(root: Path) -> Path:
    """A stopped, ingested attempt that a rerun or a replacement may take."""
    _plain_project(root)
    _ingest(root)
    sd = _spec_dir(root)
    doc = json.loads((sd / "status.json").read_text())
    doc.update(status="planner_failed", phase="stopped")
    (sd / "status.json").write_text(json.dumps(doc))
    # A rerun without a worktree needs the project's base clone (#1798).
    project = {"proj": {"name": "proj", "path": str(root / "plain")}}
    (root / "projects.json").write_text(json.dumps(project))
    return sd


def test_rerun_during_a_replacement_is_refused(tmp_path: Path) -> None:
    sd = _finished_attempt(tmp_path)

    def replace(reached: Any, go: Any) -> None:
        import spec_sources

        patch = pytest.MonkeyPatch()
        _pause_after(patch, spec_sources, "ingest", lambda *_a: True, reached, go)
        _ingest(tmp_path)

    with _paused_child(replace) as (resume, _child):
        with pytest.raises(task_lock.TaskBusyError, match=_BUSY):
            rerun_pipeline("proj", "spec1", root=tmp_path)
        assert resume() == "ok"
    assert not (sd / "test_plan.stopped.json").exists()
    status = _status(sd)
    assert status["status"] == "pending" and "rerun_count" not in status


def test_replacement_during_a_rerun_is_refused(tmp_path: Path) -> None:
    sd = _finished_attempt(tmp_path)
    before = (sd / "status.json").read_bytes()

    def rerun(reached: Any, go: Any) -> None:
        from agents.handback import rerun as module

        os.environ["TFACTORY_AUTO_PLAN"] = "0"  # this process only
        patch = pytest.MonkeyPatch()
        _pause_after(patch, module, "_rerun_sut_dir", lambda *_a: True, reached, go)
        module.rerun_pipeline("proj", "spec1", root=tmp_path)

    with _paused_child(rerun) as (resume, _child):
        with pytest.raises(task_lock.TaskBusyError, match=_BUSY):
            _ingest(tmp_path)
        assert (sd / "status.json").read_bytes() == before
        assert resume() == "ok"
    status = _status(sd)
    assert status["status"] == "pending" and status["rerun_count"] == 1


def test_rerun_of_an_interrupted_creation_is_refused(tmp_path: Path) -> None:
    sd = _finished_attempt(tmp_path)
    before = (sd / "status.json").read_bytes()
    task_lock.start(sd)
    with pytest.raises(task_lock.TaskBusyError, match="was interrupted"):
        rerun_pipeline("proj", "spec1", root=tmp_path)
    assert (sd / "status.json").read_bytes() == before


def test_record_is_back_before_the_folder(tmp_path: Path) -> None:
    """A folder is never back beside the record of the failed attempt (#1845)."""
    kw, _ = _stopped_git(tmp_path)
    _kill_at(tmp_path, _at_recorded, lambda: _ingest(tmp_path, **kw))
    spec_dir = _spec_dir(tmp_path)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Path, "replace", mock.Mock(side_effect=OSError("read-only")))
        with pytest.raises(OSError, match="read-only"):
            task_lock.undo(spec_dir)
    assert not spec_dir.exists()
    assert _aside(tmp_path)

    assert task_lock.undo(spec_dir)
    assert spec_dir.exists()


def test_a_lock_that_cannot_be_dropped_keeps_the_marker(tmp_path: Path) -> None:
    kw, _ = _stopped_git(tmp_path)
    _kill_at(tmp_path, _at_moved, lambda: _ingest(tmp_path, **kw))
    spec_dir, unlink = _spec_dir(tmp_path), Path.unlink

    def _unlink(path: Path, *args: Any, **kwargs: Any) -> None:
        if path.name == "locked":
            raise PermissionError(path)
        unlink(path, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(Path, "unlink", _unlink)
        with pytest.raises(task_lock.TaskBusyError):
            task_control._recover(spec_dir, kw["project_root"])
    assert task_lock.read_marker(spec_dir)

    task_control._recover(spec_dir, kw["project_root"])
    assert task_lock.read_marker(spec_dir) is None
