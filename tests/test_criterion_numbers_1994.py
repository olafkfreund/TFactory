"""Only numbers the spec states are demanded of a test (#1994)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from agents.gen_functional import _criterion_literal_check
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
    assert result is not None
    return list(result.missing)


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
