"""The review lane's prompt starts with the Factory reviewer contract (#1721).

The contract is vendored once at ``apps/backend/prompts/reviewer_contract.md``
and prepended by ``review_lane._build_prompt``; the output additions
(``verdict``, ``claims_checked``, ``not_checked``, per-finding ``cause``) sit
alongside the existing ``review.json`` keys without changing how it is read.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from agents import review_lane

_CONTRACT = review_lane._PROMPTS_DIR / "reviewer_contract.md"


def test_prompt_starts_with_vendored_contract(tmp_path: Path) -> None:
    contract = _CONTRACT.read_text()
    assert "Claims are testimony" in contract
    assert "The verdict starts at NOT READY" in contract

    (tmp_path / "spec.md").write_text("x")
    prompt = review_lane._build_prompt(tmp_path, tmp_path)
    assert prompt.startswith(contract)
    rest = prompt[len(contract) :]
    assert "## REVIEW CONTEXT" in rest
    assert "TFactory Review Lane" in rest
    assert "findings/review.json" in rest
    assert f"{tmp_path}/spec.md" in rest


def test_json_example_has_old_and_new_fields(tmp_path: Path) -> None:
    prompt = review_lane._build_prompt(tmp_path, tmp_path)
    blocks = re.findall(r"```json\n(.*?)```", prompt, re.S)
    assert len(blocks) == 1
    example = json.loads(blocks[0])
    for key in ("reviewer_version", "generated_at", "findings", "summary"):
        assert key in example
    for key in ("verdict", "claims_checked", "not_checked"):
        assert key in example
    assert "cause" in example["findings"][0]
    assert set(example["claims_checked"][0]) == {"claim", "status", "observation"}


def test_new_format_review_still_counts(tmp_path: Path) -> None:
    (tmp_path / "findings").mkdir()
    (tmp_path / "findings" / "review.json").write_text(
        json.dumps(
            {
                "reviewer_version": "review-lane-v1",
                "findings": [
                    {
                        "axis": "correctness",
                        "severity": "high",
                        "file": "a.py",
                        "finding": "x",
                        "suggestion": "y",
                        "cause": "build",
                    }
                ],
                "summary": "one bug",
                "verdict": "NOT READY",
                "claims_checked": [
                    {"claim": "tests pass", "status": "refuted", "observation": "z"}
                ],
                "not_checked": "nothing",
            }
        )
    )
    assert review_lane._findings_count(tmp_path) == 1
