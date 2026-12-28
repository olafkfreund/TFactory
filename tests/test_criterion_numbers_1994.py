"""Only numbers the spec states are demanded of a test (#1994)."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from agents.gen_functional import (
    _criterion_literal_check,
    _source_guardrail_rejection,
)
from spec_sources import parse_markdown

_SPEC = """# Money value class (Java 21, Maven, JUnit 5)

Amounts are held in minor units; one euro is 100 cents.

## Acceptance Criteria
1. `add` works for the same currency.
2. An overflow in `add` throws ArithmeticException.
3. `Money.of("1.234", USD)` throws, because it has more fraction digits.
4. `allocate` of 7 cents by [3,7] gives 2, 5.
"""


@pytest.fixture(params=["as written", "as ingested"])
def spec_dir(request: pytest.FixtureRequest, tmp_path: Path) -> Path:
    spec = _SPEC
    if request.param == "as ingested":
        spec = parse_markdown(_SPEC).to_markdown()
    (tmp_path / "context").mkdir()
    (tmp_path / "context" / "aifactory_spec.md").write_text(spec)
    return tmp_path


def _missing(spec_dir: Path, words: str, cites: str, code: str) -> list[str]:
    subtask = SimpleNamespace(description=words, rationale=cites, language="java")
    result = _criterion_literal_check(subtask, code, spec_dir)
    return list(result.missing) if result else []


@pytest.mark.parametrize(
    ("words", "cites", "code"),
    [
        (
            'Write ONE JUnit 5 class: Money.of("1.234", USD) throws (3 fraction '
            "digits > USD's 2, JPY allows 0).",
            "AC#3: more fraction digits throw",
            'assertThrows(X.class, () -> Money.of("1.234", USD));',
        ),
        (
            "add throws for Long.MAX_VALUE + 1, while Long.MAX_VALUE + 0 succeeds.",
            "AC#2: An overflow throws",
            "assertThrows(X.class, () -> max.add(one));",
        ),
    ],
)
def test_the_planners_own_numbers_are_not_demanded(
    spec_dir: Path, words: str, cites: str, code: str
) -> None:
    assert _missing(spec_dir, words, cites, code) == []


@pytest.mark.parametrize(
    ("words", "cites", "missing"),
    [
        ("7 cents by [3,7] gives 2 and 5", "AC#4: allocate", ["7", "3", "2", "5"]),
        ("one euro is 100 cents", "AC#1: add", ["100"]),  # stated outside the list
        ("gives 2 and 5", "AC#9: not in the spec", ["2", "5"]),
        ("gives 2 and 5", "no criterion cited", ["2", "5"]),
    ],
)
def test_a_number_of_the_spec_is_still_demanded(
    spec_dir: Path, words: str, cites: str, missing: list[str]
) -> None:
    code = "assertEquals(42, x);"
    assert sorted(_missing(spec_dir, words, cites, code)) == sorted(missing)


def test_without_a_spec_nothing_changes(tmp_path: Path) -> None:
    assert _missing(tmp_path, "gives 2", "AC#4: allocate", "f();") == ["2"]


@pytest.mark.parametrize(
    ("spec", "words"),
    [
        ("1. `allocate` splits:\n   - 7 cents by [3,7] gives 2, 5\n", "gives 2, 5"),
        ("1. The sum is `1300L`.\n", "the sum is 1300"),
        ("1. The sum is 1_300.\n", "the sum is 1300"),
        ("1. The sum is 1,300.\n", "the sum is 1300"),
        ("1. The rate is .5 here.\\n", "the rate is 0.5"),
        ("1. It takes 500ms.\n", "it takes 500 ms"),
        ("1. The result is -5.\n", "the result is 5 below zero"),
        ("- The result is 5.\n- Another 7.\n", "the result is 5"),
        ("1. As in the table.\n\n| in | out |\n|---|---|\n| 4 | 16 |\n", "4 gives 16"),
    ],
)
def test_however_the_spec_writes_a_number_it_is_demanded(
    tmp_path: Path, spec: str, words: str
) -> None:
    (tmp_path / "context").mkdir()
    (tmp_path / "context" / "aifactory_spec.md").write_text(
        f"# X\n\n## Acceptance Criteria\n{spec}"
    )
    missing = _missing(tmp_path, words, "AC#1: it works", "f();")
    assert sorted(missing) == sorted(re.findall(r"\d+(?:\.\d+)?", words))


def test_a_version_or_time_in_the_words_leaves_no_number(spec_dir: Path) -> None:
    words = "at 14:07 with version 1.2.3, seven cents by [3,7]"
    assert sorted(_missing(spec_dir, words, "AC#4: allocate", "f();")) == ["3", "7"]


def test_the_guardrail_reads_the_spec(spec_dir: Path) -> None:
    subtask = SimpleNamespace(
        description="JUnit 5: gives 2", rationale="AC#4: x", language="java"
    )
    rejected = _source_guardrail_rejection(
        subtask, "assertEquals(9, x);", spec_dir, spec_dir=spec_dir
    )
    assert rejected is not None
    assert "states 5, 2" in rejected[0]
    subtask.rationale = "AC#3: x"
    source = "assertEquals(9, x);"
    assert (
        _source_guardrail_rejection(subtask, source, spec_dir, spec_dir=spec_dir)
        is None
    )
