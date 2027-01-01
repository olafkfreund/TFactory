"""Format the Rust and Go tests TFactory adds, before they run (#2072).

A short Nix Job prints each formatted file; the bytes are written to the spec
dir and to the staged copy, so what runs is what is committed. A failure keeps
the file as it is and is recorded in ``status.json`` ``unformatted_tests``.
"""

from __future__ import annotations

import base64
import contextlib
import logging
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any, NamedTuple

from agents import nix_env, nix_rust_lane
from agents.nix_env import _shquote
from agents.workspace_status import read_status, write_status_patch

_log = logging.getLogger(__name__)

_COPY = "/tmp/tf_fmt"  # noqa: S108 - inside the Job container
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


def _placed_tests(
    spec_dir: Path,
    project_dir: Path,
    suffix: str,
    subtasks: Iterable[Mapping[str, Any]],
    placed: Mapping[str, str],
) -> list[_Test]:
    found = []
    for st in subtasks:
        for name in st.get("files_to_create") or []:
            rel = Path(name).as_posix()
            if not rel.endswith(suffix) or rel not in placed:
                continue
            source, staged = (
                _own(spec_dir, rel),
                _own(Path(project_dir), placed[rel]),
            )
            if source and staged:
                found.append(_Test(rel, source, staged))
    return found


def _job_script(language: str, crate: str, rels: list[str]) -> str:
    """Print each file of ``rels`` (checkout paths) formatted, base64 encoded."""
    mount = nix_env._NIX_MOUNT
    head = "#!/usr/bin/env bash\nset +e\n" + nix_env.TEST_USER_PREAMBLE
    if language == "go":  # gofmt writes to stdout and changes nothing
        return head + "".join(
            f"gofmt {_shquote(f'{mount}/{rel}')} > {_COPY}.go && "
            f'echo "__TF_FMT_FILE={n} $(base64 -w0 {_COPY}.go)"\n'
            for n, rel in enumerate(rels)
        )
    # cargo fmt reads the crate's edition and rustfmt.toml. It rewrites the whole
    # crate, so it works on a copy.
    return (
        head
        + f"rm -rf {_COPY} && cp -r {_shquote(mount)} {_COPY} "
        + f"&& cd {_shquote(f'{_COPY}/{crate}')} || exit 1\n"
        + f"export CARGO_HOME={_COPY}_cargo\n"
        + "cargo fmt 2>&1\necho __TF_FMT_EXIT=$?\n"
        + "".join(
            f'echo "__TF_FMT_FILE={n} $(base64 -w0 {_shquote(f"{_COPY}/{rel}")})"\n'
            for n, rel in enumerate(rels)
        )
    )


def _environment(spec_dir: Path, language: str) -> dict[str, Any]:
    if language == "go":
        return nix_env.go_environment(spec_dir)  # pkgs.go has gofmt
    env = nix_rust_lane.rust_environment(spec_dir)
    # rustc and cargo do not bring rustfmt with them.
    packages = [*(env.get("system_packages") or []), "rustfmt"]
    return {**env, "system_packages": packages}


def _run_job(spec_dir: Path, project_dir: Path, language: str, script: str) -> str:
    sandbox = nix_env.nix_runner_from_env()
    if sandbox is None:
        raise RuntimeError("no Nix sandbox is configured")
    plan = nix_env.materialize_flake(
        spec_dir, project_dir, env=_environment(spec_dir, language)
    )
    if plan is None:
        raise RuntimeError("no Nix environment for the formatter")
    job = Path(project_dir) / nix_env._JOB_SCRIPT
    mount = nix_env._NIX_MOUNT
    try:
        job.write_text(script, encoding="utf-8")
        command = (
            f"nix develop path:{mount}#default --command "
            f"bash {mount}/{nix_env._JOB_SCRIPT}"
        )
        res = sandbox.run([command], workdir=str(project_dir), timeout=600)
        return res.stdout or ""
    finally:
        with contextlib.suppress(OSError):
            job.unlink(missing_ok=True)
        nix_env._drop_generated_flake(plan)


def _apply(tests: list[_Test], language: str, output: str) -> dict[str, str]:
    """Write what came back; ``{rel: why}`` for each file not shown formatted."""
    done = dict(_RESULT_RE.findall(output))
    exit_code = (
        nix_env._parse_exit_marker(output, "__TF_FMT_EXIT=")
        if language == "rust"
        else 0
    )
    failed = {}
    for n, test in enumerate(tests):
        new = base64.b64decode(done.get(str(n), ""), validate=True)
        if not new:
            failed[test.rel] = "the formatter failed or is missing"
            continue
        # cargo fmt exits 1 for one broken file and still formats the others.
        if exit_code and new == test.staged.read_bytes():
            failed[test.rel] = f"cargo fmt failed (exit {exit_code})"
            continue
        new.decode("utf-8")
        test.source.write_bytes(new)
        test.staged.write_bytes(new)
    return failed


def _record(spec_dir: Path, tests: list[_Test], failed: Mapping[str, str]) -> None:
    before = read_status(spec_dir).get("unformatted_tests") or {}
    seen = {t.rel for t in tests}
    now = {k: v for k, v in before.items() if k not in seen} | dict(failed)
    if now != before:
        write_status_patch(spec_dir, "evaluator", unformatted_tests=now)


def format_staged(
    spec_dir: Path,
    project_dir: Path,
    language: str,
    subtasks: Iterable[Mapping[str, Any]],
    placed: Mapping[str, str],
) -> None:
    """Format the staged ``language`` ("rust" or "go") tests. Never raises.

    ``placed`` is ``{spec-dir path: path it is staged at}``. One Job per crate or
    Go module; none when no test of this language was staged.
    """
    suffix, find = (
        (".go", nix_env._go_module_dir)
        if language == "go"
        else (".rs", nix_rust_lane._cargo_crate_dir)
    )
    try:
        root = Path(project_dir).resolve()
        tests = _placed_tests(spec_dir, project_dir, suffix, subtasks, placed)
        groups: dict[str, list[_Test]] = {}
        for test in tests:
            crate = find(project_dir, test.staged).relative_to(root).as_posix()
            groups.setdefault(crate, []).append(test)
        failed: dict[str, str] = {}
        for crate, group in groups.items():
            rels = [t.staged.relative_to(project_dir).as_posix() for t in group]
            try:
                script = _job_script(language, crate, rels)
                output = _run_job(spec_dir, project_dir, language, script)
                failed |= _apply(group, language, output)
            except Exception as exc:  # noqa: BLE001 - the test is delivered as it is
                _log.warning("format: %s tests not formatted: %s", language, exc)
                failed |= {t.rel: " ".join(str(exc).split())[:200] for t in group}
        if tests:
            _record(spec_dir, tests, failed)
    except Exception as exc:  # noqa: BLE001 - formatting never fails a run
        _log.warning("format: %s tests not formatted: %s", language, exc)


def report_section(spec_dir: Path, files: Iterable[str]) -> str:
    """The report's "Not formatted" section for those of ``files``, or ""."""
    unformatted = read_status(spec_dir).get("unformatted_tests") or {}
    lines = [
        f"- `{name}`: {unformatted[name]}"
        for name in dict.fromkeys(files)
        if name in unformatted
    ]
    return "## Not formatted\n\n" + "\n".join(lines) if lines else ""
