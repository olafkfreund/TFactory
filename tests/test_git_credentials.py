#!/usr/bin/env python3
"""Tests for #82 PR-C — Git credentials table + clone-service wiring.

Covers:
- ``_inject_credential`` rewrites HTTPS URLs and leaves SSH untouched
- ``clone_or_update(credential=...)`` passes the embedded URL to git
  and restores the sanitized origin afterwards (so the token doesn't
  end up in ``.git/config``)
- The GitCredential model imports cleanly and exposes the right
  attributes (the encrypted-at-rest column is opaque to consumers)
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

_WEB_SERVER = Path(__file__).parent.parent / "apps" / "web-server"
if str(_WEB_SERVER) not in sys.path:
    sys.path.insert(0, str(_WEB_SERVER))


# ---------------------------------------------------------------------------
# _inject_credential
# ---------------------------------------------------------------------------


def test_inject_credential_rewrites_https():
    # Security review H1: the URL carries the USERNAME only -- the token is
    # delivered out-of-band via GIT_ASKPASS, never embedded in the URL/argv.
    from server.services.project_workspace_service import _inject_credential

    out = _inject_credential("https://github.com/olaf/repo.git", username="oauth2")
    assert out == "https://oauth2@github.com/olaf/repo.git"
    assert "ghp_secret" not in out  # no token anywhere


def test_inject_credential_leaves_ssh_untouched():
    """SSH URLs auth via keys, not URLs — must not be rewritten."""
    from server.services.project_workspace_service import _inject_credential

    url = "git@github.com:olaf/repo.git"
    assert _inject_credential(url, "oauth2") == url


def test_inject_credential_handles_nested_paths():
    from server.services.project_workspace_service import _inject_credential

    out = _inject_credential("https://gitlab.com/group/sub/repo.git", "oauth2")
    assert out == "https://oauth2@gitlab.com/group/sub/repo.git"


# ---------------------------------------------------------------------------
# clone_or_update with credential
# ---------------------------------------------------------------------------


def _mock_proc(returncode: int = 0):
    proc = MagicMock()
    proc.returncode = returncode

    async def _communicate():
        return (b"", b"")

    proc.communicate = _communicate
    proc.kill = MagicMock()
    return proc


@pytest.mark.asyncio
async def test_clone_or_update_with_credential_injects_then_sanitizes(tmp_path):
    """Fresh clone with a credential: the URL carries the username only and the
    token is delivered via GIT_ASKPASS (never in argv, review H1); the sanitized
    origin is then set via ``git remote set-url``."""
    from server.services import project_workspace_service as svc

    captured: list[list[str]] = []
    captured_env: list[dict] = []

    async def fake_create_subprocess_exec(*args, **kw):
        captured.append(list(args))
        captured_env.append(kw.get("env") or {})
        return _mock_proc(returncode=0)

    with patch("asyncio.create_subprocess_exec", new=fake_create_subprocess_exec):
        await svc.clone_or_update(
            git_url="https://github.com/me/private.git",
            branch="main",
            root=tmp_path,
            credential=("oauth2", "ghp_secret"),
        )

    # The clone URL carries the username only -- the token must NOT be in argv.
    clone_idx = next(i for i, c in enumerate(captured) if c[1] == "clone")
    clone_cmd = captured[clone_idx]
    assert any("oauth2@github.com" in arg for arg in clone_cmd), clone_cmd
    assert all("ghp_secret" not in arg for arg in clone_cmd), "token leaked into argv"
    # The token is delivered out-of-band via GIT_ASKPASS (GIT_PASS env).
    assert captured_env[clone_idx].get("GIT_PASS") == "ghp_secret"

    # After clone, ``git remote set-url`` must restore the sanitized URL.
    sanitize_cmd = next(
        (c for c in captured if c[1] == "remote" and c[2] == "set-url"),
        None,
    )
    assert sanitize_cmd is not None, "Origin must be sanitized post-clone"
    assert sanitize_cmd[-1] == "https://github.com/me/private.git"
    assert "ghp_secret" not in sanitize_cmd[-1], "Sanitized URL leaked the token"


@pytest.mark.asyncio
async def test_clone_or_update_existing_dir_sets_origin_for_fetch(tmp_path):
    """Update path (clone dir already exists): origin is rewritten to
    include the token for the fetch+pull, then restored afterwards."""
    from server.services import project_workspace_service as svc

    workspace = tmp_path / "me-private"
    (workspace / ".git").mkdir(parents=True)

    captured: list[list[str]] = []

    async def fake_create_subprocess_exec(*args, **kw):
        captured.append(list(args))
        return _mock_proc(returncode=0)

    with patch("asyncio.create_subprocess_exec", new=fake_create_subprocess_exec):
        await svc.clone_or_update(
            git_url="https://github.com/me/private.git",
            root=tmp_path,
            credential=("oauth2", "ghp_secret"),
        )

    cmd_names = [c[1] for c in captured]
    assert cmd_names.count("clone") == 0  # update path, not fresh clone
    assert "fetch" in cmd_names
    assert "pull" not in cmd_names  # no branch: reset to origin default (#1594)
    # Two ``remote set-url`` calls: one to inject, one to sanitize.
    set_url_calls = [c for c in captured if c[1:3] == ["remote", "set-url"]]
    assert len(set_url_calls) == 2
    # Final call restores the sanitized URL.
    assert set_url_calls[-1][-1] == "https://github.com/me/private.git"
    assert "ghp_secret" not in set_url_calls[-1][-1]


@pytest.mark.asyncio
async def test_clone_or_update_without_credential_unchanged(tmp_path):
    """Backward compat — calling without ``credential`` produces no
    ``remote set-url`` calls (no token injection happened)."""
    from server.services import project_workspace_service as svc

    captured: list[list[str]] = []

    async def fake_create_subprocess_exec(*args, **kw):
        captured.append(list(args))
        return _mock_proc(returncode=0)

    with patch("asyncio.create_subprocess_exec", new=fake_create_subprocess_exec):
        await svc.clone_or_update(
            git_url="https://github.com/me/public.git",
            root=tmp_path,
        )

    set_url_calls = [c for c in captured if c[1:3] == ["remote", "set-url"]]
    assert set_url_calls == [], (
        f"No ``remote set-url`` calls expected without a credential; got {set_url_calls}"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://git.example.com/me/private.git",
        "ssh://git@git.example.com/me/private.git",
        "git://git.example.com/me/private.git",
        "git@git.example.com:me/private.git",
    ],
)
async def test_clone_or_update_drops_credential_for_non_https_url(
    tmp_path, monkeypatch, url
):
    """#1810: a stored credential is never offered to a non-https remote."""
    from server.services import project_workspace_service as svc

    # The runner's own env may already set these; the check is on what we add.
    for key in ("GIT_ASKPASS", "GIT_USER", "GIT_PASS"):
        monkeypatch.delenv(key, raising=False)

    captured: list[list[str]] = []
    captured_env: list[dict] = []

    async def fake_create_subprocess_exec(*args, **kw):
        captured.append(list(args))
        captured_env.append(kw.get("env") or {})
        return _mock_proc(returncode=0)

    with patch("asyncio.create_subprocess_exec", new=fake_create_subprocess_exec):
        await svc.clone_or_update(
            git_url=url,
            root=tmp_path,
            credential=("oauth2", "ghp_secret"),
        )

    assert captured
    env_keys = {key for env in captured_env for key in env}
    env_values = [str(v) for env in captured_env for v in env.values()]
    argv_items = [arg for cmd in captured for arg in cmd]
    leaked_keys = env_keys & {"GIT_ASKPASS", "GIT_USER", "GIT_PASS"}
    leaked_in_env = any("ghp_secret" in v for v in env_values)
    leaked_in_argv = any("ghp_secret" in a for a in argv_items)
    set_url_calls = [c for c in captured if c[1:3] == ["remote", "set-url"]]
    clone_cmd = next(c for c in captured if c[1] == "clone")
    assert not leaked_keys, "credential env passed to git for a non-https URL"
    assert not leaked_in_env, "token leaked into env"
    assert not leaked_in_argv, "token leaked into argv"
    assert url in clone_cmd
    assert set_url_calls == []


# ---------------------------------------------------------------------------
# GitCredential model
# ---------------------------------------------------------------------------


def test_git_credential_model_exports_and_attributes():
    from server.database import GitCredential

    # Required column declarations (Mapped attributes appear as columns
    # on the SQLAlchemy table after Base scans the subclass).
    cols = GitCredential.__table__.columns
    assert "id" in cols
    assert "org_id" in cols
    assert "name" in cols
    assert "kind" in cols
    assert "token" in cols
    assert "host" in cols
    assert "username" in cols
    assert "created_by" in cols
    assert "created_at" in cols
    assert "last_used_at" in cols
    # The token column must be the encrypted (LargeBinary) variant — the
    # EncryptedString TypeDecorator's impl is LargeBinary.
    from sqlalchemy import LargeBinary

    token_col = cols["token"]
    assert isinstance(token_col.type, LargeBinary) or hasattr(token_col.type, "impl"), (
        f"token column must be encrypted-at-rest; got {token_col.type!r}"
    )
