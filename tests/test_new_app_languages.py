"""New Go, Rust and TypeScript apps can be verified (#2050).

The Go and Rust outputs are real ones, captured from sample apps in the generated
Nix environment (gotestsum 1.13 with go 1.26, cargo 1.95), trimmed of noise.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from agents import nix_env, nix_rust_lane, val_block
from agents.evaluator import _build_all_bundles
from agents.handback.loop import NOT_RUN
from agents.stability_runner import StabilityVerdict
from agents.triage_dedup import TriageCandidate
from agents.triager import _run_git_side_effect
from framework_registry import load_registry
from tools.runners.docker_runner import DockerRunResult

GO_PASSFAIL_XML = """<?xml version="1.0" encoding="UTF-8"?>
<testsuites tests="5" failures="1" errors="0" time="0.003963">
\t<testsuite tests="5" failures="1" skipped="1" time="0.004000" name="example.com/tally">
\t\t<testcase classname="example.com/tally" name="TestFail" time="0.000000">
\t\t\t<failure message="Failed" type="">fail_test.go:6: got 1 want 2</failure>
\t\t</testcase>
\t\t<testcase classname="example.com/tally" name="TestSkipped" time="0.000000">
\t\t\t<skipped message="pass_test.go:9: no"></skipped>
\t\t</testcase>
\t\t<testcase classname="example.com/tally" name="TestCountWords" time="0.000000"></testcase>
\t\t<testcase classname="example.com/tally" name="TestPass/sub" time="0.000000"></testcase>
\t\t<testcase classname="example.com/tally" name="TestPass" time="0.000000"></testcase>
\t</testsuite>
</testsuites>"""
GO_PASSFAIL_OUT = """--- FAIL: TestFail (0.00s)
PASS TestPass (0.00s)
FAIL .
DONE 5 tests, 1 skipped, 1 failure in 0.004s
__GOTEST_EXIT=1
"""
GO_BUILD_FAILED_XML = """<?xml version="1.0" encoding="UTF-8"?>
<testsuites tests="0" failures="1" errors="1" time="0.000053">
\t<testsuite tests="0" failures="0" time="0.000000" name="example.com/tally">
\t\t<testcase classname="" name="TestMain" time="0.000000">
\t\t\t<failure message="Failed" type="">FAIL&#x9;example.com/tally [build failed]&#xA;</failure>
\t\t</testcase>
\t</testsuite>
</testsuites>"""
GO_NOCOMPILE_OUT = """FAIL .

=== Failed
=== FAIL: .  (0.00s)
FAIL\texample.com/tally [build failed]

=== Errors
./nocompile_test.go:6:2: undefined: missing


DONE 0 tests, 1 failure, 1 error in 0.000s
__GOTEST_EXIT=1
"""
GO_APP_BROKEN_OUT = GO_NOCOMPILE_OUT.replace(
    "./nocompile_test.go:6:2: undefined: missing", "./main.go:30:17: undefined: nope"
)

RS_PASSFAIL_OUT = """\
   Compiling tally v0.1.0 (/work)
    Finished `test` profile [unoptimized + debuginfo] target(s) in 9.55s
     Running unittests src/main.rs (/tmp/tf_cargo_target/debug/deps/tally-e2a)

running 1 test
test tests::counts ... ok

test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s

     Running tests/fail.rs (/tmp/tf_cargo_target/debug/deps/fail-af2)

running 1 test
test fails ... FAILED

test result: FAILED. 0 passed; 1 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s

error: test failed, to rerun pass `--test fail`
     Running tests/pass.rs (/tmp/tf_cargo_target/debug/deps/pass-856)

running 1 test
test passes ... ok

test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s

error: 1 target failed:
    `--test fail`
__CARGO_EXIT=101
"""
RS_NOCOMPILE_OUT = """\
   Compiling tally v0.1.0 (/work)
warning: unused variable: `n`
 --> tests/pass.rs:1:1

error[E0432]: unresolved import `tally`
 --> tests/nocompile.rs:1:5
  |
1 | use tally::count;
  |     ^^^^^ use of unresolved module or unlinked crate `tally`

error: could not compile `tally` (test "nocompile") due to 1 previous error
__CARGO_EXIT=101
"""
RS_APP_BROKEN_OUT = """\
   Compiling tally v0.1.0 (/work)
error[E0425]: cannot find function `nope` in this scope
  --> src/main.rs:30:15

error: could not compile `tally` (bin "tally") due to 1 previous error
__CARGO_EXIT=101
"""


# ── step 1: what the test writer is told ────────────────────────────────


@pytest.mark.parametrize(
    ("framework", "needles"),
    [
        ("cargo-test", ["src/lib.rs", "CARGO_BIN_EXE_", "std::process::Command"]),
        ("go-test", ["In `package main`", "never `package main_test`"]),
        ("vitest", ["TFACTORY_TARGET_URL", "port 0"]),
    ],
)
def test_the_rules_work_for_a_program(framework, needles):
    block = load_registry()[framework].context_block
    for needle in needles:
        assert needle in block, needle


# ── step 2: graded one by one ───────────────────────────────────────────


def _sub(stid: str, language: str, rel: str) -> dict:
    return {
        "id": stid,
        "status": "completed",
        "lane": "unit",
        "language": language,
        "target": "x",
        "rationale": "AC#1",
        "files_to_create": [rel],
    }


def _write(root: Path, rel: str, text: str) -> None:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(text)


def _go_func(*names: str) -> str:
    funcs = "".join(f"func {n}(t *testing.T) {{}}\n" for n in names)
    return 'package main\n\nimport "testing"\n\n' + funcs


def _grade_go(tmp_path, monkeypatch, files: dict, xml: str | None, out: str, rc: int):
    spec, proj = tmp_path / "spec", tmp_path / "proj"
    _write(proj, "go.mod", "module example.com/tally\n\ngo 1.22\n")
    for rel, text in files.items():
        _write(spec, rel, text)

    def _fake(_spec, _proj, *, hint=None, **_k):
        junit = None
        if xml is not None:
            junit = tmp_path / "junit.xml"
            junit.write_text(xml)
        return DockerRunResult(returncode=rc, stdout=out, junit_xml_path=junit)

    monkeypatch.setattr("agents.nix_env.run_gotest_lane_via_nix", _fake)
    subs = [_sub(rel, "go", rel) for rel in files]
    bundles = _build_all_bundles(spec, proj, [], [], [], [], subs)
    return {b.test_id: b.stability for b in bundles}


def test_go_tests_are_graded_from_their_own_results(tmp_path, monkeypatch):
    got = _grade_go(
        tmp_path,
        monkeypatch,
        {
            "pass_test.go": _go_func("TestPass", "TestSkipped"),
            "fail_test.go": _go_func("TestFail"),
            "lost_test.go": _go_func("TestNeverRan"),
            "skip_test.go": _go_func("TestSkipped2"),
        },
        GO_PASSFAIL_XML,
        GO_PASSFAIL_OUT,
        1,
    )
    assert got["pass_test.go"].verdict == StabilityVerdict.STABLE
    assert got["fail_test.go"].verdict == StabilityVerdict.CONSISTENT_FAIL
    assert got["lost_test.go"].verdict == StabilityVerdict.ERROR
    assert got["skip_test.go"].verdict == StabilityVerdict.ERROR


def test_go_without_a_report_is_never_a_pass(tmp_path, monkeypatch):
    files = {"pass_test.go": _go_func("TestPass")}
    got = _grade_go(tmp_path, monkeypatch, files, None, "ok\n__GOTEST_EXIT=0\n", 0)
    assert got["pass_test.go"].verdict == StabilityVerdict.ERROR


def test_go_app_that_does_not_compile_fails_every_test(tmp_path, monkeypatch):
    files = {"pass_test.go": _go_func("TestPass")}
    got = _grade_go(
        tmp_path, monkeypatch, files, GO_BUILD_FAILED_XML, GO_APP_BROKEN_OUT, 1
    )
    assert got["pass_test.go"].verdict == StabilityVerdict.CONSISTENT_FAIL


def _grade_rust(tmp_path, monkeypatch, out: str, rc: int, *names: str):
    spec, proj = tmp_path / "spec", tmp_path / "proj"
    _write(proj, "Cargo.toml", "[package]\nname = 'tally'\n")
    rels = [f"tests/{n}.rs" for n in names]
    for rel in rels:
        _write(spec, rel, "#[test]\nfn t() {}\n")

    def _fake(_spec, _proj, *, hint=None, **_k):
        return DockerRunResult(returncode=rc, stdout=out)

    monkeypatch.setattr("agents.nix_rust_lane.run_cargo_lane_via_nix", _fake)
    subs = [_sub(Path(rel).stem, "rust", rel) for rel in rels]
    bundles = _build_all_bundles(spec, proj, [], [], [], [], [], rust=subs)
    return {b.test_id: b.stability for b in bundles}


def test_rust_targets_are_graded_from_their_own_results(tmp_path, monkeypatch):
    got = _grade_rust(
        tmp_path, monkeypatch, RS_PASSFAIL_OUT, 101, "pass", "fail", "lost"
    )
    assert got["pass"].verdict == StabilityVerdict.STABLE
    assert got["fail"].verdict == StabilityVerdict.CONSISTENT_FAIL
    assert got["lost"].verdict == StabilityVerdict.ERROR


def test_a_missing_first_file_does_not_cost_its_siblings_their_own_grade(
    tmp_path, monkeypatch
):
    spec, proj = tmp_path / "spec", tmp_path / "proj"
    _write(proj, "Cargo.toml", "[package]\nname = 'tally'\n")
    _write(spec, "tests/lost.rs", "#[test]\nfn t() {}\n")
    monkeypatch.setattr(
        "agents.nix_rust_lane.run_cargo_lane_via_nix",
        lambda *a, **k: DockerRunResult(returncode=0, stdout="__CARGO_EXIT=0\n"),
    )
    subs = [_sub(n, "rust", f"tests/{n}.rs") for n in ("gone", "lost")]
    bundles = _build_all_bundles(spec, proj, [], [], [], [], [], rust=subs)
    got = {b.test_id: b.stability for b in bundles}
    assert got["lost"].verdict == StabilityVerdict.ERROR


def test_rust_app_that_does_not_compile_fails_every_test(tmp_path, monkeypatch):
    got = _grade_rust(tmp_path, monkeypatch, RS_APP_BROKEN_OUT, 101, "pass")
    assert got["pass"].verdict == StabilityVerdict.CONSISTENT_FAIL


@pytest.mark.parametrize("language", ["go", "rust"])
def test_a_test_set_aside_did_not_run(tmp_path, monkeypatch, language):
    if language == "go":
        marker = "__TF_SET_ASIDE=nocompile_test.go\n"
        got = _grade_go(
            tmp_path,
            monkeypatch,
            {
                "pass_test.go": _go_func("TestPass"),
                "nocompile_test.go": _go_func("TestNoCompile"),
            },
            GO_PASSFAIL_XML,
            GO_PASSFAIL_OUT + marker,
            1,
        )
        bad, good = got["nocompile_test.go"], got["pass_test.go"]
    else:
        marker = "__TF_SET_ASIDE=tests/nocompile.rs\n"
        got = _grade_rust(
            tmp_path,
            monkeypatch,
            RS_PASSFAIL_OUT + marker,
            101,
            "pass",
            "nocompile",
        )
        bad, good = got["nocompile"], got["pass"]
    assert good.verdict == StabilityVerdict.STABLE
    assert bad.verdict == StabilityVerdict.ERROR
    assert bad.error_message.startswith(NOT_RUN)
    assert "did not run: does not compile" in bad.error_message


# ── step 3: what does not compile is set aside ──────────────────────────


class _Sandbox:
    """Gives one output per run and records which test files were there."""

    def __init__(self, *outputs: str):
        self.outputs, self.seen = list(outputs), []

    def run(self, _commands, *, workdir=None, timeout=300):
        root = Path(workdir)
        self.seen.append(
            sorted(
                p.relative_to(root).as_posix()
                for p in root.rglob("*")
                if p.suffix in (".go", ".rs") and ".tf_" not in p.as_posix()
            )
        )
        return SimpleNamespace(stdout=self.outputs.pop(0), returncode=0)


def _repo(root: Path, *tracked: str) -> None:
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    for rel in tracked:
        _write(root, rel, "x\n")
        subprocess.run(["git", "-C", str(root), "add", rel], check=True)


_LANES = {
    "go": (
        "go.mod",
        "main.go",
        ["pass_test.go", "nocompile_test.go"],
        GO_NOCOMPILE_OUT,
        GO_APP_BROKEN_OUT,
        GO_PASSFAIL_OUT,
    ),
    "rust": (
        "Cargo.toml",
        "src/main.rs",
        ["tests/pass.rs", "tests/nocompile.rs"],
        RS_NOCOMPILE_OUT,
        RS_APP_BROKEN_OUT,
        RS_PASSFAIL_OUT,
    ),
}


def _lane(language: str):
    if language == "go":
        return nix_env.run_gotest_lane_via_nix
    return nix_rust_lane.run_cargo_lane_via_nix


@pytest.mark.parametrize("language", sorted(_LANES))
def test_the_generated_file_that_does_not_compile_is_set_aside(
    tmp_path, monkeypatch, language
):
    manifest, app, tests, nocompile, _broken, passfail = _LANES[language]
    _repo(tmp_path, manifest, app)
    for rel in tests:
        _write(tmp_path, rel, "// generated\n")
    sandbox = _Sandbox(nocompile, passfail)
    monkeypatch.setattr(nix_env, "nix_runner_from_env", lambda: sandbox)

    res = _lane(language)(
        tmp_path, tmp_path, generated={tmp_path / rel for rel in tests}
    )

    assert set(tests) <= set(sandbox.seen[0])
    assert sandbox.seen[1] == sorted([app, tests[0]])
    assert f"__TF_SET_ASIDE={tests[1]}" in res.stdout.splitlines()
    assert all((tmp_path / rel).read_text() == "// generated\n" for rel in tests)


@pytest.mark.parametrize("language", sorted(_LANES))
def test_a_file_of_the_app_is_never_set_aside(tmp_path, monkeypatch, language):
    manifest, app, tests, _nocompile, broken, _passfail = _LANES[language]
    _repo(tmp_path, manifest, app)
    sandbox = _Sandbox(broken)
    monkeypatch.setattr(nix_env, "nix_runner_from_env", lambda: sandbox)

    # Even when the caller names it: git tracks it.
    res = _lane(language)(tmp_path, tmp_path, generated={tmp_path / app})

    assert len(sandbox.seen) == 1 and app in sandbox.seen[0]
    assert "__TF_SET_ASIDE" not in res.stdout and res.returncode != 0


# ── step 4: Go tools and imports ────────────────────────────────────────


@pytest.mark.parametrize("packages", [[], ["gotestsum"], ["jq"]])
def test_a_go_contract_still_gets_the_report_tools(monkeypatch, packages):
    contract = {
        "language": "go",
        "system_packages": list(packages),
        "provisioning": {"method": "nix"},
    }
    monkeypatch.setattr(nix_env, "environment_from_contract", lambda _d: contract)
    got = nix_env.go_environment(Path("."))["system_packages"]
    assert sorted(got) == sorted({*packages, "gotestsum", "gocover-cobertura"})
    assert contract["system_packages"] == packages


def test_go_imports_are_not_checked_as_javascript(tmp_path):
    from agents.gen_functional import _unresolvable_imports

    source = 'import (\n\t"net/http/httptest"\n)\n'
    assert _unresolvable_imports(source, tmp_path, tmp_path / "x_test.go") == []
    js = 'import a from "nope/thing";\n'
    assert _unresolvable_imports(js, tmp_path, tmp_path / "x.test.ts") == ["nope/thing"]


# ── step 5: vitest and Jest start ───────────────────────────────────────


def _run_ts(tmp_path, monkeypatch, framework: str, config: str | None) -> dict:
    spec, wt = tmp_path / "spec", tmp_path / "wt"
    test = spec / "tests" / "unit" / "x.test.ts"
    imports = "import { it } from 'vitest';\n" if framework == "vitest" else ""
    _write(spec, "tests/unit/x.test.ts", imports + "it('x', () => {});\n")
    _write(wt, "package.json", '{"type":"module","devDependencies":{}}')
    if config is not None:
        _write(wt, "vitest.config.ts", config)
    cap: dict = {}

    class _Run:
        def run(self, _cmds, **kw):
            wd = Path(kw["workdir"])
            cap["script"] = (wd / nix_env._JOB_SCRIPT).read_text()
            cap["ours"] = {p.name: p.read_text() for p in wd.glob("_tf_*config*")}
            return SimpleNamespace(
                returncode=0, stdout=" Tests  1 passed (1)\n__PYTEST_EXIT=0\n"
            )

    monkeypatch.setattr(
        nix_env, "materialize_flake", lambda *a, **k: SimpleNamespace(generated=False)
    )
    monkeypatch.setattr(nix_env, "nix_runner_from_env", _Run)
    nix_env.run_jest_lane_via_nix(test, wt, spec, framework=framework)
    cap["left"] = sorted(p.name for p in wt.glob("_tf_*"))
    return cap


def test_vitest_runs_a_test_outside_the_apps_include(tmp_path, monkeypatch):
    config = "export default { test: { include: ['test/**/*.test.ts'] } }\n"
    cap = _run_ts(tmp_path, monkeypatch, "vitest", config)
    ((name, text),) = cap["ours"].items()
    assert f"--config {name}" in cap["script"]
    assert "./vitest.config.ts" in text and '"tests/unit/x.test.ts"' in text
    assert cap["left"] == []


def test_vitest_without_a_limit_keeps_the_apps_config(tmp_path, monkeypatch):
    cap = _run_ts(tmp_path, monkeypatch, "vitest", None)
    assert cap["ours"] == {} and "--config" not in cap["script"]


def test_the_jest_config_is_commonjs_whatever_the_package_says(tmp_path, monkeypatch):
    cap = _run_ts(tmp_path, monkeypatch, "jest", None)
    assert list(cap["ours"]) == ["_tf_jest.config.cjs"]


# ── step 6: what is committed, and the app's port ───────────────────────

_PW = "import { test, expect } from '@playwright/test';\ntest('p', () => {});\n"


@pytest.mark.parametrize(
    ("package_json", "committed"),
    [
        ('{"devDependencies":{"vitest":"^3"}}', False),
        ('{"devDependencies":{"@playwright/test":"^1"}}', True),
        (None, True),
    ],
)
def test_a_browser_test_the_app_cannot_load_is_not_committed(
    tmp_path, monkeypatch, package_json, committed
):
    monkeypatch.delenv("TFACTORY_TRIAGER_GIT_WRITE", raising=False)
    if package_json:
        (tmp_path / "package.json").write_text(package_json)
    verdict = {"verdict": "accept"}
    keepers = [
        TriageCandidate("st0", "tests/unit/a.test.ts", verdict, "// unit\n"),
        TriageCandidate("st1", "tests/e2e/p.spec.ts", verdict, _PW),
    ]
    got = _run_git_side_effect(tmp_path, keepers, [], {"branch": "feature/x"})
    assert ("tests/e2e/p.spec.ts" in got["committed_paths"]) is committed
    assert "tests/unit/a.test.ts" in got["committed_paths"]
    left_out = [e["path"] for e in got.get("not_committed", [])]
    assert left_out == ([] if committed else ["tests/e2e/p.spec.ts"])


def test_the_started_app_is_given_the_port_that_is_asked():
    steps = nix_env.build_browser_job_command(
        ["playwright test"], serve_command="npm start", port=8099
    )
    asked = 'export PORT="${PORT:-8099}"'  # a PORT already set wins
    script = "\n".join(steps)
    assert script.index(asked) < script.index("npm start >/tmp/app.log 2>&1 &")
    prelude = nix_env._serve_prelude("npm start", "http://127.0.0.1:8097", "/work")
    assert prelude.index('export PORT="${PORT:-8097}"\n') < prelude.index("npm start >")


# ── step 7: a stable test rejected only by the lint rule ────────────────


def _lint(**signals) -> str:
    extra = {k: signals.pop(k) for k in ("semantic_relevance",) if k in signals}
    summary = {"stability": "stable", "lint_promotion": "1 promoted", **signals}
    return val_block._label({"verdict": "reject", "signals_summary": summary, **extra})


def test_rejected_only_by_the_lint_rule_is_weak():
    assert _lint() == "weak"
    assert _lint(mutation="killed") == "weak"


@pytest.mark.parametrize(
    "against",
    [
        {"stability": "consistent_fail"},
        {"stability": "flaky"},
        {"semantic_relevance": "low"},
        {"ci_parity": "mocked-subject"},
        {"coverage_new_lines": 0},
        {"lint_promotion": "1 high (rejected)"},
        {"lint_promotion": "no findings"},
    ],
)
def test_the_lint_label_needs_nothing_else_against_the_app(against):
    assert _lint(**against) == "reject"


# ── review findings ─────────────────────────────────────────────────────

_CASE = '<testcase classname="{0}" name="{1}">{2}</testcase>'


def _junit(*cases: tuple[str, str, str]) -> str:
    rows = "".join(_CASE.format(*c) for c in cases)
    return f"<testsuites><testsuite>{rows}</testsuite></testsuites>"


_PKG_OK = ("example.com/tally", "TestPass", "")
# Real shapes: TestMain exits 1; a sub-package that cannot be set up.
GO_TESTMAIN_OUT = (
    "FAIL . (coverage: 45.5% of statements)\nPASS\n"
    "FAIL\texample.com/tally\t0.004s\n__GOTEST_EXIT=1\n"
)
GO_SUB_SETUP_OUT = """FAIL pkg
PASS . (coverage: 45.5% of statements)
FAIL\texample.com/tally/pkg [setup failed]
found packages pkg (p.go) and other (x_test.go) in {mount}/pkg
__GOTEST_EXIT=1
"""


def test_an_app_package_that_does_not_build_fails_the_whole_module(
    tmp_path, monkeypatch
):
    out = GO_SUB_SETUP_OUT.format(mount="/work")
    files = {"pass_test.go": _go_func("TestPass")}
    got = _grade_go(tmp_path, monkeypatch, files, _junit(_PKG_OK), out, 1)
    assert got["pass_test.go"].verdict == StabilityVerdict.CONSISTENT_FAIL


def test_a_package_that_fails_outside_its_tests_fails_them(tmp_path, monkeypatch):
    xml = _junit(("", "TestMain", "<failure/>"), _PKG_OK)
    files = {"pass_test.go": _go_func("TestPass")}
    got = _grade_go(tmp_path, monkeypatch, files, xml, GO_TESTMAIN_OUT, 1)
    assert got["pass_test.go"].verdict == StabilityVerdict.CONSISTENT_FAIL


def test_go_tests_are_found_by_name_whatever_the_parameter(tmp_path, monkeypatch):
    source = (
        "package main\n\nfunc TestMain(m *testing.M) {}\n"
        "func TestPass(*testing.T) {}\nfunc TestCountWords(x *tt.T) {}\n"
    )
    got = _grade_go(
        tmp_path,
        monkeypatch,
        {"pass_test.go": source},
        GO_PASSFAIL_XML,
        GO_PASSFAIL_OUT,
        1,
    )
    assert got["pass_test.go"].verdict == StabilityVerdict.STABLE


def test_a_renamed_copy_that_is_set_aside_is_recognised(tmp_path, monkeypatch):
    # The app has its own x_tfgen1_test.go; ours is the one called x_test.go.
    files = {"x_tfgen1_test.go": _go_func("TestPass")}
    marker = "__TF_SET_ASIDE=x_tfgen1_test.go\n"
    got = _grade_go(
        tmp_path, monkeypatch, files, _junit(_PKG_OK), "__GOTEST_EXIT=0\n" + marker, 0
    )
    assert got["x_tfgen1_test.go"].error_message.startswith(NOT_RUN)


def test_a_go_test_outside_every_module_did_not_run(tmp_path, monkeypatch):
    spec, proj = tmp_path / "spec", tmp_path / "proj"
    _write(proj, "svc/go.mod", "module svc\n")
    _write(spec, "other/a_test.go", _go_func("TestA"))
    monkeypatch.setattr(
        "agents.nix_env.run_gotest_lane_via_nix",
        lambda *a, **k: DockerRunResult(returncode=0, stdout="__GOTEST_EXIT=0\n"),
    )
    subs = [_sub("a", "go", "other/a_test.go")]
    (bundle,) = _build_all_bundles(spec, proj, [], [], [], [], subs)
    assert bundle.stability.verdict == StabilityVerdict.ERROR
    assert "no Go module" in bundle.stability.error_message


def test_members_with_the_same_file_name_never_vouch_for_each_other(
    tmp_path, monkeypatch
):
    spec, proj = tmp_path / "spec", tmp_path / "proj"
    _write(proj, "Cargo.toml", '[workspace]\nmembers = ["a", "b"]\n')
    for member in ("a", "b"):
        _write(proj, f"{member}/Cargo.toml", "[package]\n")
        _write(spec, f"{member}/tests/x.rs", "#[test]\nfn t() {}\n")
    launch = "     Running tests/x.rs (target/debug/deps/x-1)\n"
    ok = "test result: ok. 1 passed; 0 failed; 0 ignored;\n"
    bad = "test result: FAILED. 0 passed; 1 failed; 0 ignored;\n"
    none = "test result: ok. 0 passed; 0 failed; 0 ignored;\n"
    for out, want in (
        (launch + ok + launch + bad, StabilityVerdict.CONSISTENT_FAIL),
        (launch + ok + launch + none, StabilityVerdict.ERROR),
        (launch + ok, StabilityVerdict.ERROR),  # one never launched
        (launch + ok + launch + ok, StabilityVerdict.STABLE),
    ):
        res = DockerRunResult(returncode=int("FAILED" in out), stdout=out)
        monkeypatch.setattr(
            "agents.nix_rust_lane.run_cargo_lane_via_nix", lambda *a, r=res, **k: r
        )
        subs = [_sub(m, "rust", f"{m}/tests/x.rs") for m in ("a", "b")]
        bundles = _build_all_bundles(spec, proj, [], [], [], [], [], rust=subs)
        assert {b.stability.verdict for b in bundles} == {want}, out


def test_setting_aside_overwrites_nothing(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    _write(tmp_path, "g_test.go", "ours")
    _write(tmp_path, "g_test.go.tf_aside", "theirs")
    outputs = iter(["bad", "good"])
    nix_env.run_setting_aside(
        lambda: SimpleNamespace(stdout=next(outputs)),
        tmp_path,
        [tmp_path / "g_test.go"],
        lambda out: {(tmp_path / "g_test.go").resolve()} if out == "bad" else set(),
        "__GOTEST_EXIT=",
    )
    assert (tmp_path / "g_test.go.tf_aside").read_text() == "theirs"
    assert (tmp_path / "g_test.go").read_text() == "ours"


@pytest.mark.parametrize(
    ("framework", "name"),
    [("vitest", "_tf_vitest.config.mts"), ("jest", "_tf_jest.config.cjs")],
)
def test_our_config_never_takes_over_a_file_or_link(
    tmp_path, monkeypatch, framework, name
):
    outside = tmp_path / "outside"
    outside.write_text("keep")
    (tmp_path / "wt").mkdir()
    (tmp_path / "wt" / name).symlink_to(outside)
    cap = _run_ts(tmp_path, monkeypatch, framework, "export default {}\n")
    assert outside.read_text() == "keep"
    assert (tmp_path / "wt" / name).is_symlink()
    assert cap["left"] == [name]


def test_vitest_wraps_a_config_that_only_re_exports(tmp_path, monkeypatch):
    config = "export { default } from '../shared.config';\n"
    cap = _run_ts(tmp_path, monkeypatch, "vitest", config)
    assert list(cap["ours"]) == ["_tf_vitest.config.mts"]


def test_the_mixed_package_names_are_read_where_go_says(tmp_path):
    out = GO_SUB_SETUP_OUT.format(mount="/work")
    got = nix_env._go_uncompilable(out, tmp_path, tmp_path, "/work")
    assert (tmp_path / "pkg" / "x_test.go").resolve() in got
    assert (tmp_path / "x_test.go").resolve() not in got


def test_an_old_go_report_is_gone_before_each_attempt(tmp_path, monkeypatch):
    _repo(tmp_path, "go.mod", "main.go")
    _write(tmp_path, "x_test.go", "// generated\n")
    junit = tmp_path / nix_env._GOTEST_STAGE / "junit.xml"

    class _Writes(_Sandbox):
        def run(self, *a, **k):
            if not self.seen:
                junit.write_text("<testsuites/>")
            return super().run(*a, **k)

    sandbox = _Writes(GO_NOCOMPILE_OUT.replace("nocompile_test", "x_test"), "")
    monkeypatch.setattr(nix_env, "nix_runner_from_env", lambda: sandbox)
    res = nix_env.run_gotest_lane_via_nix(
        tmp_path, tmp_path, generated={tmp_path / "x_test.go"}
    )
    assert len(sandbox.seen) == 2 and res.junit_xml_path is None


@pytest.mark.parametrize(
    "source",
    [
        "const pw = await import('@playwright/test');\n",
        "import '@playwright/test';\n",
    ],
)
def test_a_dynamic_or_side_effect_playwright_import_counts(tmp_path, source):
    from agents.commit_ready import cannot_load

    (tmp_path / "package.json").write_text("{}")
    assert cannot_load(tmp_path, "tests/p.spec.ts", source)


@pytest.mark.parametrize("language", ["go", "rust"])
def test_a_set_aside_test_reaches_the_report_and_not_the_branch(
    tmp_path, monkeypatch, language
):
    """The real path: grade, stamp the judge's accept, then commit and render."""
    from agents.evaluator import _stamp_measured_signals
    from agents.triager import _render_and_write_report

    spec, proj = tmp_path / "spec", tmp_path / "proj"
    rel = "a_test.go" if language == "go" else "tests/a.rs"
    _write(proj, "go.mod", "module m\n")
    _write(proj, "Cargo.toml", "[package]\n")
    _write(spec, rel, _go_func("TestA") if language == "go" else "#[test]\n")
    res = DockerRunResult(returncode=0, stdout=f"__TF_SET_ASIDE={rel}\n")
    lane = (
        "agents.nix_env.run_gotest_lane_via_nix"
        if language == "go"
        else "agents.nix_rust_lane.run_cargo_lane_via_nix"
    )
    monkeypatch.setattr(lane, lambda *a, **k: res)
    subs = [_sub("a", language, rel)]
    if language == "go":
        bundles = _build_all_bundles(spec, proj, [], [], [], [], subs)
    else:
        bundles = _build_all_bundles(spec, proj, [], [], [], [], [], rust=subs)
    doc = {"verdicts": [{"test_id": "a", "verdict": "accept"}]}
    _stamp_measured_signals(spec, doc, bundles)
    (row,) = doc["verdicts"]
    assert row["verdict"] == "not_run"

    held = TriageCandidate("a", rel, row, "x\n")
    ok = TriageCandidate("b", "tests/e.spec.ts", {"verdict": "accept"}, _PW)
    (proj / "package.json").write_text("{}")
    got = _run_git_side_effect(proj, [ok], [], {"branch": "b"}, not_run=[held])
    left = {e["path"]: e["reason"] for e in got["not_committed"]}
    assert "does not compile" in left[rel] and "committed_paths" not in got

    report, markdown = _render_and_write_report(
        spec,
        "initial",
        (ok,),
        (),
        [],
        [],
        SimpleNamespace(collisions=()),
        [ok],
        {},
        not_run=[held],
        not_committed=got["not_committed"],
    )
    assert report.committed_count == 0
    assert "accepted, not committed: package.json does not list" in markdown
    assert f"not committed: {left[rel]}" in markdown


@pytest.mark.parametrize("flags", [{"judged": False}, {"crash_driven": True}])
def test_the_lint_label_needs_a_real_judgement(flags):
    summary = {"stability": "stable", "lint_promotion": "1 promoted"}
    row = {"verdict": "reject", "signals_summary": summary, **flags}
    assert val_block._label(row) == "reject"


@pytest.mark.parametrize(
    ("docs", "driven"),
    [(["accept", None, None], True), (["reject", "reject", None], False)],
)
async def test_a_reject_made_by_crashed_judges_is_marked(docs, driven):
    from agents.evaluator import _merge_voted_verdicts

    runs = [d and {"verdicts": [{"test_id": "a", "verdict": d}]} for d in docs]
    merged, _ = await _merge_voted_verdicts(runs, {"a": "a_test.go"})
    assert merged["verdicts"][0]["verdict"] == "reject"
    assert bool(merged["verdicts"][0].get("crash_driven")) is driven


# ── review round 2 ──────────────────────────────────────────────────────


def test_an_indented_go_test_that_fails_is_not_passed(tmp_path, monkeypatch):
    source = _go_func("TestPass") + "  func TestFail(t *testing.T) {}\n"
    got = _grade_go(
        tmp_path,
        monkeypatch,
        {"pass_test.go": source},
        GO_PASSFAIL_XML,
        GO_PASSFAIL_OUT,
        1,
    )
    assert got["pass_test.go"].verdict == StabilityVerdict.CONSISTENT_FAIL


def test_an_indented_module_line_is_read(tmp_path, monkeypatch):
    spec, proj = tmp_path / "spec", tmp_path / "proj"
    _write(proj, "go.mod", "  module example.com/tally\n")
    _write(spec, "pass_test.go", _go_func("TestPass"))
    junit = tmp_path / "junit.xml"
    junit.write_text(_junit(_PKG_OK))
    monkeypatch.setattr(
        "agents.nix_env.run_gotest_lane_via_nix",
        lambda *a, **k: DockerRunResult(returncode=0, stdout="", junit_xml_path=junit),
    )
    subs = [_sub("a", "go", "pass_test.go")]
    (bundle,) = _build_all_bundles(spec, proj, [], [], [], [], subs)
    assert bundle.stability.verdict == StabilityVerdict.STABLE


def _held(spec, bundle) -> dict:
    from agents.evaluator import _stamp_measured_signals

    doc = {"verdicts": [{"test_id": bundle.test_id, "verdict": "accept"}]}
    _stamp_measured_signals(spec, doc, [bundle])
    return doc["verdicts"][0]


@pytest.mark.parametrize(
    "rel",
    [
        "helpers.go",  # not a test file: never staged, though the app has one
        "other/a_test.go",  # outside every module
    ],
)
def test_a_file_with_no_place_did_not_run_and_is_not_committed(
    tmp_path, monkeypatch, rel
):
    spec, proj = tmp_path / "spec", tmp_path / "proj"
    _write(proj, "svc/go.mod", "module m\n")
    if rel == "helpers.go":
        rel = "svc/helpers.go"
        _write(proj, rel, _go_func("TestPass"))
    _write(spec, rel, _go_func("TestPass"))
    junit = tmp_path / "junit.xml"
    junit.write_text(_junit(("m", "TestPass", "")))
    monkeypatch.setattr(
        "agents.nix_env.run_gotest_lane_via_nix",
        lambda *a, **k: DockerRunResult(returncode=0, stdout="", junit_xml_path=junit),
    )
    subs = [_sub("a", "go", rel)]
    (bundle,) = _build_all_bundles(spec, proj, [], [], [], [], subs)
    assert bundle.stability.verdict == StabilityVerdict.ERROR
    row = _held(spec, bundle)
    assert row["verdict"] == "not_run" and row["not_committed"]


@pytest.mark.parametrize("language", ["go", "rust"])
def test_set_aside_once_stays_set_aside_when_a_later_run_raises(
    tmp_path, monkeypatch, language
):
    spec, proj = tmp_path / "spec", tmp_path / "proj"
    rel = "a_test.go" if language == "go" else "tests/a.rs"
    _write(proj, "go.mod", "module m\n")
    _write(proj, "Cargo.toml", "[package]\n")
    _write(spec, rel, _go_func("TestA") if language == "go" else "#[test]\n")
    runs = iter([DockerRunResult(returncode=0, stdout=f"__TF_SET_ASIDE={rel}\n")])

    def _fake(*_a, **_k):
        for res in runs:
            return res
        raise RuntimeError("job lost")

    lane = (
        "agents.nix_env.run_gotest_lane_via_nix"
        if language == "go"
        else "agents.nix_rust_lane.run_cargo_lane_via_nix"
    )
    monkeypatch.setattr(lane, _fake)
    subs = [_sub("a", language, rel)]
    go, rust = (subs, []) if language == "go" else ([], subs)
    (bundle,) = _build_all_bundles(spec, proj, [], [], [], [], go, rust=rust)
    assert _held(spec, bundle)["verdict"] == "not_run"


@pytest.mark.parametrize("language", ["go", "rust"])
def test_results_that_were_not_collected_are_no_pass(tmp_path, monkeypatch, language):
    tail = (
        "\n[kube-sandbox] lane results not collected: gone\n__TF_LANE_NOT_COLLECTED__"
    )
    if language == "go":
        out = "[not collected] __GOTEST_EXIT=0" + tail
        files = {"pass_test.go": _go_func("TestPass")}
        got = _grade_go(tmp_path, monkeypatch, files, _junit(_PKG_OK), out, 1)
        stability = got["pass_test.go"]
    else:
        out = RS_PASSFAIL_OUT.replace("__CARGO_EXIT", "[not collected] __CARGO_EXIT")
        out += tail + "\n__TF_SET_ASIDE=tests/other.rs"
        stability = _grade_rust(tmp_path, monkeypatch, out, 1, "pass")["pass"]
    assert stability.verdict == StabilityVerdict.ERROR


def test_a_twin_in_another_cargo_root_does_not_count(tmp_path, monkeypatch):
    spec, proj = tmp_path / "spec", tmp_path / "proj"
    _write(proj, "svc/Cargo.toml", "[workspace]\nmembers = []\n")
    _write(proj, "other/Cargo.toml", "[package]\n")
    _write(proj, "other/tests/x.rs", "// another project's\n")
    _write(spec, "svc/tests/x.rs", "#[test]\nfn t() {}\n")
    out = (
        "     Running tests/x.rs (x)\ntest result: ok. 1 passed; 0 failed; 0 ignored;\n"
    )
    monkeypatch.setattr(
        "agents.nix_rust_lane.run_cargo_lane_via_nix",
        lambda *a, **k: DockerRunResult(returncode=0, stdout=out),
    )
    subs = [_sub("a", "rust", "svc/tests/x.rs")]
    (bundle,) = _build_all_bundles(spec, proj, [], [], [], [], [], rust=subs)
    assert bundle.stability.verdict == StabilityVerdict.STABLE


def test_a_diagnostic_is_read_from_the_cargo_root_that_ran(tmp_path):
    out = "error: x\n --> tests/a.rs:1:1\nerror: could not compile `t`\n"
    got = nix_rust_lane.cargo_uncompilable(out, tmp_path / "svc")
    assert got == {(tmp_path / "svc" / "tests" / "a.rs").resolve()}


async def test_a_three_way_tie_is_not_crash_driven():
    from agents.evaluator import _merge_voted_verdicts

    runs = [
        {"verdicts": [{"test_id": "a", "verdict": v}]}
        for v in ("accept", "flag", "reject")
    ]
    merged, _ = await _merge_voted_verdicts(runs, {"a": "a_test.go"})
    assert not merged["verdicts"][0].get("crash_driven")


def test_playwright_named_only_in_a_comment_is_no_import(tmp_path):
    from agents.commit_ready import cannot_load

    (tmp_path / "package.json").write_text("{}")
    source = (
        "// import { test } from '@playwright/test';\n"
        "/**\n * import '@playwright/test'\n */\n"
        "import { it } from 'vitest';\n"
    )
    assert cannot_load(tmp_path, "tests/a.test.ts", source) is None
