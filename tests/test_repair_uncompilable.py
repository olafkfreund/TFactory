"""A generated test that does not compile goes back to its author (#2052).

The compiler, vitest and Jest outputs are trimmed real ones.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from agents import evaluator, gen_functional, nix_env
from agents.handback.assertion_manifest import lost_in_repair
from agents.stability_runner import StabilityVerdict
from tools.runners.docker_runner import DockerRunResult

GO_BROKEN = 'package main\n\nimport (\n\t"os"\n\t"testing"\n)\n\nfunc TestA(t *testing.T) {\n\tif 1 != 1 {\n\t\tt.Errorf("no")\n\t}\n}\n'
GO_FIXED = GO_BROKEN.replace('\t"os"\n', "")
GO_ERROR = """FAIL\tm [build failed]
./a_test.go:4:2: "os" imported and not used
__GOTEST_EXIT=1
"""
RS_BROKEN = "use std::fs;\n#[test]\nfn a() {\n    assert_eq!(\n        1,\n        1\n    );\n}\n"
RS_FIXED = RS_BROKEN.replace("use std::fs;\n", "")
RS_ERROR = """error[E0308]: mismatched types
 --> tests/a.rs:1:5
  |
error: could not compile `tally` (test "a") due to 1 previous error
__CARGO_EXIT=101
"""
VITEST_BROKEN_TEST = """ FAIL  tests/unit/a.test.ts [ tests/unit/a.test.ts ]
Error: Cannot find module '../../src/nope' imported from '/work/tests/unit/a.test.ts'
Caused by: Error: Failed to load url ../../src/nope in /work/tests/unit/a.test.ts. Does the file exist?
 Test Files  1 failed (1)
      Tests  no tests
"""
VITEST_SYNTAX = """Error: Transform failed with 1 error:
/work/{0}:2:22: ERROR: Expected identifier but found "="
      Tests  no tests
"""
VITEST_APP = """ FAIL  tests/unit/a.test.ts [ tests/unit/a.test.ts ]
Error: Cannot find module './gone' imported from '/work/src/server.ts'
      Tests  no tests
"""
JEST_BROKEN_TEST = """  ● Test suite failed to run
    Cannot find module '../../src/nope' from 'tests/unit/a.test.ts'
Tests:       0 total
"""
JEST_SYNTAX = """    Details:

    /work/{0}:1
    SyntaxError: Unexpected token ';'
Tests:       0 total
"""


def _write(root: Path, rel: str, text: str) -> None:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(text)


def _sub(language: str, rel: str) -> dict:
    return {
        "id": "a",
        "status": "completed",
        "lane": "unit",
        "language": language,
        "target": "x",
        "rationale": "AC#1: a is one",
        "description": "AC#1: a is one",
        "files_to_create": [rel],
    }


def _session(monkeypatch, *writes: str | None | Exception) -> list[str]:
    """Stub the generation session: each call writes the next text, or fails."""
    prompts: list[str] = []
    todo = list(writes)

    async def _client(*_a):
        return object()

    async def _invoke(_client, prompt, spec_dir, _verbose):
        prompts.append(prompt)
        text = todo.pop(0)
        if isinstance(text, Exception):
            raise text
        if text is None:
            return "error", "timed out", {}
        rel = prompt.split("REPAIR ", 1)[1].split("\n", 1)[0]
        _write(spec_dir, rel, text)
        return "complete", "", {}

    monkeypatch.setattr(gen_functional, "_resolve_client", _client)
    monkeypatch.setattr(gen_functional, "_invoke_session", _invoke)
    return prompts


_LANGS = {
    "go": ("a_test.go", GO_BROKEN, GO_FIXED, GO_ERROR, "a_test.go"),
    "rust": ("tests/a.rs", RS_BROKEN, RS_FIXED, RS_ERROR, "tests/a.rs"),
}


def _compiled_lane(monkeypatch, proj: Path, language: str, app_broken=False):
    """A lane that compiles what is staged; broken means the BROKEN text is there."""
    rel, broken, _fixed, error, _ = _LANGS[language]

    def _run(_spec, _proj, **_k):
        staged = (proj / rel).read_text()
        junit = None
        extra = sorted(p.name for p in proj.rglob("*_tfgen*"))
        assert not extra, f"a second copy was staged: {extra}"
        if app_broken:
            out = error.replace(rel, "main_app_file")
        elif staged == broken:
            out = f"__TF_SET_ASIDE={rel}\n__TF_COMPILE_ERROR=" + json.dumps(
                [rel, error]
            )
        elif language == "go":
            out = "__GOTEST_EXIT=0\n"
            junit = proj.parent / "junit.xml"
            junit.write_text(
                '<t><testsuite><testcase classname="m" name="TestA"/></testsuite></t>'
            )
        else:
            out = (
                "     Running tests/a.rs (x)\ntest result: ok. 1 passed; 0 failed;"
                " 0 ignored;\n__CARGO_EXIT=0\n"
            )
        return DockerRunResult(
            returncode=1 if app_broken else 0, stdout=out, junit_xml_path=junit
        )

    lane = {
        "go": "agents.nix_env.run_gotest_lane_via_nix",
        "rust": "agents.nix_rust_lane.run_cargo_lane_via_nix",
    }[language]
    monkeypatch.setattr(lane, _run)


async def _graded(tmp_path, monkeypatch, language: str, app_broken=False):
    rel, broken, *_ = _LANGS[language]
    spec, proj = tmp_path / "spec", tmp_path / "proj"
    _write(proj, "go.mod", "module m\n")
    _write(proj, "Cargo.toml", "[package]\n")
    subprocess.run(["git", "init", "-q", str(proj)], check=True)
    _write(spec, rel, broken)
    _compiled_lane(monkeypatch, proj, language, app_broken)
    subs = [_sub(language, rel)]
    lanes = {"go": subs} if language == "go" else {"rust": subs}
    placed: dict[str, str] = {}
    bundles = evaluator._build_all_bundles(
        spec,
        proj,
        [],
        [],
        [],
        [],
        lanes.get("go", []),
        rust=lanes.get("rust", []),
        placed=placed,
    )
    (bundle,) = await evaluator._repair_uncompilable(
        spec, proj, bundles, lanes, placed, verbose=False
    )
    return spec, proj, bundle


@pytest.mark.parametrize("language", sorted(_LANGS))
async def test_it_is_repaired_and_run_again(tmp_path, monkeypatch, language):
    rel, _broken, fixed, error, _ = _LANGS[language]
    prompts = _session(monkeypatch, fixed)
    spec, proj, bundle = await _graded(tmp_path, monkeypatch, language)

    assert bundle.stability.verdict == StabilityVerdict.STABLE
    assert bundle.repairs == 1
    assert (spec / rel).read_text() == fixed == (proj / rel).read_text()
    (prompt,) = prompts
    assert error.splitlines()[1] in prompt and "a is one" in prompt
    doc = {"verdicts": [{"test_id": "a", "verdict": "accept"}]}
    evaluator._stamp_measured_signals(spec, doc, [bundle])
    (row,) = doc["verdicts"]
    assert row["verdict"] == "accept"
    assert any("repaired 1 time" in r for r in row["reasons"])
    # The run that did not compile is no outcome: it must not read as a flip.
    history = json.loads((spec.parent.parent / "test_history.json").read_text())
    assert "false" not in json.dumps(history).lower()


@pytest.mark.parametrize(
    "bad",
    [
        None,  # the session failed or timed out
        RuntimeError("no client"),
        GO_FIXED.replace('\t\tt.Errorf("no")\n', ""),  # assertion gone
        GO_FIXED.replace("if 1 != 1 {", "if false {"),  # loosened
        GO_FIXED.replace("func TestA", "func TestB"),  # test function gone
        GO_FIXED.replace("\tif", '\tt.Skip("x")\n\tif'),
        GO_FIXED.replace(
            "\tif", '\t// t.Errorf("no")\n\treturn\n}\nfunc x(t *testing.T) {\n\tif'
        ).replace('\t\tt.Errorf("no")\n', ""),
    ],
)
async def test_a_bad_repair_keeps_the_old_file_and_stays_not_run(
    tmp_path, monkeypatch, bad
):
    prompts = _session(monkeypatch, bad, bad, GO_FIXED)
    spec, _proj, bundle = await _graded(tmp_path, monkeypatch, "go")

    assert len(prompts) == 2, "two rounds, no more"
    assert (spec / "a_test.go").read_text() == GO_BROKEN
    assert bundle.stability.verdict == StabilityVerdict.ERROR
    assert bundle.repairs == 0
    doc = {"verdicts": [{"test_id": "a", "verdict": "accept"}]}
    evaluator._stamp_measured_signals(spec, doc, [bundle])
    assert doc["verdicts"][0]["verdict"] == "not_run"


async def test_the_second_round_repairs_what_the_first_did_not(tmp_path, monkeypatch):
    _session(monkeypatch, None, GO_FIXED)
    _spec, _proj, bundle = await _graded(tmp_path, monkeypatch, "go")
    assert bundle.stability.verdict == StabilityVerdict.STABLE and bundle.repairs == 1


@pytest.mark.parametrize("language", sorted(_LANGS))
async def test_a_broken_app_starts_no_session(tmp_path, monkeypatch, language):
    prompts = _session(monkeypatch)
    await _graded(tmp_path, monkeypatch, language, app_broken=True)
    assert prompts == []


def test_compiler_text_is_given_only_when_the_rest_then_builds(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    _write(tmp_path, "a_test.go", "x")
    first = './a_test.go:4:2: "os" imported and not used\n./main.go:1:1: bad\nFAIL m [build failed]\n'
    for last, given in (("ok", True), ("FAIL m [build failed]\n", False)):
        outputs = iter([first, last])
        _res, marks = nix_env.run_setting_aside(
            lambda o=outputs: SimpleNamespace(stdout=next(o)),
            tmp_path,
            [tmp_path / "a_test.go"],
            lambda out: {(tmp_path / "a_test.go").resolve()} if out == first else set(),
        )
        assert "__TF_SET_ASIDE=a_test.go" in marks
        errors = nix_env.compile_errors(marks)
        assert bool(errors) is given
        if given:
            assert '"os" imported' in errors["a_test.go"]
            assert "main.go" not in errors["a_test.go"]


@pytest.mark.parametrize(
    ("output", "at_fault"),
    [
        (VITEST_BROKEN_TEST, True),
        (VITEST_SYNTAX.format("tests/unit/a.test.ts"), True),
        (VITEST_SYNTAX.format("src/server.ts"), False),
        (VITEST_APP, False),
        (JEST_BROKEN_TEST, True),
        (JEST_SYNTAX.format("tests/unit/a.test.ts"), True),
        (JEST_SYNTAX.format("src/server.ts"), False),
        (" Tests  1 failed (1)\n/work/tests/unit/a.test.ts:2:2: ERROR: x\n", False),
    ],
)
def test_only_a_load_failure_of_the_test_file_itself_counts(output, at_fault):
    assert bool(nix_env.js_load_error(output, "tests/unit/a.test.ts")) is at_fault


TS_BROKEN = 'import { it, expect } from "vitest";\nimport x from "../../src/nope";\nit("a", () => { expect(1).toBe(1); });\n'
TS_FIXED = TS_BROKEN.replace('import x from "../../src/nope";\n', "")


@pytest.mark.parametrize("framework", ["vitest", "jest"])
async def test_a_typescript_test_that_does_not_load_is_repaired(
    tmp_path, monkeypatch, framework
):
    rel = "tests/unit/a.test.ts"
    spec, proj = tmp_path / "spec", tmp_path / "proj"
    _write(proj, "package.json", "{}")
    _write(spec, rel, TS_BROKEN)
    broken = VITEST_BROKEN_TEST if framework == "vitest" else JEST_BROKEN_TEST

    class _Sandbox:
        def run(self, _cmds, **kw):
            bad = "nope" in (proj / rel).read_text()
            one = broken if bad else "      Tests  1 passed (1)\n"
            return SimpleNamespace(
                stdout="".join(
                    f"__PYTEST_RUN={i}\n{one}__PYTEST_EXIT={int(bad)}\n"
                    for i in (1, 2, 3)
                ),
                returncode=0,
            )

    monkeypatch.setattr(
        nix_env, "materialize_flake", lambda *a, **k: SimpleNamespace(generated=False)
    )
    monkeypatch.setattr(nix_env, "nix_runner_from_env", _Sandbox)
    _session(monkeypatch, TS_FIXED)
    sub = _sub("typescript", rel) | {"framework": framework}
    bundles = evaluator._build_all_bundles(spec, proj, [], [], [], [sub], [])
    assert bundles[0].stability.verdict == StabilityVerdict.ERROR
    (bundle,) = await evaluator._repair_uncompilable(
        spec, proj, bundles, {"jest": [sub]}, {}, verbose=False
    )
    assert bundle.stability.verdict == StabilityVerdict.STABLE and bundle.repairs == 1


@pytest.mark.parametrize(
    ("suffix", "before", "after"),
    [
        (".rs", RS_FIXED, RS_FIXED.replace("        1\n    );", "        2\n    );")),
        (".rs", RS_FIXED, RS_FIXED.replace("fn a", "fn b")),
        (".rs", RS_FIXED, RS_FIXED.replace("#[test]\n", "#[test]\n#[ignore]\n")),
        (".rs", RS_FIXED, "// " + RS_FIXED.replace("\n", "\n// ")),
        (".ts", TS_FIXED, TS_FIXED.replace("toBe(1)", "toBeDefined()")),
        (".ts", TS_FIXED, TS_FIXED.replace('it("a"', 'it.skip("a"')),
        (".go", GO_FIXED, GO_FIXED + "func TestMain(m *testing.M) {}\n"),
    ],
)
def test_what_a_repair_may_not_lose(suffix, before, after):
    assert lost_in_repair(suffix, before, before) is None
    assert lost_in_repair(suffix, before, after)


@pytest.mark.parametrize(
    ("suffix", "before", "after"),
    [
        (".go", GO_BROKEN, GO_FIXED),
        (
            ".rs",
            RS_BROKEN,
            "use std::io;\n#[test]\nfn a() {\n    assert_eq!(1, 1);\n}\n",
        ),
        (".ts", TS_BROKEN, TS_FIXED),
    ],
)
def test_an_import_or_a_reformat_loses_nothing(suffix, before, after):
    assert lost_in_repair(suffix, before, after) is None


async def test_the_evaluator_repairs_before_any_judge(tmp_path, monkeypatch):
    """Through run_evaluator itself: the judge sees only the repaired run."""
    spec, proj = tmp_path / "spec", tmp_path / "proj"
    _write(proj, "go.mod", "module m\n")
    subprocess.run(["git", "init", "-q", str(proj)], check=True)
    _write(spec, "a_test.go", GO_BROKEN)
    _write(
        spec,
        "test_plan.json",
        json.dumps({"phases": [{"phase": 1, "subtasks": [_sub("go", "a_test.go")]}]}),
    )
    _compiled_lane(monkeypatch, proj, "go")
    _session(monkeypatch, GO_FIXED)
    seen = []

    async def _judge(_spec, _proj, bundles, _verbose):
        seen.extend(b.stability.verdict for b in bundles)
        return True

    monkeypatch.setattr(evaluator, "_run_evaluator_session", _judge)
    monkeypatch.setattr(evaluator, "_maybe_run_equivalence_lane", lambda *a: None)
    monkeypatch.setattr(evaluator.source_identity, "halt", lambda *a: False)

    assert await evaluator.run_evaluator(spec, proj)
    assert seen == [StabilityVerdict.STABLE]
