"""Offline tests of the campaign designer and its Claude Agent SDK profile."""

from __future__ import annotations

import asyncio
import builtins
import hashlib
import io
import json
import logging
import os
from pathlib import Path
from typing import ClassVar

import pytest
from agents import acceptance_design as design
from claude_agent_sdk import AssistantMessage, ResultMessage, ToolUseBlock
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
from core import client as client_factory
from phase_config import DEFAULT_PHASE_MODELS, MODEL_ID_MAP

_SHA = "a" * 40
_CONSOLE_KEY = "fake-console-key"
_FORWARDED_OAUTH = "fake-forwarded-oauth"
_PROVIDER_DIAGNOSTIC = "raw-provider-diagnostic"
_DECOY_PROFILES = "fake-saved-tfactory-auth"
_DECOY_CLAUDE = "sk-ant-oat01-fake-saved-claude-auth"
_AMBIENT_ENV = {
    "ANTHROPIC_AUTH_TOKEN": "fake-ambient-auth-token",
    "ANTHROPIC_BASE_URL": "https://fake-ambient-provider.invalid",
    "ANTHROPIC_DEFAULT_OPUS_MODEL": "claude-ambient-model",
    "HTTP_PROXY": "http://fake-http-proxy.invalid",
    "HTTPS_PROXY": "http://fake-https-proxy.invalid",
    "NO_PROXY": "fake-no-proxy.invalid",
    "LC_FAKE": "fake-locale-variable",
}
_LAUNCH_ENV = {
    **dict.fromkeys(
        (
            "LANG",
            "LANGUAGE",
            "LC_ALL",
            "LC_ADDRESS",
            "LC_COLLATE",
            "LC_CTYPE",
            "LC_IDENTIFICATION",
            "LC_MEASUREMENT",
            "LC_MESSAGES",
            "LC_MONETARY",
            "LC_NAME",
            "LC_NUMERIC",
            "LC_PAPER",
            "LC_TELEPHONE",
            "LC_TIME",
        ),
        "C",
    ),
    **dict.fromkeys(
        (
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
            "NIX_SSL_CERT_FILE",
            "REQUESTS_CA_BUNDLE",
            "CURL_CA_BUNDLE",
            "NODE_EXTRA_CA_CERTS",
        ),
        "/fake-ca",
    ),
    "PATH": "/bin",
    "ANTHROPIC_API_KEY": _CONSOLE_KEY,
}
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
        "max_budget_usd": 0.01,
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


def _assert_failure_output(capsys, caplog, diagnostic):
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"acceptance design: {diagnostic}\n"
    output = captured.out + captured.err + caplog.text
    for sentinel in (
        _CONSOLE_KEY,
        _FORWARDED_OAUTH,
        _DECOY_PROFILES,
        _DECOY_CLAUDE,
        _PROVIDER_DIAGNOSTIC,
        *_AMBIENT_ENV.values(),
    ):
        assert sentinel not in output


def _emit_provider_diagnostic():
    print(_PROVIDER_DIAGNOSTIC)
    print(_CONSOLE_KEY, file=design.sys.stderr)
    logging.getLogger(__name__).error(_PROVIDER_DIAGNOSTIC)


@pytest.fixture
def fake_provider(monkeypatch, tmp_path):
    parent_home = tmp_path / "home"
    profiles = parent_home / ".tfactory" / "claude-profiles.json"
    credentials = parent_home / ".claude" / ".credentials.json"
    profiles.parent.mkdir(parents=True)
    credentials.parent.mkdir()
    profiles.write_text(json.dumps({"profiles": [{"oauthToken": _DECOY_PROFILES}]}))
    credentials.write_text(
        json.dumps({"claudeAiOauth": {"accessToken": _DECOY_CLAUDE}})
    )
    monkeypatch.setenv("HOME", str(parent_home))
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    for key, value in {**_LAUNCH_ENV, **_AMBIENT_ENV}.items():
        monkeypatch.setenv(key, value)

    original_open = io.open

    def guarded_open(path, *args, **kwargs):
        if isinstance(path, (str, bytes, os.PathLike)) and Path(
            os.fsdecode(path)
        ).absolute() in (profiles, credentials):
            pytest.fail("designer opened a parent credential file")
        return original_open(path, *args, **kwargs)

    class FakeProvider:
        instances: ClassVar[list[FakeProvider]] = []
        messages: ClassVar[list[AssistantMessage | ResultMessage]] = [
            AssistantMessage([], "claude-actual-model"),
            _result(),
        ]

        def __init__(self, options):
            self.options = options
            self.environment = dict(os.environ)
            assert Path.cwd() == options.cwd
            assert self.environment == {
                **_LAUNCH_ENV,
                "HOME": str(options.cwd.parent),
                "TMPDIR": str(options.cwd.parent),
                "GIT_CEILING_DIRECTORIES": str(options.cwd.parent),
                "CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK": "1",
            }
            assert options.env == {
                "ANTHROPIC_API_KEY": _CONSOLE_KEY,
                "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
                "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
                "CLAUDE_CODE_DISABLE_FAST_MODE": "1",
                "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
            }
            self.instances.append(self)

        async def __aenter__(self):
            assert self.environment == os.environ
            assert Path.cwd() == self.options.cwd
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

    def unexpected_configuration(*_args, **_kwargs):
        pytest.fail("designer entered ordinary client configuration")

    monkeypatch.setattr(builtins, "open", guarded_open)
    monkeypatch.setattr(io, "open", guarded_open)
    monkeypatch.setattr(client_factory, "ClaudeSDKClient", FakeProvider)
    monkeypatch.setattr(
        client_factory, "_get_cached_project_data", unexpected_configuration
    )
    monkeypatch.setattr(client_factory, "require_auth_token", unexpected_configuration)
    monkeypatch.setattr(client_factory, "get_sdk_env_vars", unexpected_configuration)
    return FakeProvider


def test_designer_auth_contract_marker():
    assert design.DESIGNER_AUTH_CONTRACT == "console_api_key_v1"
    lines = Path(design.__file__).read_text().splitlines()
    assert lines.count('DESIGNER_AUTH_CONTRACT = "console_api_key_v1"') == 1


def _flag_value(command: list[str], flag: str) -> str:
    # The SDK passes a value as "--flag value" up to 0.2.119 and "--flag=value" later.
    for i, arg in enumerate(command):
        if arg == flag:
            return command[i + 1]
        if arg.startswith(flag + "="):
            return arg[len(flag) + 1 :]
    raise AssertionError(f"{flag} is not in {command}")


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
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv("GRAPHITI_MCP_URL", "https://internal.invalid")
    monkeypatch.setenv("ANTHROPIC_API_KEY", f" {_CONSOLE_KEY}\n")
    _stdin(monkeypatch, json.dumps(_request()).encode())
    original_env = dict(os.environ)

    assert design.main() == 0
    assert os.environ == original_env
    assert Path.cwd() == tmp_path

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
        "files": _request()["files"],
        "base_sha": _SHA,
        "spec_text": _SPEC,
        "criteria": {
            "AC-1": "First approved criterion.",
            "AC-2": "Second approved criterion.",
        },
    }
    assert not opts.cwd.is_relative_to(tmp_path)
    assert provider.cwd_entries == []
    assert not opts.cwd.exists()
    assert opts.tools == opts.allowed_tools == opts.setting_sources == []
    assert _flag_value(provider.command, "--tools") == ""
    assert "--setting-sources=" in provider.command
    assert "--strict-mcp-config" in provider.command
    assert "--no-session-persistence" in provider.command
    assert opts.mcp_servers == {}
    assert opts.hooks is opts.agents is opts.resume is opts.settings is None
    assert not opts.continue_conversation
    assert opts.max_turns == 1
    assert opts.model == MODEL_ID_MAP[DEFAULT_PHASE_MODELS["coding"]]
    assert opts.system_prompt == design._SYSTEM
    assert provider.closed


@pytest.mark.parametrize("budget", [0.001, 1])
def test_factory_preflight_protocol(monkeypatch, capsys, fake_provider, budget):
    # Factory f3cd193, scripts/e2e/acceptance.py::preflight_inputs
    fixture = {
        "spec_text": "# Addition\n\n## Acceptance Criteria\n\n- add(2, 3) returns 5.\n",
        "files": {"addition.py": "def add(a, b):\n    raise NotImplementedError\n"},
    }
    base_sha = hashlib.sha256(json.dumps(fixture, sort_keys=True).encode()).hexdigest()[
        :40
    ]
    base_request = {**fixture, "base_sha": base_sha}
    request = {**base_request, "max_budget_usd": budget}
    bundle = {
        "criteria": [{"ac_id": "AC-1", "test_ids": ["test_addition.py::test_add"]}],
        "files": {
            "test_addition.py": "from addition import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"
        },
        "contradictions": [],
    }
    monkeypatch.setattr(
        fake_provider,
        "messages",
        [
            AssistantMessage([], "claude-actual-model"),
            _result(result=json.dumps(bundle)),
        ],
    )
    _stdin(monkeypatch, json.dumps(request).encode())

    assert design.main() == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    result = json.loads(captured.out)
    assert result["base_sha"] == base_sha
    assert result["criteria"] == [
        {**bundle["criteria"][0], "text": "add(2, 3) returns 5."}
    ]
    assert result["files"] == bundle["files"]
    assert result["contradictions"] == []
    assert result["model"] == "claude-actual-model"
    assert result["usage"]["cost_usd"] == 0.002

    (provider,) = fake_provider.instances
    assert provider.prompt == {
        **base_request,
        "criteria": {"AC-1": "add(2, 3) returns 5."},
    }
    assert provider.options.max_budget_usd == budget
    assert _flag_value(provider.command, "--max-budget-usd") == str(budget)


def test_rejects_missing_budget_before_sdk(monkeypatch, capsys, caplog, fake_provider):
    request = _request()
    del request["max_budget_usd"]
    _stdin(monkeypatch, json.dumps(request).encode())

    assert design.main() == 1
    assert not fake_provider.instances
    _assert_failure_output(capsys, caplog, "invalid designer input")


def test_client_requires_designer_budget(tmp_path, fake_provider):
    with pytest.raises(ValueError, match="acceptance design requires max_budget_usd"):
        client_factory.create_client(
            tmp_path, tmp_path, "claude-test", agent_type="acceptance_design"
        )
    assert not fake_provider.instances


@pytest.mark.parametrize(
    "overrides",
    [
        {"max_budget_usd": value}
        for value in (
            0,
            -0.01,
            1.000001,
            float("nan"),
            float("inf"),
            -float("inf"),
            True,
            False,
            "0.01",
            None,
        )
    ]
    + [{"max_budget_usd": 0.01, "unknown": 1}],
)
def test_rejects_invalid_budget_before_sdk(
    monkeypatch, capsys, caplog, fake_provider, overrides
):
    _stdin(monkeypatch, json.dumps(_request(**overrides)).encode())

    assert design.main() == 1
    assert not fake_provider.instances
    _assert_failure_output(capsys, caplog, "invalid designer input")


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
            _result(is_error=True, result=_PROVIDER_DIAGNOSTIC),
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
    monkeypatch, capsys, caplog, fake_provider, message, diagnostic
):
    monkeypatch.setattr(fake_provider, "messages", [message])
    _stdin(monkeypatch, json.dumps(_request()).encode())
    assert design.main() == 1
    _assert_failure_output(capsys, caplog, diagnostic)


@pytest.mark.parametrize(
    ("api_key", "oauth", "diagnostic"),
    [
        (None, None, "explicit ANTHROPIC_API_KEY required"),
        ("", None, "explicit ANTHROPIC_API_KEY required"),
        (" \t", None, "explicit ANTHROPIC_API_KEY required"),
        (None, _FORWARDED_OAUTH, "forwarded CLAUDE_CODE_OAUTH_TOKEN refused"),
        (_CONSOLE_KEY, _FORWARDED_OAUTH, "forwarded CLAUDE_CODE_OAUTH_TOKEN refused"),
    ],
)
def test_rejects_invalid_credentials(
    monkeypatch, capsys, caplog, fake_provider, api_key, oauth, diagnostic
):
    if api_key is None:
        monkeypatch.delenv("ANTHROPIC_API_KEY")
    else:
        monkeypatch.setenv("ANTHROPIC_API_KEY", api_key)
    if oauth is not None:
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", oauth)
    _stdin(monkeypatch, json.dumps(_request()).encode())
    original_env = dict(os.environ)

    assert design.main() == 1
    assert not fake_provider.instances
    assert os.environ == original_env
    _assert_failure_output(capsys, caplog, diagnostic)


def test_construction_failure_restores_environment(
    monkeypatch, tmp_path, capsys, caplog, fake_provider
):
    def fail_construction(options):
        fake_provider(options)
        _emit_provider_diagnostic()
        raise RuntimeError(_PROVIDER_DIAGNOSTIC)

    monkeypatch.setattr(client_factory, "ClaudeSDKClient", fail_construction)
    monkeypatch.chdir(tmp_path)
    _stdin(monkeypatch, json.dumps(_request()).encode())
    original_env = dict(os.environ)

    assert design.main() == 1
    (provider,) = fake_provider.instances
    assert not provider.options.cwd.exists()
    assert os.environ == original_env
    assert Path.cwd() == tmp_path
    _assert_failure_output(capsys, caplog, "provider or protocol failure")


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


def test_provider_error_reports_only_classification(
    fake_provider, monkeypatch, capsys, caplog
):
    async def rejected_query(self, _prompt):
        _emit_provider_diagnostic()
        self.options.stderr(_PROVIDER_DIAGNOSTIC)

    monkeypatch.setattr(fake_provider, "query", rejected_query)
    fake_provider.messages = [
        AssistantMessage([], "claude-test", error="authentication_failed")
    ]
    _stdin(monkeypatch, json.dumps(_request()).encode())

    assert design.main() == 1
    assert fake_provider.instances[0].closed
    _assert_failure_output(capsys, caplog, "provider authentication_failed")
