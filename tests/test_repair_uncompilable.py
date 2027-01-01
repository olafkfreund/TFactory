"""A generated test that does not compile goes back to its author (#2052).

The compiler, vitest and Jest outputs are trimmed real ones.
"""

from __future__ import annotations

import contextvars
import json
import os
import shutil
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

    dirs: list[Path] = []

    async def _client(spec_dir, _project_dir):
        dirs.append(spec_dir)
        return object()

    async def _invoke(_client, prompt, _record_dir, _verbose):
        prompts.append(prompt)
        text = todo.pop(0)
        if isinstance(text, Exception):
            raise text
        if text is None:
            return "error", "timed out", {}
        rel = prompt.split("REPAIR ", 1)[1].split("\n", 1)[0]
        _write(dirs[-1], rel, text)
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
    spec, proj = tmp_path / "specs" / "spec", tmp_path / "proj"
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
        outputs = iter([first, "__GOTEST_EXIT=0\n" if last == "ok" else last])
        _res, marks = nix_env.run_setting_aside(
            lambda o=outputs: SimpleNamespace(stdout=next(o)),
            tmp_path,
            [tmp_path / "a_test.go"],
            lambda out: {(tmp_path / "a_test.go").resolve()} if out == first else set(),
            "__GOTEST_EXIT=",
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
    spec, proj = tmp_path / "specs" / "spec", tmp_path / "proj"
    subprocess.run(["git", "init", "-q", str(proj)], check=True)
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
    spec, proj = tmp_path / "specs" / "spec", tmp_path / "proj"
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


@pytest.mark.parametrize("raises", [False, True])
async def test_the_evaluator_removes_only_what_it_staged(tmp_path, monkeypatch, raises):
    """#2076: a file that was there stays, also beside or under a staged name."""
    spec, proj = tmp_path / "specs" / "spec", tmp_path / "proj"
    _write(proj, "go.mod", "module m\n")
    _write(proj, "a_test.go", "package main\n// the project's own\n")
    _write(proj, "b_test.go", GO_FIXED.replace("TestA", "TestB"))
    subprocess.run(["git", "init", "-q", str(proj)], check=True)
    subprocess.run(["git", "-C", str(proj), "add", "a_test.go"], check=True)
    subs = []
    for n, name in enumerate(("a", "b", "c", "d", "e"), start=1):
        _write(
            spec, f"{name}_test.go", GO_FIXED.replace("TestA", f"Test{name.upper()}")
        )
        subs.append(_sub("go", f"{name}_test.go") | {"id": str(n)})
    _write(
        spec,
        "test_plan.json",
        json.dumps({"phases": [{"phase": 1, "subtasks": subs}]}),
    )
    _compiled_lane(monkeypatch, proj, "go")
    _session(monkeypatch)
    kept = {p: p.read_bytes() for p in proj.glob("*_test.go")}
    staged = []

    def _format(spec_dir, project_dir, language, subtasks, placed, created):
        for source, copy in placed.items():
            if (proj.resolve() / copy) in created:  # as format_staged does
                for path in (spec_dir / source, project_dir / copy):
                    path.write_text(path.read_text() + "// formatted\n")

    monkeypatch.setattr(evaluator, "format_staged", _format)

    async def _judge(*_a):
        staged.extend(sorted(p.name for p in proj.glob("*_test.go")))
        # a staged path that is a link by now is not ours to remove
        (proj / "d_test.go").unlink()
        (proj / "d_test.go").symlink_to("go.mod")
        # and one that was edited meanwhile is the editor's now
        (proj / "e_test.go").write_text("package main\n// edited\n")
        if raises:
            raise RuntimeError("judge")
        return True

    monkeypatch.setattr(evaluator, "_run_evaluator_session", _judge)
    monkeypatch.setattr(evaluator, "_maybe_run_equivalence_lane", lambda *a: None)
    monkeypatch.setattr(evaluator.source_identity, "halt", lambda *a: False)

    assert await evaluator.run_evaluator(spec, proj) is not raises

    assert {"a_tfgen1_test.go", "c_test.go", "d_test.go", "e_test.go"} <= set(staged)
    assert {p.name for p in proj.glob("*_test.go")} == {
        "a_test.go",
        "b_test.go",
        "d_test.go",
        "e_test.go",
    }
    assert (proj / "d_test.go").is_symlink()
    assert (proj / "e_test.go").read_text() == "package main\n// edited\n"
    assert {p: p.read_bytes() for p in kept} == kept


# ── a compile error inside an assertion (#2052 review) ──────────────────

RS_TYPED = "#[test]\nfn t() {\n    assert_eq!(\n        total(),\n        5u8\n    );\n    assert_eq!(left(), right());\n}\n"
GO_FIELD = 'func TestA(t *testing.T) {\n\tif got.X != 5 {\n\t\tt.Errorf("x")\n\t}\n\tif got.Y != 6 {\n\t\tt.Errorf("y")\n\t}\n}\n'


@pytest.mark.parametrize(
    "suffix,before,after,said,name",
    [
        # rustc points inside a statement that rustfmt spread over lines
        (
            ".rs",
            RS_TYPED,
            RS_TYPED.replace("total(),", "total() as u8,"),
            "error[E0308]\n --> tests/a.rs:4:9\n",
            "a.rs",
        ),
        (
            ".go",
            GO_FIELD,
            GO_FIELD.replace("got.X", "got.Count"),
            "./a_test.go:2:9: got.X undefined\n",
            "a_test.go",
        ),
        # staged beside a file of the same name
        (
            ".go",
            GO_FIELD,
            GO_FIELD.replace("got.X", "got.Count"),
            "pkg/a_tfgen2_test.go:2:9: got.X undefined\n",
            "a_test.go",
        ),
    ],
)
def test_an_assertion_the_compiler_names_may_be_repaired(
    suffix, before, after, said, name
):
    assert lost_in_repair(suffix, before, after, said, name) is None


@pytest.mark.parametrize(
    "suffix,before,after,said,name",
    [
        # changed on a line the compiler did not name
        (
            ".go",
            GO_FIELD,
            GO_FIELD.replace("got.Y", "got.Z"),
            "./a_test.go:2:9: undefined\n",
            "a_test.go",
        ),
        # the named line is another file's
        (
            ".go",
            GO_FIELD,
            GO_FIELD.replace("got.X", "got.Z"),
            "./main_test.go:2:9: undefined\n",
            "a_test.go",
        ),
        # assert_eq! turned into assert!(true)
        (
            ".rs",
            RS_TYPED,
            RS_TYPED.replace("assert_eq!(left(), right());", "assert!(true);"),
            " --> tests/a.rs:7:5\n",
            "a.rs",
        ),
        # the named assertion is gone
        (
            ".rs",
            RS_TYPED,
            RS_TYPED.replace("    assert_eq!(left(), right());\n", ""),
            " --> tests/a.rs:7:5\n",
            "a.rs",
        ),
    ],
)
def test_a_repair_may_not_touch_other_assertions(suffix, before, after, said, name):
    assert lost_in_repair(suffix, before, after, said, name)


@pytest.mark.parametrize(
    "helper",
    ["func h(x int) int {\n\treturn x\n}\n", "func h() error {\n\treturn nil\n}\n"],
)
def test_a_missing_helper_that_returns_a_value_may_be_added(helper):
    assert lost_in_repair(".go", GO_FIELD, GO_FIELD + helper) is None


@pytest.mark.parametrize(
    "suffix,leave", [(".go", "return"), (".rs", "return;"), (".rs", "return Ok(());")]
)
def test_leaving_a_test_early_is_still_refused(suffix, leave):
    before = GO_FIELD if suffix == ".go" else RS_TYPED
    assert lost_in_repair(
        suffix, before, before.replace("{\n", "{\n    " + leave + "\n", 1)
    )


@pytest.mark.parametrize("value,kept", [("5", True), ("7", False)])
async def test_a_repair_inside_an_assertion_keeps_the_expected_value(
    tmp_path, monkeypatch, value, kept
):
    bad = 'package main\n\nimport "testing"\n\nfunc TestA(t *testing.T) {\n\tif got.X != 5 {\n\t\tt.Errorf("x")\n\t}\n}\n'
    spec, proj = tmp_path / "specs" / "spec", tmp_path / "proj"
    subprocess.run(["git", "init", "-q", str(proj)], check=True)
    _write(spec, "a_test.go", bad)
    _session(monkeypatch, bad.replace("got.X != 5", f"got.Count != {value}"))
    sub = _sub("go", "a_test.go")
    said = "./a_test.go:6:9: got.X undefined\n"
    assert await gen_functional.repair_test(spec, proj, sub, said) is kept
    assert ("got.Count" in (spec / "a_test.go").read_text()) is kept


# ── second review of the repair (#2052) ─────────────────────────────────


def _files(proj: Path) -> dict[str, bytes]:
    return {
        p.relative_to(proj).as_posix(): p.read_bytes()
        for p in proj.rglob("*")
        if p.is_file() and ".git" not in p.relative_to(proj).parts
    }


def _isolated_session(monkeypatch, act):
    """``act(project_copy, spec_copy)`` as the session; what it was given."""
    seen: dict = {}

    async def _client(spec_dir, project_dir):
        seen.update(spec=spec_dir, project=project_dir)
        return object()

    async def _invoke(_c, prompt, record_dir, _v):
        seen.update(prompt=prompt, record=record_dir)
        act(seen["project"], seen["spec"])
        return "complete", "", {}

    monkeypatch.setattr(gen_functional, "_resolve_client", _client)
    monkeypatch.setattr(gen_functional, "_invoke_session", _invoke)
    return seen


def _app(tmp_path: Path) -> tuple[Path, Path]:
    spec, proj = tmp_path / "specs" / "spec", tmp_path / "proj"
    subprocess.run(["git", "init", "-q", str(proj)], check=True)
    _write(proj, "main.go", "app\n")
    _write(proj, "target/debug/big", "build output\n")
    _write(spec, "a_test.go", GO_BROKEN)
    _write(spec, "b_test.go", "sibling\n")
    return spec, proj


async def test_a_session_works_on_copies_only(tmp_path, monkeypatch):
    spec, proj = _app(tmp_path)
    (tmp_path / "outside.txt").write_text("secret")
    (proj / "out").symlink_to(tmp_path / "outside.txt")
    (proj / "self").symlink_to(proj / "main.go")
    (proj / "near").symlink_to("main.go")
    os.mkfifo(proj / "pipe")
    before = _files(proj)

    def act(project_copy, spec_copy):
        assert not (project_copy / "out").is_symlink()
        assert not (project_copy / "self").is_symlink()
        assert (project_copy / "near").is_symlink()
        assert not (project_copy / "pipe").exists()
        assert not (project_copy / "target").exists()
        _write(spec_copy, "a_test.go", GO_FIXED)
        _write(spec_copy, "b_test.go", "edited\n")
        _write(project_copy, "main.go", "changed\n")
        _write(project_copy, "extra/x.go", "new\n")

    seen = _isolated_session(monkeypatch, act)
    sub = _sub("go", "a_test.go")
    assert await gen_functional.repair_test(spec, proj, sub, GO_ERROR)
    assert (spec / "a_test.go").read_text() == GO_FIXED
    assert (spec / "b_test.go").read_text() == "sibling\n"
    assert _files(proj) == before
    assert str(proj) not in seen["prompt"] and str(spec) not in seen["prompt"]
    # Tokens, the ceiling and the task log stay with the real run.
    assert seen["record"] == spec
    assert not seen["spec"].exists() and not seen["project"].exists()


@pytest.mark.parametrize("odd", ["symlink", "folder", "gone", "linked_parent"])
async def test_only_a_plain_file_is_taken_from_the_copy(tmp_path, monkeypatch, odd):
    spec, proj = _app(tmp_path)
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "a_test.go").write_text(GO_FIXED)

    def act(_project_copy, spec_copy):
        target = spec_copy / "a_test.go"
        target.unlink()
        if odd == "symlink":
            target.symlink_to(tmp_path / "elsewhere" / "a_test.go")
        elif odd == "folder":
            target.mkdir()
        elif odd == "linked_parent":
            shutil.rmtree(spec_copy)
            spec_copy.symlink_to(tmp_path / "elsewhere")

    _isolated_session(monkeypatch, act)
    sub = _sub("go", "a_test.go")
    assert not await gen_functional.repair_test(spec, proj, sub, GO_ERROR)
    assert (spec / "a_test.go").read_text() == GO_BROKEN


async def test_a_copy_that_fails_means_no_session(tmp_path, monkeypatch):
    spec, proj = _app(tmp_path)

    def _boom(*_a, **_k):
        raise shutil.Error("a file went away")

    monkeypatch.setattr(gen_functional.shutil, "copytree", _boom)
    prompts = _session(monkeypatch, GO_FIXED)
    sub = _sub("go", "a_test.go")
    assert not await gen_functional.repair_test(spec, proj, sub, GO_ERROR)
    assert prompts == [] and (spec / "a_test.go").read_text() == GO_BROKEN


@pytest.mark.parametrize(("extra", "kept"), [(10, True), (13000, False)])
async def test_a_repair_too_long_to_show_whole_is_thrown_away(
    tmp_path, monkeypatch, extra, kept
):
    spec, proj = _app(tmp_path)
    _session(monkeypatch, GO_FIXED + "// " + "x" * extra + "\n")
    sub = _sub("go", "a_test.go")
    assert await gen_functional.repair_test(spec, proj, sub, GO_ERROR) is kept


def test_the_judge_is_shown_the_whole_diff(tmp_path):
    from prompts_pkg.prompts import MAX_REPAIR_DIFF, get_tfactory_evaluator_prompt

    end = "\n+the end"  # the longest diff a kept repair can have
    diff = "+" + "x" * (MAX_REPAIR_DIFF - 1 - len(end)) + end
    bundle = {"test_id": "a", "repair_diff": diff}
    prompt = get_tfactory_evaluator_prompt(tmp_path, tmp_path, [bundle])
    assert diff in prompt and "(cut:" not in prompt


async def test_a_history_that_cannot_be_written_does_not_end_the_run(
    tmp_path, monkeypatch
):
    def _boom(*_a, **_k):
        raise OSError("read-only store")

    monkeypatch.setattr("agents.flaky_history.drop_last", _boom)
    _session(monkeypatch, GO_FIXED)
    _spec, _proj, bundle = await _graded(tmp_path, monkeypatch, "go")
    assert bundle.stability.verdict == StabilityVerdict.STABLE


@pytest.mark.parametrize(
    ("at", "package", "ours"),
    [
        ("/work/web/tests/a.test.ts", "web", True),
        ("tests/a.test.ts", "web", True),
        ("/work/tests/a.test.ts", "web", False),  # another file
        ("web/tests/a.test.ts", "web", False),  # relative to the package
        ("/work/web/tests/a.test.ts", ".", True),
    ],
)
def test_a_load_error_is_matched_by_its_exact_path(at, package, ours):
    out = f" Tests  no tests\nError: Cannot find module './x' from '{at}'\n"
    rel = "web/tests/a.test.ts"
    assert bool(nix_env.js_load_error(out, rel, package)) is ours


@pytest.mark.parametrize(
    ("rest", "proven"),
    [
        ("__CARGO_EXIT=0\nboom\n__CARGO_EXIT=101\n", False),  # the app's own line
        ("__GOTEST_EXIT=0\n__CARGO_EXIT=101\n", False),  # the other lane's marker
        ("__CARGO_EXIT=101\n__CARGO_EXIT=0\n", True),
    ],
)
def test_the_last_marker_of_the_lane_is_the_exit_code(tmp_path, rest, proven):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    _write(tmp_path, "a.rs", "x")
    outputs = iter(["first\n", rest])
    _res, marks = nix_env.run_setting_aside(
        lambda: SimpleNamespace(stdout=next(outputs)),
        tmp_path,
        [tmp_path / "a.rs"],
        lambda out: {(tmp_path / "a.rs").resolve()} if out == "first\n" else set(),
        "__CARGO_EXIT=",
    )
    assert bool(nix_env.compile_errors(marks)) is proven


async def test_one_session_for_each_round(tmp_path, monkeypatch):
    async def _no_retry(*_a, **_k):
        raise AssertionError("a repair has no inner retries")

    monkeypatch.setattr(gen_functional, "_repair_imports", _no_retry)
    prompts = _session(monkeypatch, GO_FIXED)
    _spec, _proj, bundle = await _graded(tmp_path, monkeypatch, "go")
    assert bundle.repairs == 1 and len(prompts) == 1


async def test_the_judges_are_shown_the_diff_of_the_repair(tmp_path, monkeypatch):
    from prompts_pkg.prompts import get_tfactory_evaluator_prompt

    _session(monkeypatch, GO_FIXED)
    spec, proj, bundle = await _graded(tmp_path, monkeypatch, "go")
    prompt = get_tfactory_evaluator_prompt(spec, proj, [bundle])
    assert '-import "os"' in prompt or '-\t"os"' in prompt
    assert "untrusted" in prompt
    assert "no longer executes a check" in prompt and "reject" in prompt


@pytest.mark.parametrize(
    ("suffix", "before", "after"),
    [
        (".go", 'if s != "a b" {\n}\n', 'if s != "ab" {\n}\n'),
        (".rs", 'assert_eq!(s, "a\n b");\n', 'assert_eq!(s, "a\nb");\n'),
        (
            ".go",
            'func TestA(tt *testing.T) {\n\ttt.Errorf("x")\n}\n',
            "func TestA(tt *testing.T) {\n}\n",
        ),
        (
            ".go",
            "func check(tb testing.TB) {\n\ttb.Fatal(1)\n}\n",
            "func check(tb testing.TB) {\n}\n",
        ),
    ],
)
def test_text_inside_strings_and_any_testing_name_count(suffix, before, after):
    assert lost_in_repair(suffix, before, after)


def test_a_load_error_in_an_app_file_of_the_same_name_is_not_ours():
    out = " Tests  no tests\nError: Cannot find module './x' from 'src/a.test.ts'\n"
    assert not nix_env.js_load_error(out, "tests/a.test.ts")
    ours = " Tests  no tests\nError: Cannot find module './x' from 'tests/a.test.ts'\n"
    assert nix_env.js_load_error(ours, "web/tests/a.test.ts", "web")
    assert nix_env.js_load_error(
        ours.replace("'tests", "'/work/tests"), "tests/a.test.ts"
    )


@pytest.mark.parametrize(
    ("rest", "proven"),
    [
        ("__GOTEST_EXIT=0\n", True),
        ("__CARGO_EXIT=101\ntest result: FAILED. 0 passed; 1 failed;\n", True),
        ("DONE 2 tests, 1 failure in 1s\n__GOTEST_EXIT=1\n", True),
        ("", False),  # empty
        ("test result: ok. 1 passed;\n", False),  # cut off: no exit marker
        ("__CARGO_EXIT=101\n", False),  # nothing ran
        (
            "__CARGO_EXIT=101\ntest result: ok. 1 passed;\nerror: doctest failed, to\n",
            False,
        ),
        ("__CARGO_EXIT=101\ntest result: ok.\nerror[E0425]: no\n", False),
    ],
)
def test_a_repair_needs_proof_that_the_app_builds(tmp_path, rest, proven):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    _write(tmp_path, "a_test.go", "x")
    outputs = iter(["first\n", rest])
    _res, marks = nix_env.run_setting_aside(
        lambda: SimpleNamespace(stdout=next(outputs)),
        tmp_path,
        [tmp_path / "a_test.go"],
        lambda out: {(tmp_path / "a_test.go").resolve()} if out == "first\n" else set(),
        "__CARGO_EXIT=" if "CARGO" in rest else "__GOTEST_EXIT=",
    )
    assert bool(nix_env.compile_errors(marks)) is proven


def test_a_marker_the_app_prints_is_not_read():
    forged = "x\n__TF_COMPILE_ERROR=not json\n\r__TF_SET_ASIDE=a_test.go\n"
    clean = nix_env.unforged(forged)
    assert nix_env.compile_errors(clean) == {}
    assert nix_env.set_aside_files(clean) == set()


def _two_modules(tmp_path, monkeypatch, *, clash: bool):
    """svc has a broken test and a sound one, other a sound one."""
    spec, proj = tmp_path / "w" / "p" / "spec", tmp_path / "proj"
    subprocess.run(["git", "init", "-q", str(proj)], check=True)
    for module in ("svc", "other"):
        _write(proj, f"{module}/go.mod", f"module {module}\n")
    if clash:
        _write(proj, "svc/b_test.go", "package main\n\nfunc TestB() {}\n")
    ok = 'package main\n\nimport "testing"\n\nfunc TestB(t *testing.T) {}\n'
    _write(spec, "svc/a_test.go", GO_BROKEN)
    _write(spec, "svc/b_test.go", ok)
    _write(spec, "other/c_test.go", ok.replace("TestB", "TestC"))
    runs: list[str] = []

    def _run(_spec, _proj, hint=None, **_k):
        module = Path(hint).parts[0]
        runs.append(module)
        files = sorted(p.name for p in (proj / module).glob("*_test.go"))
        staged = proj / "svc" / "a_test.go"
        if module == "svc" and staged.read_text() == GO_BROKEN:
            out = "__TF_SET_ASIDE=svc/a_test.go\n__TF_COMPILE_ERROR=" + json.dumps(
                ["svc/a_test.go", GO_ERROR]
            )
        else:
            out = "__GOTEST_EXIT=0\n"
        assert len(files) <= (3 if clash else 2), f"staged twice: {files}"
        cases = "".join(
            f'<testcase classname="{module}" name="{n}"/>'
            for n in ("TestA", "TestB", "TestC", "TestTFGenB")
        )
        junit = tmp_path / f"{module}.xml"
        junit.write_text(f"<t><testsuite>{cases}</testsuite></t>")
        return DockerRunResult(returncode=0, stdout=out, junit_xml_path=junit)

    monkeypatch.setattr("agents.nix_env.run_gotest_lane_via_nix", _run)
    subs = [
        {**_sub("go", rel), "id": rel}
        for rel in ("svc/a_test.go", "svc/b_test.go", "other/c_test.go")
    ]
    return spec, proj, subs, runs


@pytest.mark.parametrize("clash", [False, True])
async def test_only_the_repaired_module_runs_again_and_history_is_the_last_run(
    tmp_path, monkeypatch, clash
):
    spec, proj, subs, runs = _two_modules(tmp_path, monkeypatch, clash=clash)
    _session(monkeypatch, GO_FIXED)
    placed: dict[str, str] = {}
    bundles = evaluator._build_all_bundles(
        spec, proj, [], [], [], [], subs, placed=placed
    )
    first = len(runs)
    out = await evaluator._repair_uncompilable(
        spec, proj, bundles, {"go": subs}, placed, verbose=False
    )
    assert set(runs[first:]) == {"svc"}
    assert [b.stability.verdict for b in out] == [StabilityVerdict.STABLE] * 3
    history = json.loads((spec.parent.parent / "test_history.json").read_text())
    assert {k: v["outcomes"] for k, v in history.items()} == {
        s["id"]: [True] for s in subs
    }


@pytest.mark.parametrize("already_there", [False, True])
@pytest.mark.parametrize("language,rel", [("go", "a_test.go"), ("rust", "tests/a.rs")])
def test_the_record_names_only_files_this_run_created(
    tmp_path, language, rel, already_there
):
    """#2059/#2072: also after the repair pass removed a file and staged it again."""
    proj, spec = tmp_path / "proj", tmp_path / "spec"
    proj.mkdir()
    _write(spec, rel, GO_FIXED)
    if already_there:
        _write(proj, rel, GO_FIXED)
    st = _sub(language, rel)

    def _run() -> set:
        evaluator._track_created()
        evaluator._stage_go_test(spec, proj, st)
        evaluator._unstage(proj, rel, GO_FIXED)
        _write(spec, rel, GO_FIXED + "// repaired\n")
        evaluator._stage_go_test(spec, proj, st)
        return evaluator._RUN_CREATED.get()

    created = contextvars.copy_context().run(_run)

    assert (proj.resolve() / rel in created) is not already_there
