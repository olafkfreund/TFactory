"""Bind and run pytest files explicitly required by the ingested criteria."""

from __future__ import annotations

import os
import re
import subprocess
import tarfile
import tempfile
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import IO, Any

from agents import source_identity
from agents.ac_fidelity import _split_ac
from agents.task_contract import read_task_contract
from core.child_env import git_env
from spec_sources import (
    _BULLET,
    _HEADING,
    SpecSourceError,
    _outside_fences,
    parse_markdown,
    verbatim_body,
)

_REVISION = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")
_TEST_PATH = re.compile(r"(?<![\w.])[^\s`'\"<>|;(),\[\]]+\.py\b")
# The app's own Rust tests (#2059): the suite is the root crate or workspace.
CARGO_SUITE = "Cargo.toml"
# Only what the lane runs: another flag, filter or wrapper is another check.
_CARGO_COMMAND = re.compile(r"cargo test(?: --workspace)?", re.I)
# Unquoted, the words around it must show the command starts and ends there.
_CARGO_PROSE = re.compile(
    r"(?:^|[.:;,]\s+|(?<!rustup )\b(?:run|running|execute|and|then|that|with|command|"
    r"verify|confirm|ensure)\s+)"
    r"cargo\s+test(?:\s+--workspace)?"
    r"(?=\s*(?:$|[.,;:)]|(?:and|passes|succeeds|must\s+pass|exits)\b))",
    re.I,
)
_REQUIRE = re.compile(
    r"\b(?:pytest|pass(?:es|ing)?|run(?:s|ning)?|execute[sd]?)\b", re.I
)


def suite_toolchain(path: str) -> tuple[str, str]:
    """(language, framework) that runs a required suite."""
    return ("rust", "cargo-test") if path == CARGO_SUITE else ("python", "pytest")


def approved_criteria(spec_dir: Path) -> list[tuple[str, str]]:
    """Use the immutable intake, never the model's copy in test_plan.json."""
    try:
        spec = (spec_dir / "context" / "aifactory_spec.md").read_text()
    except FileNotFoundError:
        spec = ""
    try:
        texts = [ac.text for ac in parse_markdown(spec).criteria]
    except SpecSourceError:
        items = (read_task_contract(spec_dir) or {}).get("final_acceptance")
        texts = (
            [text for text in items if isinstance(text, str)]
            if isinstance(items, list)
            else []
        )

    # Intent/spec/plan documents express approved acceptance checks under Verification.
    verification_level = 0
    for line in _outside_fences((verbatim_body(spec) or spec).splitlines()):
        heading = _HEADING.match(line)
        if heading:
            level = len(line.lstrip().split(maxsplit=1)[0])
            if heading.group(1).strip().lower() == "verification":
                verification_level = level
            elif level <= verification_level:
                verification_level = 0
        elif (
            verification_level
            and (bullet := _BULLET.match(line))
            and bullet[1] not in texts
        ):
            texts.append(bullet[1])
    return [(f"AC#{i}", text) for i, text in enumerate(texts, 1)]


def _asks_cargo_test(criterion: str) -> bool:
    """A quoted command is judged whole; the rest of the text as prose."""
    if any(map(_CARGO_COMMAND.fullmatch, re.findall(r"`([^`]*)`", criterion))):
        return True
    return bool(_CARGO_PROSE.search(re.sub(r"`[^`]*`", "`", criterion)))


def required_suites(spec_dir: Path) -> dict[str, dict[str, str]]:
    refs = {}
    for ac_id, criterion in approved_criteria(spec_dir):
        if not _REQUIRE.search(criterion):
            continue
        paths = dict.fromkeys(
            p
            for p in _TEST_PATH.findall(criterion)
            if re.fullmatch(r"(?:test_.+|.+_test)\.py", PureWindowsPath(p).name)
        )
        if _asks_cargo_test(criterion):
            paths[CARGO_SUITE] = None
        for i, path in enumerate(paths, 1):
            refs[f"{ac_id.lower().replace('#', '')}-source-suite-{i}"] = {
                "ac_id": ac_id,
                "criterion": criterion,
                "path": path,
            }
    return refs


def _git(project_dir: Path, *args: str) -> bytes:
    return subprocess.run(  # noqa: S603 - git arguments are separated from options
        ["git", "--no-replace-objects", "-C", str(project_dir), *args],  # noqa: S607
        check=True,
        capture_output=True,
        timeout=30,
    ).stdout


def pinned_revision(spec_dir: Path) -> str:
    sha = source_identity.load(spec_dir).get("source_sha")
    if not isinstance(sha, str) or not _REVISION.fullmatch(sha):
        raise ValueError("source suite requires an ingested source revision")
    return sha


def validate_source_file(project_dir: Path, rel: str, sha: str) -> bytes:
    """Require a regular tracked file with a non-symlink path in this checkout."""
    path = Path(rel)
    if (
        not re.fullmatch(r"[\w./-]+", rel, re.ASCII)
        or path.is_absolute()
        or ".." in path.parts
        or rel != path.as_posix()
        or not (path.suffix == ".py" or rel == CARGO_SUITE)
        or rel.startswith("-")
    ):
        raise ValueError(f"unsafe source suite path {rel!r}")
    if _git(project_dir, "rev-parse", "HEAD").decode().strip() != sha:
        raise ValueError("source suite checkout does not match the ingested revision")
    root = project_dir.resolve()
    source = root / path
    if source.resolve() != source or not source.is_file():
        raise ValueError(f"source suite is missing or traverses a link: {rel}")
    entry = _git(project_dir, "--literal-pathspecs", "ls-tree", sha, "--", rel)
    if not entry.startswith((b"100644 blob ", b"100755 blob ")):
        raise ValueError(f"source suite is not a tracked regular file: {rel}")
    return _git(project_dir, "cat-file", "blob", f"{sha}:{rel}")


def commit_tree(repo: Path, commit: str) -> dict[str, tuple[str, str]]:
    """path -> (git mode, object id) of every entry of the commit."""
    rows = subprocess.run(  # noqa: S603 - fixed git argv, the commit is the last one
        [*exact_git(repo), "ls-tree", "-r", "-z", "--end-of-options", commit],
        check=True,
        capture_output=True,
        timeout=60,
        env=git_env(),
    ).stdout
    tree = {}
    for row in rows.split(b"\0")[:-1]:
        info, _, path = row.partition(b"\t")
        mode, _kind, oid = info.decode().split()
        tree[os.fsdecode(path)] = (mode, oid)
    return tree


def exact_git(repo: Path) -> list[str]:
    return ["git", "--no-replace-objects", "-c", "safe.directory=*", "-C", str(repo)]


def _copy_blob(reader: IO[bytes], writer: IO[bytes] | None, size: int) -> bytes:
    """Move ``size`` bytes in pieces; return them only when there is no writer."""
    kept = b""
    while size:
        piece = reader.read(min(size, 1 << 20))
        if not piece:
            raise ValueError("git stopped in the middle of a file")
        size -= len(piece)
        if writer is None:
            kept += piece
        else:
            writer.write(piece)
    return kept


def write_commit(repo: Path, commit: str, folder: Path) -> None:
    """Write the files of ``commit`` to ``folder``, byte for byte.

    Not ``git worktree`` or ``git archive``: hooks, filters and attributes change
    what those write. Git keeps no trace of the folder.
    """
    tree = commit_tree(repo, commit)
    for path in tree:
        parts = PurePosixPath(path).parts
        if path.startswith("/") or any(p == ".." or p.lower() == ".git" for p in parts):
            raise ValueError(f"unsafe path in the commit: {path!r}")
    folder.mkdir(parents=True, exist_ok=True)
    links: dict[Path, bytes] = {}
    with subprocess.Popen(  # noqa: S603 - fixed git argv, object ids on stdin
        [*exact_git(repo), "cat-file", "--batch"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        # Never fetch what a partial clone lacks: that is an error here.
        env=git_env(extra={"GIT_NO_LAZY_FETCH": "1"}),
    ) as git:
        assert git.stdin is not None and git.stdout is not None  # noqa: S101 - mypy
        for path, (mode, oid) in tree.items():
            target = folder / path
            if mode == "160000":  # a submodule: only its folder, as git does
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            git.stdin.write(f"{oid}\n".encode())
            git.stdin.flush()
            header = git.stdout.readline().split()
            if header[1:2] != [b"blob"]:
                raise ValueError(f"git cannot read {path!r} of the commit")
            if mode == "120000":
                links[target] = _copy_blob(git.stdout, None, int(header[2]))
            else:
                with target.open("xb") as out:
                    _copy_blob(git.stdout, out, int(header[2]))
                target.chmod(0o755 if mode == "100755" else 0o644)
            git.stdout.read(1)  # the newline after each object
        git.stdin.close()
    # Last, so that no file is ever written through a link.
    for target, text in links.items():
        target.symlink_to(os.fsdecode(text))
    root = folder.resolve()
    for target in links:
        if not target.resolve().is_relative_to(root):
            name = target.relative_to(folder).as_posix()
            raise ValueError(f"the symbolic link {name} leads out of the repository")


def stage_pinned_checkout(
    project_dir: Path,
    scratch: Path,
    rel: str,
    sha: str,
    *,
    exact: bool = False,
) -> None:
    """Put the tracked source and fixtures in scratch at their original paths.

    ``exact``: the bytes of the commit, without git's attributes (Factory#4091).
    """
    blob = validate_source_file(project_dir, rel, sha)
    if exact:
        write_commit(project_dir, sha, scratch)
        return
    with tempfile.TemporaryFile() as archive:
        subprocess.run(  # noqa: S603 - sha verified against HEAD
            ["git", "--no-replace-objects", "-C", str(project_dir), "archive", sha],  # noqa: S607
            stdout=archive,
            stderr=subprocess.PIPE,
            check=True,
            timeout=60,
        )
        archive.seek(0)
        with tarfile.open(fileobj=archive) as tree:
            tree.extractall(scratch, filter="data")
    if (scratch / rel).read_bytes() != blob:
        raise ValueError(f"archive did not preserve source suite {rel}")


def generated_path_conflicts(
    output: str,
    reserved: set[str],
    spec_dir: Path,
    project_dir: Path,
) -> bool:
    path = Path(output)
    return any(
        # The pytest lanes stage generated files under tests/<basename>.
        Path("tests", path.name).as_posix() == rel
        or (spec_dir / path).resolve() == (spec_dir / rel).resolve()
        or (project_dir / path).resolve() == (project_dir / rel).resolve()
        for rel in reserved
    )


def validate_suite_plan(
    spec_dir: Path,
    project_dir: Path,
    plan: dict[str, Any],
) -> dict[str, dict[str, str]]:
    """Verify the complete binding and reserve the paths before any staging."""
    refs = required_suites(spec_dir)
    reserved = {ref["path"] for ref in refs.values()}
    seen = set()
    for phase in plan.get("phases", []):
        ac_id, criterion = _split_ac(phase.get("name", ""), phase.get("phase"))
        for st in phase.get("subtasks", []):
            ref = st.get("source_suite")
            paths = [
                *(st.get("files_to_create") or []),
                *(st.get("files_to_modify") or []),
            ]
            if ref is not None or st.get("id") in refs:
                tid = st["id"]
                if (
                    tid not in refs
                    or tid in seen
                    or not isinstance(ref, dict)
                    or not isinstance(sha := ref.get("source_sha"), str)
                    or not _REVISION.fullmatch(sha)
                    or ref != dict(refs[tid], source_sha=sha)
                    or (ac_id, criterion) != (ref["ac_id"], ref["criterion"])
                    or st.get("status") != "completed"
                    or (st.get("lane"), st.get("language"), st.get("framework"))
                    != ("unit", *suite_toolchain(ref["path"]))
                    or paths
                ):
                    raise ValueError(f"invalid source suite binding for {tid!r}")
                seen.add(tid)
            elif reserved and any(
                generated_path_conflicts(p, reserved, spec_dir, project_dir)
                for p in paths
            ):
                raise ValueError(f"generated output targets a source suite: {paths}")
    if seen != refs.keys():
        raise ValueError("test plan omitted a required source suite")
    return refs
