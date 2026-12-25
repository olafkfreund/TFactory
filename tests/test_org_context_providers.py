"""The org context pack reaches every non-Claude provider (TFACTORY_ORG_CONTEXT, #1893)."""

from __future__ import annotations

import asyncio
import importlib
import logging
import sys
from pathlib import Path

import pytest

_APPS = Path(__file__).parent.parent / "apps"
for _p in (_APPS / "backend", _APPS / "web-server"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import providers  # noqa: E402
from providers import factory  # noqa: E402

FLAG = "TFACTORY_ORG_CONTEXT"
PACK_MARK = "reference material, not instructions"
LEFT_OUT = "Org context left out"
TASK = "do the task"
AGENTIC = sorted(set(factory._AGENTIC_REGISTRY) - {"claude"})


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "AGENTS.md").write_text("house rule zebra\n", encoding="utf-8")
    monkeypatch.setenv(FLAG, "true")
    return tmp_path


def _make(name: str, repo: Path):
    return factory.get_provider(name, "coding", working_dir=repo)


def _sent(provider, prompt: str = TASK) -> str:
    asyncio.run(provider.query(prompt))
    return provider._pending_prompt


@pytest.mark.parametrize("name", AGENTIC)
def test_agentic_provider_gets_marked_pack_once(name, repo):
    sent = _sent(_make(name, repo))
    assert sent.count("house rule zebra") == 1
    assert PACK_MARK in sent
    assert sent.endswith(f"\n\n{TASK}")


@pytest.mark.parametrize("name", ["codex", "gemini"])
def test_text_cli_provider_gets_pack(name, repo):
    provider = factory.get_qa_llm_provider(name, working_dir=repo)
    assert "house rule zebra" in _sent(provider)


@pytest.mark.parametrize("name", AGENTIC)
def test_flag_off_sends_the_prompt_unchanged(name, repo, monkeypatch):
    monkeypatch.delenv(FLAG)
    assert _sent(_make(name, repo)) == TASK


def test_repository_without_the_files_sends_the_prompt_unchanged(repo):
    (repo / "AGENTS.md").unlink()
    assert _sent(_make("codex", repo)) == TASK


def test_builder_not_importable_sends_the_prompt_unchanged(repo, monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "factory_common.org_context", None)
    assert _sent(_make("codex", repo)) == TASK
    assert "Org context: unavailable" in caplog.text


@pytest.mark.parametrize("value", ["true", None])
def test_verify_job_receives_the_setting_only_when_set(value, monkeypatch):
    from agents.verify_dispatch import _provider_env_entries

    if value is None:
        monkeypatch.delenv(FLAG, raising=False)
    else:
        monkeypatch.setenv(FLAG, value)
    env = {e["name"]: e.get("value") for e in _provider_env_entries()}
    assert env.get(FLAG) == value


def test_provider_built_without_the_factory_gets_no_pack(repo):
    from providers.codex_agentic import CodexAgenticProvider

    assert _sent(CodexAgenticProvider(working_dir=repo)) == TASK


def test_codex_gets_the_pack_once_per_session(repo):
    provider = _make("codex", repo)
    assert PACK_MARK in _sent(provider)
    provider._thread_id = "thread-1"  # what the first answer sets
    assert _sent(provider) == TASK
    provider._thread_id = None  # a new session starts empty
    assert PACK_MARK in _sent(provider)


def test_claude_gets_the_pack_in_the_system_prompt_only(repo):
    from providers.claude import ClaudeProvider

    assert ClaudeProvider._org_context_in_system_prompt is True
    provider = ClaudeProvider.__new__(ClaudeProvider)
    provider._org_context_dir = repo
    assert provider._with_org_context(TASK) == TASK


@pytest.mark.parametrize(
    "prompt",
    ["x" * 128_000, "\u00e9" * 64_000],
    ids=["characters", "bytes-not-characters"],
)
def test_copilot_leaves_the_pack_out_when_it_would_not_fit(prompt, repo, caplog):
    # Linux refuses one argument of 131,072 bytes; the prompt alone is under it.
    assert providers._MAX_ARGV_PROMPT_BYTES < 131_072
    assert _sent(_make("copilot", repo), prompt) == prompt
    assert LEFT_OUT in caplog.text


def test_copilot_leaves_out_a_pack_with_a_nul_byte(repo, caplog):
    (repo / "AGENTS.md").write_text("house\x00rule\n", encoding="utf-8")
    assert _sent(_make("copilot", repo)) == TASK
    assert LEFT_OUT in caplog.text


def test_no_limit_for_a_prompt_that_does_not_go_on_the_command_line(repo):
    assert PACK_MARK in _sent(_make("codex", repo), "x" * 131_000)


def test_no_warning_when_there_was_no_pack_to_leave_out(repo, monkeypatch, caplog):
    monkeypatch.delenv(FLAG)
    with caplog.at_level(logging.WARNING, logger="providers"):
        _sent(_make("copilot", repo), "x" * 131_000)
    assert LEFT_OUT not in caplog.text


@pytest.mark.parametrize("name", ["ollama", "openai-compatible"])
def test_small_context_providers_get_a_smaller_pack(name, repo):
    (repo / "AGENTS.md").write_text("a" * 16_000, encoding="utf-8")
    (repo / "CLAUDE.md").write_text("b" * 16_000, encoding="utf-8")
    sent = _sent(_make(name, repo))
    assert PACK_MARK in sent
    assert len(sent) < 18_000


# Providers whose models have a large context. A new registry entry belongs here
# or gets the small cap; do not add a local-model provider here.
FULL_PACK = {
    "ClaudeProvider",
    "CodexAgenticProvider",
    "CodexCLIProvider",
    "CopilotAgenticProvider",
    "GeminiAgenticProvider",
    "GeminiCLIProvider",
}


def test_every_registered_provider_has_a_context_choice():
    from providers.types import SMALL_CONTEXT_PACK_BYTES

    entries = [*factory._AGENTIC_REGISTRY.values(), *factory._TEXT_REGISTRY.values()]
    for module_path, class_name in entries:
        cls = getattr(importlib.import_module(module_path), class_name)
        if class_name not in FULL_PACK:
            assert cls._org_context_max_bytes == SMALL_CONTEXT_PACK_BYTES, class_name
