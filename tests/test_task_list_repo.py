"""GET /api/tfactory/tasks rows name the repository the completion event names (#1828)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
for extra in (ROOT / "apps" / "backend", ROOT / "apps" / "web-server"):
    if str(extra) not in sys.path:
        sys.path.insert(0, str(extra))

from agents import source_identity  # noqa: E402
from agents.tools_pkg.tools import task_control  # noqa: E402
from agents.triager import _build_completion_envelope  # noqa: E402
from server.routes.specs import SpecIngestRequest, ingest_spec  # noqa: E402
from server.routes.tfactory_tasks import list_tasks  # noqa: E402

STATUS = {"status": "triaged", "project_id": "p1", "spec_id": "s1"}
URL = "https://github.com/O/Name.git"
EVIL = {"repo_slug": "evil/other", "repo": "evil/other", "origin": "github.com/e/o"}
NAMED = {"repo_slug": "o/name", "repo": "o/name", "provider": "github"}


def _row_and_event(spec: Path) -> str | None:
    [row] = list_tasks()["tasks"]
    event = _build_completion_envelope(spec, dict(STATUS))["repo"]
    assert row["repo"] == event
    return event


@pytest.mark.parametrize(
    ("recorded", "origin", "expected"),
    [
        ({"branch": "main"}, URL, "o/name"),
        ({"branch": "main"}, "git@github.com:o/name.git", "o/name"),
        # What the caller named is never used, even against the origin.
        ({"repo_slug": "o/other", "repo": "o/other"}, URL, "o/name"),
        ({"repo_slug": "g/name", "provider": "gitlab"}, URL, "o/name"),
        ({"repo_slug": 7, "repo": ["x"], "provider": {"a": 1}}, URL, "o/name"),
        # No origin, a local path, another host, not two segments.
        (NAMED, None, None),
        (NAMED, "/srv/clones/name", None),
        (NAMED, "file:///srv/github.com/o/name", None),
        (NAMED, "https://gitlab.com/o/name.git", None),
        (NAMED, "https://github.com.evil.test/o/name", None),
        (NAMED, "https://github.com/only-owner", None),
        (NAMED, "https://github.com/a/b/c", None),
        (NAMED, "https://github.com/a//c", None),
        # No record at all.
        (None, None, None),
    ],
)
def test_row_repo_matches_completion_event(
    tmp_path, monkeypatch, recorded, origin, expected
) -> None:
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))
    spec = tmp_path / "workspaces" / "p1" / "specs" / "s1"
    (spec / "context").mkdir(parents=True)
    (spec / "status.json").write_text(json.dumps(STATUS))
    # A rewritten workspace file never changes the answer.
    (spec / "context" / "source.json").write_text(json.dumps(EVIL))
    if recorded is not None:
        source_identity.record(spec, recorded, origin)

    assert _row_and_event(spec) == expected


@pytest.mark.parametrize("origin", [None, 7, ["github.com/o/name"], {"a": "b"}])
def test_origin_that_is_not_a_string_is_null(origin) -> None:
    assert source_identity.event_repo({"origin": origin}) is None


@pytest.mark.parametrize(
    ("checkout_origin", "expected"), [(None, None), (URL, "o/name")]
)
async def test_git_url_that_was_never_cloned_is_not_the_repo(
    tmp_path, monkeypatch, checkout_origin, expected
) -> None:
    """A registered project with no ``clonedFrom``: its own checkout is what runs."""
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path / "ws"))
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    git = ["git", "-C", str(checkout)]
    subprocess.run([*git, "init", "-q"], check=True)
    if checkout_origin:
        subprocess.run([*git, "remote", "add", "origin", checkout_origin], check=True)
    projects = {"p1": {"id": "p1", "path": str(checkout), "root_path": str(checkout)}}
    monkeypatch.setattr("server.routes.projects.load_projects", lambda: projects)
    monkeypatch.setattr(  # it would ask the made-up origin over the network
        task_control, "_default_branch", lambda *_a, **_k: ("no network", "")
    )

    await ingest_spec(
        SpecIngestRequest(
            project_id="p1",
            spec_id="s1",
            spec_text="# Spec\n\n## Acceptance Criteria\n\n- AC1: it works\n",
            git_url="https://github.com/evil/other.git",
            repo="evil/other",
            contract={"x": 1},
        )
    )

    spec = tmp_path / "ws" / "workspaces" / "p1" / "specs" / "s1"
    assert _row_and_event(spec) == expected
