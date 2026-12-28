"""Tests for the git writer — Task 8 (#9) commit 4.

Default mode is ``dry_run=True`` so no test ever shells out to real
git. Tests inject a recorder ``runner_fn`` to verify both the argv
construction AND the orchestration when the writer thinks it's
calling subprocess for real.

Covered:
  - Path validation: empty, absolute, '..' escapes → GitWriterError
  - Dry-run argv assembly: all 5 stages produce the expected argv
  - Empty file list → no-op result, no add/commit argv emitted
  - Real-run (with recorder): success path, branch verify failure,
    checkout failure, add failure, commit failure
  - Author override appends --author flag
  - Captured commit_sha on success
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest
from agents.source_identity import normalize_remote
from tools import git_writer
from tools.git_writer import (
    GitWriteRequest,
    GitWriterError,
    GitWriteResult,
    _validate_relative_path,
    write_tests_to_branch,
)

# ── Helpers ────────────────────────────────────────────────────────────


@dataclass
class _FakeProc:
    returncode: int
    stdout: str = ""
    stderr: str = ""


@pytest.fixture(autouse=True)
def _stub_baseline_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fake runner works on non-git directories; the real check has its own tests (#3737)."""
    monkeypatch.setattr("agent_sandbox.check_git_metadata", lambda *_a, **_k: None)


class _RecordingRunner:
    """Records every runner_fn call; returns scripted results."""

    def __init__(self, scripted: list[_FakeProc] | None = None):
        self.calls: list[tuple[list[str], Path, str | None]] = []
        self.envs: list[dict[str, str]] = []
        self._scripted = list(scripted or [])

    def __call__(self, argv, *, cwd, stdin=None, env=None):
        if argv[:4] == ["git", "config", "-z", "--includes"]:
            return _FakeProc(returncode=0)
        self.calls.append((list(argv), cwd, stdin))
        self.envs.append(env)
        if self._scripted:
            return self._scripted.pop(0)
        return _FakeProc(returncode=0)


# ── Path validation ────────────────────────────────────────────────────


def test_validate_empty_path_rejected() -> None:
    with pytest.raises(GitWriterError, match="empty"):
        _validate_relative_path("")


def test_validate_absolute_path_rejected() -> None:
    with pytest.raises(GitWriterError, match="absolute"):
        _validate_relative_path("/etc/passwd")


def test_validate_parent_escape_rejected() -> None:
    with pytest.raises(GitWriterError, match=r"\.\."):
        _validate_relative_path("../etc/passwd")


def test_validate_nested_parent_escape_rejected() -> None:
    with pytest.raises(GitWriterError, match=r"\.\."):
        _validate_relative_path("tests/../../../etc/passwd")


def test_validate_legitimate_path_accepted() -> None:
    p = _validate_relative_path("tests/test_x.py")
    assert str(p) == "tests/test_x.py"


# ── Dry-run argv assembly ─────────────────────────────────────────────


def test_dry_run_produces_all_argvs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    req = GitWriteRequest(
        repo_dir=repo,
        branch="auto-claude/feat",
        files=(
            ("tests/test_a.py", "def test_a(): pass\n"),
            ("tests/test_b.py", "def test_b(): pass\n"),
        ),
        commit_msg="tfactory: add 2 generated tests",
    )
    result = write_tests_to_branch(req, dry_run=True)
    assert isinstance(result, GitWriteResult)
    assert result.ok is True
    assert result.dry_run is True
    assert result.commit_sha == ""  # no real run

    argvs = result.argv_log
    # 5 stages: verify, checkout, add, commit, rev-parse HEAD
    assert len(argvs) == 5
    assert argvs[0] == (
        "git",
        "-C",
        str(repo),
        "rev-parse",
        "--verify",
        "auto-claude/feat",
    )
    assert argvs[1] == ("git", "-C", str(repo), "checkout", "auto-claude/feat")
    assert argvs[2] == (
        "git",
        "-C",
        str(repo),
        "add",
        "--",
        "tests/test_a.py",
        "tests/test_b.py",
    )
    assert argvs[3] == (
        "git",
        "-C",
        str(repo),
        "commit",
        "-m",
        "tfactory: add 2 generated tests",
    )
    assert argvs[4] == ("git", "-C", str(repo), "rev-parse", "HEAD")


def test_push_path_fetches_checkout_b_and_pushes(tmp_path: Path) -> None:
    """#723: with push=True the branch is fetched + `checkout -B`'d (so a detached
    FETCH_HEAD clone still resolves it) and the commit is pushed to origin."""
    repo = tmp_path / "repo"
    req = GitWriteRequest(
        repo_dir=repo,
        branch="aifactory/055-feat",
        files=(("tests/test_a.py", "def test_a(): pass\n"),),
        commit_msg="tfactory: add 1 generated test",
    )
    argvs = write_tests_to_branch(req, dry_run=True, push=True).argv_log
    # fetch, checkout -B, add, commit, push, rev-parse HEAD
    assert len(argvs) == 6
    assert argvs[0] == (
        "git",
        "-C",
        str(repo),
        "fetch",
        "--no-tags",
        "origin",
        "aifactory/055-feat",
    )
    assert argvs[1] == (
        "git",
        "-C",
        str(repo),
        "checkout",
        "--detach",
        "FETCH_HEAD",
    )
    # push carries the scoped gh credential helper so it authenticates
    # non-interactively (the token stays in gh's env, never in argv).
    assert argvs[4] == (
        "git",
        "-C",
        str(repo),
        "-c",
        "credential.https://github.com.helper=!gh auth git-credential",
        "push",
        "origin",
        "HEAD:refs/heads/aifactory/055-feat",
    )


def test_dry_run_records_committed_paths(tmp_path: Path) -> None:
    """Even in dry-run we report the paths that WOULD have been
    committed — so the Triager can include them in its report."""
    req = GitWriteRequest(
        repo_dir=tmp_path / "repo",
        branch="b",
        files=(("tests/x.py", "x"), ("tests/y.py", "y")),
    )
    result = write_tests_to_branch(req, dry_run=True)
    assert result.committed_paths == ("tests/x.py", "tests/y.py")


def test_dry_run_does_not_write_files(tmp_path: Path) -> None:
    """Dry run must NOT touch disk."""
    repo = tmp_path / "repo"
    repo.mkdir()
    req = GitWriteRequest(
        repo_dir=repo,
        branch="b",
        files=(("tests/x.py", "should not exist"),),
    )
    write_tests_to_branch(req, dry_run=True)
    assert not (repo / "tests" / "x.py").exists()


def test_empty_file_list_no_add_commit() -> None:
    """Empty file list → only verify + checkout, no add/commit/rev-parse."""
    req = GitWriteRequest(
        repo_dir=Path("/r"),
        branch="b",
        files=(),
        commit_msg="x",
    )
    result = write_tests_to_branch(req, dry_run=True)
    assert result.ok is True
    assert result.committed_paths == ()
    # Only verify + checkout argvs emitted
    assert len(result.argv_log) == 2


def test_dry_run_validates_paths_eagerly(tmp_path: Path) -> None:
    """Path validation runs even in dry-run — catches issues early."""
    req = GitWriteRequest(
        repo_dir=tmp_path,
        branch="b",
        files=(("../bad.py", "x"),),
    )
    result = write_tests_to_branch(req, dry_run=True)
    assert result.ok is False
    assert ".." in result.error


def test_default_commit_message_used(tmp_path: Path) -> None:
    """Empty commit_msg → sensible default."""
    req = GitWriteRequest(
        repo_dir=tmp_path / "repo",
        branch="b",
        files=(("tests/x.py", "x"),),
        commit_msg="",
    )
    result = write_tests_to_branch(req, dry_run=True)
    commit_argv = result.argv_log[3]
    assert "-m" in commit_argv
    msg_idx = commit_argv.index("-m") + 1
    assert "tfactory" in commit_argv[msg_idx]


def test_author_override_appends_author_flag(tmp_path: Path) -> None:
    req = GitWriteRequest(
        repo_dir=tmp_path / "repo",
        branch="b",
        files=(("tests/x.py", "x"),),
        commit_msg="msg",
        author_name="TFactory Bot",
        author_email="bot@tfactory.local",
    )
    result = write_tests_to_branch(req, dry_run=True)
    commit_argv = result.argv_log[3]
    assert "--author" in commit_argv
    author_idx = commit_argv.index("--author") + 1
    assert commit_argv[author_idx] == "TFactory Bot <bot@tfactory.local>"


def test_author_partial_does_not_add_flag(tmp_path: Path) -> None:
    """Only one of name/email → don't emit a half-formed --author."""
    req = GitWriteRequest(
        repo_dir=tmp_path / "repo",
        branch="b",
        files=(("tests/x.py", "x"),),
        commit_msg="msg",
        author_name="TFactory Bot",  # no email
    )
    result = write_tests_to_branch(req, dry_run=True)
    commit_argv = result.argv_log[3]
    assert "--author" not in commit_argv


# ── Real-run with recorder ──────────────────────────────────────────────


def test_real_run_success_writes_files_and_captures_sha(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    runner = _RecordingRunner(
        scripted=[
            _FakeProc(returncode=0),  # verify
            _FakeProc(returncode=0),  # checkout
            _FakeProc(returncode=0),  # add
            _FakeProc(returncode=0),  # commit
            _FakeProc(returncode=0, stdout="abc123def\n"),  # rev-parse HEAD
        ]
    )
    req = GitWriteRequest(
        repo_dir=repo,
        branch="b",
        files=(("tests/x.py", "def test_x(): pass\n"),),
        commit_msg="msg",
    )
    result = write_tests_to_branch(req, dry_run=False, runner_fn=runner)
    assert result.ok is True
    assert result.dry_run is False
    assert result.commit_sha == "abc123def"
    assert result.committed_paths == ("tests/x.py",)
    # File actually written
    assert (repo / "tests" / "x.py").read_text() == "def test_x(): pass\n"
    # All 5 stages invoked
    assert len(runner.calls) == 5


def test_real_run_missing_repo(tmp_path: Path) -> None:
    runner = _RecordingRunner()
    req = GitWriteRequest(
        repo_dir=tmp_path / "missing",  # doesn't exist
        branch="b",
        files=(("tests/x.py", "x"),),
        commit_msg="m",
    )
    result = write_tests_to_branch(req, dry_run=False, runner_fn=runner)
    assert result.ok is False
    assert "does not exist" in result.error
    # No runner calls — we bailed pre-flight
    assert runner.calls == []


def test_real_run_branch_verify_fails(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    runner = _RecordingRunner(
        scripted=[
            _FakeProc(returncode=1, stderr="fatal: unknown revision"),
        ]
    )
    req = GitWriteRequest(
        repo_dir=repo,
        branch="nope",
        files=(("tests/x.py", "x"),),
        commit_msg="m",
    )
    result = write_tests_to_branch(req, dry_run=False, runner_fn=runner)
    assert result.ok is False
    assert "branch 'nope' not found" in result.error
    # Only the verify call was made (checkout skipped)
    assert len(runner.calls) == 1


def test_real_run_checkout_fails(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    runner = _RecordingRunner(
        scripted=[
            _FakeProc(returncode=0),  # verify OK
            _FakeProc(returncode=1, stderr="error: pathspec did not match"),
        ]
    )
    req = GitWriteRequest(
        repo_dir=repo,
        branch="b",
        files=(("tests/x.py", "x"),),
        commit_msg="m",
    )
    result = write_tests_to_branch(req, dry_run=False, runner_fn=runner)
    assert result.ok is False
    assert "checkout 'b' failed" in result.error
    assert len(runner.calls) == 2  # verify + checkout
    # No files were written (we bailed at checkout)
    assert not (repo / "tests" / "x.py").exists()


def test_real_run_add_fails(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    runner = _RecordingRunner(
        scripted=[
            _FakeProc(returncode=0),  # verify
            _FakeProc(returncode=0),  # checkout
            _FakeProc(returncode=1, stderr="fatal: pathspec"),
        ]
    )
    req = GitWriteRequest(
        repo_dir=repo,
        branch="b",
        files=(("tests/x.py", "x"),),
        commit_msg="m",
    )
    result = write_tests_to_branch(req, dry_run=False, runner_fn=runner)
    assert result.ok is False
    assert "git add failed" in result.error


def test_real_run_commit_fails(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    runner = _RecordingRunner(
        scripted=[
            _FakeProc(returncode=0),  # verify
            _FakeProc(returncode=0),  # checkout
            _FakeProc(returncode=0),  # add
            _FakeProc(returncode=1, stderr="hook refused"),
            _FakeProc(returncode=1),  # diff --cached: something is staged
        ]
    )
    req = GitWriteRequest(
        repo_dir=repo,
        branch="b",
        files=(("tests/x.py", "x"),),
        commit_msg="m",
    )
    result = write_tests_to_branch(req, dry_run=False, runner_fn=runner)
    assert result.ok is False
    assert "git commit failed" in result.error


def test_real_run_rev_parse_failure_does_not_fail_overall(
    tmp_path: Path,
) -> None:
    """If rev-parse HEAD fails (unlikely after successful commit) we
    don't fail the result — just leave commit_sha empty."""
    repo = tmp_path / "repo"
    repo.mkdir()
    runner = _RecordingRunner(
        scripted=[
            _FakeProc(returncode=0),  # verify
            _FakeProc(returncode=0),  # checkout
            _FakeProc(returncode=0),  # add
            _FakeProc(returncode=0),  # commit
            _FakeProc(returncode=1, stderr="git in a weird state"),  # rev-parse
        ]
    )
    req = GitWriteRequest(
        repo_dir=repo,
        branch="b",
        files=(("tests/x.py", "x"),),
        commit_msg="m",
    )
    result = write_tests_to_branch(req, dry_run=False, runner_fn=runner)
    assert result.ok is True
    assert result.commit_sha == ""


def test_real_run_creates_nested_directories(tmp_path: Path) -> None:
    """File paths with multiple directory levels work."""
    repo = tmp_path / "repo"
    repo.mkdir()
    runner = _RecordingRunner(scripted=[_FakeProc(returncode=0)] * 5)
    req = GitWriteRequest(
        repo_dir=repo,
        branch="b",
        files=(("a/b/c/test_deep.py", "deep"),),
        commit_msg="m",
    )
    result = write_tests_to_branch(req, dry_run=False, runner_fn=runner)
    assert result.ok is True
    assert (repo / "a" / "b" / "c" / "test_deep.py").read_text() == "deep"


# ── #242: opt-in GPG-signed commits ──────────────────────────────────────


def test_signed_commit_adds_dash_s(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("TFACTORY_TRIAGER_GIT_SIGN", "1")
    req = GitWriteRequest(
        repo_dir=tmp_path / "repo",
        branch="b",
        files=(("tests/x.py", "x"),),
        commit_msg="m",
    )
    result = write_tests_to_branch(req, dry_run=True)
    commit_argv = next(a for a in result.argv_log if "commit" in a)
    assert "-S" in commit_argv


def test_unsigned_commit_has_no_dash_s(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("TFACTORY_TRIAGER_GIT_SIGN", raising=False)
    req = GitWriteRequest(
        repo_dir=tmp_path / "repo",
        branch="b",
        files=(("tests/x.py", "x"),),
        commit_msg="m",
    )
    result = write_tests_to_branch(req, dry_run=True)
    commit_argv = next(a for a in result.argv_log if "commit" in a)
    assert "-S" not in commit_argv


def test_real_push_pins_remote_programs_and_keeps_github_token(tmp_path, monkeypatch):
    monkeypatch.setattr(git_writer, "check_push_target", lambda *_: None)
    monkeypatch.setenv("GITHUB_TOKEN", "sentinel-github-token")
    repo = tmp_path / "repo"
    repo.mkdir()
    runner = _RecordingRunner()
    req = GitWriteRequest(repo, "branch", (("tests/x.py", "x"),), "msg")
    result = write_tests_to_branch(req, dry_run=False, runner_fn=runner, push=True)
    assert result.ok
    for argv, _, _ in runner.calls:
        if "fetch" in argv or "push" in argv:
            assert "core.gitProxy=" in argv
            assert "remote.origin.uploadpack=git-upload-pack" in argv
            assert "remote.origin.receivepack=git-receive-pack" in argv
    assert runner.envs[0]["GITHUB_TOKEN"] == "sentinel-github-token"


def test_real_unsigned_commit_disables_repo_signing(tmp_path, monkeypatch):
    monkeypatch.delenv("TFACTORY_TRIAGER_GIT_SIGN", raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    runner = _RecordingRunner()
    req = GitWriteRequest(repo, "branch", (("tests/x.py", "x"),), "msg")
    assert write_tests_to_branch(req, dry_run=False, runner_fn=runner).ok
    argv = next(argv for argv, _, _ in runner.calls if "commit" in argv)
    assert "commit.gpgSign=false" in argv
    assert "-S" not in argv


def test_real_signed_commit_pins_global_program(tmp_path, monkeypatch):
    monkeypatch.setenv("TFACTORY_TRIAGER_GIT_SIGN", "1")
    repo = tmp_path / "repo"
    repo.mkdir()

    class SigningRunner(_RecordingRunner):
        def __call__(self, argv, *, cwd, stdin=None, env=None):
            if "--global" in argv:
                return _FakeProc(0, stdout="/usr/bin/gpg\n")
            return super().__call__(argv, cwd=cwd, stdin=stdin, env=env)

    runner = SigningRunner()
    req = GitWriteRequest(repo, "branch", (("tests/x.py", "x"),), "msg")
    assert write_tests_to_branch(req, dry_run=False, runner_fn=runner).ok
    argv = next(argv for argv, _, _ in runner.calls if "commit" in argv)
    assert "gpg.program=/usr/bin/gpg" in argv
    assert "-S" in argv


def test_signing_env_passes_only_when_signing_on(tmp_path, monkeypatch):
    monkeypatch.setenv("GNUPGHOME", "/sentinel-gnupg")
    monkeypatch.setenv("GPG_TTY", "/dev/pts/9")
    for on in ("1", ""):
        monkeypatch.setenv("TFACTORY_TRIAGER_GIT_SIGN", on)
        repo = tmp_path / f"repo{on or 'off'}"
        repo.mkdir()
        runner = _RecordingRunner()
        req = GitWriteRequest(repo, "branch", (("tests/x.py", "x"),), "msg")
        assert write_tests_to_branch(req, dry_run=False, runner_fn=runner).ok
        assert runner.envs
        for env in runner.envs:
            assert ("GNUPGHOME" in env) is bool(on)
            assert ("GPG_TTY" in env) is bool(on)


def test_config_probe_failure_prevents_write(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def runner(argv, *, cwd, stdin=None, env=None):
        return _FakeProc(1, stderr="config failed")

    req = GitWriteRequest(repo, "branch", (("tests/x.py", "x"),), "msg")
    result = write_tests_to_branch(req, dry_run=False, runner_fn=runner)
    assert not result.ok
    assert not (repo / "tests/x.py").exists()


def test_push_delivers_when_branch_checked_out_in_other_worktree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#1598: the project clone holds the PR branch; delivery from a second
    worktree must still commit and push it, leaving the clone's branch alone."""

    for k in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{k}_NAME", "t")
        monkeypatch.setenv(f"GIT_{k}_EMAIL", "t@x")

    def git(cwd: Path, *a: str) -> str:
        return subprocess.run(
            [
                "git",
                "-C",
                str(cwd),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@x",
                "-c",
                "commit.gpgsign=false",
                *a,
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    bare = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(bare), str(clone)], check=True)
    git(clone, "checkout", "-q", "-b", "feat")
    (clone / "a.txt").write_text("a\n")
    git(clone, "add", "a.txt")
    git(clone, "commit", "-qm", "init")
    git(clone, "push", "-q", "origin", "feat")
    before = git(clone, "rev-parse", "feat")
    wt = tmp_path / "wt"
    git(clone, "worktree", "add", "-q", "--detach", str(wt))

    req = GitWriteRequest(
        repo_dir=wt,
        branch="feat",
        files=(("tests/test_a.py", "def test_a(): pass\n"),),
        commit_msg="tfactory: add 1 generated test",
        expected_origin=normalize_remote(str(bare)),
    )
    result = write_tests_to_branch(req, dry_run=False, push=True)

    assert result.ok, result.error
    assert git(clone, "rev-parse", "feat") == before
    assert "tests/test_a.py" in git(bare, "ls-tree", "-r", "--name-only", "feat")
