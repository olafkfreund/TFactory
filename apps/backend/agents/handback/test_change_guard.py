"""Reject a correction that edits tests or test configuration without saying so (#1647).

A correction is meant to fix the code under test. When it also changes a test
file, the change must be declared with a line ``Test changed: <file> - <why>``
in the correction message or a commit message. Stdlib only; never raises.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import stat
import subprocess
import tomllib
from contextlib import ExitStack
from pathlib import Path, PurePosixPath
from typing import Any

_SHA_RE = re.compile(r"\A[0-9a-f]{7,40}\Z")
_DECL_RE = re.compile(
    r"^[ \t]*Test changed:[ \t]+(\S+)[ \t]+-[ \t]+(\S.*?)[ \t]*$", re.MULTILINE
)
# Basename patterns of assertion_manifest._TEST_GLOBS (without the "**/").
_TEST_BASENAMES = (
    "test_*.py", "*_test.py", "*.test.ts", "*.test.tsx", "*.test.js", "*.test.jsx",
    "*.spec.ts", "*.spec.tsx", "*.spec.js", "*.spec.jsx",
    "conftest.py", "pytest.ini", "tox.ini", "setup.cfg", "Makefile", ".tfactory.yml",
    "vitest.config.*", "jest.config.*",
)  # fmt: skip
_TEST_DIRS = frozenset({"tests", "test", "__tests__"})
_CONFIG_FILES = frozenset({"package.json", "pyproject.toml"})
_GIT_ENV_DROP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")


def is_test_surface(path: str) -> bool:
    """True for a test file, test directory entry, or test configuration.

    Excludes ``package.json`` and ``pyproject.toml`` (checked separately).
    """
    p = PurePosixPath(path)
    return bool(_TEST_DIRS & set(p.parts[:-1])) or any(
        fnmatch.fnmatchcase(p.name, pat) for pat in _TEST_BASENAMES
    )


def parse_declarations(text: str) -> dict[str, str]:
    """``{file: why}`` from every ``Test changed: <file> - <why>`` line."""
    return {m.group(1): m.group(2) for m in _DECL_RE.finditer(text or "")}


def _git(sut_dir: Path, *args: str) -> bytes | None:
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_DROP}
    try:
        proc = subprocess.run(  # noqa: S603
            ["git", "-C", str(sut_dir), *args],  # noqa: S607
            capture_output=True, timeout=30, check=False, shell=False, env=env,
        )  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _base_sha(spec_dir: Path) -> tuple[str | None, str | None]:
    try:
        src = json.loads(
            (spec_dir / "context" / "source.json").read_text(encoding="utf-8")
        )
    except (OSError, ValueError):
        return None, None
    if not isinstance(src, dict):
        return None, None
    for key, kind in (
        ("handback_sha", "handback"),
        ("source_sha", "handover"),
        ("sha_at_handover", "handover"),
    ):
        val = src.get(key)
        if isinstance(val, str) and _SHA_RE.match(val):
            return val, kind
    return None, None


def _section(path: str, data: bytes | None) -> Any:
    """The test-relevant part of a config, with empty settings for a missing file."""
    if path.endswith("package.json"):
        doc = json.loads(data.decode("utf-8")) if data is not None else {}
        return doc.get("scripts"), doc.get("jest")
    doc = tomllib.loads(data.decode("utf-8")) if data is not None else {}
    return doc.get("tool", {}).get("pytest")


def _worktree_config(sut_dir: Path, path: str) -> bytes | None:
    """Read a regular config without following symlinks below the checkout root."""
    relative = PurePosixPath(path)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("config path is outside the checkout")
    *parents, name = relative.parts
    try:
        with ExitStack() as stack:
            parent = os.open(sut_dir, os.O_RDONLY | os.O_DIRECTORY)
            stack.callback(os.close, parent)
            for part in parents:
                parent = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
                )
                stack.callback(os.close, parent)
            mode = os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode
            if not stat.S_ISREG(mode):
                raise ValueError("config is not a regular file")
            # Nonblocking open and fstat also cover replacement after the stat.
            fd = os.open(
                name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
            )
            stack.callback(os.close, fd)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("config is not a regular file")
            with os.fdopen(fd, "rb", closefd=False) as stream:
                return stream.read()
    except FileNotFoundError:
        return None


def _config_changed(sut_dir: Path, sha: str, path: str) -> bool:
    entry = _git(sut_dir, "--literal-pathspecs", "ls-tree", "-z", sha, "--", path)
    if entry is None:
        return True
    old = None
    if entry:
        if not entry.startswith((b"100644 blob ", b"100755 blob ")):
            return True
        old = _git(sut_dir, "show", f"{sha}:{path}")
        if old is None:
            return True
    try:
        return bool(
            _section(path, old) != _section(path, _worktree_config(sut_dir, path))
        )
    except (OSError, ValueError, AttributeError):
        return True


def _result(
    status: str,
    reason: str,
    sha: str | None = None,
    base_kind: str | None = None,
    **kw: Any,
) -> dict[str, Any]:
    return {
        "status": status, "reason": reason, "base_sha": sha,
        "base_kind": base_kind,
        "changed": [], "declared": [], "undeclared": [], **kw,
    }  # fmt: skip


def _check(spec_dir: Path, sut_dir: Path, message: str) -> dict[str, Any]:
    sha, base_kind = _base_sha(spec_dir)
    if sha is None:
        return _result("not_checked", "no handover sha")
    # -z: git otherwise quotes non-ASCII paths, which would dodge the name patterns.
    diff = _git(sut_dir, "diff", "-z", "--no-renames", "--name-only", sha)
    untracked = _git(sut_dir, "ls-files", "-z", "--others", "--exclude-standard")
    log = _git(sut_dir, "log", "--format=%B", f"{sha}..HEAD")
    if diff is None or untracked is None or log is None:
        return _result("not_checked", "git failed", sha, base_kind)
    try:
        log_text = log.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
    except UnicodeError:
        return _result("not_checked", "git failed", sha, base_kind)
    files = sorted({os.fsdecode(f) for f in (diff + untracked).split(b"\0") if f})
    changed = [
        f for f in files
        if is_test_surface(f)
        or (PurePosixPath(f).name in _CONFIG_FILES and _config_changed(sut_dir, sha, f))
    ]  # fmt: skip
    declared = parse_declarations(log_text)
    declared.update(parse_declarations(message))
    prior = _prior_declared(spec_dir)
    for k, v in prior.items():
        declared.setdefault(k, v)
    undeclared = [f for f in changed if f not in declared]
    kept = [
        {"file": f, "why": w} for f, w in declared.items() if f in changed or f in prior
    ]
    return _result(
        "rejected" if undeclared else "accepted",
        "undeclared test changes" if undeclared else "ok",
        sha, base_kind, changed=changed, declared=kept, undeclared=undeclared,
    )  # fmt: skip


def _prior_declared(spec_dir: Path) -> dict[str, str]:
    try:
        doc = json.loads(
            (spec_dir / "findings" / "test_change_guard.json").read_text("utf-8")
        )
        return {d["file"]: d["why"] for d in doc["declared"]}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def check_correction(spec_dir: Path, sut_dir: Path, message: str) -> dict[str, Any]:
    """Compare the SUT with the handback/handover baseline and write the guard report.

    Writes ``findings/test_change_guard.json``.
    """
    try:
        result = _check(Path(spec_dir), Path(sut_dir), message or "")
    except Exception as exc:  # noqa: BLE001 - the guard must never break the webhook
        result = _result("not_checked", type(exc).__name__)
    if (
        result["status"] == "not_checked"
    ):  # a git hiccup must not erase earlier declarations
        result["declared"] = [
            {"file": f, "why": w} for f, w in _prior_declared(Path(spec_dir)).items()
        ]
    try:
        out = Path(spec_dir) / "findings"
        out.mkdir(parents=True, exist_ok=True)
        (out / "test_change_guard.json").write_text(
            json.dumps(result, indent=2), encoding="utf-8"
        )
    except OSError:
        pass
    return result
