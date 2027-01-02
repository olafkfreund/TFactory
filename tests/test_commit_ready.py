"""A committed test fits the project's own test and lint run (#2041)."""

import os
import subprocess
import sys

import pytest
from agents import commit_ready as mod
from agents.commit_ready import commit_ready

API = '''"""AC#1."""
import json
import re

URL = "x"


def test_page():
    import os

    assert re.search("a", os.environ["TFACTORY_TARGET_URL"], re.I)
'''

UNRELATED_SKIP = """import os
import sys

import pytest

if sys.platform == "win32":
    pytest.skip("no", allow_module_level=True)
B = os.environ["TFACTORY_TARGET_URL"]
"""


def _pytest(path, **env):
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-rs", "-p", "no:cacheprovider", path],
        cwd=path.parent,
        env={"PATH": os.environ["PATH"], **env},
        capture_output=True,
        text=True,
        check=False,
    ).stdout


def test_a_test_of_the_running_app_is_skipped_without_it(tmp_path):
    path = tmp_path / "test_page.py"
    path.write_text(commit_ready(tmp_path, "test_page.py", API))
    out = _pytest(path)
    assert "1 skipped" in out and "set TFACTORY_TARGET_URL" in out
    assert "1 passed" in _pytest(path, TFACTORY_TARGET_URL="http://a")


@pytest.mark.parametrize(
    "source",
    [
        "import os\n\nBASE = os.environ['TFACTORY_TARGET_URL']\n",
        "from __future__ import annotations\nimport os as o\n\nB = o.environ['TFACTORY_TARGET_URL']\n",
        "BASE = __import__('os').environ['TFACTORY_TARGET_URL']\n",
        UNRELATED_SKIP,
    ],
)
def test_reading_the_address_at_import_is_skipped_too(tmp_path, source):
    path = tmp_path / "test_x.py"
    path.write_text(
        commit_ready(tmp_path, "test_x.py", source + "\n\ndef test_a():\n    pass\n")
    )
    assert "1 skipped" in _pytest(path)
    assert "1 passed" in _pytest(path, TFACTORY_TARGET_URL="http://a")


def test_the_projects_lint_rules_are_applied(tmp_path):
    assert "re.I)" in commit_ready(tmp_path, "test_page.py", API)  # no ruff here
    (tmp_path / "pyproject.toml").write_text(
        '[tool.ruff.lint]\nselect = ["F", "I", "E", "FURB"]\n'
    )
    ready = commit_ready(tmp_path, "test_page.py", API)
    assert "re.IGNORECASE)" in ready and "import json" not in ready
    assert list(tmp_path.iterdir()) == [tmp_path / "pyproject.toml"]
    (tmp_path / "test_page.py").write_text(ready)
    lint = [sys.executable, "-m", "ruff", "check", "--no-cache", "."]
    assert subprocess.run(lint, cwd=tmp_path, check=False).returncode == 0


def test_ruff_formats_only_when_the_project_does(tmp_path):
    (tmp_path / "ruff.toml").write_text("")
    source = "def test_a():\n    assert  1\n"
    assert commit_ready(tmp_path, "test_a.py", source).startswith(source)
    flow = tmp_path / ".github" / "workflows"
    flow.mkdir(parents=True)
    (flow / "ci.yml").write_text("run: ruff format --check .\n")
    assert "assert 1" in commit_ready(tmp_path, "test_a.py", source)


@pytest.mark.parametrize("config", ["not toml [", "[lint]\nselect = ['NOPE']\n"])
def test_a_broken_config_does_not_lose_the_test(tmp_path, config):
    (tmp_path / "ruff.toml").write_text(config)
    assert commit_ready(tmp_path, "test_a.py", "def test_a(): pass\n")


def test_a_missing_ruff_keeps_the_skip(tmp_path, monkeypatch):
    (tmp_path / "ruff.toml").write_text("")
    monkeypatch.setattr(mod.sys, "executable", "/nonexistent/python")
    ready = commit_ready(tmp_path, "test_page.py", API)
    assert "allow_module_level" in ready and "re.I)" in ready


def test_a_ruff_module_of_the_project_does_not_run(tmp_path):
    (tmp_path / "ruff.toml").write_text("")
    (tmp_path / "ruff.py").write_text("open('ran', 'w').close()")
    assert "import re" not in commit_ready(
        tmp_path, "test_a.py", "import re\n\nA = 1\n"
    )
    assert not (tmp_path / "ran").exists()


def test_unsafe_fixes_of_the_project_stay_off(tmp_path):
    source = "def test_a():\n    x = 1\n    assert True\n"
    (tmp_path / "ruff.toml").write_text('unsafe-fixes = true\n[lint]\nselect=["F"]\n')
    assert commit_ready(tmp_path, "test_a.py", source).startswith(source)


def test_no_rule_of_the_project_is_broken(tmp_path):
    """#2104: also by what ruff cannot fix safely."""
    (tmp_path / "ruff.toml").write_text('[lint]\nselect = ["ALL"]\n')
    flow = tmp_path / ".github" / "workflows"
    flow.mkdir(parents=True)
    (flow / "ci.yml").write_text("run: ruff check . && ruff format --check .\n")
    source = (
        "#!/usr/bin/env python\n"
        "def test_a():\n    try:\n        assert  1\n    except Exception:\n        pass"
    )
    ready = commit_ready(tmp_path, "test_a.py", source)
    assert ready.startswith("#!/usr/bin/env python\n")
    assert commit_ready(tmp_path, "test_a.py", ready) == ready
    (tmp_path / "test_a.py").write_text(ready)
    for command in (["check"], ["format", "--check"]):
        lint = [sys.executable, "-m", "ruff", *command, "--no-cache", "."]
        assert subprocess.run(lint, cwd=tmp_path, check=False).returncode == 0


def test_ruff_with_its_default_rules_counts(tmp_path):
    flow = tmp_path / ".github" / "workflows"
    flow.mkdir(parents=True)
    (flow / "ci.yml").write_text("run: ruff check .\n")
    assert "import re" not in commit_ready(
        tmp_path, "test_a.py", "import re\n\nA = 1\n"
    )


def test_ruff_as_a_commit_hook_counts(tmp_path):
    (tmp_path / ".pre-commit-config.yaml").write_text("- id: ruff-check\n")
    assert "import re" not in commit_ready(
        tmp_path, "test_a.py", "import re\n\nA = 1\n"
    )


def test_a_second_pass_changes_nothing(tmp_path):
    once = commit_ready(tmp_path, "test_page.py", API)
    assert commit_ready(tmp_path, "test_page.py", once) == once


@pytest.mark.parametrize(
    "rel,source", [("a.spec.js", "process.env.TFACTORY_TARGET_URL"), ("a.py", "def (")]
)
def test_other_files_are_left_alone(tmp_path, rel, source):
    assert commit_ready(tmp_path, rel, source) == source


def test_a_client_the_project_lacks_does_not_stop_the_suite(tmp_path):
    source = (
        "import os\n\nimport no_such_client\n\nB = os.environ['TFACTORY_TARGET_URL']\n"
    )
    path = tmp_path / "test_x.py"
    path.write_text(commit_ready(tmp_path, "test_x.py", source))
    assert "1 skipped" in _pytest(path)
