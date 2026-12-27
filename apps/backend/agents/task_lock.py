"""One writer per task folder, and an interrupted creation can be retried (#1843).

The rule: every path that creates, replaces, removes or rewrites a folder under
``workspaces/<project>/specs/`` takes this lock.

Both files live in ``workspaces/<project>/.locks/``, outside the folder that is
moved and removed. The lock file is never unlinked: that is what keeps two
processes on the same inode.

A creator also writes a marker, ``<spec_id>.ingest.json``, before it changes
anything, and clears it when done. The marker alone decides: not done means the
creation was interrupted, whatever the folder holds.
"""

from __future__ import annotations

import contextlib
import functools
import json
import logging
import shutil
import stat
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from agents import source_identity
from core.file_utils import write_json_atomic

_log = logging.getLogger(__name__)

_BUSY = (
    "task {!r} is being created or changed by another request; "
    "nothing was changed, try again"
)


_UNRECOVERABLE = (
    "task {!r} cannot be recovered automatically: its worktree cannot be read; "
    "nothing was changed"
)
_UNFINISHED = (
    "task {!r} was interrupted while being created; "
    "nothing was changed, ingest it again"
)


_CLEANUP = (
    "task {!r}: a replaced attempt could not be removed; remove {} from the "
    "project's workspace and try again; nothing was changed"
)


_UNLOCKABLE = (
    "task {!r}: its checkout cannot be locked, so it was not moved; nothing was changed"
)
# Marks a worktree lock as this code's own, so that only that one is released.
OUR_LOCK = "tfactory: moving this checkout (#1843)"


class TaskBusyError(FileExistsError):
    """The task cannot be touched now; nothing was changed.

    ``detail`` is one of the fixed messages here: safe to show a caller."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def cleanup_pending(spec_id: str, leftover: str) -> TaskBusyError:
    return TaskBusyError(_CLEANUP.format(spec_id, leftover))


def unlockable(spec_id: str) -> TaskBusyError:
    return TaskBusyError(_UNLOCKABLE.format(spec_id))


def worktree_admin(tree: Path) -> Path | None:
    """Where ``tree`` is registered; None if it is broken or another tree's.

    An ``OSError`` means it could not be looked at, which is neither."""
    link = tree / ".git"
    try:
        if tree.is_symlink() or not stat.S_ISREG(link.stat().st_mode):
            return None
        admin = tree / link.read_text().removeprefix("gitdir:").strip()
        claimed = admin / (admin / "gitdir").read_text().strip()
        if claimed.exists() and not claimed.samefile(link):
            return None
    except (FileNotFoundError, NotADirectoryError, ValueError):
        return None
    return admin


def release_worktree(tree: Path) -> bool:
    """Drop our own lock on ``tree``'s registration; anyone else's stays.

    False if ours may still be there."""
    try:
        admin = worktree_admin(tree)
        if admin and (admin / "locked").read_text().strip() == OUR_LOCK:
            (admin / "locked").unlink()
    except (FileNotFoundError, UnicodeDecodeError):  # no lock, or not ours
        return True
    except OSError:
        return False
    return True


def unrecoverable(spec_id: str) -> TaskBusyError:
    return TaskBusyError(_UNRECOVERABLE.format(spec_id))


def _locks_file(spec_dir: Path, suffix: str) -> Path:
    return spec_dir.parent.parent / ".locks" / f"{spec_dir.name}{suffix}"


@contextlib.contextmanager
def task_lock(spec_dir: Path) -> Iterator[None]:
    """Hold the task's lock, or raise ``TaskBusyError`` at once.

    The kernel drops it when the holder dies. Not re-entrant: a second open
    conflicts even in one process."""
    import fcntl  # noqa: PLC0415 - POSIX, only when a lock is taken

    path = _locks_file(spec_dir, ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise TaskBusyError(_BUSY.format(spec_dir.name)) from None
        yield


def holds_task_lock(
    spec_dir_of: Callable[..., Path],
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Run the decorated creator (keyword ``project_id``, ``spec_id``, ``root``)
    under the lock of ``spec_dir_of(project_id, spec_id, root)``, unless
    ``locked`` says the caller holds it."""

    def decorate(create: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(create)
        def locked(**kwargs: Any) -> Any:
            if kwargs.pop("locked", False):
                return create(**kwargs)
            spec_dir = spec_dir_of(
                kwargs["project_id"], kwargs["spec_id"], kwargs.get("root")
            )
            with task_lock(spec_dir):
                return create(**kwargs)

        return locked

    return decorate


def _marker_file(spec_dir: Path) -> Path:
    return _locks_file(spec_dir, ".ingest.json")


def read_marker(spec_dir: Path) -> dict[str, Any] | None:
    try:
        marker: dict[str, Any] = json.loads(
            _marker_file(spec_dir).read_text(encoding="utf-8")
        )
        return marker
    except FileNotFoundError:
        return None


def holds(spec_dir: Path) -> bool:
    """Whether this project holds the task: its folder, or an unfinished
    creation, during which the folder can be absent (#1844)."""
    for _ in range(2):  # an ingest can finish, or recover and restart, in between
        if spec_dir.is_dir():
            return True
        try:
            marker = read_marker(spec_dir)
            if marker is not None and marker["done"] is not True:
                return True
        except (OSError, ValueError, KeyError, TypeError):
            return True  # an unreadable marker: refuse rather than guess
    return spec_dir.is_dir()


def _aside_of(spec_dir: Path, marker: dict[str, Any]) -> Path | None:
    name = marker["aside"]
    return spec_dir.parent.parent / ".replaced" / name if name else None


def _sidecar(aside: Path) -> Path:
    """Where a replacement keeps the old attempt's identity record."""
    return aside.with_name(f"{aside.name}.identity.json")


@contextlib.contextmanager
def writer_lock(spec_dir: Path) -> Iterator[None]:
    """The lock for a writer that is not a creator: it also refuses a folder
    whose creation was interrupted, since recovery will remove what it adds."""
    with task_lock(spec_dir):
        marker = read_marker(spec_dir)
        if marker is not None and not marker["done"]:
            raise TaskBusyError(_UNFINISHED.format(spec_dir.name))
        yield


def start(spec_dir: Path, aside: Path | None = None) -> None:
    """Mark a creation as begun; ``aside`` is where the old attempt will go."""
    _marker_file(spec_dir).parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(
        _marker_file(spec_dir),
        {
            "done": False,
            "aside": aside.name if aside else None,
            "had_record": source_identity.record_path(spec_dir).exists(),
        },
    )


def abandon(spec_dir: Path) -> None:
    """Drop the marker: what it guarded is gone, or back as it was."""
    _marker_file(spec_dir).unlink(missing_ok=True)


def finish(spec_dir: Path) -> None:
    """Commit, then discard the replaced attempt. No marker: nothing to do.

    The marker stays while the aside does, so a later call removes it."""
    marker = read_marker(spec_dir)
    if marker is None:
        return
    if not marker["done"]:
        write_json_atomic(_marker_file(spec_dir), {**marker, "done": True})
    if aside := _aside_of(spec_dir, marker):
        release_worktree(aside / ".worktree")
        shutil.rmtree(aside, ignore_errors=True)
        with contextlib.suppress(OSError):
            _sidecar(aside).unlink(missing_ok=True)
        if aside.exists() or _sidecar(aside).exists():
            _log.warning("replaced attempt not removed: %s", aside)
            return
    abandon(spec_dir)


def leftover(spec_dir: Path) -> str | None:
    """What a committed creation still has to remove, relative to the project."""
    marker = read_marker(spec_dir)
    aside = _aside_of(spec_dir, marker) if marker else None
    if aside is None:
        return None
    path = aside if aside.exists() else _sidecar(aside)
    return f".replaced/{path.name}" if path.exists() else None


def old_attempt(spec_dir: Path) -> Path | None:
    """Where the attempt an unfinished replacement was replacing now is."""
    marker = read_marker(spec_dir)
    aside = _aside_of(spec_dir, marker) if marker else None
    if aside is None:
        return None
    if aside.exists():
        return aside
    return spec_dir if spec_dir.exists() else None


def undo(spec_dir: Path, before_restore: Callable[[Path], None] | None = None) -> bool:
    """Put folder and identity record back as before an unfinished creation.

    True when an old attempt is in place. A removal that fails raises; the
    marker is the caller's to drop, last."""
    marker = read_marker(spec_dir)
    if marker is None or marker["done"]:
        return False
    aside = _aside_of(spec_dir, marker)
    moved = aside is not None and aside.exists()
    # An aside that is named but not there: the folder is the old attempt.
    if (aside is None or moved) and spec_dir.exists():
        _log.warning("removing the folder of an interrupted creation: %s", spec_dir)
        shutil.rmtree(spec_dir)
    record = source_identity.record_path(spec_dir)
    if not marker["had_record"]:
        record.unlink(missing_ok=True)
    elif aside is not None and _sidecar(aside).exists():
        _sidecar(aside).replace(record)
    # After the record: a folder must never be back beside the wrong one.
    if moved and aside:
        if before_restore:
            before_restore(aside)
        aside.rename(spec_dir)
    return aside is not None and spec_dir.exists()
