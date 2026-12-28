"""Task tools answer an unreadable project registry with an error result (#1837)."""

from __future__ import annotations

from pathlib import Path

import pytest
from agents.tools_pkg.tools.task_control import create_task_control_tools

UNREADABLE = {"unreadable": b"{not json", "not-utf8": b"\xff\xfe", "number": b"5"}


@pytest.mark.parametrize("tool", ("task_rerun", "task_status", "report_get"))
@pytest.mark.parametrize("case", (*UNREADABLE, "directory"))
async def test_task_tools_answer_an_error_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, tool: str
) -> None:
    monkeypatch.delenv("TFACTORY_API_URL", raising=False)
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))
    spec = tmp_path / "workspaces" / "proj" / "specs" / "001-x"
    spec.mkdir(parents=True)
    (spec / "status.json").write_text('{"status": "triaged"}')
    registry = tmp_path / "projects.json"
    if case == "directory":
        registry.mkdir()
    else:
        registry.write_bytes(UNREADABLE[case])
    tools = {t.name: t.handler for t in create_task_control_tools()}

    answer = await tools[tool]({"task_id": "001-x"})

    assert answer["isError"] is True
    assert "projects.json" in answer["content"][0]["text"]
    assert [p.name for p in spec.iterdir()] == ["status.json"]
    assert (spec / "status.json").read_text() == '{"status": "triaged"}'
