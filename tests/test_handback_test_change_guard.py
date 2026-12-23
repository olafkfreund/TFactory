"""Test-change guard (#1647): undeclared test edits in a correction are rejected."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "apps" / "backend"))
from agents.handback import change_guard as g  # noqa: E402

pytestmark = pytest.mark.usefixtures("trust_identity_file")


def _git(sut: Path, *a: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *a],
        cwd=sut, check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip


@pytest.fixture
def env(tmp_path):
    sut, sd = tmp_path / "sut", tmp_path / "spec"
    sut.mkdir()
    (sd / "context").mkdir(parents=True)
    _git(sut, "init", "-q", "-b", "main")
    (sut / "tests").mkdir()
    (sut / "tests" / "test_x.py").write_text("x = 1\n")
    (sut / "pytest.ini").write_text("[pytest]\n")
    (sut / "package.json").write_text(
        json.dumps({"scripts": {"test": "a"}, "dependencies": {}})
    )
    (sut / "pyproject.toml").write_text("[tool.pytest.ini_options]\naddopts = '-q'\n")
    _git(sut, "add", "-A")
    _git(sut, "commit", "-q", "-m", "base")
    sha = _git(sut, "rev-parse", "HEAD")
    (sd / "context" / "source.json").write_text(json.dumps({"source_sha": sha}))
    return sut, sd


def _write(sut: Path, rel: str, text: str) -> None:
    (sut / rel).write_text(text)


def test_undeclared_test_edit_rejected(env):
    sut, sd = env
    _write(sut, "tests/test_x.py", "x = 2\n")
    res = g.check_correction(sd, sut, "fix the code")
    assert res["status"] == "rejected" and res["undeclared"] == ["tests/test_x.py"]
    assert (
        json.loads((sd / "findings" / "test_change_guard.json").read_text())["status"]
        == "rejected"
    )


def test_pytest_ini_rejected(env):
    sut, sd = env
    _write(sut, "pytest.ini", "[pytest]\naddopts=-x\n")
    assert g.check_correction(sd, sut, "")["undeclared"] == ["pytest.ini"]


def test_declared_in_message_accepted(env):
    sut, sd = env
    _write(sut, "tests/test_x.py", "x = 2\n")
    res = g.check_correction(sd, sut, "Test changed: tests/test_x.py - renamed fixture")
    assert res["status"] == "accepted"
    assert res["declared"] == [{"file": "tests/test_x.py", "why": "renamed fixture"}]


def test_declared_in_commit_message_accepted(env):
    sut, sd = env
    _write(sut, "tests/test_x.py", "x = 2\n")
    _git(sut, "commit", "-q", "-am", "fix\n\nTest changed: tests/test_x.py - new value")
    assert g.check_correction(sd, sut, "")["status"] == "accepted"


def test_package_json_only_test_relevant_keys(env):
    sut, sd = env
    _write(
        sut,
        "package.json",
        json.dumps({"scripts": {"test": "a"}, "dependencies": {"x": "1"}}),
    )
    assert g.check_correction(sd, sut, "")["status"] == "accepted"
    _write(
        sut, "package.json", json.dumps({"scripts": {"test": "b"}, "dependencies": {}})
    )
    assert g.check_correction(sd, sut, "")["undeclared"] == ["package.json"]


def test_pyproject_tool_pytest(env):
    sut, sd = env
    _write(
        sut,
        "pyproject.toml",
        "[tool.pytest.ini_options]\naddopts = '-q'\n[tool.ruff]\nx=1\n",
    )
    assert g.check_correction(sd, sut, "")["status"] == "accepted"
    _write(sut, "pyproject.toml", "[tool.pytest.ini_options]\naddopts = '-x'\n")
    assert g.check_correction(sd, sut, "")["undeclared"] == ["pyproject.toml"]


def test_untracked_conftest_rejected(env):
    sut, sd = env
    _write(sut, "conftest.py", "")
    assert g.check_correction(sd, sut, "")["undeclared"] == ["conftest.py"]


def test_no_sha_not_checked(env):
    sut, sd = env
    (sd / "context" / "source.json").write_text("{}")
    assert g.check_correction(sd, sut, "")["status"] == "not_checked"


def test_hostile_sha_not_checked(env, monkeypatch):
    sut, sd = env
    (sd / "context" / "source.json").write_text(
        json.dumps({"source_sha": "--output=x"})
    )
    calls = []
    monkeypatch.setattr(g, "_git", lambda *a: calls.append(a))
    assert g.check_correction(sd, sut, "")["status"] == "not_checked"
    assert not calls


def test_earlier_declaration_survives_next_cycle(env):
    sut, sd = env
    _write(sut, "tests/test_x.py", "x = 2\n")
    g.check_correction(sd, sut, "Test changed: tests/test_x.py - why")
    assert g.check_correction(sd, sut, "")["status"] == "accepted"


def test_not_a_git_dir_not_checked(env, tmp_path):
    _, sd = env
    plain = tmp_path / "plain"
    plain.mkdir()
    assert g.check_correction(sd, plain, "")["status"] == "not_checked"


def test_rejected_cycle_keeps_earlier_declarations(env):
    sut, sd = env
    _write(sut, "tests/test_x.py", "x = 2\n")
    g.check_correction(sd, sut, "Test changed: tests/test_x.py - why")
    (sut / "tests" / "test_y.py").write_text("")
    assert g.check_correction(sd, sut, "")["undeclared"] == ["tests/test_y.py"]
    assert (
        g.check_correction(sd, sut, "Test changed: tests/test_y.py - new")["status"]
        == "accepted"
    )


def test_non_ascii_test_path_is_seen(env):
    sut, sd = env
    (sut / "test_café.py").write_text("")
    assert g.check_correction(sd, sut, "")["undeclared"] == ["test_café.py"]


def test_non_utf8_path_does_not_hide_test_edits(env):
    sut, sd = env
    name = os.fsdecode(b"test_\xff.py")
    (sut / name).touch()
    _write(sut, "tests/test_x.py", "x = 2\n")
    assert g.check_correction(sd, sut, "")["undeclared"] == [name, "tests/test_x.py"]


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_nonregular_config_counts_as_changed_without_reading(env, kind, monkeypatch):
    sut, sd = env
    config = sut / "package.json"
    contents = config.read_bytes()
    config.unlink()
    if kind == "symlink":
        outside = sut.parent / "outside.json"
        outside.write_bytes(contents)
        config.symlink_to(outside)
    else:
        os.mkfifo(config)

    read_text = Path.read_text

    def reject_config_read(path, *args, **kwargs):
        assert path != config, "the guard tried to read a non-regular config"
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", reject_config_read)
    assert g.check_correction(sd, sut, "")["undeclared"] == ["package.json"]


@pytest.mark.parametrize(
    ("old", "new", "expected"),
    [
        (None, b'{"dependencies": {"x": "1"}}', []),
        (b'{"dependencies": {"x": "1"}}', None, []),
        (b"\xff", b"[project]\nname = 'example'\n", ["pyproject.toml"]),
    ],
)
def test_config_absence_differs_from_an_unreadable_blob(env, old, new, expected):
    sut, sd = env
    config = sut / ("pyproject.toml" if expected else "package.json")
    if old is None:
        config.unlink()
    else:
        config.write_bytes(old)
    _git(sut, "commit", "-qam", "handover configuration")
    sha = _git(sut, "rev-parse", "HEAD")
    (sd / "context" / "source.json").write_text(json.dumps({"source_sha": sha}))
    if new is None:
        config.unlink()
    else:
        config.write_bytes(new)
    result = g.check_correction(sd, sut, "")
    assert result["status"] == ("rejected" if expected else "accepted")
    assert result["undeclared"] == expected


def test_binary_config_counts_as_changed(env):
    sut, sd = env
    (sut / "pyproject.toml").write_bytes(b"\xff\xfe\x00")
    assert g.check_correction(sd, sut, "")["undeclared"] == ["pyproject.toml"]


def test_not_checked_keeps_earlier_declarations(env, monkeypatch):
    sut, sd = env
    _write(sut, "tests/test_x.py", "x = 2\n")
    g.check_correction(sd, sut, "Test changed: tests/test_x.py - why")
    monkeypatch.setattr(g, "_git", lambda *a: None)
    assert g.check_correction(sd, sut, "")["status"] == "not_checked"
    monkeypatch.undo()
    assert g.check_correction(sd, sut, "")["status"] == "accepted"


def _seed_pre_handback_tfactory_commit(sut: Path, sd: Path) -> tuple[str, str]:
    """Commit a TFactory test edit, then a clean AIFactory fix commit."""
    handover_sha = json.loads((sd / "context" / "source.json").read_text())[
        "source_sha"
    ]
    _write(sut, "tests/test_generated.py", "def test_gen():\n    assert True\n")
    _git(sut, "add", "tests/test_generated.py")
    _git(sut, "commit", "-q", "-m", "tfactory: add generated test")
    handback_sha = _git(sut, "rev-parse", "HEAD")

    _write(sut, "app.py", "VALUE = 42\n")
    _git(sut, "add", "app.py")
    _git(sut, "commit", "-q", "-m", "aifactory: fix bug")
    return handover_sha, handback_sha


def test_tfactory_test_commit_before_handback_accepted_with_handback_sha(env):
    sut, sd = env
    handover_sha, handback_sha = _seed_pre_handback_tfactory_commit(sut, sd)
    (sd / "context" / "source.json").write_text(
        json.dumps({"source_sha": handover_sha, "handback_sha": handback_sha})
    )

    res = g.check_correction(sd, sut, "")
    assert res["status"] == "accepted"
    assert res["base_kind"] == "handback"
    assert res["base_sha"] == handback_sha
    assert res["undeclared"] == []
    persisted = json.loads((sd / "findings" / "test_change_guard.json").read_text())
    assert persisted["base_kind"] == "handback"
    assert persisted["base_sha"] == handback_sha


def test_tfactory_test_commit_without_handback_sha_keeps_handover_baseline(env):
    """Documents the old limit when handback_sha is absent: handover sha sees TFactory's commit."""
    sut, sd = env
    handover_sha, _ = _seed_pre_handback_tfactory_commit(sut, sd)

    res = g.check_correction(sd, sut, "")
    assert res["status"] == "rejected"
    assert res["base_kind"] == "handover"
    assert res["base_sha"] == handover_sha
    assert res["undeclared"] == ["tests/test_generated.py"]


def test_undeclared_test_edit_after_handback_rejected(env):
    sut, sd = env
    handover_sha, handback_sha = _seed_pre_handback_tfactory_commit(sut, sd)
    (sd / "context" / "source.json").write_text(
        json.dumps({"source_sha": handover_sha, "handback_sha": handback_sha})
    )
    _write(sut, "tests/test_x.py", "x = 2\n")

    res = g.check_correction(sd, sut, "")
    assert res["status"] == "rejected"
    assert res["base_kind"] == "handback"
    assert res["base_sha"] == handback_sha
    assert res["undeclared"] == ["tests/test_x.py"]


@pytest.mark.parametrize(
    "bad_sha", ["--output=x", "not-a-sha", "abcdef1\n", "", "123456", 12345]
)
def test_invalid_handback_sha_falls_back_to_handover_sha(env, monkeypatch, bad_sha):
    sut, sd = env
    handover_sha = json.loads((sd / "context" / "source.json").read_text())[
        "source_sha"
    ]
    (sd / "context" / "source.json").write_text(
        json.dumps({"source_sha": handover_sha, "handback_sha": bad_sha})
    )
    _write(sut, "tests/test_x.py", "x = 2\n")

    seen_args: list[tuple[str, ...]] = []
    real_git = g._git

    def _spy_git(sut_dir: Path, *args: str) -> bytes | None:
        seen_args.append(args)
        return real_git(sut_dir, *args)

    monkeypatch.setattr(g, "_git", _spy_git)
    res = g.check_correction(sd, sut, "")
    assert res["status"] == "rejected"
    assert res["base_kind"] == "handover"
    assert res["base_sha"] == handover_sha
    assert res["undeclared"] == ["tests/test_x.py"]
    assert all(str(bad_sha) not in arg for args in seen_args for arg in args if bad_sha)


def test_prior_declaration_does_not_authorize_different_baseline(env):
    """F3 (#1647): two handbacks changing the same test file — the second change
    is undeclared and must be rejected even though the first was declared;
    earlier declarations stay in the report for reporting."""
    sut, sd = env
    base1 = json.loads((sd / "context" / "source.json").read_text())["source_sha"]

    # Handback 1: declared test edit on tests/test_x.py.
    _write(sut, "tests/test_x.py", "x = 2\n")
    _git(sut, "commit", "-q", "-am", "fix 1")
    res1 = g.check_correction(sd, sut, "Test changed: tests/test_x.py - first fix")
    assert res1["status"] == "accepted"
    assert res1["base_sha"] == base1

    # Handback 2: new baseline after fix 1; undeclared second edit to tests/test_x.py.
    base2 = _git(sut, "rev-parse", "HEAD")
    assert base2 != base1
    (sd / "context" / "source.json").write_text(
        json.dumps({"source_sha": base1, "handback_sha": base2})
    )
    _write(sut, "tests/test_x.py", "x = 3\n")
    _git(sut, "commit", "-q", "-am", "fix 2 without declaration")

    res2 = g.check_correction(sd, sut, "")
    assert res2["status"] == "rejected"
    assert res2["base_sha"] == base2
    assert res2["undeclared"] == ["tests/test_x.py"]
    assert res2["declared"] == [{"file": "tests/test_x.py", "why": "first fix"}]

    # Retrying handback 2 (still undeclared) must still reject.
    res2_retry = g.check_correction(sd, sut, "")
    assert res2_retry["status"] == "rejected"
    assert res2_retry["undeclared"] == ["tests/test_x.py"]


def _commit_raw_message(sut: Path, msg: bytes) -> str:
    """Create a commit whose ``git log --format=%B`` emits ``msg`` raw bytes."""
    _git(sut, "add", "-A")
    tree = _git(sut, "write-tree")
    parent = _git(sut, "rev-parse", "HEAD")
    raw = (
        f"tree {tree}\nparent {parent}\n"
        "author t <t@t> 1700000000 +0000\n"
        "committer t <t@t> 1700000000 +0000\n"
        "encoding utf-8\n\n"
    ).encode() + msg
    commit = (
        subprocess.run(
            ["git", "hash-object", "-t", "commit", "-w", "--stdin"],
            cwd=sut,
            input=raw,
            check=True,
            capture_output=True,
        )
        .stdout.decode()
        .strip()
    )
    _git(sut, "update-ref", "HEAD", commit)
    return commit


def test_non_utf8_commit_message_still_rejects_undeclared_test_edit(env):
    """F4 (#1647): a non-UTF-8 commit message must not fall back to not_checked."""
    sut, sd = env
    _write(sut, "tests/test_x.py", "x = 2\n")
    _commit_raw_message(sut, b"fix bug \xff\xfe\n")

    res = g.check_correction(sd, sut, "")
    assert res["status"] == "rejected"
    assert res["undeclared"] == ["tests/test_x.py"]

    # A usable declaration in the same non-UTF-8 log still counts.
    _write(sut, "tests/test_x.py", "x = 3\n")
    _commit_raw_message(
        sut, b"bad bytes \xff\n\nTest changed: tests/test_x.py - updated assertion\n"
    )
    res_decl = g.check_correction(sd, sut, "")
    assert res_decl["status"] == "accepted"
    assert res_decl["declared"] == [
        {"file": "tests/test_x.py", "why": "updated assertion"}
    ]


def test_record_cycle_clears_handback_sha_and_rejects_next_cycle_undeclared_edit(env):
    """F2 (#1647 r4): record_cycle clears handback_sha so resolve_base_sha falls
    back to the advanced source_sha B, and a next-cycle edit of a file declared
    in the previous cycle is rejected when undeclared."""
    from agents.handback.loop import record_cycle  # noqa: PLC0415

    sut, sd = env
    src_path = sd / "context" / "source.json"
    sha_a = json.loads(src_path.read_text())["source_sha"]

    # Cycle 1: declared test edit on tests/test_x.py producing commit B.
    _write(sut, "tests/test_x.py", "x = 2\n")
    _git(sut, "commit", "-q", "-am", "cycle 1 fix")
    sha_b = _git(sut, "rev-parse", "HEAD")
    assert sha_b != sha_a

    src_path.write_text(json.dumps({"source_sha": sha_b, "handback_sha": sha_a}))
    res1 = g.check_correction(sd, sut, "Test changed: tests/test_x.py - cycle 1 fix")
    assert res1["status"] == "accepted"
    assert res1["base_sha"] == sha_a

    # Cycle completes: record_cycle must clear handback_sha so resolver returns B.
    record_cycle(sd, cycle=1, failure_signature={"t_bad"})
    assert g.resolve_base_sha(sd) == (sha_b, "handover")
    assert "handback_sha" not in json.loads(src_path.read_text())

    # Cycle 2 (no fresh handback_sha recorded): undeclared edit of the same file
    # must be rejected against B, not accepted via cycle 1's declaration.
    _write(sut, "tests/test_x.py", "x = 3\n")
    _git(sut, "commit", "-q", "-am", "cycle 2 undeclared test edit")

    res2 = g.check_correction(sd, sut, "")
    assert res2["status"] == "rejected"
    assert res2["base_sha"] == sha_b
    assert res2["base_kind"] == "handover"
    assert res2["undeclared"] == ["tests/test_x.py"]
    assert res2["declared"] == [{"file": "tests/test_x.py", "why": "cycle 1 fix"}]
