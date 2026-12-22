"""The agent system prompt with and without the org context pack (#1787).

``TFACTORY_ORG_CONTEXT`` off: the prompt and console output are today's.
On: the hub's pack replaces the separate CLAUDE.md injection. On but the
builder cannot be imported: the flag-off prompt, and the run goes on.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_APPS = Path(__file__).parent.parent / "apps"
for _p in (_APPS / "backend", _APPS / "web-server"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from core import client  # noqa: E402

FLAG = "TFACTORY_ORG_CONTEXT"
CLAUDE_HEADING = "Project Instructions (from CLAUDE.md)"
WITH_CLAUDE_MD = "# Project Instructions (from CLAUDE.md)\n\nhello\n\nBASE_MARK"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(FLAG, raising=False)
    monkeypatch.delenv("USE_CLAUDE_MD", raising=False)


def test_flag_off_without_claude_md_flag_is_base_alone(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert client._system_prompt("BASE_MARK", tmp_path, None) == "BASE_MARK"
    assert capsys.readouterr().out == "   - CLAUDE.md: disabled by project settings\n\n"


def test_flag_off_with_claude_md_is_todays_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("USE_CLAUDE_MD", "true")
    (tmp_path / "CLAUDE.md").write_text("hello")
    assert client._system_prompt("BASE_MARK", tmp_path, None) == WITH_CLAUDE_MD


def test_flag_off_missing_claude_md_says_not_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("USE_CLAUDE_MD", "true")
    assert client._system_prompt("BASE_MARK", tmp_path, None) == "BASE_MARK"
    assert capsys.readouterr().out == "   - CLAUDE.md: not found in project root\n\n"


def test_flag_on_includes_pack_before_base(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(FLAG, "true")
    (tmp_path / "CONTRIBUTING.md").write_text("CONTRIB_MARK")
    (tmp_path / "CODEOWNERS").write_text("* @OWNERS_MARK")
    result = client._system_prompt("BASE_MARK", tmp_path, None)
    base_at = result.rindex("BASE_MARK")
    assert "<org-context>" in result
    assert 0 <= result.index("CONTRIB_MARK") < base_at
    assert 0 <= result.index("OWNERS_MARK") < base_at
    assert result.endswith("BASE_MARK")
    assert (
        capsys.readouterr().out == "   - Org context: 2 source(s) in system prompt\n\n"
    )


def test_flag_on_claude_md_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(FLAG, "TRUE")
    monkeypatch.setenv("USE_CLAUDE_MD", "true")
    (tmp_path / "CLAUDE.md").write_text("CLAUDE_MARK")
    result = client._system_prompt("BASE_MARK", tmp_path, None)
    assert result.count("CLAUDE_MARK") == 1
    assert CLAUDE_HEADING not in result


def test_flag_on_caps_claude_md(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(FLAG, "true")
    (tmp_path / "CLAUDE.md").write_text("x" * 20_000)
    result = client._system_prompt("BASE_MARK", tmp_path, None)
    assert "[truncated: CLAUDE.md cut at 16000 bytes]" in result.splitlines()


def test_flag_on_empty_repo_is_base_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(FLAG, "true")
    assert client._system_prompt("BASE_MARK", tmp_path, None) == "BASE_MARK"
    assert capsys.readouterr().out == "   - Org context: no org files found\n\n"


def test_flag_on_unimportable_builder_falls_back_to_flag_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv(FLAG, "true")
    monkeypatch.setenv("USE_CLAUDE_MD", "true")
    (tmp_path / "CLAUDE.md").write_text("hello")
    # A None entry makes the import raise ImportError.
    monkeypatch.setitem(sys.modules, "factory_common.org_context", None)
    assert client._system_prompt("BASE_MARK", tmp_path, None) == WITH_CLAUDE_MD
    assert capsys.readouterr().out == (
        "   - Org context: unavailable (factory_common is not importable)\n"
        "   - CLAUDE.md: included in system prompt\n\n"
    )
