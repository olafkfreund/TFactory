"""Tests for the path-traversal sanitizer (CodeQL py/path-injection fix).

Spec ids arrive from request URLs; ``safe_spec_dir`` must build the specs path
for a legitimate id but reject any value that could escape the specs root.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

_WEB_SERVER = Path(__file__).resolve().parents[1]
if str(_WEB_SERVER) not in sys.path:
    sys.path.insert(0, str(_WEB_SERVER))

from server.routes._specpath import (  # noqa: E402
    _require_safe_git_date,
    _require_safe_git_ref,
    allowed_project_path,
    browse_roots,
    project_roots,
    safe_join,
    safe_spec_dir,
    trusted_project_root,
    within_roots,
)
from server.routes.project_authz import canonical_project_path  # noqa: E402


def test_valid_spec_id_builds_expected_path(tmp_path):
    base = tmp_path / "proj"
    result = safe_spec_dir(base, "001-feature")
    assert result == base / ".tfactory" / "specs" / "001-feature"


@pytest.mark.parametrize(
    "evil",
    [
        "..",
        ".",
        "",
        "../etc",
        "../../etc/passwd",
        "a/b",
        "a/../../b",
        "/abs",
        "foo\\bar",
        "foo\x00bar",
    ],
)
def test_traversal_components_are_rejected(tmp_path, evil):
    with pytest.raises(HTTPException) as exc:
        safe_spec_dir(tmp_path / "proj", evil)
    assert exc.value.status_code == 400


def test_a_valid_but_absent_id_does_not_raise(tmp_path):
    # Only malicious components raise; a normal-but-nonexistent id returns the
    # path so callers can probe ``.exists()`` themselves.
    result = safe_spec_dir(tmp_path / "proj", "999-not-created-yet")
    assert result.name == "999-not-created-yet"
    assert not result.exists()


def test_result_stays_within_specs_root(tmp_path):
    base = tmp_path / "proj"
    root = (base / ".tfactory" / "specs").resolve()
    result = safe_spec_dir(base, "001-feature").resolve()
    assert root == result or root in result.parents


def test_trusted_project_root_resolves_existing_dir(tmp_path):

    assert trusted_project_root(str(tmp_path)) == tmp_path.resolve()


def test_trusted_project_root_expands_home(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert trusted_project_root("~") == tmp_path


def test_trusted_project_root_rejects_missing_dir(tmp_path):

    with pytest.raises(ValueError, match="Project path does not exist"):
        trusted_project_root(str(tmp_path / "nope"))
    assert (
        trusted_project_root(str(tmp_path / "nope"), must_exist=False)
        == tmp_path / "nope"
    )


def test_canonical_project_path_checks_resolved_containment(tmp_path, monkeypatch):
    project = tmp_path / "project"
    outside = tmp_path / "outside"
    project.mkdir()
    outside.mkdir()
    (project / "escape").symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(
        "server.routes.projects.load_projects",
        lambda: {"p": {"path": str(project)}},
    )

    assert canonical_project_path(str(project / "child")) == project / "child"
    with pytest.raises(HTTPException) as exc:
        canonical_project_path(str(project / "escape"))
    assert exc.value.status_code == 404
    assert canonical_project_path(str(outside), allow_unregistered=True) == outside


def test_safe_join_expands_home_inside_containment(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    assert safe_join(tmp_path, "~/note.txt", expand_user=True) == tmp_path / "note.txt"
    assert safe_join(
        tmp_path, "~tfactory_nonexistent_user/note.txt", expand_user=True
    ) == (tmp_path / "~tfactory_nonexistent_user/note.txt")
    with pytest.raises(HTTPException):
        safe_join(tmp_path / "project", "~/note.txt", expand_user=True)


def test_within_roots_inside_returns_resolved(tmp_path):

    assert within_roots(tmp_path / "a", [tmp_path], "x") == (tmp_path / "a").resolve()


@pytest.mark.parametrize("evil", ["/etc", "a/../../etc"])
def test_within_roots_outside_is_403_without_path(tmp_path, evil):

    cand = evil if evil.startswith("/") else str(tmp_path / evil)
    with pytest.raises(HTTPException) as exc:
        within_roots(cand, [tmp_path], "x")
    assert exc.value.status_code == 403
    assert "etc" not in exc.value.detail


def test_browse_roots_env_not_registry(tmp_path, monkeypatch):

    monkeypatch.setenv("APP_FILE_BROWSE_ROOTS", str(tmp_path))
    monkeypatch.setattr(
        "server.routes.projects.load_projects",
        lambda: {"p": {"path": "/"}},
    )
    roots = browse_roots()
    assert tmp_path.resolve() in roots
    assert Path("/") not in roots  # a registered "/" must not widen the roots


def test_project_roots_parses_comma_list(tmp_path, monkeypatch):

    monkeypatch.delenv("APP_PROJECT_ROOTS", raising=False)
    assert project_roots() == []
    assert allowed_project_path("~/x/../y") == "~/x/../y"  # unset: not resolved
    monkeypatch.setenv("APP_PROJECT_ROOTS", " , ")
    assert project_roots() == []
    a, b = tmp_path / "a", tmp_path / "b"
    monkeypatch.setenv("APP_PROJECT_ROOTS", f" {a} ,, {b} ")
    assert project_roots() == [str(a), str(b)]


def test_allowed_project_path_canonical_inside_403_outside(tmp_path, monkeypatch):

    monkeypatch.setenv("APP_PROJECT_ROOTS", str(tmp_path / "root"))
    inside = tmp_path / "nope" / ".." / "root" / "p"
    assert allowed_project_path(str(inside)) == str((tmp_path / "root" / "p").resolve())
    with pytest.raises(HTTPException) as exc:
        allowed_project_path(str(tmp_path / "other"))
    assert exc.value.status_code == 403
    assert "other" not in exc.value.detail
    assert str(tmp_path) not in exc.value.detail


def test_allowed_project_path_unresolvable_root_fails_closed(tmp_path, monkeypatch):

    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    target = tmp_path / "root" / "p"
    # A bad entry does not hide a good one.
    monkeypatch.setenv("APP_PROJECT_ROOTS", f"{loop},{tmp_path / 'root'}")
    assert allowed_project_path(str(target)) == str(target.resolve())
    # Only an unresolvable entry: refuse (403), never unrestricted, never a 500.
    monkeypatch.setenv("APP_PROJECT_ROOTS", str(loop))
    with pytest.raises(HTTPException) as exc:
        allowed_project_path(str(target))
    assert exc.value.status_code == 403


def test_contained_path_unknown_user_is_403(tmp_path):

    with pytest.raises(HTTPException) as exc:
        within_roots("~nosuchuser_zz/x", [tmp_path], "x", expand_user=True)
    assert exc.value.status_code == 403


def test_git_ref_allow_list():
    assert _require_safe_git_ref("HEAD") == "HEAD"
    assert _require_safe_git_ref("v1.0.0+build") == "v1.0.0+build"
    for bad in ("-x", "a;b", "HEAD~1"):
        with pytest.raises(HTTPException) as exc:
            _require_safe_git_ref(bad)
        assert exc.value.status_code == 400


def test_git_date_allow_list():
    assert _require_safe_git_date("2026-10-24", "since") == "2026-10-24"
    with pytest.raises(HTTPException) as exc:
        _require_safe_git_date("-1", "since")
    assert exc.value.status_code == 400
