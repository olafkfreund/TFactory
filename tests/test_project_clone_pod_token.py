"""Pod GitHub credentials for project clones and Auto-Fix refreshes (#1777)."""

import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "apps/web-server"))

from server.routes import projects, specs
from server.services import auto_fix_service
from server.services import project_workspace_service as workspace

GITHUB_URL = "https://github.com/o/r.git"
POD_CREDENTIAL = ("x-access-token", "tok")


def test_pod_credential_url_table(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    for url in ("https://github.com/o/r", GITHUB_URL, "https://GitHub.com/o/r/"):
        assert workspace.pod_github_credential(url) == POD_CREDENTIAL

    for url in (
        "http://github.com/o/r",
        "https://gitlab.com/o/r",
        "https://github.com.evil.test/o/r",
        "https://g\u0131thub.com/o/r",
        "https://github.com:443/o/r",
        "https://github.com:/o/r",
        "https://u@github.com/o/r",
        "https://github.com/o/r?x=1",
        "https://github.com/o/r#f",
        "https://github.com/o/r/extra",
        "git@github.com:o/r.git",
    ):
        assert workspace.pod_github_credential(url) is None, url

    for key in ("GITHUB_TOKEN", "GH_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    assert workspace.pod_github_credential(GITHUB_URL) is None


@pytest.fixture
def mock_clone(monkeypatch, tmp_path):
    clone = AsyncMock(return_value=tmp_path)
    monkeypatch.setattr(workspace, "clone_or_update", clone)
    monkeypatch.setattr(projects, "load_projects", dict)
    monkeypatch.setattr(projects, "save_projects", lambda data: None)
    return clone


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key,other", [("GITHUB_TOKEN", "GH_TOKEN"), ("GH_TOKEN", "GITHUB_TOKEN")]
)
async def test_create_project_uses_pod_token(monkeypatch, mock_clone, key, other):
    monkeypatch.setenv(key, "tok")
    monkeypatch.delenv(other, raising=False)
    await projects.create_project(projects.ProjectCreate(gitUrl=GITHUB_URL))
    assert mock_clone.await_args.kwargs["credential"] == POD_CREDENTIAL


@pytest.mark.asyncio
async def test_stored_credential_wins(monkeypatch, mock_clone):
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    stored = ("user", "stored")
    monkeypatch.setattr(
        projects, "_resolve_git_credential", AsyncMock(return_value=stored)
    )
    await projects.create_project(
        projects.ProjectCreate(gitUrl=GITHUB_URL, gitCredentialId="c1")
    )
    assert mock_clone.await_args.kwargs["credential"] == stored


def test_askpass_answers_only_the_bound_host():
    def answer(env, prompt):
        result = subprocess.run(
            [env["GIT_ASKPASS"], prompt],
            env={**os.environ, **env},
            capture_output=True,
            text=True,
            check=False,
        )
        return result.returncode, result.stdout

    other = "Password for 'https://x-access-token@evil.test': "
    with workspace._git_askpass_env(*POD_CREDENTIAL, host="github.com") as env:
        assert answer(env, "Password for 'https://x-access-token@github.com': ") == (
            0,
            "tok",
        )
        assert answer(env, other) == (1, "")
        assert answer(env, "Username for 'https://github.com': ") == (
            0,
            "x-access-token",
        )
    with workspace._git_askpass_env(*POD_CREDENTIAL) as env:
        assert answer(env, other) == (0, "tok")


@pytest.mark.parametrize("host", [None, "github.com"])
def test_askpass_env_disables_credential_helpers(host, monkeypatch):
    monkeypatch.delenv("GIT_CONFIG_PARAMETERS", raising=False)
    with workspace._git_askpass_env(*POD_CREDENTIAL, host=host) as env:
        assert (
            env["GIT_CONFIG_PARAMETERS"]
            == "'credential.helper=' 'credential.useHttpPath=false'"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url,credential", [(GITHUB_URL, POD_CREDENTIAL), ("https://gitlab.com/o/r", None)]
)
async def test_pull_clone_uses_pod_token(
    monkeypatch, tmp_path, mock_clone, url, credential
):
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setattr(
        projects,
        "load_projects",
        lambda: {"project": {"path": str(tmp_path), "clonedFrom": url}},
    )
    await auto_fix_service._pull_clone_if_any("project")
    assert mock_clone.await_args.kwargs["credential"] == credential


def test_bound_prompt_host_follows_git_spelling():
    """The bound host is spelled as git prints it; other URLs stay unbound (diff review r1 F1)."""
    from server.services import project_workspace_service as pws

    assert (
        pws._bound_prompt_host("https://github.com/o/r.git", "x-access-token")
        == "github.com"
    )
    assert (
        pws._bound_prompt_host("https://GitHub.com/o/r/", "x-access-token")
        == "GitHub.com"
    )
    assert pws._bound_prompt_host("https://git.example.com:8443/o/r", "u") is None
    assert pws._bound_prompt_host("http://host.test/o/r", "u") is None
    assert pws._bound_prompt_host("https://github.com/o/r", "a+b") is None


def test_askpass_matches_the_exact_prompt(tmp_path):
    """Only git's exact prompt gets the password, for a mixed-case host too."""
    import subprocess

    from server.services import project_workspace_service as pws

    with pws._git_askpass_env("x-access-token", "tok", host="GitHub.com") as env:
        run = lambda prompt: subprocess.run(  # noqa: E731
            [env["GIT_ASKPASS"], prompt],
            env={**os.environ, **env},
            capture_output=True,
            text=True,
        )
        assert run("Password for 'https://x-access-token@GitHub.com': ").stdout == "tok"
        longer = run("Password for 'https://x-access-token@GitHub.com.evil.test': ")
        assert (longer.stdout, longer.returncode) == ("", 1)
        suffixed = run("Password for 'https://x-access-token@GitHub.com': extra")
        assert (suffixed.stdout, suffixed.returncode) == ("", 1)


def test_credential_helper_reset_wins_over_inherited_git_config(monkeypatch, tmp_path):
    """Git's effective config: an inherited helper is reset last; useHttpPath is off (diff review r1)."""
    monkeypatch.setenv(
        "GIT_CONFIG_PARAMETERS",
        "'credential.helper=cache' 'credential.useHttpPath=true'",
    )
    env = {**os.environ, **workspace._no_credential_helper_env()}

    def git_config(*args: str) -> list[str]:
        out = subprocess.run(  # noqa: S603 - fixed git argv in a test
            ["git", "config", *args],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        return out.stdout.splitlines()

    assert git_config("--get-all", "credential.helper")[-1] == ""
    assert git_config("--get", "credential.useHttpPath") == ["false"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url,expected",
    [(GITHUB_URL, POD_CREDENTIAL), ("https://gitlab.example/o/r.git", None)],
)
async def test_spec_clones_select_pod_credential(
    monkeypatch, tmp_path, mock_clone, url, expected
):
    monkeypatch.setenv("GITHUB_TOKEN", POD_CREDENTIAL[1])
    monkeypatch.setattr(workspace, "workspace_root", lambda: tmp_path)
    await specs._clone_named_repo(url)
    assert mock_clone.await_args.kwargs["credential"] == expected
    await specs._clone_and_register_project(url, branch=None, name="r")
    assert mock_clone.await_args.kwargs["credential"] == expected


@pytest.mark.parametrize("url", [None, "https://gitlab.example/o/r.git"])
def test_spec_fetch_without_pod_auth(monkeypatch, url):
    monkeypatch.setenv("GITHUB_TOKEN", POD_CREDENTIAL[1])
    with specs._pod_git_auth(url) as env:
        assert env == {}


def test_spec_fetch_binds_password_prompt(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", POD_CREDENTIAL[1])
    with specs._pod_git_auth(GITHUB_URL) as env:
        assert (
            env["GIT_PASS_PROMPT"] == "Password for 'https://x-access-token@github.com'"
        )


@pytest.mark.asyncio
async def test_refresh_replaces_stale_origin_without_credentials(tmp_path):
    def git(*args):
        return subprocess.run(
            ["git", *map(str, args)],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    bare = tmp_path / "remote.git"
    git("init", "--bare", "-b", "main", bare)
    checkout = tmp_path / "checkout"
    git("clone", bare, checkout)
    git(
        "-C",
        checkout,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=t@example.test",
        "commit",
        "--allow-empty",
        "-m",
        "initial",
    )
    git("-C", checkout, "push", "origin", "HEAD:main")
    git("-C", checkout, "remote", "set-url", "origin", tmp_path / "gone")
    git("-C", checkout, "config", f"url.{bare}.insteadOf", GITHUB_URL)
    await workspace.clone_or_update(
        GITHUB_URL, slug="checkout", root=tmp_path, credential=None
    )
    assert git("-C", checkout, "config", "remote.origin.url") == GITHUB_URL
