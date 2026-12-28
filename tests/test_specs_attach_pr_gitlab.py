"""#1901: a GitLab project can attach its own merge request, and no other."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

_WEB = Path(__file__).parent.parent / "apps" / "web-server"
if str(_WEB) not in sys.path:
    sys.path.insert(0, str(_WEB))

pytest.importorskip("fastapi")

from agents import source_identity  # noqa: E402
from fastapi import HTTPException, Request  # noqa: E402
from runners.github.providers.gitlab_provider import GitLabProvider  # noqa: E402
from server.routes.specs import PrAttachRequest, attach_pr  # noqa: E402

_URL = "https://oauth2:s3cret@git.example.com/Group/sub/project.git"
_PATH = "Group/sub/project"


def _setup(
    tmp_path: Path,
    monkeypatch,
    *,
    cloned: str | None = _URL,
    provider: str = "gitlab",
    slug: str | None = _PATH,
    origin: str | None = _URL,
    status: str | None = None,
) -> Path:
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))
    entry = {"name": "demo", "path": str(tmp_path)}
    if cloned:
        entry["clonedFrom"] = cloned
    monkeypatch.setattr("server.routes.projects.load_projects", lambda: {"pid": entry})

    async def allow(*_a: object) -> None:
        return None

    monkeypatch.setattr("server.routes.specs.require_project_role", allow)

    def no_gh(*_a: object, **_k: object) -> None:
        raise AssertionError("gh must not run for a gitlab: slug")

    monkeypatch.setattr("server.routes.github._get_repo_full_name", no_gh)
    monkeypatch.setattr("tools.pr_comment.post_pr_comment", no_gh)
    spec_dir = tmp_path / "workspaces" / "pid" / "specs" / "048-feat"
    (spec_dir / "context").mkdir(parents=True)
    (spec_dir / "findings").mkdir(parents=True)
    source = {"provider": provider, "repo_slug": slug}
    (spec_dir / "context" / "source.json").write_text(json.dumps(source))
    source_identity.record(spec_dir, source, origin)
    if status:
        (spec_dir / "status.json").write_text(json.dumps({"status": status}))
        (spec_dir / "findings" / "pr_comment_body.md").write_text("# Report\n")
    return spec_dir


async def _attach(slug: str | None) -> dict:
    return await attach_pr(
        "demo",
        "048-feat",
        PrAttachRequest(pr_number=7, repo_slug=slug),
        Request({"type": "http", "headers": []}),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["triaged", "evaluating"])
async def test_a_finished_verify_is_posted_on_the_merge_request(
    tmp_path, monkeypatch, state
) -> None:
    sent: list[tuple[str, str]] = []

    def gitlab(request: httpx.Request) -> httpx.Response:
        path = request.url.raw_path.decode().split("?")[0]
        if path == "/api/v4/user":
            return httpx.Response(200, json={"username": "bot"})
        if request.method == "GET":
            return httpx.Response(200, json=[])
        sent.append((request.method, path))
        return httpx.Response(201, json={"id": 5})

    monkeypatch.setattr(
        GitLabProvider,
        "_client",
        lambda self: httpx.AsyncClient(
            base_url=self._base_url, transport=httpx.MockTransport(gitlab)
        ),
    )
    monkeypatch.setenv("GITLAB_TOKEN", "tok")
    monkeypatch.setenv("GITLAB_INSTANCE_URL", "https://git.example.com")
    monkeypatch.setenv("TFACTORY_TRIAGER_PR_COMMENT", "1")
    _setup(tmp_path, monkeypatch, status=state)

    out = await _attach(f"gitlab:{_PATH}")

    if state != "triaged":  # the triager posts later; two posts would race
        assert not out.get("posted")
        assert not sent
        return
    assert out["posted"]["ok"] is True
    notes = "/api/v4/projects/Group%2Fsub%2Fproject/merge_requests/7/notes"
    assert sent == [("POST", notes)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        _URL,
        "git@git.example.com:Group/sub/project.git",
        "ssh://git@git.example.com:22/Group/sub/project",
        "https://git.example.com:8443/Group/sub/project",
    ],
)
async def test_own_merge_request_is_recorded(
    tmp_path, monkeypatch, caplog, url
) -> None:
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("GITLAB_INSTANCE_URL", "https://git.example.com")
    monkeypatch.delenv("TFACTORY_TRIAGER_PR_COMMENT", raising=False)
    spec_dir = _setup(tmp_path, monkeypatch, cloned=url, origin=url, status="triaged")
    out = await _attach(f"gitlab:{_PATH}")
    src = json.loads((spec_dir / "context" / "source.json").read_text())
    assert (src["pr_number"], src["repo_slug"]) == (7, _PATH)
    assert out["attached"] is True
    assert (out["posted"]["ok"], out["posted"]["dry_run"]) == (True, True)
    assert "s3cret" not in json.dumps(out)
    assert "s3cret" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("setup", "slug", "code"),
    [
        ({}, "gitlab:Group/sub/other", 404),
        ({}, "gitlab:sub/project", 404),
        ({}, "gitlab:group/sub/project", 404),  # case differs
        ({}, _PATH, 404),  # unqualified reads as GitHub
        ({"cloned": None}, f"gitlab:{_PATH}", 404),
        # A local path, and a github.com clone, each with a record that agrees.
        ({"cloned": f"/{_PATH}", "origin": f"/{_PATH}"}, f"gitlab:{_PATH}", 404),
        (
            {
                "cloned": "https://github.com/group/sub/project",
                "origin": "https://github.com/group/sub/project",
                "slug": "group/sub/project",
            },
            "gitlab:group/sub/project",
            404,
        ),
        # Same group/project on another host than the one the task was ingested from.
        ({"cloned": f"https://other.example.com/{_PATH}"}, f"gitlab:{_PATH}", 409),
        ({"origin": None}, f"gitlab:{_PATH}", 409),
        ({"provider": "github"}, f"gitlab:{_PATH}", 409),
        ({"slug": "Group/sub/other"}, f"gitlab:{_PATH}", 409),
        ({"slug": None}, f"gitlab:{_PATH}", 409),
        ({}, "azure_devops:org/project/repo", 422),
        ({}, "bitbucket:workspace/repo", 422),
        ({}, "gitea:owner/repo", 422),
        ({}, "forgejo:owner/repo", 422),
        ({}, "gitlab:", 422),
    ],
)
async def test_anything_else_is_refused(
    tmp_path, monkeypatch, caplog, setup, slug, code
) -> None:
    caplog.set_level(logging.DEBUG)
    spec_dir = _setup(tmp_path, monkeypatch, **setup)
    before = (spec_dir / "context" / "source.json").read_bytes()
    with pytest.raises(HTTPException) as caught:
        await _attach(slug)
    assert caught.value.status_code == code
    assert "s3cret" not in str(caught.value.detail)
    assert "s3cret" not in caplog.text
    assert (spec_dir / "context" / "source.json").read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "ssh://git@github.com:443/group/project",
        "https://github.com:8443/group/project",
        "ssh://git@ssh.github.com:443/group/project",
        "https://www.github.com/group/project",
        "https://github.com./group/project",
        "https://%67ithub.com/group/project",
        "https://\uff47ithub.com/group/project",
    ],
)
async def test_no_spelling_of_github_is_gitlab(tmp_path, monkeypatch, url) -> None:
    spec_dir = _setup(
        tmp_path, monkeypatch, cloned=url, origin=url, slug="group/project"
    )
    before = (spec_dir / "context" / "source.json").read_bytes()
    with pytest.raises(HTTPException) as caught:
        await _attach("gitlab:group/project")
    assert caught.value.status_code == 404
    assert (spec_dir / "context" / "source.json").read_bytes() == before


@pytest.mark.asyncio
async def test_a_task_with_no_record_is_refused(tmp_path, monkeypatch) -> None:
    spec_dir = _setup(tmp_path, monkeypatch)
    source_identity.record_path(spec_dir).unlink()
    with pytest.raises(HTTPException) as caught:
        await _attach(f"gitlab:{_PATH}")
    assert caught.value.status_code == 409


@pytest.mark.asyncio
async def test_the_checkout_origin_is_not_read(tmp_path, monkeypatch) -> None:
    _setup(tmp_path, monkeypatch, cloned=None)
    for args in (["init", "-q"], ["remote", "add", "origin", _URL]):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True)
    with pytest.raises(HTTPException) as caught:
        await _attach(f"gitlab:{_PATH}")
    assert caught.value.status_code == 404
