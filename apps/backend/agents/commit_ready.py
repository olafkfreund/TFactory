"""Make a generated test ready for the project's own test and lint run (#2041).

TFactory runs an api test with the app started for it. In the project's CI nobody
starts the app, and the project's lint rules cover the new files too.
"""

from __future__ import annotations

import ast
import logging
import subprocess
import sys
from pathlib import Path

from agents.nix_env import _reads_target_url
from core.child_env import child_env

_log = logging.getLogger(__name__)

_GUARD = """
if not os.environ.get("TFACTORY_TARGET_URL"):
    pytest.skip(
        "needs the running app: set TFACTORY_TARGET_URL", allow_module_level=True
    )
"""


def _skip_without_app(source: str) -> str:
    """``source`` with a module-level skip after its imports, if it calls the app."""
    if "allow_module_level" in source or not _reads_target_url(source):
        return source
    body = ast.parse(source).body
    docstring = bool(body) and ast.get_docstring(ast.Module(body, [])) is not None
    imports = []
    for node in body[docstring:]:
        if not isinstance(node, ast.Import | ast.ImportFrom):
            break
        imports.append(node)
    names = {
        a.name
        for n in imports
        if isinstance(n, ast.Import)
        for a in n.names
        if not a.asname
    }
    missing = "".join(f"import {m}\n" for m in ("os", "pytest") if m not in names)
    before = imports[-1:] or (body[:1] if docstring else [])
    at = before[0].end_lineno or 0 if before else 0
    lines = source.splitlines(keepends=True)
    head = "".join(lines[:at])
    if head and not head.endswith("\n"):
        head += "\n"
    return head + missing + _GUARD + "".join(lines[at:])


def _uses_ruff(project_dir: Path) -> bool:
    if any((project_dir / f).is_file() for f in ("ruff.toml", ".ruff.toml")):
        return True
    try:
        text = (project_dir / "pyproject.toml").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    return "[tool.ruff" in text


def _formats_with_ruff(project_dir: Path) -> bool:
    return any(
        "ruff format" in f.read_text(encoding="utf-8", errors="ignore")
        for f in (project_dir / ".github" / "workflows").glob("*.y*ml")
        if f.is_file()
    )


def _ruff(project_dir: Path, rel: str, source: str, *args: str) -> str:
    """ruff over stdin: the project's config applies, and no file is written."""
    done = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [
            *(sys.executable, "-m", "ruff", *args, "--no-cache"),
            *("--stdin-filename", str(project_dir / rel), "-"),
        ],
        cwd=project_dir,
        env=child_env(),
        input=source,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if done.returncode not in (0, 1) or not done.stdout.strip():
        _log.warning("ruff could not process %s: %s", rel, done.stderr.strip()[-300:])
        return source
    if done.returncode == 1:
        _log.warning("%s still breaks the project's lint rules", rel)
    return done.stdout


def commit_ready(project_dir: Path, rel: str, source: str) -> str:
    """The copy of a generated test to commit; ``source`` itself when this fails."""
    if not rel.endswith(".py"):
        return source
    try:
        ready = _skip_without_app(source)
        if _uses_ruff(project_dir):
            ready = _ruff(project_dir, rel, ready, "check", "--fix")
            if _formats_with_ruff(project_dir):
                ready = _ruff(project_dir, rel, ready, "format")
        ast.parse(ready)
    except (OSError, SyntaxError, ValueError, subprocess.SubprocessError) as exc:
        _log.warning("%s is committed as it was generated: %s", rel, exc)
        return source
    return ready
