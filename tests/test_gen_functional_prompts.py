"""Tests for the Gen-Functional prompt assembly helper — Task 6 (#7 v0.1 / #22 v0.2).

The helper assembles a per-subtask system prompt by loading
``apps/backend/prompts/gen_functional.md`` and prepending a SUBTASK
CONTEXT block. Covered:

  - Path injection (spec_dir, project_dir, files_to_create resolved
    against spec_dir for the Write target)
  - Subtask-field injection (id, description, target, rationale,
    verification command)
  - Both shapes: Subtask dataclass AND raw dict (post-JSON-load shape)
  - Verification command discovery handles both schema variants
    (``run`` from the dataclass, ``command`` from the planner prompt)
  - FileNotFoundError when gen_functional.md is missing
  - Body content sanity (mentions key rules + tools + anti-patterns)

  v0.2 additions (Task 6 / #22):
  - FRAMEWORK CONTEXT injection via FrameworkDescriptor.context_block
  - v0.1 legacy path uses gen_functional-v01-legacy.md + DeprecationWarning
  - SUBTASK CONTEXT precedes FRAMEWORK CONTEXT precedes generic body
  - intent: update subtask write-path mention
  - Combined prompt size guard (< 15KB)
"""

from __future__ import annotations

from pathlib import Path

import pytest
from framework_registry.loader import load_registry
from prompts_pkg.prompts import get_tfactory_gen_functional_prompt
from test_plan import Lane, Subtask, Verification, VerificationType

# ── Fixtures ────────────────────────────────────────────────────────────


@pytest.fixture
def subtask_dataclass() -> Subtask:
    return Subtask(
        id="ac1-login-expiry",
        description="Verify login_user sets expires_at to +24h",
        lane=Lane.UNIT,
        target="app/auth/login.py::login_user",
        rationale="AC#1: login_user returns session with expires_at=+24h",
        files_to_create=["tests/test_login_expiry.py"],
        verification=Verification(
            type=VerificationType.COMMAND,
            run="pytest tests/test_login_expiry.py",
        ),
    )


@pytest.fixture
def subtask_dict() -> dict:
    """The shape that ImplementationPlan.load() produces from JSON."""
    return {
        "id": "ac1-login-expiry",
        "description": "Verify login_user sets expires_at to +24h",
        "lane": "functional",
        "target": "app/auth/login.py::login_user",
        "rationale": "AC#1: login_user returns session with expires_at=+24h",
        "files_to_create": ["tests/test_login_expiry.py"],
        "verification": {
            "type": "command",
            "command": "pytest tests/test_login_expiry.py",
        },
    }


# ── Path + field injection ──────────────────────────────────────────────


def test_includes_spec_dir(subtask_dataclass: Subtask) -> None:
    p = get_tfactory_gen_functional_prompt(
        Path("/ws/demo/001"),
        Path("/proj"),
        subtask_dataclass,
    )
    assert "/ws/demo/001" in p


def test_includes_project_dir(subtask_dataclass: Subtask) -> None:
    p = get_tfactory_gen_functional_prompt(
        Path("/ws/demo/001"),
        Path("/proj"),
        subtask_dataclass,
    )
    assert "/proj" in p


def test_includes_subtask_id_and_description(subtask_dataclass: Subtask) -> None:
    p = get_tfactory_gen_functional_prompt(
        Path("/ws/x"),
        Path("/p"),
        subtask_dataclass,
    )
    assert "ac1-login-expiry" in p
    assert "expires_at" in p  # from description


def test_includes_target(subtask_dataclass: Subtask) -> None:
    p = get_tfactory_gen_functional_prompt(
        Path("/ws/x"),
        Path("/p"),
        subtask_dataclass,
    )
    assert "app/auth/login.py::login_user" in p


def test_includes_rationale(subtask_dataclass: Subtask) -> None:
    p = get_tfactory_gen_functional_prompt(
        Path("/ws/x"),
        Path("/p"),
        subtask_dataclass,
    )
    assert "AC#1" in p


def test_write_path_resolves_against_spec_dir(subtask_dataclass: Subtask) -> None:
    p = get_tfactory_gen_functional_prompt(
        Path("/ws/demo/001"),
        Path("/p"),
        subtask_dataclass,
    )
    # The agent should see the full absolute path it must Write to.
    assert "/ws/demo/001/tests/test_login_expiry.py" in p


def test_includes_verification_command_from_dataclass(
    subtask_dataclass: Subtask,
) -> None:
    p = get_tfactory_gen_functional_prompt(
        Path("/ws"),
        Path("/p"),
        subtask_dataclass,
    )
    assert "pytest tests/test_login_expiry.py" in p


# ── Dict shape (post-JSON-load) ─────────────────────────────────────────


def test_accepts_dict_shape(subtask_dict: dict) -> None:
    p = get_tfactory_gen_functional_prompt(
        Path("/ws/demo/001"),
        Path("/proj"),
        subtask_dict,
    )
    assert "ac1-login-expiry" in p
    assert "app/auth/login.py::login_user" in p


def test_dict_verification_uses_command_key(subtask_dict: dict) -> None:
    """Planner emits ``"command"`` in JSON; helper finds it."""
    p = get_tfactory_gen_functional_prompt(
        Path("/ws"),
        Path("/p"),
        subtask_dict,
    )
    assert "pytest tests/test_login_expiry.py" in p


def test_dict_verification_falls_back_to_run_key() -> None:
    """The Verification.to_dict() shape uses ``run`` — helper supports that too."""
    sd = {
        "id": "x",
        "description": "y",
        "lane": "functional",
        "target": "f.py::g",
        "rationale": "AC#X",
        "files_to_create": ["tests/x.py"],
        "verification": {"type": "command", "run": "pytest tests/x.py"},
    }
    p = get_tfactory_gen_functional_prompt(Path("/w"), Path("/p"), sd)
    assert "pytest tests/x.py" in p


# ── Body content sanity ────────────────────────────────────────────────


def test_mentions_guardrails(subtask_dataclass: Subtask) -> None:
    p = get_tfactory_gen_functional_prompt(
        Path("/ws"),
        Path("/p"),
        subtask_dataclass,
    )
    # The prompt body should describe the two guardrails by name.
    assert "Pre-flight" in p or "pre-flight" in p.lower()
    assert "Flake-risk" in p or "flake" in p.lower()


def test_mentions_tool_grants(subtask_dataclass: Subtask) -> None:
    p = get_tfactory_gen_functional_prompt(
        Path("/ws"),
        Path("/p"),
        subtask_dataclass,
    )
    for tool in ("Read", "Write", "Glob", "Grep"):
        assert tool in p
    # Negative: no Bash / Edit
    assert "Bash" in p  # mentioned in the "do NOT have" list
    assert "do NOT have" in p or "no bash" in p.lower()


def test_mentions_all_five_flake_patterns(subtask_dataclass: Subtask) -> None:
    p = get_tfactory_gen_functional_prompt(
        Path("/ws"),
        Path("/p"),
        subtask_dataclass,
    )
    # The flake-lint patterns the agent must avoid.
    assert "dict" in p.lower()
    assert "set" in p.lower()
    assert "random" in p.lower()
    assert "time.sleep" in p
    assert "datetime.now" in p or "datetime.now()" in p


def test_lists_anti_patterns(subtask_dataclass: Subtask) -> None:
    p = get_tfactory_gen_functional_prompt(
        Path("/ws"),
        Path("/p"),
        subtask_dataclass,
    )
    assert "Anti-patterns" in p or "anti-pattern" in p.lower()


# ── #888: the criterion is the reference, never the implementation ──────
#
# The generator justified an expected value from what the code returned and
# called the criterion a typo. Both prompt bodies must forbid that in words and
# name the check that enforces it — the legacy body too, since it is still
# reachable whenever the framework registry is unavailable.


class _PytestDescriptor:
    name = "pytest"
    context_block = "FRAMEWORK BLOCK"
    multi_artifact = False


def _both_prompt_bodies(subtask: Subtask) -> list[str]:
    """Both bodies, whitespace-collapsed so line wrapping can't hide a phrase."""
    legacy = get_tfactory_gen_functional_prompt(Path("/ws"), Path("/p"), subtask)
    generic = get_tfactory_gen_functional_prompt(
        Path("/ws"),
        Path("/p"),
        subtask,
        framework_descriptor=_PytestDescriptor(),
    )
    return [" ".join(body.lower().split()) for body in (legacy, generic)]


def test_forbids_deriving_expected_values_from_the_implementation(
    subtask_dataclass: Subtask,
) -> None:
    for body in _both_prompt_bodies(subtask_dataclass):
        assert "never derive an expected value from the implementation" in body
        # The correct outcome for a wrong criterion is a FAILING test, not a
        # corrected one.
        assert "as written" in body
        assert "typo" in body  # named explicitly as the thing not to write


def test_documents_the_criterion_literal_check(subtask_dataclass: Subtask) -> None:
    for body in _both_prompt_bodies(subtask_dataclass):
        assert "criterion-literal check" in body
        # The hole the check closes: prose does not count as an assertion.
        assert "comments and docstrings do not count" in body


# ── Size sanity ────────────────────────────────────────────────────────


def test_total_size_in_range(subtask_dataclass: Subtask) -> None:
    p = get_tfactory_gen_functional_prompt(
        Path("/ws"),
        Path("/p"),
        subtask_dataclass,
    )
    # Body ~7KB + context block (~1KB). Combined: 5-15 KB.
    assert 5_000 < len(p) < 15_000, f"unexpected size {len(p)}"


# ── Failure mode ───────────────────────────────────────────────────────


def test_raises_when_md_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    subtask_dataclass: Subtask,
) -> None:
    """v0.2 path: when the generic gen_functional.md is missing, raise FileNotFoundError."""
    import prompts_pkg.prompts as mod

    class FakeDesc:
        name = "pytest"
        context_block = "pytest block"

    monkeypatch.setattr(mod, "PROMPTS_DIR", tmp_path)  # empty dir — generic md absent
    with pytest.raises(FileNotFoundError, match="gen_functional.md"):
        get_tfactory_gen_functional_prompt(
            Path("/ws"),
            Path("/p"),
            subtask_dataclass,
            framework_descriptor=FakeDesc(),
        )


def test_raises_when_legacy_md_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    subtask_dataclass: Subtask,
) -> None:
    """v0.1 legacy path: when gen_functional-v01-legacy.md is missing, raise FileNotFoundError."""
    import prompts_pkg.prompts as mod

    monkeypatch.setattr(mod, "PROMPTS_DIR", tmp_path)  # empty dir — legacy md absent
    import warnings

    with warnings.catch_warnings(record=True):
        warnings.simplefilter("always")
        with pytest.raises(FileNotFoundError, match="gen_functional-v01-legacy.md"):
            get_tfactory_gen_functional_prompt(
                Path("/ws"),
                Path("/p"),
                subtask_dataclass,
            )


def test_handles_missing_files_to_create_gracefully(subtask_dict: dict) -> None:
    """If the planner emits a subtask with no files_to_create, we degrade
    to a "?" placeholder rather than crashing."""
    subtask_dict["files_to_create"] = []
    import warnings

    with warnings.catch_warnings(record=True):
        warnings.simplefilter("always")
        p = get_tfactory_gen_functional_prompt(
            Path("/ws"),
            Path("/p"),
            subtask_dict,
        )
    # Falls back to "?"; agent will surface the issue rather than write
    # to a real-looking but wrong path.
    assert "write the file at:" in p


# ── v0.2: FRAMEWORK CONTEXT injection (Task 6 / #22) ────────────────────


class _PytestDesc:
    name = "pytest"
    context_block = "pytest context: use @pytest.fixture and assert statements"


class _JestDesc:
    name = "jest"
    context_block = "jest context: use describe/it blocks and expect().toBe()"


class _PlaywrightDesc:
    name = "playwright"
    context_block = (
        "playwright context: use page.getByRole selectors and auto-wait expectations"
    )


def test_helper_with_pytest_descriptor_includes_framework_context_block(
    subtask_dataclass: Subtask,
) -> None:
    """v0.2: pytest descriptor → FRAMEWORK CONTEXT (pytest) section in prompt."""
    p = get_tfactory_gen_functional_prompt(
        Path("/ws"),
        Path("/p"),
        subtask_dataclass,
        framework_descriptor=_PytestDesc(),
    )
    assert "## FRAMEWORK CONTEXT (pytest)" in p
    assert "pytest context:" in p
    assert "@pytest.fixture" in p


def test_helper_with_jest_descriptor_includes_jest_context(
    subtask_dataclass: Subtask,
) -> None:
    """v0.2: jest descriptor → FRAMEWORK CONTEXT (jest) section in prompt."""
    p = get_tfactory_gen_functional_prompt(
        Path("/ws"),
        Path("/p"),
        subtask_dataclass,
        framework_descriptor=_JestDesc(),
    )
    assert "## FRAMEWORK CONTEXT (jest)" in p
    assert "jest context:" in p
    assert "describe/it" in p


def test_helper_with_playwright_descriptor_includes_playwright_context(
    subtask_dataclass: Subtask,
) -> None:
    """v0.2: playwright descriptor → FRAMEWORK CONTEXT (playwright) section in prompt."""
    p = get_tfactory_gen_functional_prompt(
        Path("/ws"),
        Path("/p"),
        subtask_dataclass,
        framework_descriptor=_PlaywrightDesc(),
    )
    assert "## FRAMEWORK CONTEXT (playwright)" in p
    assert "playwright context:" in p
    assert "page.getByRole" in p


def test_helper_without_descriptor_uses_legacy_prompt_with_warning(
    subtask_dataclass: Subtask,
) -> None:
    """v0.1 path: framework_descriptor=None → DeprecationWarning + legacy prompt body."""
    import warnings

    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        p = get_tfactory_gen_functional_prompt(
            Path("/ws"),
            Path("/p"),
            subtask_dataclass,
        )
    depr = [x for x in w if issubclass(x.category, DeprecationWarning)]
    assert depr, "expected a DeprecationWarning when framework_descriptor is None"
    assert "v0.1 legacy" in str(depr[0].message).lower() or "v0.1" in str(
        depr[0].message
    )
    # Legacy prompt body contains pytest-specific wording
    assert "pytest" in p


def test_helper_with_descriptor_omits_legacy_prompt(
    subtask_dataclass: Subtask,
) -> None:
    """v0.2 path: when descriptor provided, the v0.1 legacy body is NOT in the prompt."""
    p = get_tfactory_gen_functional_prompt(
        Path("/ws"),
        Path("/p"),
        subtask_dataclass,
        framework_descriptor=_PytestDesc(),
    )
    # The legacy prompt opens with "DEPRECATED: v0.1 legacy Gen-Functional prompt".
    # The generic prompt does NOT contain this string.
    assert "DEPRECATED" not in p
    assert "v0.1 legacy Gen-Functional prompt" not in p


def test_subtask_context_block_appears_first(subtask_dataclass: Subtask) -> None:
    """v0.2 assembly order: SUBTASK CONTEXT → FRAMEWORK CONTEXT → generic body."""
    p = get_tfactory_gen_functional_prompt(
        Path("/ws"),
        Path("/p"),
        subtask_dataclass,
        framework_descriptor=_PytestDesc(),
    )
    subtask_idx = p.index("## SUBTASK CONTEXT")
    framework_idx = p.index("## FRAMEWORK CONTEXT")
    # Generic body starts with "# TFactory Gen-Functional — generic"
    body_idx = p.index("# TFactory Gen-Functional")
    assert subtask_idx < framework_idx < body_idx, (
        "prompt sections out of order: SUBTASK CONTEXT must precede "
        "FRAMEWORK CONTEXT which must precede the generic body"
    )


def test_intent_update_subtask_write_path_mentioned() -> None:
    """intent: update subtask — write-path in SUBTASK CONTEXT is the existing test file."""
    subtask = {
        "id": "t1",
        "description": "update login test",
        "lane": "browser",
        "target": "app/login.ts::LoginPage",
        "rationale": "AC#2",
        "intent": "update",
        "files_to_create": ["tests/e2e/login.spec.ts"],
        "verification": {
            "type": "command",
            "run": "npx playwright test tests/e2e/login.spec.ts",
        },
    }
    p = get_tfactory_gen_functional_prompt(
        Path("/ws/demo"),
        Path("/proj"),
        subtask,
        framework_descriptor=_PlaywrightDesc(),
    )
    assert "/ws/demo/tests/e2e/login.spec.ts" in p
    assert "update" in p  # intent is visible in SUBTASK CONTEXT


def test_language_and_framework_appear_in_subtask_context(
    subtask_dataclass: Subtask,
) -> None:
    """v0.2: SUBTASK CONTEXT includes language + framework fields."""
    subtask_dataclass.language = "typescript"
    subtask_dataclass.framework = "jest"
    p = get_tfactory_gen_functional_prompt(
        Path("/ws"),
        Path("/p"),
        subtask_dataclass,
        framework_descriptor=_JestDesc(),
    )
    assert "typescript" in p
    assert "jest" in p.lower()


def test_helper_with_descriptor_size_in_range(subtask_dataclass: Subtask) -> None:
    """Combined prompt (v0.2) must be < 15KB to stay within comfortable context budget."""
    p = get_tfactory_gen_functional_prompt(
        Path("/ws"),
        Path("/p"),
        subtask_dataclass,
        framework_descriptor=_PytestDesc(),
    )
    assert len(p) < 15_000, (
        f"prompt too large: {len(p)} bytes. "
        "Trim gen_functional.md or the context_block."
    )


def test_v02_prompt_includes_all_universal_anti_patterns(
    subtask_dataclass: Subtask,
) -> None:
    """v0.2 generic prompt body must list the universal anti-patterns."""
    p = get_tfactory_gen_functional_prompt(
        Path("/ws"),
        Path("/p"),
        subtask_dataclass,
        framework_descriptor=_PytestDesc(),
    )
    assert "Anti-patterns" in p or "anti-pattern" in p.lower()
    # Universal guards present in the generic body
    assert "timeout" in p.lower()
    assert (
        "replan" in p.lower() or "replan_request" in p.lower() or "test_plan.json" in p
    )


# ── Multi-artifact overlays (Cucumber: .feature + steps + World) ────────


class _CucumberDesc:
    name = "cucumber"
    context_block = "cucumber context: emit a .feature plus step definitions"
    multi_artifact = True


def _bdd_subtask() -> dict:
    """A Cucumber subtask that emits three files in one consistent set."""
    return {
        "id": "ac1-checkout-bdd",
        "description": "Checkout flow as a Gherkin scenario + step defs",
        "lane": "browser",
        "target": "app/checkout",
        "rationale": "AC#1: user completes checkout",
        "files_to_create": [
            "features/checkout.feature",
            "features/step_definitions/checkout.steps.ts",
            "features/support/world.ts",
        ],
        "verification": {"type": "command", "command": "npx cucumber-js"},
    }


def test_cucumber_descriptor_emits_multi_file_instruction() -> None:
    """multi_artifact descriptor → the prompt instructs writing ALL files,
    not a single one, with the Gherkin↔step-defs consistency rule."""
    p = get_tfactory_gen_functional_prompt(
        Path("/ws/demo"),
        Path("/p"),
        _bdd_subtask(),
        framework_descriptor=_CucumberDesc(),
    )
    assert "write ALL of these files" in p
    # Every artifact path is listed, resolved against spec_dir.
    assert "/ws/demo/features/checkout.feature" in p
    assert "/ws/demo/features/step_definitions/checkout.steps.ts" in p
    assert "/ws/demo/features/support/world.ts" in p
    # The consistency rule that keeps the two artifacts in sync.
    assert "MUST match the step" in p
    # The single-file phrasing must NOT appear for a multi-artifact set.
    assert "write the file at:" not in p


def test_single_artifact_descriptor_keeps_single_file_instruction(
    subtask_dataclass: Subtask,
) -> None:
    """A normal (single-file) framework keeps the 'write the file at:' phrasing."""
    p = get_tfactory_gen_functional_prompt(
        Path("/ws/demo"),
        Path("/p"),
        subtask_dataclass,
        framework_descriptor=_PytestDesc(),
    )
    assert "write the file at:" in p
    assert "/ws/demo/tests/test_login_expiry.py" in p
    assert "write ALL of these files" not in p


def test_multiple_files_trigger_multi_file_instruction_without_flag() -> None:
    """Even without the descriptor flag, >1 files_to_create lists all of them."""
    sd = {
        "id": "x",
        "description": "y",
        "lane": "functional",
        "target": "f.py::g",
        "rationale": "AC#X",
        "files_to_create": ["tests/test_a.py", "tests/test_b.py"],
        "verification": {"type": "command", "run": "pytest tests/"},
    }
    p = get_tfactory_gen_functional_prompt(
        Path("/ws"),
        Path("/p"),
        sd,
        framework_descriptor=_PytestDesc(),
    )
    assert "write ALL of these files" in p
    assert "/ws/tests/test_a.py" in p
    assert "/ws/tests/test_b.py" in p


# ── #714: authoritative import root threaded to every subtask ────────────


def _wordcount_subtask(sub_id: str) -> dict:
    return {
        "id": sub_id,
        "description": "count words",
        "lane": "functional",
        "target": "app/helpers/wordcount.py::word_count",
        "rationale": "AC",
        "files_to_create": [f"tests/test_{sub_id}.py"],
        "verification": {"type": "command", "run": "pytest"},
    }


def _make_src_layout(root: Path, pkg: str = "app") -> Path:
    (root / "src" / pkg / "helpers").mkdir(parents=True)
    (root / "src" / pkg / "__init__.py").write_text("")
    (root / "src" / pkg / "helpers" / "__init__.py").write_text("")
    (root / "src" / pkg / "helpers" / "wordcount.py").write_text(
        "def word_count(s):\n    return len(s.split())\n"
    )
    return root


def test_import_root_src_layout_strips_src(tmp_path: Path) -> None:
    """src/app → import root `app`, and the prompt forbids the `src.` prefix."""
    proj = _make_src_layout(tmp_path / "proj")
    p = get_tfactory_gen_functional_prompt(
        Path("/ws"),
        proj,
        _wordcount_subtask("a"),
        framework_descriptor=_PytestDesc(),
    )
    assert "import root:" in p
    assert "`app`" in p
    assert "from app... import" in p
    assert "do NOT prefix imports with `src.`" in p


def test_import_root_consistent_across_subtasks(tmp_path: Path) -> None:
    """Every subtask of one spec gets the SAME import-root line (#714)."""
    proj = _make_src_layout(tmp_path / "proj")
    prompts = [
        get_tfactory_gen_functional_prompt(
            Path("/ws"),
            proj,
            _wordcount_subtask(sid),
            framework_descriptor=_PytestDesc(),
        )
        for sid in ("a", "b", "c")
    ]
    line = "- import root:       `app`"
    assert all(line in p for p in prompts)


def test_import_root_flat_layout(tmp_path: Path) -> None:
    """Flat top-level package → that package is the import root."""
    proj = tmp_path / "flat"
    (proj / "mypkg").mkdir(parents=True)
    (proj / "mypkg" / "__init__.py").write_text("")
    p = get_tfactory_gen_functional_prompt(
        Path("/ws"),
        proj,
        _wordcount_subtask("a"),
        framework_descriptor=_PytestDesc(),
    )
    assert "`mypkg`" in p


def test_import_root_absent_when_undetectable(tmp_path: Path) -> None:
    """No detectable package → no import-root line (LLM falls back to inference)."""
    proj = tmp_path / "empty"
    proj.mkdir()
    p = get_tfactory_gen_functional_prompt(
        Path("/ws"),
        proj,
        _wordcount_subtask("a"),
        framework_descriptor=_PytestDesc(),
    )
    assert "import root:" not in p


def test_resolve_import_root_skips_tests_dir(tmp_path: Path) -> None:
    """A top-level `tests` package must not be picked as the SUT import root."""
    from prompts_pkg.prompts import _resolve_import_root

    proj = tmp_path / "p"
    (proj / "tests").mkdir(parents=True)
    (proj / "tests" / "__init__.py").write_text("")
    (proj / "realpkg").mkdir()
    (proj / "realpkg" / "__init__.py").write_text("")
    assert _resolve_import_root(str(proj)) == "realpkg"


# ── #1619: computed values are written as literals ─────────────────────


_REGISTRY = load_registry()


@pytest.mark.parametrize("step", ["single", "assert", "wire"])
@pytest.mark.parametrize("framework", sorted(_REGISTRY))
def test_asks_for_computed_values_as_literals(
    subtask_dataclass: Subtask, framework: str, step: str
) -> None:
    body = get_tfactory_gen_functional_prompt(
        Path("/ws"),
        Path("/p"),
        subtask_dataclass,
        framework_descriptor=_REGISTRY[framework],
        step=step,
    )
    assert "Write computed values as literals" in body


def test_legacy_prompt_asks_for_computed_values_as_literals(
    subtask_dataclass: Subtask,
) -> None:
    with pytest.warns(DeprecationWarning):
        body = get_tfactory_gen_functional_prompt(
            Path("/ws"), Path("/p"), subtask_dataclass
        )
    assert "Write computed values as literals" in body
