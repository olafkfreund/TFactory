"""Whether a rewrite of a faulty test still checks what the original did (#2054).

Only the cheap first filter: comparing text can always be fooled. Whether a
rewrite really checks as much is the judges' decision (``fault_rewrite_refusal``).
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from itertools import pairwise
from typing import cast

from agents.handback.assertion_manifest import (
    _JVM_COMMENT_RE,
    _JVM_METHOD_RE,
    _LITERALS,
    _STRING_RE,
    _repair_facts,
    lost_in_repair,
)


@dataclass
class _Read:
    """One test file. ``checks`` maps a check as written to the visible texts its
    locators look for, one entry per occurrence."""

    tests: Counter[str] = field(default_factory=Counter)
    checks: dict[object, list[Counter[str]]] = field(default_factory=dict)
    # What must be identical: pinned values.
    fixed: Counter[object] = field(default_factory=Counter)
    decorators: Counter[tuple[str, str]] = field(default_factory=Counter)

    def add(self, key: object, texts: Counter[str] | None = None) -> None:
        self.checks.setdefault(key, []).append(texts or Counter())


# ─── Python ──────────────────────────────────────────────────────────────

# Dropping these is the repair for a missing async plugin.
_ASYNC_MARKS = frozenset(f"pytest.mark.{m}" for m in ("asyncio", "anyio", "trio"))
_DEFS = (ast.FunctionDef, ast.AsyncFunctionDef)


def _check_text(node: ast.AST) -> str | None:
    if isinstance(node, ast.Assert):
        return ast.unparse(node.test)
    if isinstance(node, ast.Call):
        name = ast.unparse(node.func)
        if name in ("pytest.raises", "pytest.warns", "pytest.fail") or name.split(".")[
            -1
        ].startswith("assert"):
            return ast.unparse(node)
    return None


def _literal(node: ast.expr | None) -> bool:
    try:
        ast.literal_eval(node) if node is not None else None
    except (ValueError, TypeError):
        return False
    return node is not None


def _assignments(tree: ast.Module) -> Iterator[tuple[str, ast.expr | None]]:
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    yield target.id, node.value
        elif isinstance(node, ast.AnnAssign | ast.AugAssign) and isinstance(
            node.target, ast.Name
        ):
            yield node.target.id, node.value


class _Unawaited(ast.NodeTransformer):
    """``await x`` and ``asyncio.run(x)`` read as ``x``: the main repair."""

    def visit_Await(self, node: ast.Await) -> ast.AST:
        return cast(ast.AST, self.visit(node.value))

    def visit_Call(self, node: ast.Call) -> ast.AST:
        if ast.unparse(node.func) == "asyncio.run" and len(node.args) == 1:
            return cast(ast.AST, self.visit(node.args[0]))
        return self.generic_visit(node)


def _python(source: str, pinned: set[str]) -> _Read:
    """Read one file; ``pinned`` collects the names whose values must not change."""
    tree = _Unawaited().visit(ast.parse(source))
    read = _Read()
    used: list[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, (*_DEFS, ast.ClassDef)):
            if isinstance(node, _DEFS) and node.name.startswith("test"):
                read.tests[node.name] += 1
            for decorator in node.decorator_list:
                if ast.unparse(decorator) not in _ASYNC_MARKS:
                    read.decorators[(node.name, ast.unparse(decorator))] += 1
                    used.append(decorator)
        if (text := _check_text(node)) is not None:
            read.add(text)
            used.append(node)
    names = {n.id for u in used for n in ast.walk(u) if isinstance(n, ast.Name)}
    values = list(_assignments(tree))
    pinned |= {name for name, value in values if name in names and _literal(value)}
    for name, value in values:
        if name in pinned and value is not None:
            read.fixed[(name, ast.unparse(value))] += 1
    return read


# ─── JavaScript / TypeScript ─────────────────────────────────────────────

_JS_TOKEN = re.compile(
    r"""(?P<skip>\s+|//[^\n]*|/\*.*?\*/)
    |'(?:\\.|[^'\\\n])*'|"(?:\\.|[^"\\\n])*"|`(?:\\.|[^`\\])*`
    |=>|&&|\|\||\?\?|[A-Za-z_$][\w$]*|\d+(?:\.\d+)?|.""",
    re.S | re.X,
)
_JS_REGEX = re.compile(r"/(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])+/[a-z]*")
_BEFORE_REGEX = frozenset(
    {
        "(",
        ",",
        "=",
        ":",
        "[",
        "!",
        "&",
        "|",
        "?",
        "{",
        "}",
        ";",
        "=>",
        "&&",
        "||",
        "??",
        "return",
    }
)
_CLOSERS = {"(": ")", "[": "]", "{": "}"}
_BUILDERS = frozenset(
    {
        "locator",
        "getByRole",
        "getByText",
        "getByLabel",
        "getByPlaceholder",
        "getByTestId",
        "getByTitle",
        "getByAltText",
        "filter",
        "first",
        "last",
        "nth",
        "and",
        "or",
        "frameLocator",
    }
)
_TEXT_BUILDERS = frozenset(
    {
        "getByText",
        "getByLabel",
        "getByPlaceholder",
        "getByTestId",
        "getByTitle",
        "getByAltText",
    }
)
# Matchers a wrong element cannot satisfy by being absent. Everything else
# (``.not``, toBeHidden, toHaveCount, …) keeps its locator as written.
_PRESENCE_MATCHERS = frozenset(
    {
        "toBeVisible",
        "toBeAttached",
        "toBeEnabled",
        "toBeDisabled",
        "toBeChecked",
        "toBeEditable",
        "toBeFocused",
        "toBeInViewport",
        "toHaveText",
        "toContainText",
        "toHaveValue",
        "toHaveAttribute",
        "toHaveClass",
        "toHaveCSS",
        "toHaveAccessibleName",
    }
)


def _tokens(source: str, breaks: set[int]) -> list[str]:
    """The words of the source; ``breaks`` collects those that start a line."""
    out: list[str] = []
    at = 0
    while at < len(source):
        if (
            source[at] == "/"
            and source[at + 1 : at + 2] not in ("/", "*")
            and (not out or out[-1] in _BEFORE_REGEX)
            and (found := _JS_REGEX.match(source, at))
        ):
            out.append(found[0])
            at = found.end()
            continue
        found = _JS_TOKEN.match(source, at)
        if found is None:  # unreachable: "." matches anything
            raise ValueError("unreadable source")
        at = found.end()
        if found["skip"] is not None:
            if "\n" in found[0]:
                breaks.add(len(out))
            continue
        word = found[0]
        if word[0] == '"' and "'" not in word:
            word = f"'{word[1:-1]}'"
        if word in (")", "]", "}") and out and out[-1] == ",":
            out.pop()  # a formatter's trailing comma
        out.append(word)
    return out


def _end(tokens: list[str], at: int) -> int:
    """The index after the bracket group that opens at ``at``."""
    open_: list[str] = []
    for i in range(at, len(tokens)):
        if tokens[i] in _CLOSERS:
            open_.append(_CLOSERS[tokens[i]])
        elif tokens[i] in _CLOSERS.values():
            if not open_ or open_.pop() != tokens[i]:
                break
            if not open_:
                return i + 1
    raise ValueError("unbalanced brackets")


def _value(tokens: list[str], at: int, breaks: set[int] | None = None) -> str:
    """The expression that starts at ``at``, up to its comma or closing bracket, or
    to the end of the line when ``breaks`` is given."""
    i = at
    while i < len(tokens) and tokens[i] not in (",", ";", ")", "]", "}"):
        if i > at and i in (breaks or ()):
            break
        i = _end(tokens, i) if tokens[i] in _CLOSERS else i + 1
    return " ".join(tokens[at:i]) or tokens[at - 1]


def _locator_texts(arg: list[str]) -> Counter[str] | None:
    """The visible texts a locator chain looks for, or None if it is not one."""
    i, calls = 1, 0
    while i < len(arg):
        if arg[i] != "." or arg[i + 1 : i + 2] == [] or arg[i + 1] not in _BUILDERS:
            return None
        if arg[i + 2 : i + 3] != ["("]:
            return None
        i, calls = _end(arg, i + 2), calls + 1
    if not calls:
        return None
    texts: Counter[str] = Counter()
    for i, word in enumerate(arg):
        if word in ("name", "hasText"):
            colon = arg[i + 1 : i + 2] == [":"]
            texts[f"{word} {_value(arg, i + 2) if colon else word}"] += 1
        elif word in _TEXT_BUILDERS and arg[i + 1 : i + 2] == ["("]:
            texts[f"text {_value(arg, i + 2)}"] += 1
    return texts


def _expect(tokens: list[str], at: int) -> tuple[list[str], list[str], list[str], int]:
    """(modifiers, argument, matcher chain, end) of the ``expect`` at ``at``."""
    i = at + 1
    modifiers: list[str] = []
    while tokens[i : i + 1] == ["."]:
        modifiers.append(tokens[i + 1])
        i += 2
    if tokens[i : i + 1] != ["("]:
        return modifiers, [], [], i
    end = _end(tokens, i)
    arg, i, chain = tokens[i + 1 : end - 1], end, []
    while tokens[i : i + 1] == ["."]:
        chain += tokens[i : i + 2]
        i += 2
        if tokens[i : i + 1] == ["("]:
            end = _end(tokens, i)
            chain += tokens[i:end]
            i = end
    return modifiers, arg, chain, i


def _without_timeout(chain: list[str]) -> list[str]:
    """A matcher's ``timeout`` option is how long it waits, not what it checks."""
    out = list(chain)
    while "timeout" in out:
        at = out.index("timeout")
        if out[at + 1 : at + 2] != [":"]:
            break
        end = at + 2
        while out[end] not in (",", "}"):
            end = _end(out, end) if out[end] in _CLOSERS else end + 1
        del out[at : end + (out[end] == ",")]
    while "{" in out:
        at = out.index("{")
        if out[at + 1 : at + 2] != ["}"]:
            break
        del out[at - (out[at - 1] == ",") : at + 2]
    if out[-2:] == [",", ")"]:
        del out[-2]
    return out


def _js_check(read: _Read, tokens: list[str], at: int) -> list[str]:
    """Record the check at ``at``; return the tokens its expected values are in."""
    awaited = tokens[max(at - 1, 0) : at] == ["await"]
    if tokens[at] == "assert":
        i = at + 1
        while tokens[i : i + 1] == ["."]:
            i += 2
        end = _end(tokens, i) if tokens[i : i + 1] == ["("] else i
        read.add((" ".join(tokens[at:end]), awaited))
        return tokens[at:end]
    modifiers, arg, chain, _ = _expect(tokens, at)
    chain = _without_timeout(chain)
    names = chain[1::2][:1]
    texts = None
    if names and names[0] in _PRESENCE_MATCHERS:
        texts = _locator_texts(arg)
    shown = "<locator>" if texts is not None else " ".join(arg)
    read.add((" ".join(modifiers), shown, " ".join(chain), awaited), texts)
    return chain


_WORD_LITERALS = frozenset({"true", "false", "null", "undefined"})


def _javascript(source: str, pinned: set[str]) -> _Read:
    breaks: set[int] = set()
    tokens = _tokens(source, breaks)
    read = _Read()
    expected: set[str] = set()
    for i, word in enumerate(tokens):
        if word in ("test", "it"):
            j = i + 1
            while tokens[j : j + 1] == ["."]:
                j += 2
            if tokens[j : j + 1] == ["("] and tokens[j + 1][:1] in "'\"`":
                read.tests[tokens[j + 1]] += 1
        elif word in ("expect", "assert") and tokens[i - 1 : i] != ["."]:
            if tokens[i + 1 : i + 2] in (["("], ["."]):
                expected.update(_js_check(read, tokens, i))
    values = [
        (name, _value(tokens, i + 2, breaks))
        for i, (name, sign) in enumerate(pairwise(tokens))
        if sign == "="
    ]
    pinned |= {
        n
        for n, v in values
        if n in expected and (v[:1] in "'\"`[{0123456789-" or v in _WORD_LITERALS)
    }
    read.fixed.update(f"{n} = {v}" for n, v in values if n in pinned)
    return read


# ─── the comparison ──────────────────────────────────────────────────────

_SKIP_RE = re.compile(
    r"\b(?:test|it|describe)(?:\.\w+)*\.(?:skip|fixme|only|fail)\b"
    r"|\bmark\.(?:skip|skipif|xfail)\b"
    r"|\bpytest\.(?:skip|xfail|importorskip)\b"
)


def _missing_check(old: _Read, new: _Read) -> bool:
    """Is a check of the original gone, changed, or looking for less?"""
    for key, wanted in old.checks.items():
        found = list(new.checks.get(key, []))
        for texts in sorted(wanted, key=lambda t: -sum(t.values())):
            match = next((f for f in found if not texts - f), None)
            if match is None:
                return True
            found.remove(match)
    return False


# What evaluator._rename_go_names puts before a name the package already has.
_GO_RENAMED_RE = re.compile(
    rf"({_STRING_RE.pattern})"
    r"|(?<![\w.])(?:(Test|Benchmark|Example|Fuzz)(?:TFGen)+|(?:tfgen_)+)(?=\w)"
)


def _lost_statements(suffix: str, original: str, rewrite: str) -> str | None:
    """``lost_checks`` for Go, Rust, Java and Kotlin: whole test names and
    assertions (#2066, #2067).

    shortcut: an expected value kept in a variable or a table is not compared; the
    judges see the diff and all have to say that it checks as much.
    """
    if suffix == ".go":  # the rewrite was staged beside the original
        original, rewrite = (
            _GO_RENAMED_RE.sub(lambda m: m[1] or m[2] or "", s)
            for s in (original, rewrite)
        )
    names, checks, _ = _repair_facts(suffix, original)
    if not names or not checks:
        return "no checks found in the original: the replacement cannot be compared"
    lost = lost_in_repair(suffix, original, rewrite)
    return f"replacement: {lost}" if lost else None


# What gen_functional._regenerated_test_path puts into a Java or Kotlin class name.
_JVM_RENAMED_RE = re.compile(r"(?<=\w)Regen1(?=(?:TestCase|Tests|Test|IT)?\b)")
_JVM_VALUE_RE = re.compile(
    rf"{_LITERALS['.java'].pattern}|\b(?:\d[\w.]*|true|false|null)\b", re.S
)
# A name declared as a literal or a literal collection.
_JVM_PINNABLE_RE = re.compile(
    r"\b(\w+)(?:\s*:\s*[\w<>?, ]+)?\s*=(?!=)\s*(?=[\"'\d{-]|true\b|false\b|null\b"
    r"|new\s+[\w.]+(?:\[\])+\s*\{|(?:List|Set|Map)\.of\(|Arrays\.asList\("
    r"|(?:list|set|map|array|\w+Array)Of\()"
)


def _jvm_unsure(original: str, rewrite: str) -> str | None:
    """What the assertion texts of a Java or Kotlin test do not show.

    shortcut: any literal the rewrite no longer has refuses it, also a changed
    piece of test data; a syntax tree would tell the two apart.
    """
    old, new = (
        _JVM_COMMENT_RE.sub(lambda m: m[1] or " ", s) for s in (original, rewrite)
    )
    if re.search(r"\bshould[A-Z]?\w*\s", old):
        return "no checks found: infix `should` checks cannot be compared"
    if Counter(_JVM_VALUE_RE.findall(old)) - Counter(_JVM_VALUE_RE.findall(new)):
        return "replacement changed or dropped a value"
    # Names a check reads: every value they are given has to stay.
    checked: set[str] = set()
    lines = old.splitlines()
    for _, _, span in _repair_facts(".java", old)[1]:
        checked |= set(re.findall(r"\w+", " ".join(lines[i - 1] for i in span)))
    pinned = checked & set(_JVM_PINNABLE_RE.findall(old))
    for name in pinned:
        given = rf"\b{name}\b(?:\s*:\s*[\w<>?, ]+)?\s*[-+*/]?=(?!=)\s*([^;\n]*)"
        if Counter(re.findall(given, old)) != Counter(re.findall(given, new)):
            return "replacement changed an expected value"
    # A helper may hold checks: it is still called as often.
    for helper in set(_JVM_METHOD_RE.findall(old)):
        call = rf"(?<![\w`]){re.escape(helper)}\s*\("
        if len(re.findall(call, new)) < len(re.findall(call, old)):
            return "replacement dropped a call"
    return None


def lost_checks(original: str, rewrite: str, name: str) -> str | None:
    """Why a rewrite of a faulty test may not replace it, or None."""
    if name.endswith((".java", ".kt")):
        original, rewrite = (_JVM_RENAMED_RE.sub("", s) for s in (original, rewrite))
        suffix = name[name.rindex(".") :]
        return _lost_statements(suffix, original, rewrite) or _jvm_unsure(
            original, rewrite
        )
    if name.endswith((".go", ".rs")):
        return _lost_statements(name[-3:], original, rewrite)
    if name.endswith(".py"):
        reader = _python
    elif re.search(r"\.[cm]?[jt]sx?$", name):
        reader = _javascript
    else:
        return "no checks found: this language cannot be compared"
    pinned: set[str] = set()
    try:
        old = reader(original, pinned)
        new = reader(rewrite, pinned)
    except (SyntaxError, ValueError, IndexError, RecursionError):
        return "replacement or original could not be read for its checks"
    if not old.tests or not old.checks:
        return "no checks found in the original: the replacement cannot be compared"
    tests = {n for n, _ in (*old.decorators, *new.decorators) if n.startswith("test")}
    added = [d for d in new.decorators - old.decorators if d[0] in tests]
    skips = len(_SKIP_RE.findall(rewrite)) - len(_SKIP_RE.findall(original))
    problems = (
        (old.tests - new.tests, "dropped or renamed a test"),
        (_missing_check(old, new), "dropped or changed a check"),
        (old.decorators - new.decorators or added, "changed a test's decorators"),
        (old.fixed != new.fixed, "changed an expected value"),
        (skips > 0, "skips a test"),
    )
    return next((f"replacement {why}" for bad, why in problems if bad), None)
