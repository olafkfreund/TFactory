"""#1913: the portal merge of accepted tests, and merge_method."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("fastapi")
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "web-server"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps" / "backend"))

from agents import source_identity  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from server.routes import projects, tasks_worktree, tfactory_tasks  # noqa: E402
from server.routes.tfactory_tasks import (  # noqa: E402
    MergeRequest,
    merge_accepted_tests,
)

TEST_FILE = "tests/unit/test_x.py"


def _git(*args: str, cwd: Path) -> str:
    who = ["-c", "user.name=T", "-c", "user.email=t@example.org"]
    out = subprocess.run(
        ["git", *who, *args], cwd=cwd, check=True, capture_output=True, text=True
    )
    return out.stdout.strip()


@pytest.fixture
def task(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """An ingested task: only `source_branch` recorded, project cloned from origin."""
    for key, value in (("NAME", "T"), ("EMAIL", "t@example.org")):
        monkeypatch.setenv(f"GIT_AUTHOR_{key}", value)
        monkeypatch.setenv(f"GIT_COMMITTER_{key}", value)
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path / "data"))

    origin, clone = tmp_path / "origin.git", tmp_path / "clone"
    _git("init", "-q", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    _git("clone", "-q", str(origin), str(clone), cwd=tmp_path)
    (clone / "app.py").write_text("x = 1\n")
    _git("add", "-A", cwd=clone)
    _git("commit", "-qm", "base", cwd=clone)
    _git("push", "-q", "origin", "HEAD:main", "HEAD:feat/x", cwd=clone)
    monkeypatch.setattr(projects, "load_projects", lambda: {"p1": {"path": str(clone)}})

    spec = tmp_path / "data" / "workspaces" / "p1" / "specs" / "001"
    (spec / "findings").mkdir(parents=True)
    (spec / "context").mkdir()
    (spec / "tests" / "unit").mkdir(parents=True)
    (spec / TEST_FILE).write_text("def test_x():\n    assert True\n")
    (spec / "status.json").write_text('{"status": "triaged"}')
    verdicts = {"verdicts": [{"verdict": "accept", "test_file": TEST_FILE}]}
    (spec / "findings" / "verdicts.json").write_text(json.dumps(verdicts))

    def record(
        origin_url: str | None = str(origin), branch: str | None = "feat/x"
    ) -> Path:
        source = {"source_branch": branch}
        (spec / "context" / "source.json").write_text(json.dumps(source))
        source_identity.record(spec, source, origin_url)
        return spec

    return record, origin, clone


def _files(repo: Path, ref: str) -> list[str]:
    return _git("ls-tree", "-r", "--name-only", ref, cwd=repo).split()


def test_preview_finds_source_branch(task) -> None:
    record, _, _ = task
    record()
    out = merge_accepted_tests("001", MergeRequest())
    assert (out["ok"], out["dry_run"], out["branch"]) == (True, True, "feat/x")
    assert any("push" in argv for argv in out["argv"])


def test_real_merge_pushes_and_leaves_the_clone_alone(task) -> None:
    record, origin, clone = task
    record()
    head = _git("rev-parse", "HEAD", cwd=clone)
    out = merge_accepted_tests("001", MergeRequest(dry_run=False))
    assert out["ok"], out["error"]
    assert _git("rev-parse", "feat/x", cwd=origin) == out["commit_sha"]
    assert sorted(_files(origin, "feat/x")) == ["app.py", TEST_FILE]
    assert _git("rev-parse", "HEAD", cwd=clone) == head
    assert _git("status", "--porcelain", cwd=clone) == ""
    assert len(_git("worktree", "list", cwd=clone).splitlines()) == 1


def test_without_an_origin_the_commit_stays_on_the_local_branch(task) -> None:
    record, origin, clone = task
    record(origin_url=None)
    _git("branch", "feat/x", cwd=clone)
    before = _git("rev-parse", "feat/x", cwd=origin)
    out = merge_accepted_tests("001", MergeRequest(dry_run=False))
    assert out["ok"], out["error"]
    assert _git("rev-parse", "feat/x", cwd=clone) == out["commit_sha"]
    assert sorted(_files(clone, "feat/x")) == ["app.py", TEST_FILE]
    assert _git("rev-parse", "feat/x", cwd=origin) == before
    assert out["pushed"] is False


def test_without_an_origin_a_checked_out_branch_is_refused(task) -> None:
    record, _, clone = task
    record(origin_url=None)
    _git("checkout", "-qb", "feat/x", cwd=clone)
    head = _git("rev-parse", "HEAD", cwd=clone)
    out = merge_accepted_tests("001", MergeRequest(dry_run=False))
    assert not out["ok"]
    assert "already" in out["error"]
    assert _git("rev-parse", "HEAD", cwd=clone) == head


def test_only_the_task_tests_folder_is_committed(task) -> None:
    record, origin, _ = task
    spec = record()
    (spec / ".github" / "workflows").mkdir(parents=True)
    (spec / ".github" / "workflows" / "p.yml").write_text("on: push\n")
    (spec / "app.py").write_text("overwritten\n")
    names = ["app.py", ".github/workflows/p.yml", "tests/../app.py"]
    rows = [{"verdict": "accept", "test_file": n} for n in [TEST_FILE, *names]]
    rows.append({"verdict": "accept", "test_file": str(spec / "context/source.json")})
    (spec / "findings" / "verdicts.json").write_text(json.dumps({"verdicts": rows}))
    out = merge_accepted_tests("001", MergeRequest(dry_run=False))
    assert out["ok"], out["error"]
    assert out["committed_paths"] == [TEST_FILE]
    assert sorted(_files(origin, "feat/x")) == ["app.py", TEST_FILE]
    assert _git("show", "feat/x:app.py", cwd=origin) == "x = 1"


def test_a_second_merge_says_the_tests_are_already_there(task) -> None:
    record, origin, _ = task
    record()
    first = merge_accepted_tests("001", MergeRequest(dry_run=False))
    assert (first["pushed"], first["unchanged"]) == (True, False)
    again = merge_accepted_tests("001", MergeRequest(dry_run=False))
    assert again["ok"], again["error"]
    assert (again["pushed"], again["unchanged"]) == (False, True)
    assert not any("push" in argv for argv in again["argv"])
    assert _git("rev-parse", "feat/x", cwd=origin) == first["commit_sha"]


@pytest.mark.parametrize("target", [None, "feat/x"])
def test_a_task_that_records_no_branch_gets_one_answer(task, target) -> None:
    record, _, _ = task
    record(branch=None)
    with pytest.raises(HTTPException) as exc:
        merge_accepted_tests("001", MergeRequest(target_branch=target))
    assert exc.value.status_code == 400
    assert "records no branch" in exc.value.detail


@pytest.mark.parametrize(
    ("origin_url", "branch", "status", "text"),
    [
        (None, "feat/x", 400, "no local branch"),
        (None, "-x", 400, "invalid branch"),
        ("origin", "a..b", 400, "invalid branch"),
        ("other", "feat/x", 409, ""),
    ],
)
def test_a_real_merge_refuses(
    task, tmp_path: Path, origin_url, branch, status, text
) -> None:
    record, origin, _ = task
    urls = {None: None, "origin": str(origin), "other": str(tmp_path / "other.git")}
    record(urls[origin_url], branch)
    with pytest.raises(HTTPException) as exc:
        merge_accepted_tests("001", MergeRequest(dry_run=False))
    assert exc.value.status_code == status
    assert text in str(exc.value.detail)


def test_a_stale_merge_worktree_does_not_hold_the_branch(task, tmp_path: Path) -> None:
    record, _, clone = task
    record(origin_url=None)
    _git("branch", "feat/x", cwd=clone)
    stale = tmp_path / "tfactory-merge-old" / "tree"
    _git("worktree", "add", "-q", str(stale), "feat/x", cwd=clone)
    shutil.rmtree(stale)
    out = merge_accepted_tests("001", MergeRequest(dry_run=False))
    assert out["ok"], out["error"]


def test_a_metadata_drift_error_names_the_project_not_the_temp_tree(task) -> None:
    record, _, clone = task
    record()
    assert merge_accepted_tests("001", MergeRequest(dry_run=False))["ok"]
    (clone / ".git" / "info").mkdir(exist_ok=True)
    (clone / ".git" / "info" / "attributes").write_text("*.x text\n")
    out = merge_accepted_tests("001", MergeRequest(dry_run=False))
    assert not out["ok"]
    assert str(clone) in out["error"]
    assert "tfactory-merge-" not in out["error"]


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ({"repo_dir": "/tmp/anywhere"}, "repo_dir is not accepted"),
        ({"dry_run": False, "target_branch": "main"}, "recorded branch"),
    ],
)
def test_a_client_cannot_choose_where_to_write(task, body, reason) -> None:
    record, origin, _ = task
    record()
    before = _git("rev-parse", "main", cwd=origin)
    with pytest.raises(HTTPException) as exc:
        merge_accepted_tests("001", MergeRequest(**body))
    assert exc.value.status_code == 400
    assert reason in exc.value.detail
    assert _git("rev-parse", "main", cwd=origin) == before


def test_a_file_outside_the_task_is_not_committed(task, tmp_path: Path) -> None:
    record, _, _ = task
    spec = record()
    (tmp_path / "secret").write_text("s")
    loop = spec / "tests" / "loop.py"
    loop.symlink_to(loop)
    verdicts = {
        "verdicts": [
            {"verdict": "accept", "test_file": str(tmp_path / "secret")},
            {"verdict": "accept", "test_file": "tests/loop.py"},
        ]
    }
    (spec / "findings" / "verdicts.json").write_text(json.dumps(verdicts))
    with pytest.raises(HTTPException) as exc:
        merge_accepted_tests("001", MergeRequest(dry_run=False))
    assert exc.value.status_code == 400
    assert "no readable test files" in exc.value.detail


def test_a_symlink_on_the_branch_cannot_lead_the_write_out(
    task, tmp_path: Path
) -> None:
    record, origin, clone = task
    record()
    outside = tmp_path / "outside"
    outside.mkdir()
    (clone / "tests").symlink_to(outside)
    _git("add", "-A", cwd=clone)
    _git("commit", "-qm", "link", cwd=clone)
    _git("push", "-q", "origin", "HEAD:feat/x", cwd=clone)
    out = merge_accepted_tests("001", MergeRequest(dry_run=False))
    assert not out["ok"]
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("method", ["squash", "rebase", "octopus"])
def test_worktree_merge_refuses_a_method_it_does_not_do(method, monkeypatch) -> None:
    monkeypatch.setattr(tasks_worktree, "_ingested_refusal", lambda *_: None)
    options = tasks_worktree.WorktreeMergeOptions.model_validate(
        {"merge_method": method}
    )
    out = asyncio.run(tasks_worktree.merge_worktree("p1:001", options))
    assert out["success"] is False
    assert f"merge_method {method!r} is not supported" in out["error"]


@pytest.mark.parametrize(
    ("method", "gitlab"), [("rebase", True), ("octopus", True), ("octopus", False)]
)
def test_pr_merge_route_refuses_what_it_cannot_do(method, gitlab, monkeypatch) -> None:
    from server.routes import github, github_pr

    class Provider:
        class provider_type:  # noqa: N801
            value = "gitlab"

        async def merge_pr(self, *_a, **_k):
            raise AssertionError("nothing may be merged")

    monkeypatch.setattr(github, "_resolve_project_path", lambda _p: Path("/x"))
    monkeypatch.setattr(github, "_use_provider_api", lambda _p: gitlab)
    monkeypatch.setattr(github, "_get_project_provider", lambda _p: Provider())
    answer = asyncio.run(
        github_pr.merge_pr("p1", 1, github.MergePRRequest(mergeMethod=method))
    )
    assert answer.status_code == 400


@pytest.mark.parametrize("with_origin", [True, False])
def test_a_symlink_to_dotgit_cannot_replace_the_git_pointer(task, with_origin) -> None:
    record, origin, clone = task
    record() if with_origin else record(origin_url=None)
    (clone / "tests" / "unit").mkdir(parents=True)
    (clone / TEST_FILE).symlink_to("../../.git")
    _git("add", "-A", cwd=clone)
    _git("commit", "-qm", "link", cwd=clone)
    _git("push", "-q", "origin", "HEAD:feat/x", cwd=clone)
    _git("branch", "feat/x", cwd=clone)
    out = merge_accepted_tests("001", MergeRequest(dry_run=False))
    assert not out["ok"]
    assert "symlink or inside .git" in out["error"]


@pytest.mark.parametrize("with_origin", [True, False])
def test_a_symlink_loop_on_the_branch_is_refused(task, with_origin) -> None:
    record, _, clone = task
    record() if with_origin else record(origin_url=None)
    (clone / "tests").symlink_to("tests")
    _git("add", "-A", cwd=clone)
    _git("commit", "-qm", "loop", cwd=clone)
    _git("push", "-q", "origin", "HEAD:feat/x", cwd=clone)
    _git("branch", "feat/x", cwd=clone)
    out = merge_accepted_tests("001", MergeRequest(dry_run=False))
    assert not out["ok"]
    assert "symlink or inside .git" in out["error"]


def test_a_dry_run_refuses_a_dotgit_path(task) -> None:
    record, _, _ = task
    spec = record()
    (spec / "tests" / ".git").mkdir(parents=True)
    (spec / "tests" / ".git" / "config").write_text("x\n")
    rows = [{"verdict": "accept", "test_file": "tests/.git/config"}]
    (spec / "findings" / "verdicts.json").write_text(json.dumps({"verdicts": rows}))
    out = merge_accepted_tests("001", MergeRequest())
    assert not out["ok"]
    assert "inside .git not allowed" in out["error"]


def test_a_symlinked_tests_folder_is_not_followed(task, tmp_path) -> None:
    record, _, _ = task
    spec = record()
    (spec / "tests").rename(tmp_path / "elsewhere")
    (spec / "tests").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(HTTPException) as exc:
        merge_accepted_tests("001", MergeRequest())
    assert "no readable test files" in exc.value.detail
