#!/usr/bin/env python3
"""Tests for the mcp__tfactory__project_create tool.

`project_create` registers an AIFactory project with TFactory so it can be
handed off for test generation. It is a *local* registration: the caller
supplies ``id`` (matches the AIFactory project_id), ``name``, and
``root_path`` (the local checkout where the feature branch lives). The
entry is persisted to ``<workspace_root>/projects.json``. There is no
clone / git_url mode — TFactory always operates on a local checkout (see
the worktree model in CLAUDE.md).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_BACKEND = Path(__file__).parent.parent / "apps" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

# Another test module may have left a MagicMock in sys.modules. These tests
# need a real `@tool` decorator — under a MagicMock the tools list ends up
# populated with MagicMocks instead of SdkMcpTool dataclasses. Drop it plus
# the cached task_control module so the import re-binds to the actual SDK.
if isinstance(sys.modules.get("claude_agent_sdk"), MagicMock):
    sys.modules.pop("claude_agent_sdk", None)
    sys.modules.pop("claude_agent_sdk.types", None)
    sys.modules.pop("agents.tools_pkg.tools.task_control", None)


_UUID = "22222222-2222-4222-8222-222222222222"


def _get_project_create_tool():
    """Return the SdkMcpTool wrapper for project_create from the registry."""
    from agents.tools_pkg.tools.task_control import create_task_control_tools

    for t in create_task_control_tools():
        if t.name == "project_create":
            return t
    raise AssertionError("project_create not registered in MCP tool list")


@pytest.fixture
def isolated_workspace(tmp_path, monkeypatch):
    """Point the projects store at a throwaway workspace root."""
    import agents.tools_pkg.tools.task_control as tc

    monkeypatch.setattr(tc, "_workspace_root", lambda: tmp_path)
    return tmp_path


def test_project_create_is_in_the_registry():
    tool = _get_project_create_tool()
    assert tool.name == "project_create"
    desc = tool.description.lower()
    assert "root_path" in desc and "aifactory" in desc


@pytest.mark.asyncio
async def test_project_create_rejects_missing_all_fields(isolated_workspace):
    """No id / name / root_path → graceful isError, not a KeyError."""
    tool = _get_project_create_tool()
    result = await tool.handler({})
    assert result.get("isError") is True
    text = result["content"][0]["text"]
    assert "id" in text and "name" in text and "root_path" in text


@pytest.mark.asyncio
async def test_project_create_rejects_missing_root_path(isolated_workspace):
    tool = _get_project_create_tool()
    result = await tool.handler({"id": "proj-1", "name": "My Project"})
    assert result.get("isError") is True
    assert "root_path" in result["content"][0]["text"]


@pytest.mark.asyncio
async def test_project_create_registers_new_project(isolated_workspace):
    tool = _get_project_create_tool()
    result = await tool.handler(
        {"id": _UUID, "name": "My Project", "root_path": "/tmp/checkout"}
    )
    assert result.get("isError") is not True
    entry = json.loads(result["content"][0]["text"])
    assert entry["id"] == _UUID
    assert entry["name"] == "My Project"
    assert (
        entry["root_path"].endswith("/tmp/checkout")
        or entry["root_path"] == "/tmp/checkout"
    )
    assert "created_at" in entry

    # Persisted to <workspace_root>/projects.json in the id-keyed map shape the
    # web-server's JsonProjectStore reads. The old {"projects": [...]} envelope
    # left the file invisible to the portal (and vice versa).
    saved = json.loads((isolated_workspace / "projects.json").read_text())
    assert list(saved) == [_UUID]
    assert saved[_UUID]["name"] == "My Project"
    assert saved[_UUID]["path"] == saved[_UUID]["root_path"]


@pytest.mark.asyncio
async def test_project_create_rejects_duplicate_id(isolated_workspace):
    tool = _get_project_create_tool()
    args = {"id": _UUID, "name": "My Project", "root_path": "/tmp/checkout"}
    first = await tool.handler(args)
    assert first.get("isError") is not True

    second = await tool.handler(args)
    assert second.get("isError") is True
    assert "already registered" in second["content"][0]["text"]


async def _create(pid: str, name: str) -> dict:
    return await _get_project_create_tool().handler(
        {"id": pid, "name": name, "root_path": "/tmp/checkout"}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["Factory", "x-" + _UUID])
async def test_project_create_refuses_an_old_name(isolated_workspace, name):
    """An old name is never issued again, nor a name holding an id (#1660)."""
    registry = isolated_workspace / "projects.json"
    registry.write_text(json.dumps({"u1": {"name": "new", "aliases": ["factory"]}}))
    before = registry.read_bytes()

    result = await _create(_UUID, name)

    assert result.get("isError") is True
    assert registry.read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pid",
    [
        # Its built link "west-west" could be another project's old name.
        "west",
        # Removed later, it could be taken as a name by another project.
        "retired-key",
        _UUID.upper().replace("2", "A"),
        _UUID.replace("-", ""),
        "{" + _UUID + "}",
    ],
)
async def test_project_create_refuses_a_new_non_uuid_id(isolated_workspace, pid):
    registry = isolated_workspace / "projects.json"
    registry.write_text(json.dumps({"u1": {"name": "new", "aliases": ["west-west"]}}))
    before = registry.read_bytes()

    result = await _create(pid, pid)

    assert result.get("isError") is True
    text = result["content"][0]["text"]
    assert "AIFactory project id" in text and "name" in text
    assert registry.read_bytes() == before


@pytest.mark.asyncio
async def test_registering_an_existing_readable_id_again_changes_nothing(
    isolated_workspace,
):
    registry = isolated_workspace / "projects.json"
    registry.write_text(json.dumps({"l3-readable": {"name": "old", "path": "/tmp/c"}}))
    before = registry.read_bytes()

    result = await _create("l3-readable", "old")

    assert "already registered" in result["content"][0]["text"]
    assert registry.read_bytes() == before
