"""#1953: the triage report on a GitLab merge request. Stand-in HTTP only."""

from __future__ import annotations

import json
import re

import httpx
import pytest
from agents import source_identity, triager
from agents.verify_dispatch import VerifyJobConfig, build_verify_job_manifest
from runners.github.providers import gitlab_provider

_ORIGIN = "gitlab.example.com/group/sub/project"
_NOTES = "/api/v4/projects/group%2Fsub%2Fproject/merge_requests/42/notes"
_MARKER = "<!-- tfactory-triage-report -->"


class FakeGitLab:
    def __init__(self, fail: int | None = None) -> None:
        self.notes: list[dict] = []
        self.writes: list[tuple[str, str]] = []
        self.fail = fail
        self.user = "bot"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "gitlab.example.com"
        assert request.headers["PRIVATE-TOKEN"] == "tok"
        path = request.url.raw_path.decode().split("?")[0]
        assert "/issues/" not in path
        if path == "/api/v4/user":
            return httpx.Response(200, json={"username": self.user})
        if request.method == "GET":
            assert path == _NOTES
            return httpx.Response(200, json=self.notes)
        self.writes.append((request.method, path))
        if self.fail:
            return httpx.Response(self.fail, json={"message": "no"})
        body = json.loads(request.content)["body"]
        if request.method == "POST":
            assert path == _NOTES
            note = {"id": len(self.notes) + 1, "author": {"username": "bot"}}
            self.notes.append(note | {"body": body})
            return httpx.Response(201, json={"id": note["id"]})
        note_id = int(path.removeprefix(_NOTES + "/"))
        next(n for n in self.notes if n["id"] == note_id)["body"] = body
        return httpx.Response(200, json={"id": note_id})


@pytest.fixture
def gitlab(monkeypatch):
    fake = FakeGitLab()

    def _client(self):
        return httpx.AsyncClient(
            base_url=self._base_url,
            headers=self._headers,
            transport=httpx.MockTransport(fake),
        )

    monkeypatch.setattr(gitlab_provider.GitLabProvider, "_client", _client)
    monkeypatch.setenv("GITLAB_TOKEN", "tok")
    monkeypatch.setenv("GITLAB_INSTANCE_URL", "https://gitlab.example.com/")
    monkeypatch.setenv("TFACTORY_TRIAGER_PR_COMMENT", "1")
    return fake


def _post(tmp_path, report="# Verdict\n\npass", **changes):
    source = {
        "pr_number": 42,
        "provider": "gitlab",
        "repo_slug": "group/sub/project",
        "origin": _ORIGIN,
    } | changes
    return triager._run_pr_side_effect(tmp_path, tmp_path, source, report)


def test_the_report_is_posted_once_and_then_updated(tmp_path, gitlab):
    assert _post(tmp_path)["ok"] is True
    assert _post(tmp_path, "# Verdict\n\nfail")["ok"] is True
    assert gitlab.writes == [("POST", _NOTES), ("PUT", f"{_NOTES}/1")]
    assert [n["body"] for n in gitlab.notes] == [f"{_MARKER}\n# Verdict\n\nfail"]


def test_another_users_note_with_the_marker_is_left_alone(tmp_path, gitlab):
    gitlab.notes.append(
        {"id": 1, "author": {"username": "eve"}, "body": f"{_MARKER}\nmine"}
    )
    assert _post(tmp_path)["ok"] is True
    assert gitlab.writes == [("POST", _NOTES)]


def test_the_token_users_other_notes_are_left_alone(tmp_path, gitlab):
    other = {"id": 1, "author": {"username": "bot"}, "body": "LGTM"}
    gitlab.notes.append(dict(other))
    assert _post(tmp_path)["ok"] is True
    assert gitlab.writes == [("POST", _NOTES)]
    assert gitlab.notes[0] == other


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [None, 500])
async def test_a_triager_run_posts_and_keeps_its_result(
    tmp_path, gitlab, monkeypatch, fail
):
    """The real run path: inside an event loop, with the post failing or not."""
    gitlab.fail = fail
    for name in ("PLAN", "GENERATE", "EVALUATE", "TRIAGE"):
        monkeypatch.setenv(f"TFACTORY_AUTO_{name}", "0")
    monkeypatch.delenv("TFACTORY_TRIAGER_GIT_WRITE", raising=False)
    spec_dir = tmp_path / "workspaces" / "demo" / "specs" / "001-feat"
    for sub in ("context", "tests", "findings"):
        (spec_dir / sub).mkdir(parents=True)
    (tmp_path / "project").mkdir()
    (spec_dir / "status.json").write_text(json.dumps({"status": "evaluated"}))
    source = {
        "pr_number": 42,
        "provider": "gitlab",
        "repo_slug": "group/sub/project",
    }
    (spec_dir / "context" / "source.json").write_text(json.dumps(source))
    source_identity.record(spec_dir, source, f"https://{_ORIGIN}.git")
    verdict = {"test_id": "st0", "test_file": "tests/test_0.py", "verdict": "accept"}
    (spec_dir / "findings" / "verdicts.json").write_text(
        json.dumps({"verdicts": [verdict]})
    )
    (spec_dir / "tests" / "test_0.py").write_text("def test_0():\n    assert 1\n")

    assert await triager.run_triager(spec_dir, tmp_path / "project") is True

    status = json.loads((spec_dir / "status.json").read_text())
    assert status["status"] == "triaged"
    assert gitlab.writes == [("POST", _NOTES)]
    assert len(gitlab.notes) == (0 if fail else 1)


def test_report_text_cannot_run_a_quick_action(tmp_path, gitlab):
    _post(tmp_path, "ok\n/merge\n  /approve\na/b")
    body = gitlab.notes[0]["body"]
    assert not re.search(r"(?m)^\s*/", body)
    assert body.endswith("\n\\/merge\n  \\/approve\na/b")


def test_a_carriage_return_cannot_hide_a_quick_action(tmp_path, gitlab):
    _post(tmp_path, "ok\r/merge\r\n/close")
    assert gitlab.notes[0]["body"] == f"{_MARKER}\nok\n\\/merge\n\\/close"


def test_a_nameless_token_user_takes_over_no_note(tmp_path, gitlab):
    gitlab.user = ""
    gitlab.notes.append({"id": 1, "author": None, "body": f"{_MARKER}\nold"})
    assert _post(tmp_path)["ok"] is False
    assert not gitlab.writes


def test_switch_off_sends_nothing(tmp_path, gitlab, monkeypatch):
    monkeypatch.delenv("TFACTORY_TRIAGER_PR_COMMENT")
    result = _post(tmp_path)
    assert result["dry_run"] is True
    assert not gitlab.writes


@pytest.mark.parametrize(
    "changes",
    [
        {"origin": "other.example.com/group/sub/project"},
        {"origin": None},
        {"origin": "gitlab.example.com/other/project"},
        {"identity_missing": True},
    ],
)
def test_no_post_unless_the_recorded_repository_is_on_this_instance(
    tmp_path, gitlab, changes
):
    result = _post(tmp_path, **changes)
    assert "recorded repository" in result["reason"]
    assert not gitlab.writes


@pytest.mark.parametrize(
    "instance",
    [
        "https://[abc",
        "gitlab.example.com",
        "https://gitlab.example.com/gitlab",
        "ftp://gitlab.example.com",
        "https://user:pw@gitlab.example.com",
        "https://gitlab.example.com?a=1",
    ],
)
def test_an_unusable_instance_url_is_named_not_raised(
    tmp_path, gitlab, monkeypatch, instance
):
    monkeypatch.setenv("GITLAB_INSTANCE_URL", instance)
    result = _post(tmp_path)
    assert "GITLAB_INSTANCE_URL" in result["reason"]
    assert not gitlab.writes


def test_no_token_sends_nothing(tmp_path, gitlab, monkeypatch):
    monkeypatch.delenv("GITLAB_TOKEN")
    assert _post(tmp_path)["reason"] == "GITLAB_TOKEN is not set"
    assert not gitlab.writes


@pytest.mark.parametrize("status", [302, 403, 404, 500])
def test_a_failed_post_is_reported_not_raised(tmp_path, gitlab, status):
    gitlab.fail = status
    result = _post(tmp_path)
    assert result["ok"] is False
    assert result["error"]
    assert "tok" not in result["error"].split()
    assert (tmp_path / "pr_comment_body.md").exists()


def _job_env(provider: str | None = "gitlab") -> dict[str, dict]:
    values = {"provider": provider}
    identity = {"record": {"values": values}} if provider else None
    manifest = build_verify_job_manifest(
        VerifyJobConfig(
            job_id="proj:1953",
            image="img",
            spec_subpath="workspaces/p/specs/1",
            project_subpath="workspaces/p",
            workspace_uri="s3://b/k",
            source_identity=json.dumps(identity),
        )
    )
    spec = manifest["spec"]["template"]["spec"]
    return {e["name"]: e for e in spec["containers"][0]["env"]}


def test_only_a_posting_gitlab_task_gets_gitlab_settings(monkeypatch):
    monkeypatch.setenv("GITLAB_TOKEN", "tok")
    monkeypatch.setenv("GITLAB_INSTANCE_URL", "https://gitlab.example.com")
    monkeypatch.delenv("TFACTORY_VERIFY_PROVIDER_SECRET_NAME", raising=False)
    monkeypatch.delenv("TFACTORY_TRIAGER_PR_COMMENT", raising=False)
    gitlab_env = {"GITLAB_TOKEN", "GITLAB_INSTANCE_URL"}
    assert not gitlab_env & set(_job_env())
    for off in ("0", "false", "off"):
        monkeypatch.setenv("TFACTORY_TRIAGER_PR_COMMENT", off)
        assert not gitlab_env & set(_job_env())
    monkeypatch.setenv("TFACTORY_TRIAGER_PR_COMMENT", "1")
    assert _job_env()["GITLAB_TOKEN"]["value"] == "tok"
    assert _job_env()["GITLAB_INSTANCE_URL"]["value"] == "https://gitlab.example.com"
    for other in ("github", "azure_devops", None):
        assert not gitlab_env & set(_job_env(other))
    monkeypatch.setenv("TFACTORY_VERIFY_PROVIDER_SECRET_NAME", "provider")
    ref = _job_env()["GITLAB_TOKEN"]["valueFrom"]["secretKeyRef"]
    assert (ref["name"], ref["key"]) == ("provider", "gitlab-token")
    monkeypatch.setenv("TFACTORY_TRIAGER_PR_COMMENT", "0")
    assert not gitlab_env & set(_job_env())
