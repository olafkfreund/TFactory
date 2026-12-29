"""#2017: a committed test must also run in the project's own environment."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from agents.gen_functional import _source_guardrail_rejection
from agents.preflight_static import undeclared_client

REQUESTS = "import requests\n\ndef test_x():\n    assert requests.get\n"
HTTPX = "from httpx import Client\n\ndef test_x():\n    assert Client\n"
ROOMBOOK = """[project]
name = "roombook"
dependencies = ["fastapi", "uvicorn"]
[project.optional-dependencies]
test = ["pytest", "httpx"]
"""


def _project(
    tmp_path: Path, name: str = "pyproject.toml", text: str = ROOMBOOK
) -> Path:
    (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / name).write_text(text)
    return tmp_path


def test_the_test_of_the_proof_run_is_refused(tmp_path):
    subtask = SimpleNamespace(language="python", target="x", id="x", rationale="")
    reason, phase = _source_guardrail_rejection(subtask, REQUESTS, _project(tmp_path))
    assert "does not declare requests" in reason
    assert "Use httpx instead" in reason
    assert phase == "gen_functional_preflight_rejected"


def test_without_a_declared_client_the_standard_library_is_named(tmp_path):
    project = _project(tmp_path, "requirements.txt", "flask\nrequests-mock\n")
    for source in (REQUESTS, HTTPX):
        assert "urllib.request" in (undeclared_client(source, project) or "")


@pytest.mark.parametrize(
    ("source", "name", "text"),
    [
        (HTTPX, "pyproject.toml", ROOMBOOK),
        (HTTPX, "pyproject.toml", 'dependencies = ["fastapi[standard]>=0.115"]'),
        (REQUESTS, "requirements-dev.txt", "requests==2.32.3\n"),
        (REQUESTS, "apps/api/requirements.txt", "requests[socks]>=2\n"),
        (REQUESTS, "setup.py", "setup(install_requires=['requests'])"),
        (REQUESTS, "requirements.txt", "Requests==2.32.3\n"),
        (REQUESTS, "requirements/test.txt", "  requests ; python_version > '3.8'\n"),
        (REQUESTS, "Pipfile", '[packages]\nrequests = "*"\n'),
        (
            HTTPX,
            "pyproject.toml",
            'fastapi = {version = "^0.1", extras = ["standard"]}',
        ),
        (REQUESTS, "package.json", "{}"),  # no Python project: nothing to break
        ("import urllib.request\n", "pyproject.toml", ROOMBOOK),
        ("def test_x(): 'import requests'\n", "pyproject.toml", ROOMBOOK),
    ],
)
def test_a_test_that_works_in_the_project_is_kept(tmp_path, source, name, text):
    assert undeclared_client(source, _project(tmp_path, name, text)) is None


@pytest.mark.parametrize(
    "text",
    [
        "pytest\n# requests was removed\n",
        "pytest  # not requests\n",
        "requests-mock\n",
        'description = "requests a room"\nkeywords = ["http requests"]\n',
    ],
)
def test_a_mention_is_no_declaration(tmp_path, text):
    project = _project(tmp_path, "requirements.txt", text)
    assert undeclared_client(REQUESTS, project) is not None


def test_an_included_file_counts_and_one_outside_does_not(tmp_path):
    outside = _project(tmp_path / "outside", "requirements.txt", "requests\n")
    project = _project(
        tmp_path / "p", "requirements.txt", "-r ../outside/requirements.txt\n"
    )
    (project / "shared").symlink_to(outside)
    assert undeclared_client(REQUESTS, project) is not None
    _project(project, "requirements.txt", "-r deps/test.txt\n")
    _project(project, "deps/test.txt", "-r ../requirements.txt\nrequests==2\n")
    assert undeclared_client(REQUESTS, project) is None


def test_a_vendored_manifest_declares_nothing(tmp_path):
    _project(tmp_path)
    _project(tmp_path, "node_modules/x/requirements.txt", "requests\n")
    assert undeclared_client(REQUESTS, tmp_path) is not None


def test_the_instructions_do_not_promise_a_package():
    root = Path(__file__).resolve().parents[1]
    text = (root / "frameworks" / "pytest" / "descriptor.yaml").read_text()
    assert "already installed" not in text
    assert "import requests" not in text
    assert "urllib.request" in text
