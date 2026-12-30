"""
Worktree IDE/terminal launcher routes.

Self-contained sub-router (extracted from routes/tasks.py, issue #360) that
handles opening worktree paths in external IDEs / terminal emulators and
detecting which such tools are installed on the host.

Behavior-preserving: routes keep the same paths and the same prefix
("/api/tasks") via include_router in routes/tasks.py.
"""

import logging
import re
import subprocess
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from server.database.engine import get_db
from server.pty.access import project_id_for_path
from server.routes.project_authz import guarded_by, require_project_role

from ._specpath import safe_join

router = APIRouter()
logger = logging.getLogger(__name__)


# Characters allowed in a value that is placed into a subprocess argv element.
# Deliberately excludes shell metacharacters (``; | & $ `` `` < > ( ) { } * ?``
# quotes, newline, ...) so a request-controlled value cannot smuggle a command
# even if it ever reached a shell. Path-like values (absolute/relative dirs and
# executable names, with spaces, colons and Windows backslashes) still match.
_SAFE_ARG = re.compile(r"[\w./:\\ -]+")


def _validated_worktree_path(worktree_path: str) -> str:
    """Confirm a request-supplied worktree path stays inside a known project.

    The path arrives from the request body and is attacker-controlled. Worktrees
    always live under a registered project root, so we confirm containment with
    :func:`safe_join` (which resolves and range-checks the path), clearing the
    ``py/path-injection`` taint. A path outside every known project -- or a
    traversal attempt -- is refused with HTTP 400.
    """
    from .projects import load_projects

    for project in load_projects().values():
        root = project.get("path")
        if not root:
            continue
        try:
            return str(safe_join(Path(root), worktree_path))
        except HTTPException:
            continue
    raise HTTPException(status_code=400, detail="Path is not within a known project")


def _safe_arg(value: str) -> str:
    """Return ``value`` if it holds no shell metacharacters, else raise 400.

    Applied to the request-controlled strings that compose a subprocess command
    (the worktree path) so they cannot inject a
    command -- belt-and-suspenders alongside the list-argv / ``shell=False`` form
    already used by ``subprocess.Popen``. Clears ``py/command-line-injection``.
    """
    if not _SAFE_ARG.fullmatch(value):
        raise HTTPException(status_code=400, detail="Invalid command value")
    return value


CUSTOM_PATH_DISABLED = (
    "customPath is no longer accepted: it let the request body choose the "
    "program the server executes, outside the agent sandbox, for any token "
    "holder. Use the `ide`/`terminal` name instead. See AIFactory#1267 for the "
    "operator-side allowlist that would replace it."
)


class OpenInIDERequest(BaseModel):
    """Request body for opening a path in IDE."""

    worktreePath: str
    ide: str
    # Kept in the model ONLY so a client that still sends it gets a 400 that
    # says why. Dropping the field instead would make pydantic discard it and
    # the server would launch a different program than the caller asked for,
    # reporting success -- a silent substitution is a worse bug than the
    # refusal (AIFactory#1267).
    customPath: str | None = Field(default=None, description=CUSTOM_PATH_DISABLED)


class OpenInTerminalRequest(BaseModel):
    """Request body for opening a path in terminal."""

    worktreePath: str
    terminal: str
    customPath: str | None = Field(default=None, description=CUSTOM_PATH_DISABLED)


def reject_custom_path(custom_path: str | None) -> None:
    """Raise 400 if the caller tried to name its own launcher binary."""
    if custom_path:
        raise HTTPException(status_code=400, detail=CUSTOM_PATH_DISABLED)


def get_ide_command(ide: str, path: str) -> list[str]:
    """Get the command to open a path in the specified IDE.

    The program always comes from the table, never the request (AIFactory#1267).
    """
    import platform

    system = platform.system()

    # IDE command mappings
    ide_commands = {
        # VS Code family
        "vscode": ["code", path],
        "cursor": ["cursor", path],
        "vscodium": ["codium", path],
        "vscode-insiders": ["code-insiders", path],
        # JetBrains IDEs
        "webstorm": ["webstorm", path]
        if system != "Darwin"
        else ["open", "-a", "WebStorm", path],
        "intellij": ["idea", path]
        if system != "Darwin"
        else ["open", "-a", "IntelliJ IDEA", path],
        "pycharm": ["pycharm", path]
        if system != "Darwin"
        else ["open", "-a", "PyCharm", path],
        "phpstorm": ["phpstorm", path]
        if system != "Darwin"
        else ["open", "-a", "PhpStorm", path],
        "goland": ["goland", path]
        if system != "Darwin"
        else ["open", "-a", "GoLand", path],
        "rider": ["rider", path]
        if system != "Darwin"
        else ["open", "-a", "Rider", path],
        "clion": ["clion", path]
        if system != "Darwin"
        else ["open", "-a", "CLion", path],
        "rubymine": ["rubymine", path]
        if system != "Darwin"
        else ["open", "-a", "RubyMine", path],
        "datagrip": ["datagrip", path]
        if system != "Darwin"
        else ["open", "-a", "DataGrip", path],
        # Sublime Text
        "sublime": ["subl", path]
        if system != "Darwin"
        else ["open", "-a", "Sublime Text", path],
        # Atom / Pulsar
        "atom": ["atom", path],
        "pulsar": ["pulsar", path],
        # Vim/Neovim (terminal-based)
        "vim": ["vim", path],
        "neovim": ["nvim", path],
        "nvim": ["nvim", path],
        # Emacs
        "emacs": ["emacs", path],
        # Zed
        "zed": ["zed", path] if system != "Darwin" else ["open", "-a", "Zed", path],
        # Nova (macOS)
        "nova": ["open", "-a", "Nova", path],
        # BBEdit (macOS)
        "bbedit": ["open", "-a", "BBEdit", path],
        # TextMate (macOS)
        "textmate": ["open", "-a", "TextMate", path],
        # Notepad++ (Windows)
        "notepadpp": ["notepad++", path],
        # Visual Studio (Windows)
        "visualstudio": ["devenv", path],
        # Fleet
        "fleet": ["fleet", path],
        # Lapce
        "lapce": ["lapce", path],
        # Helix
        "helix": ["hx", path],
        # Kate (Linux/KDE)
        "kate": ["kate", path],
        # Geany (Linux)
        "geany": ["geany", path],
    }

    return ide_commands.get(ide, ["code", path])  # Default to VS Code


def get_terminal_command(terminal: str, path: str) -> list[str]:
    """Get the command to open a terminal at the specified path.

    The program always comes from the table, never the request (AIFactory#1267).
    """
    import platform

    system = platform.system()

    # Terminal command mappings by platform
    if system == "Darwin":  # macOS
        terminal_commands = {
            "system": ["open", "-a", "Terminal", path],
            "terminal": ["open", "-a", "Terminal", path],
            "iterm2": ["open", "-a", "iTerm", path],
            "iterm": ["open", "-a", "iTerm", path],
            "warp": ["open", "-a", "Warp", path],
            "hyper": ["open", "-a", "Hyper", path],
            "kitty": ["kitty", "--directory", path],
            "alacritty": ["alacritty", "--working-directory", path],
            "wezterm": ["wezterm", "start", "--cwd", path],
            "tabby": ["open", "-a", "Tabby", path],
        }
    elif system == "Windows":
        terminal_commands = {
            "system": ["cmd", "/c", "start", "cmd", "/k", f"cd /d {path}"],
            "wt": ["wt", "-d", path],
            "windows-terminal": ["wt", "-d", path],
            "cmd": ["cmd", "/c", "start", "cmd", "/k", f"cd /d {path}"],
            "powershell": ["powershell", "-NoExit", "-Command", f"cd '{path}'"],
            "pwsh": ["pwsh", "-NoExit", "-Command", f"cd '{path}'"],
            "hyper": ["hyper", path],
            "alacritty": ["alacritty", "--working-directory", path],
            "wezterm": ["wezterm", "start", "--cwd", path],
            "kitty": ["kitty", "--directory", path],
            "cmder": ["cmder", "/START", path],
            "conemu": ["conemu", "-Dir", path],
        }
    else:  # Linux and others
        terminal_commands = {
            "system": ["x-terminal-emulator", "-e", f"cd {path} && $SHELL"],
            "gnome-terminal": ["gnome-terminal", f"--working-directory={path}"],
            "konsole": ["konsole", f"--workdir={path}"],
            "xfce4-terminal": ["xfce4-terminal", f"--working-directory={path}"],
            "terminator": ["terminator", f"--working-directory={path}"],
            "tilix": ["tilix", f"--working-directory={path}"],
            "kitty": ["kitty", "--directory", path],
            "alacritty": ["alacritty", "--working-directory", path],
            "wezterm": ["wezterm", "start", "--cwd", path],
            "hyper": ["hyper", path],
            "xterm": ["xterm", "-e", f"cd {path} && $SHELL"],
            "urxvt": ["urxvt", "-cd", path],
            "st": ["st", "-d", path],
            "foot": ["foot", f"--working-directory={path}"],
            "sakura": ["sakura", f"--working-directory={path}"],
            "tabby": ["tabby", path],
        }

    return terminal_commands.get(terminal, terminal_commands.get("system", ["xterm"]))


@router.post("/worktree/open-in-ide")
@guarded_by(require_project_role)
async def open_worktree_in_ide(
    request: OpenInIDERequest,
    http_request: Request = None,  # type: ignore[assignment]
    db: AsyncSession = Depends(get_db),  # noqa: B008
):
    """
    Open a worktree path in the specified IDE.
    Used by the web UI to launch external IDE applications.
    """
    # Sanitize request-controlled inputs before they reach the filesystem or a
    # subprocess: containment-check the worktree path (path-injection) and
    # reject shell metacharacters in the values that compose the command
    # (command-line-injection).

    reject_custom_path(request.customPath)
    worktree_path = _safe_arg(_validated_worktree_path(request.worktreePath))
    if http_request is not None:
        principal = getattr(http_request.state, "user", None)
        db_session = db if isinstance(db, AsyncSession) else None
        await require_project_role(
            principal, project_id_for_path(worktree_path), "admin", db_session
        )
    ide = request.ide

    # Validate the path exists
    if not Path(worktree_path).exists():
        return {"success": False, "error": f"Path does not exist: {worktree_path}"}

    try:
        cmd = get_ide_command(ide, worktree_path)

        # Launch the IDE (don't wait for it to finish)
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

        return {"success": True, "data": {"opened": True}}
    except FileNotFoundError:
        return {
            "success": False,
            "error": f"IDE command not found. Make sure '{ide}' is installed and in your PATH.",
        }
    except Exception:
        logger.exception("Failed to open worktree in IDE")
        return {"success": False, "error": "Failed to open IDE"}


@router.post("/worktree/open-in-terminal")
@guarded_by(require_project_role)
async def open_worktree_in_terminal(
    request: OpenInTerminalRequest,
    http_request: Request = None,  # type: ignore[assignment]
    db: AsyncSession = Depends(get_db),  # noqa: B008
):
    """
    Open a worktree path in the specified terminal emulator.
    Used by the web UI to launch external terminal applications.
    """
    # Sanitize request-controlled inputs before they reach the filesystem or a
    # subprocess: containment-check the worktree path (path-injection) and
    # reject shell metacharacters in the values that compose the command
    # (command-line-injection).
    reject_custom_path(request.customPath)
    worktree_path = _safe_arg(_validated_worktree_path(request.worktreePath))
    if http_request is not None:
        principal = getattr(http_request.state, "user", None)
        db_session = db if isinstance(db, AsyncSession) else None
        await require_project_role(
            principal, project_id_for_path(worktree_path), "admin", db_session
        )
    terminal = request.terminal

    # Validate the path exists
    if not Path(worktree_path).exists():
        return {"success": False, "error": f"Path does not exist: {worktree_path}"}

    try:
        cmd = get_terminal_command(terminal, worktree_path)

        # Launch the terminal (don't wait for it to finish)
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

        return {"success": True, "data": {"opened": True}}
    except FileNotFoundError:
        return {
            "success": False,
            "error": f"Terminal command not found. Make sure '{terminal}' is installed and in your PATH.",
        }
    except Exception:
        logger.exception("Failed to open worktree in terminal")
        return {"success": False, "error": "Failed to open terminal"}


@router.post("/worktree/detect-tools")
async def detect_worktree_tools():
    """
    Detect installed IDEs and terminal emulators on the system.
    Returns lists of available tools with their installation status.
    """
    import platform
    import shutil

    system = platform.system()

    # IDE detection
    ide_definitions = [
        {"id": "vscode", "name": "Visual Studio Code", "command": "code"},
        {"id": "cursor", "name": "Cursor", "command": "cursor"},
        {"id": "vscodium", "name": "VSCodium", "command": "codium"},
        {
            "id": "vscode-insiders",
            "name": "VS Code Insiders",
            "command": "code-insiders",
        },
        {"id": "sublime", "name": "Sublime Text", "command": "subl"},
        {
            "id": "webstorm",
            "name": "WebStorm",
            "command": "webstorm" if system != "Darwin" else None,
        },
        {
            "id": "intellij",
            "name": "IntelliJ IDEA",
            "command": "idea" if system != "Darwin" else None,
        },
        {
            "id": "pycharm",
            "name": "PyCharm",
            "command": "pycharm" if system != "Darwin" else None,
        },
        {"id": "zed", "name": "Zed", "command": "zed"},
        {"id": "atom", "name": "Atom", "command": "atom"},
        {"id": "pulsar", "name": "Pulsar", "command": "pulsar"},
        {"id": "vim", "name": "Vim", "command": "vim"},
        {"id": "neovim", "name": "Neovim", "command": "nvim"},
        {"id": "emacs", "name": "Emacs", "command": "emacs"},
        {"id": "helix", "name": "Helix", "command": "hx"},
        {"id": "fleet", "name": "Fleet", "command": "fleet"},
        {"id": "lapce", "name": "Lapce", "command": "lapce"},
    ]

    if system == "Windows":
        ide_definitions.extend(
            [
                {"id": "notepadpp", "name": "Notepad++", "command": "notepad++"},
                {"id": "visualstudio", "name": "Visual Studio", "command": "devenv"},
            ]
        )
    elif system == "Linux":
        ide_definitions.extend(
            [
                {"id": "kate", "name": "Kate", "command": "kate"},
                {"id": "geany", "name": "Geany", "command": "geany"},
            ]
        )

    # Terminal detection
    terminal_definitions = []
    if system == "Darwin":
        terminal_definitions = [
            {"id": "terminal", "name": "Terminal", "command": None, "app": "Terminal"},
            {"id": "iterm2", "name": "iTerm2", "command": None, "app": "iTerm"},
            {"id": "warp", "name": "Warp", "command": None, "app": "Warp"},
            {"id": "hyper", "name": "Hyper", "command": None, "app": "Hyper"},
            {"id": "kitty", "name": "Kitty", "command": "kitty"},
            {"id": "alacritty", "name": "Alacritty", "command": "alacritty"},
            {"id": "wezterm", "name": "WezTerm", "command": "wezterm"},
        ]
    elif system == "Windows":
        terminal_definitions = [
            {"id": "wt", "name": "Windows Terminal", "command": "wt"},
            {"id": "cmd", "name": "Command Prompt", "command": "cmd"},
            {"id": "powershell", "name": "PowerShell", "command": "powershell"},
            {"id": "pwsh", "name": "PowerShell Core", "command": "pwsh"},
            {"id": "hyper", "name": "Hyper", "command": "hyper"},
            {"id": "alacritty", "name": "Alacritty", "command": "alacritty"},
            {"id": "wezterm", "name": "WezTerm", "command": "wezterm"},
            {"id": "kitty", "name": "Kitty", "command": "kitty"},
        ]
    else:  # Linux
        terminal_definitions = [
            {
                "id": "gnome-terminal",
                "name": "GNOME Terminal",
                "command": "gnome-terminal",
            },
            {"id": "konsole", "name": "Konsole", "command": "konsole"},
            {
                "id": "xfce4-terminal",
                "name": "Xfce Terminal",
                "command": "xfce4-terminal",
            },
            {"id": "terminator", "name": "Terminator", "command": "terminator"},
            {"id": "tilix", "name": "Tilix", "command": "tilix"},
            {"id": "kitty", "name": "Kitty", "command": "kitty"},
            {"id": "alacritty", "name": "Alacritty", "command": "alacritty"},
            {"id": "wezterm", "name": "WezTerm", "command": "wezterm"},
            {"id": "hyper", "name": "Hyper", "command": "hyper"},
            {"id": "xterm", "name": "XTerm", "command": "xterm"},
            {"id": "foot", "name": "Foot", "command": "foot"},
        ]

    # Check which tools are installed
    ides = []
    for ide_def in ide_definitions:
        installed = False
        path = ""
        if ide_def.get("command"):
            found = shutil.which(ide_def["command"])
            if found:
                installed = True
                path = found
        ides.append(
            {
                "id": ide_def["id"],
                "name": ide_def["name"],
                "path": path,
                "installed": installed,
            }
        )

    terminals = []
    for term_def in terminal_definitions:
        installed = False
        path = ""
        if term_def.get("command"):
            found = shutil.which(term_def["command"])
            if found:
                installed = True
                path = found
        elif term_def.get("app") and system == "Darwin":
            # Check macOS applications
            app_path = f"/Applications/{term_def['app']}.app"
            if Path(app_path).exists():
                installed = True
                path = app_path
        terminals.append(
            {
                "id": term_def["id"],
                "name": term_def["name"],
                "path": path,
                "installed": installed,
            }
        )

    return {"success": True, "data": {"ides": ides, "terminals": terminals}}
