"""Offline tests of the campaign designer and its Claude Agent SDK profile."""

from __future__ import annotations

import asyncio
import io
import json
import os
from typing import ClassVar

import pytest
from agents import acceptance_design as design
from claude_agent_sdk import AssistantMessage, ResultMessage, ToolUseBlock
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
from core import client as client_factory

_SHA = "a" * 40
_FAKE_AUTH = "fake-provider-auth"
_SPEC = """# Approved example

## Design

- Background instruction.

## Verification

Acceptance criteria:

- First approved criterion.
- Second approved criterion.
"""
_NODE = "test_pilot.py::test_first"


def _bundle():
    return {
        "criteria": [
            {"ac_id": "AC-2", "test_ids": [], "reason": "Requires manual inspection."},
            {"ac_id": "AC-1", "test_ids": [_NODE]},
        ],
        "files": {"test_pilot.py": "def test_first():\n    assert 2 + 2 == 4\n"},
        "contradictions": [],
    }


def _stdin(monkeypatch, payload):
    monkeypatch.setattr(design.sys, "stdin", io.TextIOWrapper(io.BytesIO(payload)))


def _request(**overrides):
    return {
        "base_sha": _SHA,
        "spec_text": _SPEC,
        "files": {"src/starter.py": "BASE_EXCERPT", ".gitignore": ".cache"},
        **overrides,
    }


def _result(**overrides):
    return ResultMessage(
        **{
            "subtype": "success",
            "duration_ms": 1,
            "duration_api_ms": 1,
            "is_error": False,
            "num_turns": 1,
            "session_id": "fake",
            "result": json.dumps(_bundle()),
            "usage": {"input_tokens": 40, "output_tokens": 10},
            "total_cost_usd": 0.002,
            **overrides,
        }
    )


@pytest.fixture
def fake_provider(monkeypatch):
    class FakeProvider:
        instances: ClassVar[list[FakeProvider]] = []
        messages: ClassVar[list[AssistantMessage | ResultMessage]] = [
            AssistantMessage([], "claude-actual-model"),
            _result(),
        ]

        def __init__(self, options):
            self.options = options
            self.instances.append(self)

        async def __aenter__(self):
            self.environment = dict(os.environ)
            self.cwd_entries = list(self.options.cwd.iterdir())
            self.sdk_command = SubprocessCLITransport("", self.options)
            self.sdk_command._cli_path = "fake-claude"
            self.command = self.sdk_command._build_command()
            return self

        async def __aexit__(self, *exc):
            self.closed = True

        async def query(self, message):
            self.prompt = json.loads(message)

        async def receive_response(self):
            for message in self.messages:
                yield message

    def unexpected_discovery(*_args, **_kwargs):
        pytest.fail("design entered normal project configuration")

    monkeypatch.setattr(client_factory, "ClaudeSDKClient", FakeProvider)
    monkeypatch.setattr(
        client_factory, "_get_cached_project_data", unexpected_discovery
    )
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", _FAKE_AUTH)
    return FakeProvider


def test_protocol_and_isolated_sdk_profile(
    monkeypatch, tmp_path, capsys, fake_provider
):
    for path, marker in (
        (".git", "BASE_REPOSITORY"),
        ("CLAUDE.md", "AMBIENT_INSTRUCTIONS"),
        ("candidate.py", "CANDIDATE_CODE"),
        ("test_hidden.py", "HIDDEN_SUITE"),
        (".env", "PROJECT_SECRET"),
    ):
        (tmp_path / path).write_text(marker)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / ".git"))
    monkeypatch.setenv("GITHUB_TOKEN", "SECRET_GITHUB_TOKEN")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "AMBIENT_API_KEY")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("GRAPHITI_MCP_URL", "https://internal.invalid")
    monkeypatch.setenv("ANTHROPIC_DEFAULT_OPUS_MODEL", "claude-requested-model")
    _stdin(monkeypatch, json.dumps(_request()).encode())

    assert design.main() == 0

    captured = capsys.readouterr()
    assert captured.err == ""
    assert len(captured.out.splitlines()) == 1
    result = json.loads(captured.out)
    assert set(result) == {
        "base_sha",
        "criteria",
        "files",
        "contradictions",
        "provider",
        "model",
        "elapsed_seconds",
        "usage",
    }
    assert result["base_sha"] == _SHA
    assert result["criteria"] == [
        {"ac_id": "AC-1", "text": "First approved criterion.", "test_ids": [_NODE]},
        {
            "ac_id": "AC-2",
            "text": "Second approved criterion.",
            "test_ids": [],
            "reason": "Requires manual inspection.",
        },
    ]
    assert result["provider"] == "claude"
    assert result["model"] == "claude-actual-model"
    assert result["elapsed_seconds"] >= 0
    assert result["usage"] == {
        "input_tokens": 40,
        "output_tokens": 10,
        "total_tokens": 50,
        "cost_usd": 0.002,
    }

    (provider,) = fake_provider.instances
    opts = provider.options
    assert provider.prompt == {
        **_request(),
        "criteria": {
            "AC-1": "First approved criterion.",
            "AC-2": "Second approved criterion.",
        },
    }
    assert not opts.cwd.is_relative_to(tmp_path)
    assert provider.cwd_entries == []
    assert not opts.cwd.exists()
    assert provider.environment["HOME"] == str(opts.cwd.parent)
    assert provider.environment["GIT_CEILING_DIRECTORIES"] == str(opts.cwd.parent)
    assert (
        not {
            "GIT_DIR",
            "GITHUB_TOKEN",
            "ANTHROPIC_API_KEY",
            "CLAUDE_CONFIG_DIR",
            "GRAPHITI_MCP_URL",
            "CLAUDE_CODE_OAUTH_TOKEN",
        }
        & provider.environment.keys()
    )
    assert opts.env["CLAUDE_CODE_OAUTH_TOKEN"] == _FAKE_AUTH
    for disabled in ("AUTO_MEMORY", "CLAUDE_MDS", "FAST_MODE"):
        assert opts.env[f"CLAUDE_CODE_DISABLE_{disabled}"] == "1"
    assert opts.tools == opts.allowed_tools == opts.setting_sources == []
    assert provider.command[provider.command.index("--tools") + 1] == ""
    assert "--setting-sources=" in provider.command
    assert "--strict-mcp-config" in provider.command
    assert "--no-session-persistence" in provider.command
    assert opts.mcp_servers == {}
    assert opts.hooks is opts.agents is opts.resume is opts.settings is None
    assert not opts.continue_conversation
    assert opts.model == "claude-requested-model"
    assert opts.system_prompt == design._SYSTEM
    assert provider.closed


@pytest.mark.parametrize(
    "path",
    [
        "../candidate.py",
        "nested/../starter.py",
        "/etc/passwd",
        ".git/config",
        r"src\starter.py",
        "C:/starter.py",
    ],
)
def test_rejects_unsafe_base_path(path):
    with pytest.raises(design.DesignError, match="invalid designer input"):
        design._input(json.dumps(_request(files={path: "private"})).encode())


@pytest.mark.parametrize(
    "change",
    [
        lambda bundle: bundle["criteria"].append(bundle["criteria"][0]),
        lambda bundle: bundle["criteria"].pop(),
        lambda bundle: bundle["criteria"][0].update(ac_id="AC-9"),
        lambda bundle: bundle["criteria"][0].pop("reason"),
        lambda bundle: bundle["criteria"][1].update(
            test_ids=["test_pilot.py::test_missing"]
        ),
        lambda bundle: bundle["files"].update(
            {"../test_other.py": "def test_other(): pass"}
        ),
        lambda bundle: bundle["files"].update(
            {"test_other.py": "def test_other(): pass"}
        ),
        lambda bundle: bundle["contradictions"].append(
            {"ac_ids": ["AC-1", "AC-9"], "reason": "Mismatch"}
        ),
    ],
)
def test_rejects_invalid_bundle(change):
    bundle = _bundle()
    change(bundle)
    with pytest.raises(design.DesignError, match="invalid provider bundle"):
        design._validate_bundle(json.dumps(bundle), design._criteria(_SPEC))


def test_contradiction_preserves_ids_without_tests(monkeypatch, fake_provider):
    bundle = {
        "criteria": [{"ac_id": ac, "test_ids": []} for ac in ("AC-2", "AC-1")],
        "files": {},
        "contradictions": [{"ac_ids": ["AC-1", "AC-2"], "reason": "Incompatible."}],
    }
    monkeypatch.setattr(
        fake_provider,
        "messages",
        [
            _result(
                result=json.dumps(bundle),
                model_usage={"claude-receipt": {}},
                usage=None,
            )
        ],
    )
    result = design._design(_request())
    assert [row["ac_id"] for row in result["criteria"]] == ["AC-1", "AC-2"]
    assert result["contradictions"] == bundle["contradictions"]
    assert result["usage"] is None
    assert result["model"] == "claude-receipt"


def test_usage_without_reported_cost(monkeypatch, fake_provider):
    monkeypatch.setattr(
        fake_provider,
        "messages",
        [
            AssistantMessage([], "claude-actual-model"),
            _result(total_cost_usd=None),
        ],
    )
    assert design._design(_request())["usage"] == {
        "input_tokens": 40,
        "output_tokens": 10,
        "total_tokens": 50,
    }


@pytest.mark.parametrize(
    ("message", "diagnostic"),
    [
        (
            _result(is_error=True, result="fake-provider-auth"),
            "provider session failed",
        ),
        (_result(), "provider model receipt missing or invalid"),
        (
            AssistantMessage(
                [ToolUseBlock("id", "Read", {"file_path": "test_hidden.py"})],
                "claude-fake",
            ),
            "unexpected provider tool call",
        ),
    ],
)
def test_provider_failure_is_bounded_and_nonsecret(
    monkeypatch, capsys, fake_provider, message, diagnostic
):
    monkeypatch.setattr(fake_provider, "messages", [message])
    _stdin(monkeypatch, json.dumps(_request()).encode())
    assert design.main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"acceptance design: {diagnostic}\n"


def test_rejects_oversized_input_and_output(monkeypatch, capsys, fake_provider):
    _stdin(monkeypatch, b" " * (design._MAX_INPUT + 1))
    assert design.main() == 1
    assert "input exceeds size limit" in capsys.readouterr().err
    assert not fake_provider.instances
    with pytest.raises(design.DesignError, match="output exceeds size limit"):
        design._validate_bundle(" " * (design._MAX_OUTPUT + 1), {})


def test_timeout_closes_client(monkeypatch, fake_provider):
    async def stall(_self, _prompt):
        await asyncio.Event().wait()

    monkeypatch.setattr(fake_provider, "query", stall)
    monkeypatch.setattr(design, "_TIMEOUT_SECONDS", 0.05)
    with pytest.raises(design.DesignError, match="provider session timed out"):
        design._design(_request())
    assert fake_provider.instances[0].closed


def test_provider_error_reports_only_classification(fake_provider, monkeypatch, capsys):
    fake_provider.messages = [
        AssistantMessage([], "claude-test", error="authentication_failed")
    ]
    _stdin(monkeypatch, json.dumps(_request()).encode())

    assert design.main() == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "acceptance design: provider authentication_failed\n"
