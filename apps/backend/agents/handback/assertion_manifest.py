"""Assertion pinning for the bounded handback loop (#283).

``agents/handback/rerun.py`` resets a task to ``pending`` and re-fires the
Planner → Gen-Functional, which **regenerates** the test suite every cycle.
Assertions can therefore drift or weaken between rounds non-deterministically and
mask an unfixed bug — even though AIFactory's fixer never touches TFactory's
tests. This module pins the assertion set across cycles so each round provably
tests against the same bar.

The mechanism:

  1. On the first failure, snapshot the generated suite to an **assertion
     manifest** — a per-file set of normalized per-assertion hashes — stored at
     ``findings/assertion_manifest.json`` with a stable ``manifest_hash``.
  2. On a handback re-run, diff the regenerated suite against the pinned
     manifest: it may only **add** assertions. A dropped or *loosened* assertion
     (its normalized hash changes, so the pinned hash is no longer present) is a
     violation — the cycle is rejected, not silently accepted.
  3. The ``manifest_hash`` rides on the handback triage contract so CFactory can
     surface "round N ran the same assertions as round 1".

Python assertions are extracted structurally via ``ast`` (``assert`` statements +
``unittest`` ``self.assertX(...)`` calls), normalized by un-parsing so formatting
churn doesn't change a hash. Non-Python suites fall back to a language-spanning
assertion-token line extraction. Stdlib-only; never raises into the pipeline.
"""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

_log = logging.getLogger(__name__)

__all__ = [
    "MANIFEST_NAME",
    "AssertionViolation",
    "DriftReport",
    "check_drift",
    "compute_manifest",
    "diff_manifest",
    "lost_in_repair",
    "manifest_hash",
    "pin_manifest",
    "read_pinned_manifest",
]

MANIFEST_NAME = "assertion_manifest.json"

_TEST_GLOBS = (
    "**/test_*.py",
    "**/*_test.py",
    "**/*.test.ts",
    "**/*.test.tsx",
    "**/*.test.js",
    "**/*.test.jsx",
    "**/*.spec.ts",
    "**/*.spec.tsx",
    "**/*.spec.js",
    "**/*.spec.jsx",
)
_PRUNE_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        "dist",
        "build",
        ".mypy_cache",
        ".pytest_cache",
    }
)

# Fallback assertion tokens for non-Python suites (jest/vitest/chai + node).
# Stop at ``;`` so semicolon-separated assertions on one line count separately.
_TOKEN_RE = re.compile(
    r"\bexpect\s*\([^;\n]*|\bassert\s*\([^;\n]*|\bassert\.\w+\s*\([^;\n]*"
)


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _python_assertions(source: str) -> list[str]:
    """Normalized fingerprints of every assertion in a Python test source.

    Uses the AST so whitespace/quote churn doesn't change a fingerprint: an
    ``assert`` node or a ``self.assert*`` / bare ``assert*`` call is un-parsed to
    canonical source and hashed. Returns ``[]`` on a syntax error (a half-written
    regeneration) — the caller treats "no assertions parsed" conservatively.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assert):
            out.append(_hash(ast.unparse(node.test)))
        elif isinstance(node, ast.Call):
            fn = node.func
            name = (
                fn.attr
                if isinstance(fn, ast.Attribute)
                else fn.id
                if isinstance(fn, ast.Name)
                else ""
            )
            if name.startswith("assert") and name != "assert":
                out.append(_hash(ast.unparse(node)))
    return out


def _token_assertions(source: str) -> list[str]:
    """Fallback for non-Python suites: hash each assertion-token line."""
    return [_hash(re.sub(r"\s+", " ", m.strip())) for m in _TOKEN_RE.findall(source)]


# ── A repair of a test that did not build (#2052) ──────────────────────
# Whole statements, not lines: rustfmt and prettier spread one over several.

_COMMENT_RE = re.compile(
    r"(\"(?:\\.|[^\"\\\n])*\"|`[^`]*`|'(?:\\.|[^'\\\n])*')|//[^\n]*|/\*.*?\*/", re.S
)
_STRING_RE = re.compile(r"\"(?:\\.|[^\"\\])*\"|`[^`]*`|'(?:\\.|[^'\\\n])*'")
# Rust apart: a lifetime (`'a`) opens no string, and `r#"..."#` may hold quotes.
_LITERALS = {
    ".go": _STRING_RE,
    ".rs": re.compile(
        r"\br(#*)\".*?\"\1|\"(?:\\.|[^\"\\])*\"|'(?:\\.[^']*|[^'\\\n])'", re.S
    ),
}
# Java and Kotlin: text blocks and raw strings come before plain ones.
_JVM_STRING = (
    r"\"\"\"(?:\\.|[^\\])*?\"\"\"|\"(?:\\.|[^\"\\\n])*\"|'(?:\\.[^'\n]*|[^'\\\n])'"
)
_JVM_COMMENT_RE = re.compile(rf"({_JVM_STRING}|`[^`\n]*`)|//[^\n]*|/\*.*?\*/", re.S)
_LITERALS[".java"] = _LITERALS[".kt"] = re.compile(_JVM_STRING, re.S)
_ASSERTION_STARTS = {
    # NAMES: what the file calls its testing parameters (t, tb, tt, ...).
    ".go": r"\bif\b|\b(?:(?:NAMES)\.(?:Error|Errorf|Fatal|Fatalf|Fail|FailNow)"
    r"|(?:assert|require)\.\w+)\s*\(",
    ".rs": r"\b(?:assert|assert_eq|assert_ne|debug_assert\w*|panic)!\s*(?=[(\[{])",
}
# What checks in JUnit, AssertJ, Mockito, MockMvc, REST Assured and their kin.
_ASSERTION_STARTS[".java"] = _ASSERTION_STARTS[".kt"] = (
    r"\b(?:assert|Assert|expect|verify|check|then|andExpect)\w*"
    r"\s*(?:<[^<>()]*(?:<[^<>()]*>)?>\s*)?(?=[({])|\bfail\s*\(|\bassert\b(?=[ \t]+[^\s=])"
)
# An annotation that holds expected values: `@Test(expected = ...)`, `@CsvSource`.
_JVM_ANNOTATED = r"@(?:[\w.]+\.)?(?:Test|\w+Source)\s*(?=\()"
_JVM_TEST = (
    r"@(?:[\w.]+\.)?(?:Test|ParameterizedTest|RepeatedTest|TestFactory|TestTemplate)\b"
    r"(?:\s*\((?:[^()]|\([^()]*\))*\))?(?:\s*@[\w.]+(?:\s*\((?:[^()]|\([^()]*\))*\))?)*"
    r"[\w\s<>\[\],.?]*?\b(?:void|fun)\s+(\w+|`[^`\n]+`)\s*\("
)
_JVM_METHOD_RE = re.compile(r"\b(?:void|fun)\s+(?:<[^>]*>\s*)?(\w+|`[^`\n]+`)\s*\(")
# Anything that may keep a check from running or from failing. An annotation not
# listed here counts: `@Disabled`, `@Ignore`, `@Enabled...`, `@Tag`, a custom one.
_JVM_OFF_RE = re.compile(
    r"@(?!(?:[\w.]+\.)?(?:Test|ParameterizedTest|RepeatedTest|BeforeEach|AfterEach"
    r"|BeforeAll|AfterAll|Before|After|BeforeClass|AfterClass|Timeout|TempDir|Nested"
    r"|DisplayName|Override|Throws|SuppressWarnings|JvmStatic)\b)[\w.:]+"
    r"|@(?:[\w.]+\.)?Test\s*\([^)]*\)"
    r"|\bassum\w+\s*\(|\bSystem\.exit\(|\bexitProcess\(|\brunCatching\b|\benabled\s*=\s*false"
    r"|\b(?:if|switch|when|catch)\b(?=\s*[({])"
)
_JS_STARTS = r"\b(?:expect|assert(?:\.\w+)?)\s*\("
_TEST_NAMES = {
    ".java": _JVM_TEST,
    ".kt": _JVM_TEST,
    ".go": r"(?m)^func\s+((?:Test|Fuzz|Example)\w*)\s*\(",
    ".rs": r"#\[(?:\w+::)*test\b[^\]]*\](?:\s*#\[[^\]]*\])*\s*(?:pub\s+)?"
    r"(?:async\s+)?fn\s+(\w+)",
}
_JS_NAMES = r"\b(?:it|test)(?:\.each\([^\n]*?\))?\(\s*(['\"`].*?['\"`])"
# An expected panic is a check of the function it stands on.
_RUST_PANICS_RE = re.compile(
    r"(#\[should_panic\b(?:\"(?:\\.|[^\"\\])*\"|[^\]\"])*\])(?:\s*#\[[^\]]*\])*\s*"
    r"(?:pub\s+)?(?:async\s+)?fn\s+(\w+)"
)
# What turns a test off without removing it.
_OFF_RE = re.compile(
    r"\.Skip(?:f|Now)?\(|\bos\.Exit\(|func\s+TestMain\b|#\[ignore|\.(?:skip|only|todo)\b"
    r"|\bx(?:it|describe)\(|#\[cfg\(|//go:build|\bif\s+false\b"
    # Only what leaves a test early: a helper's `return x` is an ordinary repair.
    r"|\breturn\b(?=[ \t]*(?:[;}\r\n]|$))|\breturn[ \t]+Ok\(\(\)\)"
)


def _statement(
    code: str,
    start: int,
    stop_at_brace: bool,
    strings: re.Pattern[str] = _STRING_RE,
    ends: str = ";\n",
) -> tuple[str, int]:
    """The text from ``start`` to the end of its statement (or its ``{``), and where."""
    depth, i = 0, start
    while i < len(code):
        if string := strings.match(code, i):
            i = string.end()
            continue
        char = code[i]
        # gofmt puts a space before the body's brace and none in `[]int{1}`.
        if stop_at_brace and depth == 0 and char == "{" and code[i - 1].isspace():
            break
        if char in "([{":
            depth += 1
        elif char in ")]}":
            if depth == 0:
                break
            depth -= 1
        elif (
            depth == 0
            # Go's `if got := f(); ok &&` + newline + `got != 3 {` is one check.
            and not stop_at_brace
            and char in ends
            and not code[i:].lstrip(";\n \t").startswith(".")
            and not code[:i].rstrip().endswith(".")
        ):
            break
        i += 1
    return _squeeze(code[start:i]), i


def _squeeze(statement: str) -> str:
    """Without layout: white space and trailing commas outside string literals."""
    for layout in (r"\s+", r",(?=[)\]}])"):
        statement = re.sub(
            rf"({_STRING_RE.pattern})|{layout}", lambda m: m.group(1) or "", statement
        )
    return statement


def _repair_facts(
    suffix: str, source: str
) -> tuple[Counter[str], list[tuple[str, str, range]], Counter[str]]:
    """(test names, assertions, ways a test is turned off) in ``source``.

    Each assertion is (what it calls, its whole text, its lines).
    """
    jvm = suffix in (".java", ".kt")
    comments = _JVM_COMMENT_RE if jvm else _COMMENT_RE
    code = comments.sub(lambda m: m.group(1) or "\n" * m.group().count("\n"), source)
    if suffix == ".go" and "//go:build" in source:
        code += "\n//go:build"
    pattern = _ASSERTION_STARTS.get(suffix, _JS_STARTS)
    if suffix == ".go":
        names = re.findall(r"(\w+)\s+\*?testing\.(?:TB|T|B|F)\b", code)
        pattern = pattern.replace("NAMES", "|".join(sorted({"t", *names})))
    literals = _LITERALS.get(suffix)
    quoted = [m.span() for m in literals.finditer(code)] if literals else []
    asserts = []
    for m in re.finditer(pattern, code):
        if any(a <= m.start() < b for a, b in quoted):
            continue  # text about a check is no check
        text, end = _statement(
            code,
            m.start(),
            m.group() == "if",
            literals or _STRING_RE,
            ";" if suffix == ".java" else ";\n",  # Java ends a statement with `;`
        )
        if jvm:  # a check moved to another method is not the same check
            before = _JVM_METHOD_RE.findall(code[: m.start()])
            text = f"{before[-1] if before else ''}:{text}"
        first = code.count("\n", 0, m.start()) + 1
        lines = range(first, first + code.count("\n", m.start(), end) + 1)
        asserts.append((re.sub(r"[\s(\[{]", "", m.group()), text, lines))
    off = Counter(m.group() for m in _OFF_RE.finditer(code))
    if jvm:
        bare = literals.sub('""', code) if literals else code
        off += Counter(m.group() for m in _JVM_OFF_RE.finditer(bare))
        for m in re.finditer(_JVM_ANNOTATED, code):
            if any(a <= m.start() < b for a, b in quoted):
                continue
            text, end = _statement(code, m.start(), False, literals or _STRING_RE)
            first = code.count("\n", 0, m.start()) + 1
            lines = range(first, first + code.count("\n", m.start(), end) + 1)
            asserts.append(("annotation", text, lines))
    if suffix == ".rs":
        for m in _RUST_PANICS_RE.finditer(code):
            first = code.count("\n", 0, m.start()) + 1
            what = f"{_squeeze(m[1])} {m[2]}"
            asserts.append(("should_panic", what, range(first, first + 1)))
        del off[".skip"]  # an iterator's, not a test's
    return (
        Counter(re.findall(_TEST_NAMES.get(suffix, _JS_NAMES), code)),
        asserts,
        off,
    )


def _named_lines(compiler_output: str, file_name: str) -> set[int]:
    """The lines of ``file_name`` (or its staged copy) the compiler points at."""
    if not file_name:
        return set()
    name = re.escape(file_name)
    if file_name.endswith("_test.go"):
        stem = re.escape(file_name.removesuffix("_test.go"))
        name = rf"{stem}(?:_tfgen\d*)?_test\.go"
    found = re.findall(rf"(?<![\w.-]){name}:(\d+)", compiler_output)
    return {int(line) for line in found}


def lost_in_repair(
    suffix: str, before: str, after: str, compiler_output: str = "", file_name: str = ""
) -> str | None:
    """What a repaired test no longer checks, or None when it lost nothing.

    An assertion may change only where ``compiler_output`` names one of its lines
    in ``file_name``, and then still has to call the same thing.
    shortcut: what it compares is not checked here (the caller keeps the expected
    values); ``assert_eq!(a, a)`` on a named line passes.
    """
    names, asserts, off = _repair_facts(suffix, before)
    names_now, asserts_now, off_now = _repair_facts(suffix, after)
    if gone := names - names_now:
        return f"test functions removed: {sorted(gone)}"
    named = _named_lines(compiler_output, file_name)
    fixed = Counter(text for _, text, lines in asserts if named.isdisjoint(lines))
    if changed := fixed - Counter(text for _, text, _ in asserts_now):
        return f"{sum(changed.values())} assertion(s) removed or changed"
    if Counter(a[0] for a in asserts) - Counter(a[0] for a in asserts_now):
        return "assertions removed or replaced by another kind"
    if added := off_now - off:
        return f"a test is turned off: {sorted(added)}"
    return None


def _assertions_for(path: Path, source: str) -> list[str]:
    return (
        _python_assertions(source)
        if path.suffix == ".py"
        else _token_assertions(source)
    )


def compute_manifest(tests_dir: Path | str) -> dict:
    """Build the assertion manifest for every test file under ``tests_dir``.

    Returns ``{"files": {relpath: {"assertions": [hash, ...], "count": n}},
    "manifest_hash": "<sha>"}``. ``manifest_hash`` is stable for a byte-stable
    (or merely reformatted) suite and changes when any assertion is added,
    dropped, or loosened.
    """
    base = Path(tests_dir)
    files: dict[str, dict] = {}
    if base.is_dir():
        seen: set[str] = set()
        for pattern in _TEST_GLOBS:
            for fp in sorted(base.glob(pattern)):
                if not fp.is_file() or _PRUNE_DIRS & set(fp.relative_to(base).parts):
                    continue
                rel = fp.relative_to(base).as_posix()
                if rel in seen:
                    continue
                seen.add(rel)
                try:
                    src = fp.read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    continue
                hashes = sorted(_assertions_for(fp, src))
                files[rel] = {"assertions": hashes, "count": len(hashes)}
    return {"files": files, "manifest_hash": _manifest_hash(files)}


def _manifest_hash(files: dict) -> str:
    canonical = json.dumps(files, sort_keys=True, separators=(",", ":"))
    return _hash(canonical)


def manifest_hash(manifest: dict) -> str:
    """The stable hash of a manifest (recomputed from its files for safety)."""
    return _manifest_hash(manifest.get("files", {}))


def _manifest_path(spec_dir: Path | str) -> Path:
    return Path(spec_dir) / "findings" / MANIFEST_NAME


def read_pinned_manifest(spec_dir: Path | str) -> dict | None:
    """The pinned manifest for a spec, or ``None`` if none has been pinned."""
    try:
        return json.loads(_manifest_path(spec_dir).read_text())
    except (OSError, ValueError):
        return None


def pin_manifest(
    spec_dir: Path | str, tests_dir: Path | str, *, force: bool = False
) -> dict:
    """Pin the current suite as the bar for this spec, if not already pinned.

    Idempotent: once pinned, later cycles read the same manifest (so the bar
    can't drift) unless ``force`` is set. Returns the effective manifest.
    Best-effort write — never raises into the pipeline.
    """
    existing = read_pinned_manifest(spec_dir)
    if existing is not None and not force:
        return existing
    manifest = compute_manifest(tests_dir)
    path = _manifest_path(spec_dir)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(manifest, indent=2))
    except OSError as exc:
        # If the manifest can't be pinned, the next handback round has
        # nothing to diff against, so a weakened/dropped assertion would go
        # undetected instead of being rejected. Log it — this module's whole
        # job is catching that silently.
        _log.warning("assertion_manifest.json write failed for %s: %s", spec_dir, exc)
    return manifest


@dataclass(frozen=True)
class AssertionViolation:
    path: str
    kind: str  # "file_removed" | "assertions_dropped"
    dropped: int = 0

    def to_dict(self) -> dict:
        return {"path": self.path, "kind": self.kind, "dropped": self.dropped}


@dataclass(frozen=True)
class DriftReport:
    ok: bool
    violations: list[AssertionViolation] = field(default_factory=list)
    pinned_hash: str | None = None
    current_hash: str | None = None

    def to_dict(self) -> dict:
        return {
            "ok": self.ok,
            "violations": [v.to_dict() for v in self.violations],
            "pinned_hash": self.pinned_hash,
            "current_hash": self.current_hash,
        }


def diff_manifest(pinned: dict, current: dict) -> DriftReport:
    """Additive-only gate: ``current`` must keep every pinned assertion.

    A pinned file that vanished, or any pinned assertion hash absent from the
    current suite (dropped *or* loosened — loosening changes the hash), is a
    violation. New files and new assertions are fine.
    """
    pinned_files = pinned.get("files", {})
    current_files = current.get("files", {})
    violations: list[AssertionViolation] = []
    for rel, pdata in pinned_files.items():
        cdata = current_files.get(rel)
        if cdata is None:
            violations.append(
                AssertionViolation(
                    rel, "file_removed", len(pdata.get("assertions", []))
                )
            )
            continue
        pinned_set = set(pdata.get("assertions", []))
        current_set = set(cdata.get("assertions", []))
        missing = pinned_set - current_set
        if missing:
            violations.append(
                AssertionViolation(rel, "assertions_dropped", len(missing))
            )
    return DriftReport(
        ok=not violations,
        violations=violations,
        pinned_hash=manifest_hash(pinned),
        current_hash=manifest_hash(current),
    )


def check_drift(spec_dir: Path | str, tests_dir: Path | str) -> DriftReport:
    """Diff the current suite under ``tests_dir`` against the pinned manifest.

    Returns ``ok=True`` (no violations) when nothing is pinned yet — the gate
    only engages once a bar exists, so first-run generation is never blocked.
    """
    pinned = read_pinned_manifest(spec_dir)
    if pinned is None:
        return DriftReport(ok=True)
    return diff_manifest(pinned, compute_manifest(tests_dir))
