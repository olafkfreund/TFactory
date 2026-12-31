"""Git writer — Task 8 (#9) commit 4.

Commits a set of test files onto AIFactory's feature branch. Used by
the Triager (commit 5) after dedup + rank produces the accepted +
flagged set.

Design principles:
  - **Dry-run first.** Default ``dry_run=True`` returns the exact
    argv sequences without invoking subprocess — safe for the test
    suite + CI.
  - **No remote push.** Per CLAUDE.md: "NO automatic pushes to GitHub
    - user controls when to push". This module only writes + commits
    locally; pushing is the operator's call.
  - **Injected runner_fn.** Tests pass a recorder; commit-5 wiring
    passes a thin subprocess.run wrapper.
  - **Path safety.** Every file path is validated against escape
    attempts (``..``) and absolute paths before being touched.

The git workflow this module orchestrates:

  1. git -C <repo> rev-parse --verify <branch>      (branch exists?)
  2. git -C <repo> checkout <branch>                 (switch to it)
  3. write files to disk                              (local I/O)
  4. git -C <repo> add -- <file1> <file2> ...        (stage)
  5. git -C <repo> commit -m "<msg>" --no-verify=false (commit)
  6. git -C <repo> rev-parse HEAD                    (capture new sha)
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from agents.source_identity import check_push_target
from core.child_env import GITHUB_KEEP, git_env, merge_driver_pins
from tools.git_retry import retry_network

# Remote git needs the gh token and, for ssh origins, the agent socket.
_REMOTE_KEEP = (*GITHUB_KEEP, "SSH_AUTH_SOCK")

# Only with TFACTORY_TRIAGER_GIT_SIGN: the variables gpg / ssh signing needs.
_SIGN_KEEP = ("GNUPGHOME", "GPG_TTY", "GPG_AGENT_INFO", "SSH_AUTH_SOCK")

_REMOTE_PINS = (
    "-c",
    "core.gitProxy=",
    "-c",
    "remote.origin.uploadpack=git-upload-pack",
    "-c",
    "remote.origin.receivepack=git-receive-pack",
)


def _sign_enabled() -> bool:
    """Opt-in GPG-signed commits via TFACTORY_TRIAGER_GIT_SIGN (#242)."""
    return (os.environ.get("TFACTORY_TRIAGER_GIT_SIGN") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


class GitWriterError(Exception):
    """Raised for fatal git-writer failures (path validation,
    branch missing, etc.)."""


class _SubprocessResultLike(Protocol):
    """Duck-type for subprocess.CompletedProcess."""

    @property
    def returncode(self) -> int: ...
    @property
    def stdout(self) -> str: ...
    @property
    def stderr(self) -> str: ...


# ─── Data shapes ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class GitWriteRequest:
    """One git-write operation.

    Args:
        repo_dir: Absolute path to the git repo (AIFactory's feature
            branch worktree).
        branch: Branch to commit on. Must already exist locally.
        files: Sequence of ``(relative_path, contents)`` tuples. Each
            relative_path is interpreted relative to ``repo_dir`` and
            must NOT contain ``..`` segments or be absolute.
        commit_msg: Single-line commit message. Multi-line acceptable
            but the first line should be ≤72 chars.
        author_name / author_email: optional. If both provided, passed
            via ``--author``. If absent, uses the repo's git config.
    """

    repo_dir: Path
    branch: str
    files: tuple[tuple[str, str], ...] = field(default_factory=tuple)
    commit_msg: str = ""
    author_name: str | None = None
    author_email: str | None = None
    # The recorded ``host/path`` a push may reach (#1825); None refuses a push.
    expected_origin: str | None = None


@dataclass(frozen=True)
class GitWriteResult:
    """Outcome of a write_tests_to_branch call.

    Args:
        ok: True if the commit landed (or if dry-run completed
            cleanly).
        dry_run: Whether this was a dry-run.
        committed_paths: The relative paths the commit included.
        commit_sha: The new HEAD sha (real-run only; empty for
            dry-run).
        argv_log: List of argv sequences in invocation order.
            Includes BOTH real-run and dry-run for full traceability.
        error: Human-readable error if ok=False.
    """

    ok: bool = True
    dry_run: bool = True
    committed_paths: tuple[str, ...] = field(default_factory=tuple)
    commit_sha: str = ""
    argv_log: tuple[tuple[str, ...], ...] = field(default_factory=tuple)
    error: str = ""
    # True when the branch already held these files, so no commit was made.
    unchanged: bool = False


# ─── Path validation ────────────────────────────────────────────────────


def _validate_relative_path(rel_path: str) -> Path:
    """Validate that ``rel_path`` is safe to write under repo_dir.

    Rules:
      - Must NOT be empty.
      - Must NOT be absolute.
      - Must NOT contain ``..`` segments (no parent escapes).
      - Must NOT start with a ``/``.
      - Must NOT contain a ``.git`` segment.

    Returns the path as a PurePath. Raises GitWriterError on violation.
    """
    if not rel_path:
        raise GitWriterError("empty file path")
    p = Path(rel_path)
    if p.is_absolute():
        raise GitWriterError(f"absolute path not allowed: {rel_path!r}")
    if any(part == ".." for part in p.parts):
        raise GitWriterError(f"path escape via '..' not allowed: {rel_path!r}")
    # Here, not at the write, so a dry run refuses it too.
    if any(part.lower() == ".git" for part in p.parts):
        raise GitWriterError(f"path inside .git not allowed: {rel_path!r}")
    return p


# ─── Subprocess seam (real implementation lives in commit 5) ────────────


def _default_runner_fn(
    argv: list[str],
    *,
    cwd: Path,
    stdin: str | None = None,
    env: dict[str, str] | None = None,
) -> _SubprocessResultLike:
    """Default runner_fn that ACTUALLY shells out. Only used outside
    tests; commit 5's wiring passes this through unchanged."""
    import subprocess

    return subprocess.run(
        argv,
        cwd=str(cwd),
        input=stdin if stdin is not None else None,
        capture_output=True,
        text=True,
        errors="surrogateescape",
        check=False,
        env=env,
    )


def _run(
    runner: Callable[..., _SubprocessResultLike],
    argv: tuple[str, ...] | list[str],
    cwd: Path,
    *,
    keep: tuple[str, ...] = (),
) -> _SubprocessResultLike:
    if _sign_enabled():  # the allowlist drops these, which breaks gpg/ssh signing
        keep = (*keep, *_SIGN_KEEP)
    return runner(list(argv), cwd=cwd, env=git_env(keep=keep))


def _write_pins(runner: Callable[..., _SubprocessResultLike], cwd: Path) -> list[str]:
    def probe(argv: list[str]) -> tuple[int, str]:
        result = _run(runner, argv, cwd)
        return result.returncode, result.stdout

    return merge_driver_pins(cwd, run=probe, baseline=True)


def _pinned(argv: tuple[str, ...] | list[str], pins: list[str]) -> list[str]:
    return [*argv[:3], *pins, *argv[3:]]


def _commit_pin(runner: Callable[..., _SubprocessResultLike], cwd: Path) -> list[str]:
    if not _sign_enabled():
        return ["-c", "commit.gpgSign=false"]
    result = _run(
        runner,
        ["git", "-C", str(cwd), "config", "--global", "--get", "gpg.program"],
        cwd,
    )
    program = (result.stdout or "").strip() if result.returncode == 0 else ""
    return ["-c", f"gpg.program={program or 'gpg'}"]


def _resolve_branch(  # noqa: PLR0913 - one more pin list than the call is worth a type
    request: GitWriteRequest,
    *,
    push: bool,
    dry_run: bool,
    runner: Callable[..., _SubprocessResultLike],
    argv_log: list[tuple[str, ...]],
    pins: list[str],
) -> GitWriteResult | None:
    """Get the clone onto ``request.branch``. Returns an error result on failure,
    else None (having appended argvs + run them). See write_tests_to_branch."""
    if push:
        # #723: the verify Job's clone sits at a detached FETCH_HEAD, so fetch the
        # branch and check FETCH_HEAD out detached (#1598: a named checkout is refused
        # when the project clone holds the branch); we push HEAD:refs/heads/<branch>.
        fetch_argv = (
            "git",
            "-C",
            str(request.repo_dir),
            "fetch",
            "--no-tags",
            "origin",
            request.branch,
        )
        argv_log.append(fetch_argv)
        if not dry_run:
            check_push_target(request.repo_dir, request.expected_origin)
            res = retry_network(
                lambda: _run(
                    runner,
                    _pinned(fetch_argv, list(_REMOTE_PINS)),
                    request.repo_dir,
                    keep=_REMOTE_KEEP,
                )
            )
            if res.returncode != 0:
                return GitWriteResult(
                    ok=False,
                    dry_run=False,
                    argv_log=tuple(argv_log),
                    error=f"fetch origin {request.branch!r} failed: "
                    f"{(res.stderr or '').strip()[:200]}",
                )
        checkout_argv: tuple[str, ...] = (
            "git",
            "-C",
            str(request.repo_dir),
            "checkout",
            "--detach",
            "FETCH_HEAD",
        )
    else:
        verify_argv = (
            "git",
            "-C",
            str(request.repo_dir),
            "rev-parse",
            "--verify",
            request.branch,
        )
        argv_log.append(verify_argv)
        if not dry_run:
            res = _run(runner, verify_argv, request.repo_dir)
            if res.returncode != 0:
                return GitWriteResult(
                    ok=False,
                    dry_run=False,
                    argv_log=tuple(argv_log),
                    error=f"branch {request.branch!r} not found: "
                    f"{(res.stderr or '').strip()[:200]}",
                )
        checkout_argv = ("git", "-C", str(request.repo_dir), "checkout", request.branch)
    argv_log.append(checkout_argv)
    if not dry_run:
        res = _run(runner, _pinned(checkout_argv, pins), request.repo_dir)
        if res.returncode != 0:
            return GitWriteResult(
                ok=False,
                dry_run=False,
                argv_log=tuple(argv_log),
                error=f"checkout {request.branch!r} failed: "
                f"{(res.stderr or '').strip()[:200]}",
            )
    return None


# ─── Public entrypoint ──────────────────────────────────────────────────


def _commit_argv(request: GitWriteRequest) -> list[str]:
    """The ``git commit`` argv for this request."""
    argv = [
        "git",
        "-C",
        str(request.repo_dir),
        "commit",
        "-m",
        request.commit_msg or "tfactory: add generated tests",
    ]
    # Optional GPG-signed commits (#242). Opt-in: the signing key must be
    # configured in the repo/global git config (user.signingkey + gpg.program).
    if _sign_enabled():
        argv.append("-S")
    if request.author_name and request.author_email:
        argv += [
            "--author",
            f"{request.author_name} <{request.author_email}>",
        ]
    return argv


def _write_files(
    repo_dir: Path, validated: list[tuple[Path, str]], written: list[str]
) -> str:
    """Write each file below ``repo_dir``, naming it in ``written``.

    Returns the refusal for the first unsafe path, or "" when all were written.
    """
    for rel, contents in validated:
        abs_path = repo_dir / rel
        # A symlink on the branch can lead the write out, or into .git.
        # Not resolve(): from 3.13 it returns a symlink loop unchanged.
        below_repo = (abs_path, *abs_path.parents)[: len(rel.parts)]
        if any(part.is_symlink() for part in below_repo):
            return f"path is a symlink or inside .git: {str(rel)!r}"
        abs_path.parent.mkdir(parents=True, exist_ok=True)
        abs_path.write_text(contents, encoding="utf-8")
        written.append(str(rel))
    return ""


def write_tests_to_branch(
    request: GitWriteRequest,
    *,
    dry_run: bool = True,
    runner_fn: Callable[..., _SubprocessResultLike] | None = None,
    push: bool = False,
) -> GitWriteResult:
    """Write + commit ``request.files`` onto ``request.branch``.

    Args:
        request: GitWriteRequest describing the operation.
        dry_run: If True (default), only assemble the argv sequences
            and return them in the result; no subprocess invocations,
            no files written. Tests + CI run with dry_run=True.
        runner_fn: Subprocess seam. Default uses real subprocess.run.
            Tests inject a recorder.
        push: SCOPED override of the no-auto-push default (#723). When True,
            the branch is FETCHED and ``checkout -B``'d (so an ephemeral verify
            Job whose clone sits at a detached FETCH_HEAD still resolves the
            feature branch) and the commit is PUSHED to ``origin/<branch>`` — so
            the accepted tests actually land on the PR. Off by default; the
            Triager opts in only when ``TFACTORY_TRIAGER_GIT_WRITE`` is set, so
            the "user controls when to push" rule holds everywhere else.

    Returns:
        GitWriteResult capturing what was (or would have been) done.
    """
    runner = runner_fn or _default_runner_fn
    argv_log: list[tuple[str, ...]] = []

    # 1. Pre-flight validation (path safety + repo existence).
    if not dry_run and not request.repo_dir.exists():
        return GitWriteResult(
            ok=False,
            dry_run=False,
            error=f"repo_dir does not exist: {request.repo_dir}",
        )
    try:
        validated = [
            (_validate_relative_path(rp), contents) for rp, contents in request.files
        ]
    except GitWriterError as exc:
        return GitWriteResult(
            ok=False,
            dry_run=dry_run,
            error=str(exc),
        )

    try:
        pins = _write_pins(runner, request.repo_dir) if not dry_run else []
    except RuntimeError as exc:
        return GitWriteResult(ok=False, dry_run=False, error=str(exc))

    # 2-3. Resolve + checkout the target branch (fetch + `checkout -B` on the
    # push path; verify + checkout on the local-only path). See _resolve_branch.
    branch_err = _resolve_branch(
        request, push=push, dry_run=dry_run, runner=runner, argv_log=argv_log, pins=pins
    )
    if branch_err is not None:
        return branch_err

    # 4. Write files. (Dry-run: skip; record paths only.)
    committed_paths: list[str] = []
    unchanged = False
    if not dry_run:
        error = _write_files(request.repo_dir, validated, committed_paths)
        if error:
            return GitWriteResult(
                ok=False, dry_run=False, argv_log=tuple(argv_log), error=error
            )
    else:
        committed_paths = [str(rel) for rel, _ in validated]

    if not committed_paths:
        # Nothing to commit — empty request. Return success-with-no-op.
        return GitWriteResult(
            ok=True,
            dry_run=dry_run,
            argv_log=tuple(argv_log),
            committed_paths=(),
        )

    # 5. git add.
    add_argv = (
        "git",
        "-C",
        str(request.repo_dir),
        "add",
        "--",
        *committed_paths,
    )
    argv_log.append(add_argv)
    if not dry_run:
        res = _run(runner, _pinned(add_argv, pins), request.repo_dir)
        if res.returncode != 0:
            return GitWriteResult(
                ok=False,
                dry_run=False,
                argv_log=tuple(argv_log),
                error=f"git add failed: {(res.stderr or '').strip()[:200]}",
            )

    # 6. git commit.
    commit_argv = _commit_argv(request)
    argv_log.append(tuple(commit_argv))
    if not dry_run:
        res = _run(
            runner,
            _pinned(commit_argv, [*pins, *_commit_pin(runner, request.repo_dir)]),
            request.repo_dir,
        )
        if res.returncode != 0:
            # Nothing staged means the branch already has these files.
            staged = ["git", "-C", str(request.repo_dir), "diff", "--cached"]
            staged += ["--quiet", "--no-ext-diff", "--no-textconv"]
            unchanged = (
                _run(runner, _pinned(staged, pins), request.repo_dir).returncode == 0
            )
            if not unchanged:
                why = (res.stderr or res.stdout or "").strip()[:200]
                return GitWriteResult(
                    ok=False,
                    dry_run=False,
                    argv_log=tuple(argv_log),
                    error=f"git commit failed: {why}",
                )

    # 7. Push to origin (#723, scoped override — only when asked). Without this
    # the commit is local to the ephemeral verify Job and vanishes with it; the
    # accepted tests never reach the PR. Gated by the Triager's opt-in flag.
    # Unchanged means the fetched tip already has the files: nothing to push.
    if push and not unchanged:
        # Authenticate the push via gh's credential helper (scoped to this one
        # command, no global git-config mutation). gh reads the token from its
        # own env (GH_TOKEN/GITHUB_TOKEN) — the same credential the pr_comment
        # path already uses — so no secret ever touches argv (cf. env-not-argv).
        # Without this, `git push` over the plain https origin has no credential
        # helper and dies non-interactively: "could not read Username".
        push_argv = (
            "git",
            "-C",
            str(request.repo_dir),
            "-c",
            "credential.https://github.com.helper=!gh auth git-credential",
            "push",
            "origin",
            f"HEAD:refs/heads/{request.branch}",
        )
        argv_log.append(push_argv)
        if not dry_run:
            # Again: everything since the fetch could have moved the remote.
            check_push_target(request.repo_dir, request.expected_origin)
            res = retry_network(
                lambda: _run(
                    runner,
                    _pinned(push_argv, list(_REMOTE_PINS)),
                    request.repo_dir,
                    keep=_REMOTE_KEEP,
                )
            )
            if res.returncode != 0:
                return GitWriteResult(
                    ok=False,
                    dry_run=False,
                    argv_log=tuple(argv_log),
                    error=f"git push failed: {(res.stderr or '').strip()[:200]}",
                )

    # 8. Capture new HEAD sha.
    sha = ""
    rev_parse_argv = (
        "git",
        "-C",
        str(request.repo_dir),
        "rev-parse",
        "HEAD",
    )
    argv_log.append(rev_parse_argv)
    if not dry_run:
        res = _run(runner, rev_parse_argv, request.repo_dir)
        if res.returncode == 0:
            sha = (res.stdout or "").strip()

    return GitWriteResult(
        ok=True,
        dry_run=dry_run,
        committed_paths=tuple(committed_paths),
        commit_sha=sha,
        argv_log=tuple(argv_log),
        unchanged=unchanged,
    )


def write_paths_to_branch(
    repo_dir: Path,
    paths: list[str],
    branch: str,
    message: str,
    *,
    dry_run: bool = True,
    runner_fn: Callable[..., _SubprocessResultLike] | None = None,
) -> GitWriteResult:
    """Commit already-on-disk ``paths`` (relative to ``repo_dir``) onto ``branch``.

    Generalises :func:`write_tests_to_branch` (which writes *file contents*) to
    commit an arbitrary artifact directory — e.g. a Visual Inspection's
    ``automated-test/<run>/`` folder (#170 / P4). Same **dry-run-first** contract:
    ``dry_run=True`` (default) only assembles + returns the argv sequences; no
    subprocess, no commit. The branch is created-or-reset with ``checkout -B``.
    """
    runner = runner_fn or _default_runner_fn
    argv_log: list[tuple[str, ...]] = []
    repo_dir = Path(repo_dir)

    if not dry_run and not repo_dir.exists():
        return GitWriteResult(
            ok=False, dry_run=False, error=f"repo_dir does not exist: {repo_dir}"
        )
    try:
        rels = [str(_validate_relative_path(p)) for p in paths]
    except GitWriterError as exc:
        return GitWriteResult(ok=False, dry_run=dry_run, error=str(exc))
    if not rels:
        return GitWriteResult(ok=False, dry_run=dry_run, error="no paths to commit")

    try:
        pins = _write_pins(runner, repo_dir) if not dry_run else []
    except RuntimeError as exc:
        return GitWriteResult(ok=False, dry_run=False, error=str(exc))

    steps = [
        ("git", "-C", str(repo_dir), "checkout", "-B", branch),
        ("git", "-C", str(repo_dir), "add", "--", *rels),
        ("git", "-C", str(repo_dir), "commit", "--no-verify", "-m", message),
    ]
    for argv in steps:
        argv_log.append(argv)
        if not dry_run:
            command = _pinned(argv, pins)
            if argv[3] == "commit":
                command = _pinned(argv, [*pins, *_commit_pin(runner, repo_dir)])
                if _sign_enabled():
                    command.append("-S")
            res = _run(runner, command, repo_dir)
            if res.returncode != 0:
                return GitWriteResult(
                    ok=False,
                    dry_run=False,
                    argv_log=tuple(argv_log),
                    error=f"{argv[3]} failed: {(res.stderr or '').strip()[:200]}",
                )

    sha_argv = ("git", "-C", str(repo_dir), "rev-parse", "HEAD")
    argv_log.append(sha_argv)
    sha = ""
    if not dry_run:
        res = _run(runner, sha_argv, repo_dir)
        sha = (res.stdout or "").strip()

    return GitWriteResult(
        ok=True,
        dry_run=dry_run,
        committed_paths=tuple(rels),
        commit_sha=sha,
        argv_log=tuple(argv_log),
    )
