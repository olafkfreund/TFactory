"""Format the Rust and Go tests TFactory adds, before they run (#2072).

The formatter never sees the project. A short Nix Job gets a throwaway folder
with TFactory's own flake, the test files and, for Rust, the project's
``rustfmt.toml``; it prints each formatted file, and the bytes are written to the
spec dir and to the staged copy, so what runs is what is committed. A failure
keeps the file as it is and is recorded in ``status.json`` ``unformatted_tests``.
"""

from __future__ import annotations

import base64
import logging
import os
import re
import shutil
import tempfile
import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, NamedTuple

from agents import nix_env
from agents.workspace_status import read_status, write_status_patch
from tools.runners.nix_provisioner import generate_flake, generate_lock

_log = logging.getLogger(__name__)

_MAX_SETTINGS = 65536  # bytes of a Cargo.toml or rustfmt.toml we will read
_EDITIONS = ("2015", "2018", "2021", "2024")
_RUSTFMT_TOML = (".rustfmt.toml", "rustfmt.toml")  # rustfmt's own order
_EXEMPT = (
    b"# Written by TFactory. The project's style rules do not apply to this file.\n",
    b"# ruff: noqa: PGH004\n",  # a rule against the next line
    b"# ruff: noqa\n",
    b"# fmt: off\n",
)
_FIRST_RE = re.compile(rb"#!|#.*coding[:=]")
_RESULT_RE = re.compile(r"(?m)^__TF_FMT_FILE=(\d+) ([A-Za-z0-9+/=]+)$")


class _Test(NamedTuple):
    rel: str  # in the spec dir; what the triager commits
    source: Path
    staged: Path  # in the checkout; what runs


def _own(root: Path, rel: str) -> Path | None:
    """The regular file at ``rel``, unless it is a link or leaves ``root``."""
    path = root / rel
    inside = path.resolve().is_relative_to(root.resolve())
    return path if inside and path.is_file() and not path.is_symlink() else None


def _placed_tests(  # noqa: PLR0913 - what to format, and where
    spec_dir: Path,
    project_dir: Path,
    suffix: str,
    subtasks: Iterable[Mapping[str, Any]],
    placed: Mapping[str, str],
    created: set[Path],
) -> tuple[list[_Test], dict[str, str]]:
    """The staged tests this run created, and why each other one is left alone."""
    found: list[_Test] = []
    kept: dict[str, str] = {}
    for st in subtasks:
        for name in st.get("files_to_create") or []:
            rel = Path(name).as_posix()
            if not rel.endswith(suffix) or rel not in placed:
                continue
            source = _own(spec_dir, rel)
            staged = _own(Path(project_dir), placed[rel])
            if not (source and staged):
                kept[rel] = "not a regular file inside its folder (a link?)"
                continue
            # What was there before the run is the project's, also with our text.
            if staged.resolve() in created:
                found.append(_Test(rel, source, staged))
            else:
                kept[rel] = "this run did not create the file in the checkout"
    return found, kept


def _setting(root: Path, path: Path) -> str:
    """The text of a project settings file: regular, inside ``root`` and small."""
    rel = path.relative_to(root).as_posix()
    if not _own(root, rel) or path.stat().st_size > _MAX_SETTINGS:
        raise ValueError(f"{rel} is not a small regular file of the project")
    return path.read_text(encoding="utf-8")


def _edition(root: Path, test: Path) -> str:
    """The edition of the crate that holds ``test``, as cargo reads it."""
    value: object = None
    inherited = False
    for folder in test.parents:
        manifest = folder / "Cargo.toml"
        if manifest.is_file():
            data = tomllib.loads(_setting(root, manifest))
            if not inherited and "package" in data:
                value = data["package"].get("edition", "2015")
                if value != {"workspace": True}:
                    break
                inherited, value = True, None
            if inherited and "workspace" in data:
                value = data["workspace"].get("package", {}).get("edition")
                break
        if folder == root:
            break
    if value not in _EDITIONS:
        raise ValueError("no Cargo.toml gives a known edition")
    return str(value)


def _rustfmt_toml(root: Path, test: Path) -> Path | None:
    for folder in test.parents:
        for name in _RUSTFMT_TOML:
            if (folder / name).exists() or (folder / name).is_symlink():
                return folder / name
        if folder == root:
            break
    return None


def _command(root: Path, work: Path, n: int, test: _Test) -> str:
    """Copy what file ``n`` needs into ``work``; the shell line that formats it."""
    given = f"in/{n}{test.staged.suffix}"
    (work / "in").mkdir(exist_ok=True)
    shutil.copyfile(test.staged, work / given)
    if test.staged.suffix == ".go":
        tool = "gofmt"
    else:
        # On stdin rustfmt does not follow `mod x;` to files it was not given.
        tool = f"rustfmt --edition {_edition(root, test.staged)}"
        if toml := _rustfmt_toml(root, test.staged):
            (work / f"cfg/{n}").mkdir(parents=True)
            text = _setting(root, toml)
            (work / f"cfg/{n}" / toml.name).write_text(text, encoding="utf-8")
            tool += f" --config-path cfg/{n}"
        # After the project's config: one text staged, tested and committed.
        tool += " --config newline_style=Unix"
    return f'{tool} < {given} > out && echo "__TF_FMT_FILE={n} $(base64 -w0 out)"\n'


def _environment(language: str) -> dict[str, Any]:
    """TFactory's own toolchain: never the contract's or the project's."""
    if language == "go":
        return {"language": "go"}  # pkgs.go has gofmt
    return {"language": "rust", "system_packages": ["rustfmt"]}


def _run_job(work: Path, language: str, commands: str) -> str:
    sandbox = nix_env.nix_runner_from_env()
    if sandbox is None:
        raise RuntimeError("no Nix sandbox is configured")
    mount = nix_env._NIX_MOUNT
    (work / "flake.nix").write_text(
        generate_flake(_environment(language)), encoding="utf-8"
    )
    if lock := generate_lock():
        (work / "flake.lock").write_text(lock, encoding="utf-8")
    (work / nix_env._JOB_SCRIPT).write_text(
        # `true`: one file that does not format must not fail the others.
        f"#!/usr/bin/env bash\nset +e\ncd {mount} || exit 1\n{commands}true\n",
        encoding="utf-8",
    )
    job = (
        f"nix develop path:{mount}#default --command bash {mount}/{nix_env._JOB_SCRIPT}"
    )
    res = sandbox.run([job], workdir=str(work), timeout=600)
    if res.returncode:
        raise RuntimeError(f"the formatter job failed (exit {res.returncode})")
    return res.stdout or ""


def _install(test: _Test, new: bytes) -> None:
    """Put ``new`` in both copies, or leave both as they were."""
    targets = (test.source, test.staged)
    spare: list[Path] = []

    def beside(path: Path) -> Path:
        handle, name = tempfile.mkstemp(prefix=".tf_fmt-", dir=path.parent)
        os.close(handle)
        spare.append(Path(name))
        return spare[-1]

    done: list[tuple[Path, Path]] = []  # (copy of the original, target)
    try:
        # Originals and replacements are all written before any is replaced.
        ready = []
        for path in targets:
            before, after = beside(path), beside(path)
            shutil.copy2(path, before)
            after.write_bytes(new)
            shutil.copymode(path, after)
            ready.append((before, after, path))
        for before, after, path in ready:
            after.replace(path)
            done.append((before, path))
    except OSError:
        for before, path in done:  # a rename also restores a read-only file
            before.replace(path)
        raise
    finally:
        for temp in spare:
            temp.unlink(missing_ok=True)


def _format(project_dir: Path, language: str, tests: list[_Test]) -> dict[str, str]:
    """Format ``tests`` in one Job; ``{rel: why}`` for each file left as it was."""
    root = Path(project_dir).resolve()
    failed: dict[str, str] = {}
    with tempfile.TemporaryDirectory(prefix="tf_fmt-") as folder:
        work = Path(folder)
        commands: dict[int, str] = {}
        for n, test in enumerate(tests):
            try:
                commands[n] = _command(root, work, n, test)
            except (OSError, ValueError, AttributeError) as exc:
                failed[test.rel] = " ".join(str(exc).split())[:200]
        if not commands:
            return failed
        output = _run_job(work, language, "".join(commands.values()))
    done = dict(_RESULT_RE.findall(output))
    for n in commands:
        test = tests[n]
        try:
            new = base64.b64decode(done.get(str(n), ""), validate=True)
            if not new:
                raise ValueError("the formatter failed or is missing")
            new.decode("utf-8")
            _install(test, new)
        except (OSError, ValueError) as exc:
            failed[test.rel] = " ".join(str(exc).split())[:200]
    return failed


def _record(spec_dir: Path, seen: set[str], failed: Mapping[str, str]) -> None:
    before = read_status(spec_dir).get("unformatted_tests") or {}
    now = {k: v for k, v in before.items() if k not in seen} | dict(failed)
    if now != before:
        write_status_patch(spec_dir, "evaluator", unformatted_tests=now)


def format_staged(  # noqa: PLR0913 - what to format, and where
    spec_dir: Path,
    project_dir: Path,
    language: str,
    subtasks: Iterable[Mapping[str, Any]],
    placed: Mapping[str, str],
    created: set[Path],
) -> None:
    """Format the staged ``language`` ("rust" or "go") tests. Never raises.

    ``placed`` is ``{spec-dir path: path it is staged at}``; only a path in
    ``created``, the run's record, is formatted. One Job per language, and none
    when there is nothing to format.
    """
    suffix = ".go" if language == "go" else ".rs"
    try:
        tests, failed = _placed_tests(
            spec_dir, project_dir, suffix, subtasks, placed, created
        )
        seen = {t.rel for t in tests} | set(failed)
        if tests:
            try:
                failed |= _format(project_dir, language, tests)
            except Exception as exc:  # noqa: BLE001 - the test is delivered as it is
                _log.warning("format: %s tests not formatted: %s", language, exc)
                why = " ".join(str(exc).split())[:200]
                failed |= {t.rel: why for t in tests}
        if seen:
            _record(spec_dir, seen, failed)
    except Exception as exc:  # noqa: BLE001 - formatting never fails a run
        _log.warning("format: %s tests not formatted: %s", language, exc)


def exempt_python(
    spec_dir: Path, project_dir: Path, subtasks: Iterable[Mapping[str, Any]]
) -> None:
    """Exempt TFactory's own Python tests from the project's style checks (#2104).

    Before they run, so what runs is what is committed. Never raises.
    """
    for name in (n for st in subtasks for n in st.get("files_to_create") or []):
        try:
            path = _own(spec_dir, name) if name.endswith(".py") else None
            # What the project already has at this path is not ours.
            if path is None or (Path(project_dir) / name).exists():
                continue
            lines = path.read_bytes().splitlines(keepends=True)
            if _EXEMPT[0] in lines:
                continue
            # A shebang and an encoding count only on the first two lines.
            top = 0
            while top < min(2, len(lines)) and _FIRST_RE.match(lines[top]):
                top += 1
            path.write_bytes(b"".join([*lines[:top], *_EXEMPT, *lines[top:]]))
        except OSError as exc:
            _log.warning("format: %s not exempted from style checks: %s", name, exc)


def report_section(spec_dir: Path, files: Iterable[str]) -> str:
    """The report's "Not formatted" section for those of ``files``, or ""."""
    unformatted = read_status(spec_dir).get("unformatted_tests") or {}
    lines = [
        f"- `{name}`: {unformatted[name]}"
        for name in dict.fromkeys(files)
        if name in unformatted
    ]
    return "## Not formatted\n\n" + "\n".join(lines) if lines else ""
