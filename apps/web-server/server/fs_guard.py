"""What a server request may not open: ``.git`` writes and links out of a project.

A project member who can write ``.git/config`` or a hook runs code as the server
user. A link inside a repository or task folder can point at a server secret.
The audit hook refuses both, for every in-process open of a request. Threads that
carry the request context (``asyncio.to_thread``) and tasks the request starts
are covered. Subprocesses, ``run_in_executor`` and plain threads are not; for git
subprocesses ``core.child_env.git_env`` pins the configuration.
"""

from __future__ import annotations

import os
import stat
import sys
import tempfile
import time
from contextvars import ContextVar
from pathlib import Path
from typing import Any

# None outside a request. Inside one: folders seen with no link on the way, so
# opening many files resolves each folder once. Forgotten after ``_TTL``: a
# socket or a task of a request lives long, and a folder can become a link.
_IN_REQUEST: ContextVar[dict[str, float] | None] = ContextVar("fs_guard", default=None)
# shortcut: a folder swapped for a link is followed for up to this long.
_TTL = 0.1
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC
# event -> (indexes of the paths, indexes of their dir_fd)
_EVENTS: dict[str, tuple[tuple[int, ...], tuple[int, ...]]] = {
    "os.remove": ((0,), (1,)),
    "os.rmdir": ((0,), (1,)),
    "os.mkdir": ((0,), (2,)),
    "os.rename": ((0, 1), (2, 3)),
    "os.link": ((0, 1), (2, 3)),
    "os.symlink": ((1,), (2,)),
    "os.truncate": ((0,), ()),
    "shutil.rmtree": ((0,), (1,)),
}


class Refused(PermissionError):  # noqa: N818 - a refusal, not an error; name in use
    """A refusal of this guard. The message never names the path."""


def in_git_dir(path: str | Path) -> bool:
    """True when the real path is a ``.git`` entry or lies inside one."""
    return any(p.lower() == ".git" for p in Path(os.path.realpath(path)).parts)


def _own_staging(path: str) -> bool:
    """Whether the real path is in a folder this server made to pack or unpack a run."""
    temp = os.path.realpath(tempfile.gettempdir()) + os.sep
    real = os.path.realpath(path)
    return real.startswith((temp + "tf-pack-", temp + "tf-restore-"))


def _refused(path: str, event: str) -> bool:
    if not in_git_dir(path) or _own_staging(path):
        return False
    # The server itself adds ``.tfactory/`` to the repo's private exclude file.
    tail = Path(os.path.realpath(path)).parts
    if event == "os.mkdir":
        return tail[-2:] != (".git", "info")
    return tail[-3:] != (".git", "info", "exclude")


def _inside(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder + os.sep)


def _project_folders(given: str) -> list[list[str]]:
    """Per registered project: its folder, then its task workspaces."""
    # Lazy: these modules import the app, and the app imports this one.
    from server.routes.projects import load_projects  # noqa: PLC0415 - import cycle
    from server.routes.tfactory_tasks import (  # noqa: PLC0415 - import cycle
        _resolve_workspace_root,
    )
    from server.services.project_workspace_service import (  # noqa: PLC0415 - import cycle
        workspace_root,
    )

    tasks = _resolve_workspace_root() / "workspaces"
    spaces = list(dict.fromkeys(map(str, (tasks, workspace_root()))))
    groups = [
        [os.path.abspath(p["path"]), *(os.path.join(w, pid) for w in spaces)]  # noqa: PTH100, PTH118 - audit hook: cheap os.path, no pathlib
        for pid, p in load_projects().items()
        if p.get("path")
    ]
    # Clones and task workspaces without a registry entry stand on their own.
    for space in spaces:
        for form in (space, os.path.realpath(space)):
            if given != form and _inside(given, form):
                child = os.path.relpath(given, form).split(os.sep)[0]  # noqa: PTH206 - audit hook: cheap os.path, no pathlib
                groups.append([os.path.join(form, child)])  # noqa: PTH118 - audit hook: cheap os.path, no pathlib
    return groups


def _is_link(path: str) -> bool | None:
    """None when there is nothing to look at: absent, or not readable."""
    try:
        return stat.S_ISLNK(os.lstat(path).st_mode)
    except (OSError, ValueError):
        return None


def _plain(folder: str, seen: dict[str, float]) -> bool:
    """True when neither ``folder`` nor a folder above it is a link."""
    if not folder:
        return True
    if folder in seen:
        return True
    if not _plain(folder.rpartition("/")[0], seen):
        return False
    link = _is_link(folder)
    if link is False:  # an absent or unreadable folder is looked at again
        seen[folder] = 1.0
    return not link


def leaves_project(path: str) -> bool:
    """True when ``path`` is in a project folder but a link takes it outside.

    The folder is the innermost one that holds the path as written. The only
    other places it may end in are the same project's folder and workspaces.
    """
    seen = _IN_REQUEST.get()
    # The cheap answer for an absolute path: neither it nor a folder above it is a link.
    if seen is not None and path.startswith("/"):
        now = time.monotonic()
        if now >= seen.get("", 0.0):
            seen.clear()
            seen[""] = now + _TTL
        if _plain(path.rpartition("/")[0], seen) and not _is_link(path):
            return False
    # ``..`` after a link counts from the link's target, so the part before each
    # ``..`` is looked at too, not only the path as written.
    parts = os.path.join(Path.cwd(), path).split(os.sep)  # noqa: PTH118, PTH206 - audit hook: `..` must be taken as written
    starts = [
        os.sep.join(parts[:i]) or os.sep  # noqa: PTH118 - audit hook: `..` must be taken as written
        for i, part in enumerate(parts)
        if part == ".."
    ]
    real = os.path.realpath(path)
    return any(_outside(os.path.abspath(start), real) for start in (path, *starts))  # noqa: PTH100 - audit hook: `..` must be taken as written


def _outside(given: str, real: str) -> bool:
    """``real`` is outside the innermost project folder that holds ``given``."""
    if given == real:
        return False
    token = _IN_REQUEST.set(None)  # our own reads are not checked
    try:
        best, allowed = "", None
        for group in _project_folders(given):
            for folder in group:
                for form in (folder, os.path.realpath(folder)):
                    if len(form) > len(best) and _inside(given, form):
                        best, allowed = form, group
        return allowed is not None and not any(
            _inside(real, os.path.realpath(f)) for f in allowed
        )
    finally:
        _IN_REQUEST.reset(token)


def _audit(event: str, args: tuple[Any, ...]) -> None:
    if _IN_REQUEST.get() is None:
        return
    if event in ("open", "os.listdir", "os.scandir"):
        # A file number (already open) has no path to check.
        if not isinstance(args[0], (str, bytes, os.PathLike)):
            return
        if leaves_project(os.fsdecode(args[0])):
            raise Refused("This link leaves its project; not opened")
        if event != "open" or not args[2] & _WRITE_FLAGS:
            return
        paths: tuple[Any, ...] = (args[0],)
    elif event in _EVENTS:
        indexes, fds = _EVENTS[event]
        # Names relative to a dir_fd (rmtree's own steps) cannot be resolved.
        if any(len(args) > i and args[i] not in (-1, None) for i in fds):
            return
        paths = tuple(args[i] for i in indexes)
    else:
        return
    for position, path in enumerate(paths):
        if not isinstance(path, (str, bytes, os.PathLike)):
            continue
        name = os.fsdecode(path)
        if _refused(name, event):
            verb = "Deleting inside" if "rm" in event else "Writing into"
            raise Refused(f"{verb} .git/ is not allowed")
        if event != "open" and leaves_project(_changed(name, event, position)):
            raise Refused("This link leaves its project; not changed")


def _changed(path: str, event: str, position: int) -> str:
    """What a change goes through: the folder of the entry, not the entry.

    Removing or renaming a link changes the link, not its target. Truncating
    or hard-linking from it follows it. ``dirname`` of ``link/`` is the link,
    so that is checked too.
    """
    follows = event == "os.truncate" or (event == "os.link" and position == 0)
    if follows:
        return path
    return os.path.dirname(path)  # noqa: PTH120 - audit hook: cheap os.path, no pathlib


sys.addaudithook(_audit)


class RequestFsGuard:
    """ASGI middleware: switch the audit hook on for every request and socket."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        token = _IN_REQUEST.set(None if scope["type"] == "lifespan" else {})
        try:
            await self.app(scope, receive, send)
        finally:
            _IN_REQUEST.reset(token)
