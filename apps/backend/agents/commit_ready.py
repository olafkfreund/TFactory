"""Make a generated test ready for the project's own test and lint run (#2041).

TFactory runs an api test with the app started for it. In the project's CI nobody
starts the app, and the project's lint rules cover the new files too.
"""

from __future__ import annotations

import ast
import json
import logging
import re
import subprocess
import sys
from functools import partial
from pathlib import Path

from agents.nix_env import _reads_target_url
from core.child_env import child_env

_log = logging.getLogger(__name__)

_OWN_IMPORTS = ("import os", "import pytest")

_REASON = "needs the running app: set TFACTORY_TARGET_URL"
_GUARD = f"""import os

import pytest

if not os.environ.get("TFACTORY_TARGET_URL"):
    pytest.skip(
        "{_REASON}", allow_module_level=True
    )

"""


def _skip_without_app(source: str) -> str:
    """``source`` with a module-level skip at its top, if it calls the app.

    Before the other imports: the project may not have the test's HTTP client.
    """
    if _REASON in source or not _reads_target_url(source):
        return source
    body = ast.parse(source).body
    docstring = bool(body) and ast.get_docstring(ast.Module(body, [])) is not None
    at = (body[0].end_lineno or 0) if docstring else 0
    for node in body[docstring:]:
        if not (isinstance(node, ast.ImportFrom) and node.module == "__future__"):
            break
        at = node.end_lineno or at
    # The guard imports these two itself.
    again = {
        node.lineno
        for node in body
        if isinstance(node, ast.Import) and ast.unparse(node) in _OWN_IMPORTS
    }
    lines = source.splitlines(keepends=True)
    head = "".join(lines[:at])
    rest = [line for i, line in enumerate(lines[at:], at + 1) if i not in again]
    return (head.rstrip("\n") + "\n\n" if head else "") + _GUARD + "".join(rest)


def _workflows(project_dir: Path) -> str:
    return "".join(
        f.read_text(encoding="utf-8", errors="ignore")
        for f in (project_dir / ".github" / "workflows").glob("*.y*ml")
        if f.is_file()
    )


def _uses_ruff(project_dir: Path) -> bool:
    if any((project_dir / f).is_file() for f in ("ruff.toml", ".ruff.toml")):
        return True
    pyproject = project_dir / "pyproject.toml"
    if pyproject.is_file() and "[tool.ruff" in pyproject.read_text(
        encoding="utf-8", errors="ignore"
    ):
        return True
    hooks = project_dir / ".pre-commit-config.yaml"
    if hooks.is_file() and "ruff" in hooks.read_text(encoding="utf-8", errors="ignore"):
        return True
    return "ruff check" in _workflows(project_dir)


def _ruff(project_dir: Path, rel: str, source: str, *args: str) -> str:
    """ruff over stdin: the project's config applies, and no file is written.

    ``-I``: a ``ruff.py`` in the project must not run here.
    """
    done = subprocess.run(  # noqa: S603 - fixed argv, no shell
        [
            *(sys.executable, "-I", "-m", "ruff", *args, "--no-cache"),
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


# What no safe fix solves, or only a newer ruff than ours reports (#2104). At the end,
# where ruff reads it too: a shebang, an encoding and every line number stay.
_NOT_LINTED = """


# TFactory wrote this test: the project's lint rules do not apply to it.
# ruff: noqa: PGH004
# ruff: noqa
"""


def _linted(project_dir: Path, rel: str, source: str) -> str:
    if not _uses_ruff(project_dir):
        return source
    # Safe fixes only, whatever the project's config says: the test is judged already.
    ready = _ruff(project_dir, rel, source, "check", "--fix", "--no-unsafe-fixes")
    if "ruff format" in _workflows(project_dir):
        ready = _ruff(project_dir, rel, ready, "format")
    if ready.endswith(_NOT_LINTED):
        return ready
    return ready.rstrip("\n") + _NOT_LINTED


_PLAYWRIGHT_RE = re.compile(
    r"""\b(?:from|import|require)\s*\(?\s*['"`]@playwright/test['"`]"""
)


def cannot_load(project_dir: Path, rel: str, source: str) -> str | None:
    """Why the project's own test run cannot load this test, or None (#2050).

    A Playwright spec committed into a project that does not depend on Playwright
    breaks its ``npm test``. No package.json: not a node project, nothing to break.
    """
    lines = source.splitlines()
    code = "\n".join(x for x in lines if not x.lstrip().startswith(("//", "*")))
    if not _PLAYWRIGHT_RE.search(code):
        return None
    root = project_dir.resolve()
    manifests = [
        d / "package.json"
        for d in (root / rel).parents
        if d.is_relative_to(root) and (d / "package.json").is_file()
    ]
    for manifest in manifests:
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
            listed = {**data.get("dependencies", {}), **data.get("devDependencies", {})}
        except (OSError, ValueError, TypeError, AttributeError):
            return None
        if "@playwright/test" in listed:
            return None
    if not manifests:
        return None
    return "package.json does not list @playwright/test"


def commit_ready(project_dir: Path, rel: str, source: str) -> str:
    """The copy of a generated test to commit; a step that fails is left out."""
    if not rel.endswith(".py"):
        return source
    ready = source
    for step in (_skip_without_app, partial(_linted, project_dir, rel)):
        try:
            result = step(ready)
            ast.parse(result)
            ready = result
        except (OSError, SyntaxError, ValueError, subprocess.SubprocessError) as exc:
            _log.warning("%s: a step before the commit failed: %s", rel, exc)
    return ready
