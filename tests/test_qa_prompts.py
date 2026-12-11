"""Tests for QA prompt loading, reviewer contract prepending, and TFactory adaptation."""

from __future__ import annotations

from pathlib import Path

import pytest
from prompts_pkg.prompts import (
    PROMPTS_DIR,
    get_qa_fixer_prompt,
    get_qa_reviewer_prompt,
)

QA_PROMPT_FILES = (
    "qa_reviewer.md",
    "qa_reviewer_quick.md",
    "qa_fixer.md",
)

FORBIDDEN_STRINGS = (
    "implementation_plan.json",
    ".aifactory",
    "AIFactory",
    "Auto Claude",
    "Auto-Build",
)


def _make_dirs(tmp_path: Path) -> tuple[Path, Path]:
    spec_dir = tmp_path / ".tfactory" / "specs" / "001-feature"
    spec_dir.mkdir(parents=True)
    project_dir = tmp_path / "project"
    project_dir.mkdir()
    return spec_dir, project_dir


@pytest.mark.parametrize("quick_mode", [False, True])
def test_qa_getters_return_non_empty_prompts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    quick_mode: bool,
) -> None:
    if quick_mode:
        monkeypatch.setenv("QUICK_MODE", "true")
    else:
        monkeypatch.delenv("QUICK_MODE", raising=False)

    spec_dir, project_dir = _make_dirs(tmp_path)

    reviewer_prompt = get_qa_reviewer_prompt(spec_dir, project_dir)
    fixer_prompt = get_qa_fixer_prompt(spec_dir, project_dir)

    assert reviewer_prompt.strip()
    assert fixer_prompt.strip()
    assert str(spec_dir) in reviewer_prompt
    assert str(project_dir) in reviewer_prompt
    assert str(spec_dir) in fixer_prompt
    assert str(project_dir) in fixer_prompt


@pytest.mark.parametrize("quick_mode", [False, True])
def test_reviewer_prompt_starts_with_reviewer_contract(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    quick_mode: bool,
) -> None:
    if quick_mode:
        monkeypatch.setenv("QUICK_MODE", "true")
    else:
        monkeypatch.delenv("QUICK_MODE", raising=False)

    contract = (PROMPTS_DIR / "reviewer_contract.md").read_text()
    spec_dir, project_dir = _make_dirs(tmp_path)

    reviewer_prompt = get_qa_reviewer_prompt(spec_dir, project_dir)
    fixer_prompt = get_qa_fixer_prompt(spec_dir, project_dir)

    assert reviewer_prompt.startswith(contract)
    assert not fixer_prompt.startswith(contract)


@pytest.mark.parametrize("filename", QA_PROMPT_FILES)
def test_qa_prompt_files_use_tfactory_layout_and_tool(filename: str) -> None:
    content = (PROMPTS_DIR / filename).read_text()
    for forbidden in FORBIDDEN_STRINGS:
        assert forbidden not in content, f"{filename} still contains {forbidden!r}"
    assert "update_qa_status" in content


@pytest.mark.parametrize("quick_mode", [False, True])
def test_returned_prompts_contain_no_forbidden_strings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    quick_mode: bool,
) -> None:
    if quick_mode:
        monkeypatch.setenv("QUICK_MODE", "true")
    else:
        monkeypatch.delenv("QUICK_MODE", raising=False)

    spec_dir, project_dir = _make_dirs(tmp_path)

    for prompt in (
        get_qa_reviewer_prompt(spec_dir, project_dir),
        get_qa_fixer_prompt(spec_dir, project_dir),
    ):
        for forbidden in FORBIDDEN_STRINGS:
            assert forbidden not in prompt
