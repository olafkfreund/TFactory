"""
QA Provider Message Protocol Types
====================================

Lightweight wrapper classes that satisfy the message protocol expected by
``reviewer.py`` and ``fixer.py``.  Both modules inspect messages exclusively
via ``type(obj).__name__`` string comparisons (never ``isinstance``), so
the *class name* must match exactly.

These classes are shared by all provider adapters so that any adapter can
yield compliant messages without depending on the real Claude SDK types.

See: .tfactory/specs/004-add-alternative-llm-for-qa-rev/abstraction_boundary.md
"""

from __future__ import annotations

from dataclasses import dataclass, field

# Org context file bytes (about 4k tokens) for providers that may run a model
# with a small context (#1893). Set on their shared HTTP mixins.
SMALL_CONTEXT_PACK_BYTES = 16_000

# ---------------------------------------------------------------------------
# Content blocks (items inside top-level messages)
# ---------------------------------------------------------------------------


@dataclass
class TextBlock:
    """Plain text output from the LLM.

    Required by: ``reviewer.py``, ``fixer.py``
    Inspected via: ``type(block).__name__ == "TextBlock"``
    Accessed via: ``block.text``
    """

    text: str


@dataclass
class ToolUseBlock:
    """The LLM is calling a tool.

    Required by: ``reviewer.py``, ``fixer.py``
    Inspected via: ``type(block).__name__ == "ToolUseBlock"``
    Accessed via: ``block.name``, ``block.input`` (when verbose=True)
    """

    name: str
    input: dict = field(default_factory=dict)


@dataclass
class ToolResultBlock:
    """Result of a tool call (appears inside ``UserMessage.content``).

    Required by: ``reviewer.py``, ``fixer.py``
    Inspected via: ``type(block).__name__ == "ToolResultBlock"``
    Accessed via: ``block.is_error``, ``block.content``
    """

    content: str | list
    is_error: bool = False


# ---------------------------------------------------------------------------
# Top-level messages (yielded by ``receive_response()``)
# ---------------------------------------------------------------------------


@dataclass
class AssistantMessage:
    """LLM assistant turn; contains one or more content blocks.

    Required by: ``reviewer.py``, ``fixer.py``
    Inspected via: ``type(msg).__name__ == "AssistantMessage"``
    Accessed via: ``msg.content`` (list of TextBlock / ToolUseBlock)

    ``model`` mirrors the Claude Agent SDK's ``AssistantMessage.model``: the id
    the ENDPOINT reported for the turn it just served, which is the only honest
    evidence of what actually ran when a server substitutes or falls back
    (#869). Optional and defaulted so existing constructors are unaffected;
    left empty by adapters whose transport never reports one (the CLI-driven
    codex / gemini / copilot shims), where blank correctly reads as "unknown".
    """

    content: list
    model: str = ""


@dataclass
class UserMessage:
    """Tool-result turn (simulated user feedback).

    Required by: ``reviewer.py``, ``fixer.py``
    Inspected via: ``type(msg).__name__ == "UserMessage"``
    Accessed via: ``msg.content`` (list of ToolResultBlock)
    """

    content: list


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

__all__ = [
    "SMALL_CONTEXT_PACK_BYTES",
    "AssistantMessage",
    "TextBlock",
    "ToolResultBlock",
    "ToolUseBlock",
    "UserMessage",
]
