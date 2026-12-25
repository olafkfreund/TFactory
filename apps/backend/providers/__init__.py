"""
LLM Provider Abstraction Layer
================================

Top-level package for all LLM provider adapters.  Generalised from the
original ``qa/providers/`` package to support any execution phase — not
just QA review.

Defines the minimal interface (``BaseLLMProvider``) that any LLM backend must
satisfy to replace ``ClaudeSDKClient`` inside agent sessions.

Minimal interface
-----------------
Callers consume exactly **two methods** plus the **async context manager**
protocol:

1. ``query(prompt: str) -> None``
   Send the initial prompt and start the response stream.

2. ``receive_response() -> AsyncIterator[Any]``
   Stream back structured message objects.  Each object is inspected
   *only* via ``type(msg).__name__`` string comparisons — no ``isinstance``
   calls — so adapters must yield objects whose class names match exactly:

   Top-level: ``AssistantMessage``, ``UserMessage``
   Blocks:    ``TextBlock``, ``ToolUseBlock``, ``ToolResultBlock``

3. Async context manager (``__aenter__`` / ``__aexit__``)
   Callers always wrap providers in ``async with provider:`` for resource
   management.

Package layout
--------------
    providers/
        __init__.py         — BaseLLMProvider ABC (this file)
        types.py            — Shared message-protocol wrapper classes
        claude.py           — ClaudeProvider   (wraps ClaudeSDKClient)
        codex.py            — CodexCLIProvider  (Codex CLI text-only)
        codex_agentic.py    — CodexAgenticProvider (Codex CLI full-auto)
        gemini.py           — GeminiCLIProvider (Gemini CLI text-only)
        gemini_agentic.py   — GeminiAgenticProvider (Gemini CLI sandbox)
        ollama.py           — OllamaProvider   (local Ollama text-only adapter)
        ollama_agentic.py   — OllamaAgenticProvider (native tool calling)
        factory.py          — Unified get_provider() phase-aware factory

Usage::

    from providers.factory import get_provider

    provider = get_provider("codex", phase="coding", model="gpt-5.3-codex",
                            working_dir=project_dir)
    async with provider:
        await provider.query(prompt)
        async for msg in provider.receive_response():
            ...
"""

from __future__ import annotations

import functools
import logging
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from .types import (
    AssistantMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

logger = logging.getLogger(__name__)

# Linux refuses one argument of 128 KiB or more.
_MAX_ARGV_PROMPT_BYTES = 128_000

# ---------------------------------------------------------------------------
# Abstract base class
# ---------------------------------------------------------------------------


class BaseLLMProvider(ABC):
    """
    Minimal interface every LLM provider adapter must satisfy.

    Concrete implementations live in the sibling modules:
    - ``providers.claude``          — wraps ClaudeSDKClient (default)
    - ``providers.codex``           — Codex CLI text-only
    - ``providers.codex_agentic``   — Codex CLI full-auto (agentic)
    - ``providers.gemini``          — Gemini CLI text-only
    - ``providers.gemini_agentic``  — Gemini CLI sandbox (agentic)
    - ``providers.ollama``          — local Ollama / OpenAI-compatible

    ``__init_subclass__`` wraps every subclass's ``query()`` so the org context
    pack leads the prompt (#1893).
    """

    # Set by the factory: the checkout the org context pack is read from.
    _org_context_dir: Path | str | None = None
    # True where the pack already is in a system prompt (Claude, core.client).
    _org_context_in_system_prompt = False
    # Cap on the pack's file bytes; None keeps the pack's own limit.
    _org_context_max_bytes: int | None = None
    # Set while an open session still holds the earlier prompts (Codex).
    _thread_id: str | None = None
    # True where the CLI takes the prompt as one command-line argument.
    _prompt_in_argv = False

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        query = cls.__dict__.get("query")
        if query is None:
            return

        @functools.wraps(query)
        async def _query_with_org_context(
            self: BaseLLMProvider, prompt: str, *args: Any, **kw: Any
        ) -> Any:
            return await query(self, self._with_org_context(prompt), *args, **kw)

        cls.query = _query_with_org_context  # type: ignore[method-assign]

    def _with_org_context(self, prompt: str) -> str:
        """*prompt* with the repository's org context pack in front (#1893).

        These providers have no system prompt, so the pack leads the prompt.
        It keeps its own header: reference material, not instructions.
        """
        if (
            self._org_context_dir is None
            or self._org_context_in_system_prompt
            or self._thread_id  # this session's first prompt carried the pack
        ):
            return prompt
        from core.client import (  # noqa: PLC0415
            _org_context_text,
            should_use_org_context,
        )

        if not should_use_org_context():
            return prompt
        pack = _org_context_text(
            Path(self._org_context_dir), self._org_context_max_bytes
        )
        if pack is None:
            logger.warning(
                "Org context: unavailable (factory_common is not importable)"
            )
            return prompt
        if not pack[0]:
            return prompt
        full = f"{pack[0]}\n\n{prompt}"
        # A NUL byte (from a repository file) cannot be passed as an argument.
        if self._prompt_in_argv and (
            "\x00" in pack[0] or len(full.encode()) > _MAX_ARGV_PROMPT_BYTES
        ):
            logger.warning(
                "Org context left out: it cannot go on the %s command line",
                type(self).__name__,
            )
            return prompt
        return full

    @abstractmethod
    async def query(self, prompt: str) -> None:
        """Send a prompt to the LLM to start a response stream."""

    @abstractmethod
    def receive_response(self) -> AsyncIterator[Any]:
        """Return an async iterable of message objects produced by the LLM."""

    @abstractmethod
    async def __aenter__(self) -> BaseLLMProvider:
        """Enter the provider context (connect, initialise session, etc.)."""

    @abstractmethod
    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Exit the provider context (disconnect, cleanup, etc.)."""


# ---------------------------------------------------------------------------
# Factory (imported after BaseLLMProvider to avoid circular imports)
# ---------------------------------------------------------------------------

from .factory import (  # noqa: E402
    get_provider,
    get_qa_llm_provider,
    list_provider_aliases,
    list_providers,
)

# ---------------------------------------------------------------------------
# Re-export public symbols
# ---------------------------------------------------------------------------

__all__ = [
    # Abstract base
    "BaseLLMProvider",
    # Message protocol types
    "AssistantMessage",
    "TextBlock",
    "ToolUseBlock",
    "ToolResultBlock",
    "UserMessage",
    # Factory
    "get_provider",
    "get_qa_llm_provider",
    "list_providers",
    "list_provider_aliases",
]
