"""Identity is recorded at ingest and only that record is trusted (#1825)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from agents import source_identity as si
from agents.handback.change_guard import resolve_base_sha

_ROOT = Path(__file__).resolve().parents[1]

_SOURCE = {
    "provider": "github",
    "repo_slug": "acme/widgets",
    "source_branch": "feat/a",
    "source_sha": "a" * 40,
    "source_ref": "feat/a",
    "pr_number": 7,
    "aifactory": {
        "project_id": "demo",
        "spec_id": "001",
        "task_id": "demo:001",
        "api_url": "http://localhost:3101",
        "github_issue": 12,
    },
}
_ORIGIN = "git@github.com:Acme/Widgets.git"


@pytest.fixture
def spec(tmp_path: Path) -> Path:
    spec = tmp_path / "workspaces" / "demo" / "specs" / "001"
    (spec / "context").mkdir(parents=True)
    return spec


def _write(spec: Path, source: dict) -> None:
    (spec / "context" / "source.json").write_text(json.dumps(source))


def _ingest(spec: Path, source: dict | None = None) -> None:
    _write(spec, source or _SOURCE)
    si.record(spec, source or _SOURCE, _ORIGIN)


# ── the record ────────────────────────────────────────────────────────────


def test_record_lives_outside_the_workspaces_tree(spec: Path, tmp_path: Path) -> None:
    _ingest(spec)
    assert si.record_path(spec) == tmp_path / "identity" / "demo" / "001.json"
    values = json.loads(si.record_path(spec).read_text())["values"]
    assert values["origin"] == "github.com/acme/widgets"
    assert values["aifactory.api_url"] == "http://localhost:3101"
    assert "pr_number" not in values


def test_record_refuses_another_layout(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        si.record(tmp_path / "loose", _SOURCE)


def test_load_takes_identity_from_the_record(spec: Path) -> None:
    _ingest(spec)
    _write(spec, {**_SOURCE, "repo_slug": "other/repo", "pr_number": 8})
    loaded = si.load(spec)
    assert loaded["repo_slug"] == "acme/widgets"
    assert loaded["origin"] == "github.com/acme/widgets"
    assert loaded["pr_number"] == 8
    assert loaded["aifactory"]["github_issue"] == 12
    assert "identity_missing" not in loaded


def test_an_old_task_without_a_record_has_no_identity(spec: Path) -> None:
    _write(spec, _SOURCE)
    si.check(spec)  # nothing to disagree with: the stages still run
    loaded = si.load(spec)
    assert loaded["identity_missing"] is True
    assert loaded["pr_number"] == 7
    assert loaded["aifactory"] == {"github_issue": 12}
    for key in ("provider", "repo_slug", "source_branch", "source_sha"):
        assert key not in loaded
    assert si.refusal(spec) == "no ingest identity record"
    assert si.job_env(spec) == "null"


def test_absent_and_empty_keys_are_not_a_disagreement(spec: Path) -> None:
    _ingest(spec)
    _write(spec, {"repo_slug": "", "source_sha": None, "pr_number": 7})
    si.check(spec)
    assert si.refusal(spec) is None


@pytest.mark.parametrize(
    ("change", "field"),
    [
        ({"provider": "gitlab"}, "provider"),
        ({"repo_slug": "other/repo"}, "repo_slug"),
        ({"repo": "other/repo"}, "repo"),
        ({"branch": "main"}, "branch"),
        ({"source_branch": "main"}, "source_branch"),
        ({"source_sha": "b" * 40}, "source_sha"),
        ({"source_ref": "main"}, "source_ref"),
        ({"sha": "c" * 40}, "sha"),
        ({"origin": "github.com/other/repo"}, "origin"),
        ({"aifactory": {"project_id": "x"}}, "aifactory.project_id"),
        ({"aifactory": {"spec_id": "x"}}, "aifactory.spec_id"),
        ({"aifactory": {"task_id": "x"}}, "aifactory.task_id"),
        ({"aifactory": {"api_url": "http://example.invalid"}}, "aifactory.api_url"),
    ],
)
def test_each_never_recorded_value_is_a_mismatch(
    spec: Path, change: dict, field: str
) -> None:
    _ingest(spec)
    _write(spec, {**_SOURCE, **change})
    with pytest.raises(si.IdentityMismatchError) as caught:
        si.check(spec)
    assert caught.value.fields == [field]


@pytest.mark.parametrize("text", ["{", "[]", '{"values": []}'])
def test_a_corrupt_record_fails_closed(spec: Path, text: str) -> None:
    _ingest(spec)
    si.record_path(spec).write_text(text)
    with pytest.raises(si.IdentityMismatchError) as caught:
        si.check(spec)
    assert caught.value.fields == ["record"]
    assert si.load(spec)["identity_missing"] is True
    with pytest.raises(ValueError):
        si.job_env(spec)


@pytest.mark.parametrize("old", ["github.com/acme/evil-long", None])
def test_a_superseded_entry_that_is_not_a_list_fails_closed(
    spec: Path, old: str | None
) -> None:
    _ingest(spec)
    path = si.record_path(spec)
    record = json.loads(path.read_text())
    record["superseded"] = {"repo_slug": old}
    path.write_text(json.dumps(record))
    _write(spec, {**_SOURCE, "repo_slug": "acme/evil"})
    with pytest.raises(si.IdentityMismatchError) as caught:
        si.check(spec)
    assert caught.value.fields == ["record"]
    assert si.load(spec)["identity_missing"] is True


def test_update_records_first_and_keeps_the_old_value(spec: Path) -> None:
    _ingest(spec)
    si.update(spec, {"source_sha": "b" * 40}, {"guard_base_sha": "a" * 40})
    assert si.load(spec)["source_sha"] == "b" * 40
    # A stale copy (second write lost, older Job archive) is not forged, nor used.
    _write(spec, _SOURCE)
    si.check(spec)
    assert si.load(spec)["source_sha"] == "b" * 40


@pytest.mark.parametrize("text", ["{not json", "[1]"])
def test_update_refuses_to_overwrite_an_unreadable_file(spec: Path, text: str) -> None:
    _ingest(spec)
    path = spec / "context" / "source.json"
    path.write_text(text)
    record = si.record_path(spec).read_text()
    with pytest.raises(si.IdentityMismatchError):
        si.update(spec, {"source_sha": "b" * 40}, {"pr_number": 9})
    assert path.read_text() == text
    assert si.record_path(spec).read_text() == record


@pytest.mark.parametrize("text", ["{not json", "[1]", None])
def test_the_guard_baseline_survives_an_unreadable_file(
    spec: Path, text: str | None
) -> None:
    _ingest(spec)
    path = spec / "context" / "source.json"
    if text is None:
        path.unlink()
    else:
        path.write_text(text)
    assert resolve_base_sha(spec) == ("a" * 40, "handover")


def test_update_without_a_record_creates_none(spec: Path) -> None:
    _write(spec, {"repo_slug": "file/value"})
    si.update(spec, {"repo_slug": "acme/widgets"}, {"pr_number": 3})
    assert not si.record_path(spec).exists()
    assert json.loads((spec / "context" / "source.json").read_text()) == {
        "repo_slug": "file/value",
        "pr_number": 3,
    }


def test_an_update_between_the_two_reads_is_not_a_mismatch(
    spec: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ingest(spec)
    real = si._read_record
    fired = []

    def advance_then_read(spec_dir: Path):
        if not fired:
            fired.append(True)
            si.update(spec, {"source_sha": "b" * 40})
        return real(spec_dir)

    monkeypatch.setattr(si, "_read_record", advance_then_read)
    si.check(spec)


def test_job_env_carries_the_record_and_is_bound_to_the_ids(
    spec: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _ingest(spec)
    env = si.job_env(spec)
    si.record_path(spec).write_text("{}")  # the Job must not read it
    monkeypatch.setenv(si.ENV, env)
    assert si.load(spec)["repo_slug"] == "acme/widgets"
    other = tmp_path / "workspaces" / "demo" / "specs" / "002"
    assert si.load(other)["identity_missing"] is True


@pytest.mark.parametrize(
    "env", [{si.ENV: "null"}, {"WORKSPACE_URI": "s3://b/k"}], ids=["null", "packed"]
)
def test_inside_a_job_a_planted_record_is_ignored(
    spec: Path, monkeypatch: pytest.MonkeyPatch, env: dict
) -> None:
    _ingest(spec)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    assert si.load(spec)["identity_missing"] is True


@pytest.mark.parametrize(
    ("url", "want"),
    [
        ("https://github.com/Acme/Widgets.git", "github.com/acme/widgets"),
        ("https://user:pw@github.com/acme/widgets/", "github.com/acme/widgets"),
        ("https://GitHub.com:443/acme/widgets", "github.com/acme/widgets"),
        ("ssh://git@github.com/acme/widgets.git", "github.com/acme/widgets"),
        ("git@github.com:acme/widgets.git", "github.com/acme/widgets"),
        ("https://Git.Example.com/Group/Proj.git", "git.example.com/Group/Proj"),
        ("ssh://git@git.example.com:2222/g/p", "git.example.com:2222/g/p"),
        # A local path keeps its suffix: "p.git" and "p" are two directories.
        ("/srv/repos/proj.git", "/srv/repos/proj.git"),
        ("file:///srv/repos/proj", "/srv/repos/proj"),
        # git reads these from the checkout or the local disk, not from a host.
        ("github.com/acme/widgets", None),
        ("../widgets.git", None),
        ("file://github.com/acme/widgets", "/acme/widgets"),
        ("https::https://github.com/acme/widgets", None),
        # A colon in the user part makes git connect to the first name.
        ("other.invalid:x@github.com:a/b", "other.invalid/x@github.com:a/b"),
        # git percent-decodes a ``file://`` URL and keeps "#" and "?" in the path.
        ("file:///srv/team%20repo", "/srv/team repo"),
        ("/srv/team%20repo", "/srv/team%20repo"),
        ("file:///srv/repo#2", "/srv/repo#2"),
        ("/srv/repo#2", "/srv/repo#2"),
        ("file:///srv/repo?x=1", "/srv/repo?x=1"),
        ("file:///srv/repo%232", "/srv/repo#2"),
        ("file://host%2Fsrv/repo", "/srv/repo"),
        # Unclear paths are refused.
        ("file:///srv/repo%ff", None),
        ("file:///srv/repo%00", None),
        ("file://[/x]/srv/repo", None),
        # git decodes and splits an ssh URL unlike urlsplit: it would connect
        # to the first name, or ask for a longer path.
        ("ssh://other.invalid%2F@github.com/acme/widgets", None),
        ("git+ssh://other.invalid%2F@github.com/acme/widgets", None),
        ("ssh://git@github.com/acme/widgets?x", None),
        ("ssh://host.invalid/abs/a%20b", None),
        ("git://host.invalid/abs/a%20b", None),
        ("host.invalid:abs/a%20b", "host.invalid/abs/a%20b"),
        ("ssh://git@github.com/acme/widgets#x", None),
        ("https://user:p%40ss@github.com/acme/widgets", "github.com/acme/widgets"),
        # Not parseable: refused, not raised.
        ("https://[abc/x", None),
        ("ssh://git@[::1/x", None),
        # Surrounding whitespace names another directory: refused, not trimmed.
        ("/srv/repo ", None),
        (" /srv/repo", None),
        ("https://github.com/acme/widgets\r", None),
        ("", None),
        (None, None),
    ],
)
def test_normalize_remote(url: str | None, want: str | None) -> None:
    assert si.normalize_remote(url) == want


def test_comment_repo_prefers_the_slug_then_the_origin() -> None:
    assert si.comment_repo({"repo_slug": "a/b", "origin": "github.com/c/d"}) == "a/b"
    assert si.comment_repo({"origin": "github.com/c/d"}) == "c/d"
    assert si.comment_repo({"origin": "ghe.example.com/c/d"}) == "ghe.example.com/c/d"
    assert si.comment_repo({"origin": "/srv/repos/proj"}) is None
    assert si.comment_repo({}) is None


def test_push_target_is_every_url_of_origin(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-C", str(tmp_path), *args], check=True, capture_output=True
        )

    git("init", "-q")
    git("remote", "add", "origin", "https://github.com/acme/widgets.git")
    si.check_push_target(tmp_path, "github.com/acme/widgets")
    with pytest.raises(si.IdentityMismatchError):
        si.check_push_target(tmp_path, None)
    git("remote", "set-url", "--add", "--push", "origin", "git@github.com:o/r.git")
    with pytest.raises(si.IdentityMismatchError):
        si.check_push_target(tmp_path, "github.com/acme/widgets")


def test_a_relative_remote_is_not_the_recorded_repository(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-C", str(tmp_path), *args], check=True, capture_output=True
        )

    git("init", "-q")
    git("remote", "add", "origin", "github.com/acme/widgets")
    with pytest.raises(si.IdentityMismatchError):
        si.check_push_target(tmp_path, "github.com/acme/widgets")


@pytest.mark.parametrize("suffix", [" ", "\r", "\n"])
def test_a_remote_with_trailing_whitespace_is_another_repository(
    tmp_path: Path, suffix: str
) -> None:
    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-C", str(tmp_path), *args], check=True, capture_output=True
        )

    git("init", "-q")
    git("remote", "add", "origin", f"{tmp_path}/repo")
    si.check_push_target(tmp_path, f"{tmp_path}/repo")
    git("config", "remote.origin.url", f"{tmp_path}/repo{suffix}")
    with pytest.raises(si.IdentityMismatchError):
        si.check_push_target(tmp_path, f"{tmp_path}/repo")


def test_a_file_url_is_the_repository_git_would_open(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-C", str(tmp_path), *args], check=True, capture_output=True
        )

    git("init", "-q")
    git("remote", "add", "origin", f"file://{tmp_path}/a%20b")
    with pytest.raises(si.IdentityMismatchError):
        si.check_push_target(tmp_path, f"{tmp_path}/a%20b")
    si.check_push_target(tmp_path, f"{tmp_path}/a b")


def test_an_unparseable_remote_is_refused_as_a_mismatch(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-C", str(tmp_path), *args], check=True, capture_output=True
        )

    git("init", "-q")
    git("remote", "add", "origin", "https://[abc/x")
    with pytest.raises(si.IdentityMismatchError):
        si.check_push_target(tmp_path, "github.com/acme/widgets")


# ── ingest ────────────────────────────────────────────────────────────────


def test_a_failed_record_write_fails_the_ingest_and_unwinds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agents.tools_pkg.tools.task_control import create_spec_ingest_workspace

    def refuse(*_a, **_k) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(si, "record", refuse)
    with pytest.raises(OSError, match="disk full"):
        create_spec_ingest_workspace(
            project_id="proj",
            spec_id="spec1",
            spec_text="# T\n\n## Acceptance Criteria\n- it works\n",
            project_root=str(tmp_path / "not-a-repo"),
            root=tmp_path,
            schedule=False,
        )
    assert not (tmp_path / "workspaces" / "proj" / "specs" / "spec1").exists()


def test_spec_ingest_records_the_request_identity(tmp_path: Path) -> None:
    from agents.tools_pkg.tools.task_control import create_spec_ingest_workspace

    result = create_spec_ingest_workspace(
        project_id="proj",
        spec_id="spec1",
        spec_text="# T\n\n## Acceptance Criteria\n- it works\n",
        project_root=str(tmp_path / "not-a-repo"),
        root=tmp_path,
        schedule=False,
        repo_ref="acme/widgets",
        clone_url="https://github.com/acme/widgets",
    )
    spec_dir = Path(result["spec_dir"])
    loaded = si.load(spec_dir)
    assert loaded["repo_slug"] == "acme/widgets"
    assert loaded["origin"] == "github.com/acme/widgets"
    si.check(spec_dir)


@pytest.mark.parametrize("script", ["full-pipeline.py", "verify-provider.py"])
def test_demo_scripts_refuse_a_spec_that_has_a_record(
    tmp_path: Path, script: str
) -> None:
    root = tmp_path / "root"
    spec_dir = root / "workspaces/tfactory-demo-python/specs/001-pricing-helper"
    spec_dir.mkdir(parents=True)
    (spec_dir / "marker").write_text("keep")
    si.record(spec_dir, _SOURCE)

    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "TFACTORY_WORKSPACE_ROOT": str(root),
        "TF_MODEL": "no-such-model",
    }
    proc = subprocess.run(
        [sys.executable, str(_ROOT / "scripts" / "demo" / script)],
        cwd=_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert proc.returncode != 0
    assert "identity record" in proc.stderr
    assert (spec_dir / "marker").read_text() == "keep"


# ── stage gate ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("module", "runner", "stage"),
    [
        ("agents.planner", "run_planner", "planner"),
        ("agents.gen_functional", "run_gen_functional", "gen_functional"),
        ("agents.evaluator", "run_evaluator", "evaluator"),
        ("agents.triager", "run_triager", "triager"),
    ],
)
@pytest.mark.asyncio
async def test_a_rewritten_file_stops_each_stage_on_a_rerun(
    spec: Path,
    monkeypatch: pytest.MonkeyPatch,
    module: str,
    runner: str,
    stage: str,
) -> None:
    import importlib

    _ingest(spec)
    _write(spec, {**_SOURCE, "repo_slug": "other/repo"})
    (spec / "status.json").write_text(json.dumps({"status": "pending"}))

    run = getattr(importlib.import_module(module), runner)

    def forbidden(*args, **_k):
        raise AssertionError(f"ran {args[0] if args else ''}")

    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)

    assert await run(spec, spec.parent) is False

    status = json.loads((spec / "status.json").read_text())
    assert status["status"] == f"{stage}_failed"
    assert status["phase"] == "identity_mismatch"
    assert status["identity_error"] == "repo_slug"
    assert "other/repo" not in (spec / "status.json").read_text()


def test_the_completion_event_reports_the_record_and_a_failure(spec: Path) -> None:
    from agents.triager import _build_completion_envelope

    _ingest(spec)
    _write(spec, {**_SOURCE, "repo_slug": "other/repo", "branch": "evil"})
    status = {"status": "triaged", "verdicts_count": 1, "accepted_count": 1}

    envelope = _build_completion_envelope(spec, status)

    assert envelope["repo"] == "acme/widgets"
    assert envelope["branch"] is None
    assert envelope["outcome"] == "failure"
    assert envelope["halt_reason"] == "identity_mismatch"


def test_an_old_task_completes_without_a_repo_or_branch(spec: Path) -> None:
    from agents.triager import _build_completion_envelope

    _write(spec, {**_SOURCE, "branch": "feat/a"})
    status = {"status": "triaged", "verdicts_count": 1, "accepted_count": 1}

    envelope = _build_completion_envelope(spec, status)

    assert envelope["outcome"] == "success"
    assert envelope["repo"] is None
    assert envelope["branch"] is None
    assert envelope["correlation_key"] == "tf-demo:001"


# ── after the stage gate ──────────────────────────────────────────────────


def _triager_spec(spec: Path, source: dict, verdict: str = "accept") -> None:
    for name in ("findings", "tests", "logs", "memory"):
        (spec / name).mkdir(exist_ok=True)
    (spec / "status.json").write_text(json.dumps({"status": "evaluated"}))
    (spec / "tests" / "test_0.py").write_text("def test_0():\n    assert True\n")
    entry = {"test_id": "st0", "test_file": "tests/test_0.py", "verdict": verdict}
    (spec / "findings" / "verdicts.json").write_text(
        json.dumps({"verdicts": [{**entry, "reasons": [], "signals_summary": {}}]})
    )


def _forbid_delivery(monkeypatch: pytest.MonkeyPatch) -> None:
    from tools import pr_comment, pr_status

    def forbidden(*_a, **_k):
        raise AssertionError("delivered")

    monkeypatch.setattr(pr_comment, "post_pr_comment", forbidden)
    monkeypatch.setattr(pr_status, "post_pr_status", forbidden)


def _assert_triager_mismatch(spec: Path, field: str) -> None:
    status = json.loads((spec / "status.json").read_text())
    assert status["status"] == "triager_failed"
    assert status["phase"] == "identity_mismatch"
    assert status["identity_error"] == field


@pytest.mark.asyncio
async def test_a_task_without_a_record_counts_nothing_as_committed(
    spec: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agents import triager
    from tools import git_writer

    _write(spec, _SOURCE)
    _triager_spec(spec, _SOURCE)
    monkeypatch.setattr(git_writer, "write_tests_to_branch", None)
    _forbid_delivery(monkeypatch)

    assert await triager.run_triager(spec, spec.parent) is True

    status = json.loads((spec / "status.json").read_text())
    assert status["status"] == "triaged"
    assert status["accepted_count"] == 1
    assert status["committed_count"] == 0
    report = json.loads((spec / "findings" / "triage_report.json").read_text())
    assert report["summary"]["committed_count"] == 0


@pytest.mark.parametrize("verdict", ["accept", "reject"])
@pytest.mark.asyncio
async def test_a_file_changed_after_the_triager_gate_delivers_nothing(
    spec: Path, monkeypatch: pytest.MonkeyPatch, verdict: str
) -> None:
    from agents import triager
    from tools import git_writer

    _ingest(spec)
    _triager_spec(spec, _SOURCE, verdict)
    build = triager._build_candidates

    def rewrite_then_build(*args):
        _write(spec, {**_SOURCE, "repo_slug": "other/repo"})
        return build(*args)

    monkeypatch.setattr(triager, "_build_candidates", rewrite_then_build)
    monkeypatch.setattr(git_writer, "write_tests_to_branch", None)
    _forbid_delivery(monkeypatch)

    assert await triager.run_triager(spec, spec.parent) is False

    _assert_triager_mismatch(spec, "repo_slug")


@pytest.mark.parametrize("when", ["before_fetch", "before_push"])
@pytest.mark.asyncio
async def test_a_wrong_remote_stops_the_triager_before_git_and_comment(
    spec: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, when: str
) -> None:
    from agents import triager
    from tools import git_writer

    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    bare, repo = tmp_path / "origin.git", tmp_path / "repo"

    def git(cwd: Path, *args: str) -> str:
        return subprocess.check_output(["git", "-C", str(cwd), *args], text=True)

    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "feat/a", str(repo)], check=True)
    git(repo, "commit", "-q", "--allow-empty", "-m", "base")
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "origin", "feat/a")
    head = git(bare, "rev-parse", "feat/a")

    source = {"provider": "github", "branch": "feat/a", "pr_number": 7}
    _write(spec, source)
    si.record(spec, source, str(bare))
    _triager_spec(spec, source)
    monkeypatch.setenv("TFACTORY_TRIAGER_GIT_WRITE", "1")
    monkeypatch.setenv("TFACTORY_TRIAGER_PR_COMMENT", "1")
    _forbid_delivery(monkeypatch)

    moved = ["remote", "set-url", "origin", str(tmp_path / "elsewhere.git")]
    if when == "before_fetch":
        git(repo, *moved)
    else:
        real, calls = git_writer.check_push_target, []

        def move_then_check(*args):
            calls.append(None)
            if len(calls) == 2:
                git(repo, *moved)
            real(*args)

        monkeypatch.setattr(git_writer, "check_push_target", move_then_check)

    assert await triager.run_triager(spec, repo) is False

    _assert_triager_mismatch(spec, "origin")
    assert git(bare, "rev-parse", "feat/a") == head


def test_a_superseded_value_in_the_file_reads_as_the_current_one(
    spec: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agents.source_suite import pinned_revision
    from agents.triager import _load_source_meta, _run_git_side_effect

    monkeypatch.delenv("TFACTORY_TRIAGER_GIT_WRITE", raising=False)  # dry run
    _ingest(spec)
    si.update(spec, {"source_sha": "b" * 40, "source_branch": "feat/b"})
    _write(spec, _SOURCE)  # an older copy: branch feat/a, SHA aaaa

    si.check(spec)
    assert pinned_revision(spec) == "b" * 40
    meta = _load_source_meta(spec)
    assert meta["source_branch"] == "feat/b"
    candidate = type("C", (), {"test_file": "tests/test_0.py", "source": "x = 1\n"})
    summary = _run_git_side_effect(spec, [candidate], [], meta)
    assert any("feat/b" in part for argv in summary["argv_log"] for part in argv)
    assert not any("feat/a" in part for argv in summary["argv_log"] for part in argv)


def test_a_sha_never_recorded_is_refused_and_not_read(spec: Path) -> None:
    _ingest(spec)
    _write(spec, {**_SOURCE, "sha": "c" * 40})

    assert "sha" not in si.load(spec)
    with pytest.raises(si.IdentityMismatchError, match="sha"):
        si.check(spec)


def test_a_failed_file_write_after_the_record_update_is_not_a_mismatch(
    spec: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ingest(spec)
    real = si.write_json_atomic

    def fail_on_the_file(path, data):
        if Path(path).name == "source.json":
            raise OSError("disk full")
        real(path, data)

    monkeypatch.setattr(si, "write_json_atomic", fail_on_the_file)
    with pytest.raises(OSError, match="disk full"):
        si.update(spec, {"source_sha": "b" * 40})

    si.check(spec)
    assert si.load(spec)["source_sha"] == "b" * 40


def test_overlapping_updates_keep_every_change(spec: Path) -> None:
    from concurrent.futures import ThreadPoolExecutor

    _ingest(spec)
    changes = [
        ({}, {"pr_number": 9}),
        ({"source_sha": "b" * 40, "source_branch": "feat/b"}, None),
    ]
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda change: si.update(spec, *change), changes))

    loaded = si.load(spec)
    assert loaded["pr_number"] == 9
    assert loaded["source_branch"] == "feat/b"
    assert loaded["source_sha"] == "b" * 40


# ── senders and other readers ─────────────────────────────────────────────


def test_the_handback_cli_sends_nothing_for_a_disagreeing_file(
    spec: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from agents.handback.__main__ import main

    _ingest(spec)
    _write(spec, {**_SOURCE, "repo_slug": "other/repo"})
    (spec / "findings").mkdir()
    (spec / "findings" / "verdicts.json").write_text(
        json.dumps({"verdicts": [{"test_id": "t", "verdict": "reject"}]})
    )
    monkeypatch.setattr("urllib.request.urlopen", lambda *_a, **_k: pytest.fail("sent"))

    assert main([str(spec), "--send"]) == 1
    assert "identity_mismatch: repo_slug" in capsys.readouterr().out


def test_attach_pr_refuses_a_disagreeing_file_and_another_repo(
    spec: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    sys.path.insert(0, str(_ROOT / "apps" / "web-server"))
    from fastapi import HTTPException
    from server.routes import specs

    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(
        "server.routes.projects.load_projects", lambda: {"demo": {"name": "demo"}}
    )
    _ingest(spec)

    def attach(repo: str) -> HTTPException:
        with pytest.raises(HTTPException) as caught:
            asyncio.run(
                specs.attach_pr(
                    "demo", "001", specs.PrAttachRequest(pr_number=9, repo_slug=repo)
                )
            )
        return caught.value

    before = (spec / "context" / "source.json").read_text()
    assert attach("other/repo").status_code == 409
    assert (spec / "context" / "source.json").read_text() == before

    _write(spec, {**_SOURCE, "branch": "evil"})
    refused = attach("acme/widgets")
    assert (refused.status_code, refused.detail) == (409, "identity_mismatch: branch")
    assert json.loads((spec / "context" / "source.json").read_text())["pr_number"] == 7

    path = spec / "context" / "source.json"
    path.write_text("{not json")
    refused = attach("acme/widgets")
    assert (refused.status_code, refused.detail) == (
        409,
        "identity_mismatch: source.json",
    )
    assert path.read_text() == "{not json"


@pytest.mark.parametrize(
    ("origin", "allowed"),
    [
        ("https://github.com/acme/widgets.git", True),
        ("https://github.com/acme/before-re-registration", False),
        ("https://ghe.example.invalid/acme/widgets", False),
        ("/srv/repos/widgets", False),
        (None, False),
    ],
)
def test_attach_pr_fills_an_empty_slug_only_with_the_origin_repository(
    spec: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    origin: str | None,
    allowed: bool,
) -> None:
    import asyncio

    sys.path.insert(0, str(_ROOT / "apps" / "web-server"))
    from fastapi import HTTPException
    from server.routes import specs

    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setattr(
        "server.routes.projects.load_projects", lambda: {"demo": {"name": "demo"}}
    )
    _write(spec, {"provider": "github"})
    si.record(spec, {"provider": "github"}, origin)
    attach = specs.attach_pr(
        "demo", "001", specs.PrAttachRequest(pr_number=9, repo_slug="Acme/Widgets")
    )

    if allowed:
        asyncio.run(attach)
        assert si.load(spec)["repo_slug"] == "Acme/Widgets"
        return
    with pytest.raises(HTTPException) as caught:
        asyncio.run(attach)
    assert (caught.value.status_code, caught.value.detail) == (
        409,
        "identity_mismatch: repo_slug",
    )
    assert "repo_slug" not in si.load(spec)
    assert "pr_number" not in si.load(spec)
