"""MCP creation tools against the real ingest route and a local git origin (#1574)."""

from __future__ import annotations

import importlib  # the package attribute may shadow the http_client module
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

_ROOT = Path(__file__).parent.parent / "apps"
for _path in (_ROOT / "backend", _ROOT / "web-server"):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from agents.tools_pkg.tools import task_control  # noqa: E402
from server.routes import specs  # noqa: E402

SPEC = "## Acceptance Criteria\n- The branch works"
NAMES = {
    "create_from_spec": "task_create_from_spec",
    "create_and_run": "task_create_and_run",
}


def _git(*args: object) -> str:
    return subprocess.run(
        ["git", *map(str, args)], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def cluster(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple:
    """A git origin behind https://github.com/owner/name.git, and the real ingest."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    origin = tmp_path / "origin"
    origin.mkdir()
    _git("-C", origin, "init", "-q", "-b", "main")
    ident = ("-c", "user.email=t@example.test", "-c", "user.name=T")
    (origin / "a.txt").write_text("base")
    _git("-C", origin, "add", ".")
    _git("-C", origin, *ident, "commit", "-qm", "base")
    _git("-C", origin, "checkout", "-qb", "feature")
    (origin / "b.txt").write_text("feature")
    _git("-C", origin, "add", ".")
    _git("-C", origin, *ident, "commit", "-qm", "feature")
    head = _git("-C", origin, "rev-parse", "HEAD")
    _git("-C", origin, "checkout", "-q", "main")

    for key, value in {
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"url.file://{origin}.insteadOf",
        "GIT_CONFIG_VALUE_0": "https://github.com/owner/name.git",
        "PROJECT_WORKSPACE_ROOT": str(tmp_path / "clones"),
        "TFACTORY_WORKSPACE_ROOT": str(tmp_path / "data"),
        "TFACTORY_API_URL": "https://tfactory.example",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    projects: dict = {}
    monkeypatch.setattr("server.routes.projects.load_projects", lambda: dict(projects))
    monkeypatch.setattr("server.routes.projects.save_projects", projects.update)
    monkeypatch.setattr("agents.planner.schedule_planner", lambda **kw: None)

    async def api(method, path, **kwargs):
        assert (method, path) == ("POST", "/api/specs/ingest")
        return await specs.ingest_spec(specs.SpecIngestRequest(**kwargs["json"]))

    monkeypatch.setattr(task_control, "_api", api)
    tools = {t.name: t.handler for t in task_control.create_task_control_tools()}

    async def call(kind, **extra):
        args = {"project_id": "af-id", "spec_id": "001-x", "confirm": True}
        args = {
            **args,
            "spec_text": SPEC,
            "repo": "owner/name",
            "base_ref": "main",
            **extra,
        }
        result = await tools[NAMES[kind]](args)
        return result.get("isError", False), result["content"][0]["text"]

    return call, head, tmp_path / "data", projects


@pytest.mark.parametrize("kind", NAMES)
async def test_remote_only_branch_is_the_tree_verified(cluster, kind):
    call, head, _, _ = cluster
    failed, text = await call(kind, branch="feature")
    assert not failed, text
    body = json.loads(text)
    assert (body["tree"], body["source_sha"]) == ("cluster_clone", head)


async def test_pr_number_without_a_ref_is_refused(cluster):
    call, _, data, projects = cluster
    failed, text = await call("create_from_spec", pr_number=7)
    assert failed, text
    assert "pr_number" in text and "branch" in text
    assert not data.exists() and not projects


@pytest.mark.parametrize(
    "repo", ["https://github.com/owner/name/pull/7", "bitbucket:group/project"]
)
async def test_unusable_repo_is_refused_not_ignored(cluster, repo):
    """A registered project's clone must not be verified in place of ``repo``."""
    call, _, data, projects = cluster
    failed, text = await call("create_from_spec", branch="feature")
    assert not failed, text
    pid = json.loads(text)["project_id"]
    failed, text = await call(
        "create_from_spec", project_id=pid, spec_id="002-y", repo=repo
    )
    assert failed, text
    assert "owner/name" in text
    assert not (data / "workspaces" / pid / "specs" / "002-y").exists()


@pytest.mark.parametrize(
    "repo",
    [
        "owner/name",
        " owner/name ",
        "https://github.com/owner/name",
        "https://github.com/owner/name.git/",
        "git@github.com:owner/name",
        "gitlab:group/sub/project",
        "azure_devops:org/project/repo",
    ],
)
def test_valid_repo_forms_are_accepted(monkeypatch, repo):
    monkeypatch.setenv("TFACTORY_API_URL", "https://tfactory.example")
    args = {"repo": repo, "pr_number": 7, "ref": "feature"}
    assert task_control._verify_args_error(args) is None
    if not repo.startswith(("gitlab:", "azure_devops:")):
        assert specs._github_slug(repo)  # the route checks it out, not just records


async def test_gitlab_preview_shows_the_registered_project(cluster):
    failed, text = await cluster[0](
        "create_from_spec", repo="gitlab:group/project", confirm=False
    )
    assert not failed, text
    assert json.loads(text)["tree"] == "cluster_project"


async def test_gitlab_repo_is_still_recorded(cluster):
    """A GitLab merge request can only be attached to a task recorded so (#1901)."""
    call, _, data, projects = cluster
    failed, text = await call("create_from_spec", branch="feature")
    assert not failed, text
    pid = json.loads(text)["project_id"]
    projects[pid]["clonedFrom"] = "https://gitlab.example.com/group/project"
    failed, text = await call(
        "create_from_spec", project_id=pid, spec_id="002-y", repo="gitlab:group/project"
    )
    assert not failed, text
    source = data / "workspaces" / pid / "specs" / "002-y" / "context" / "source.json"
    record = json.loads(source.read_text())
    assert (record["provider"], record["repo_slug"]) == ("gitlab", "group/project")


async def test_other_ingest_errors_carry_no_timeout_advice(cluster):
    call = cluster[0]
    failed, text = await call("create_from_spec", branch="feature")
    assert not failed, text
    pid = json.loads(text)["project_id"]
    failed, text = await call("create_from_spec", project_id=pid, branch="feature")
    assert failed, text
    assert "may still be cloning" not in text


def _answer_with(monkeypatch, handler) -> None:
    """Send the tool's ingest call through the real HTTP client to ``handler``."""
    http_client = importlib.import_module("agents.tools_pkg.http_client")

    async def client():
        return httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="https://tfactory.example"
        )

    monkeypatch.setattr(task_control, "_api", http_client.request)
    monkeypatch.setattr(http_client._state, "get_client", client)
    monkeypatch.setenv("TFACTORY_MCP_KEY", "test-key")


@pytest.mark.parametrize("status", [504, 524])
async def test_proxy_timeout_says_to_check_first(cluster, monkeypatch, status):
    _answer_with(monkeypatch, lambda _request: httpx.Response(status))
    failed, text = await cluster[0]("create_from_spec", branch="feature")
    assert failed, text
    assert "task_status" in text


async def test_timeout_reports_the_wait_and_says_not_to_repeat(cluster, monkeypatch):
    """The ingest POST waits 660s, not the 30s default."""

    def stall(request):
        raise httpx.ReadTimeout("slow clone", request=request)

    _answer_with(monkeypatch, stall)
    failed, text = await cluster[0]("create_from_spec", branch="feature")
    assert failed, text
    assert "660.0s" in text and "task_status" in text and "001-x" in text
