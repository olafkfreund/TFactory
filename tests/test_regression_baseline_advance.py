"""The regression baseline moves on a full run that made nothing worse (#1912)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

_BACKEND = Path(__file__).parent.parent / "apps" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from agents.flaky_history import record_outcome  # noqa: E402
from agents.regression import (  # noqa: E402
    CorpusEntry,
    RegressionRequest,
    TestOutcome,
    TestStatus,
    load_baseline,
    regression_dir,
    run_regression,
    store,
)
from tests_catalog.io import save_catalog  # noqa: E402
from tests_catalog.schema import CatalogEntry, TestsCatalog  # noqa: E402

P, F, E = TestStatus.PASSED, TestStatus.FAILED, TestStatus.ERROR
S = TestStatus.SKIPPED


class _Runner:
    def __init__(self, statuses: dict[str, TestStatus]):
        self._statuses = statuses

    def run(self, entry: CorpusEntry) -> TestOutcome:
        return TestOutcome(
            test_id=entry.test_id,
            lane=entry.lane,
            framework=entry.framework,
            status=self._statuses[entry.test_id],
        )


def _run(root: Path, run_id: str, statuses: dict[str, TestStatus], **request):
    """One run over a corpus holding exactly the tests in *statuses*."""
    entries = tuple(
        CatalogEntry.from_dict(
            {
                "test_id": tid,
                "test_file": f"tests/{tid}.py",
                "framework": "pytest",
                "lane": "unit",
                "language": "python",
                "covers_acs": [f"AC#1: {tid}"],
                "generated_at": "2026-06-22T12:00:00Z",
                "generated_by_task": "demo",
                "last_verdict": "accept",
            }
        )
        for tid in statuses
    )
    save_catalog(
        root,
        TestsCatalog(version=1, updated_at="2026-06-22T12:00:00Z", tests=entries),
    )
    req = RegressionRequest(
        project_id="demo",
        repo_root=root,
        reg_dir=regression_dir(root, "demo"),
        run_id=run_id,
        ran_at="2026-06-22T12:00:00Z",
        **request,
    )
    return run_regression(req, _Runner(statuses))[1]


def _baseline(root: Path) -> str:
    return load_baseline(regression_dir(root, "demo")).run_id


def test_test_added_later_is_protected(tmp_path):
    _run(tmp_path, "r1", {"a": P})
    _run(tmp_path, "r2", {"a": P, "b": P})
    assert _run(tmp_path, "r3", {"a": P, "b": F}).regressions == ("b",)


def test_broken_first_run_does_not_stick(tmp_path):
    _run(tmp_path, "r1", {"a": E, "b": E})
    _run(tmp_path, "r2", {"a": P, "b": F})  # b stays broken, a is fixed
    assert _baseline(tmp_path) == "r2"
    assert _run(tmp_path, "r3", {"a": F, "b": F}).regressions == ("a",)


def test_failing_run_keeps_the_baseline(tmp_path):
    _run(tmp_path, "r1", {"a": P})
    for run_id in ("r2", "r3"):
        assert _run(tmp_path, run_id, {"a": F}).has_regressions
    assert _baseline(tmp_path) == "r1"


def test_flaky_failure_is_not_baselined(tmp_path):
    history = tmp_path / "flaky.json"
    for passed in (True, False, True, False, True, False):
        record_outcome(history, "a", passed=passed)
    _run(tmp_path, "r1", {"a": P})
    diff = _run(tmp_path, "r2", {"a": F}, flaky_store_path=history)
    assert diff.counts["flaky"] == 1 and not diff.has_regressions
    assert _baseline(tmp_path) == "r1"


def test_partial_and_empty_runs_keep_the_baseline(tmp_path):
    _run(tmp_path, "r1", {"a": P, "b": P})
    _run(tmp_path, "r2", {"a": P, "b": P}, changed_files=("tests/a.py",))
    _run(tmp_path, "r3", {"a": P, "b": P}, lanes=("unit",))
    _run(tmp_path, "r4", {})
    assert _baseline(tmp_path) == "r1"


def test_removed_test_is_reported_once(tmp_path):
    _run(tmp_path, "r1", {"a": P, "b": P})
    assert _run(tmp_path, "r2", {"a": P}).counts["dropped"] == 1
    assert _run(tmp_path, "r3", {"a": P}).counts["dropped"] == 0


def test_dangling_baseline_is_replaced(tmp_path, caplog):
    _run(tmp_path, "r1", {"a": P})
    reg = regression_dir(tmp_path, "demo")
    (reg / "baseline.json").write_text('{"run_id": "gone"}')
    _run(tmp_path, "r2", {"a": P})
    assert _baseline(tmp_path) == "r2"
    assert "unreadable regression baseline" in caplog.text


def test_failed_baseline_write_keeps_the_old_one(tmp_path, monkeypatch, caplog):
    _run(tmp_path, "r1", {"a": P})
    write = store.write_json

    def failing(path, data):
        if path.name == "baseline.json":
            raise OSError("disk full")
        write(path, data)

    monkeypatch.setattr(store, "write_json", failing)
    assert not _run(tmp_path, "r2", {"a": P}).has_regressions
    assert _baseline(tmp_path) == "r1"
    assert (regression_dir(tmp_path, "demo") / "r2-report.json").is_file()
    assert "baseline not updated" in caplog.text


def test_test_added_while_held_is_protected(tmp_path):
    _run(tmp_path, "r1", {"a": P})
    _run(tmp_path, "r2", {"a": F})  # holds the baseline
    _run(tmp_path, "r3", {"a": F, "b": P})
    assert _run(tmp_path, "r4", {"a": F, "b": F}).regressions == ("a", "b")
    assert _run(tmp_path, "r5", {"a": P, "b": F}).regressions == ("b",)
    assert _baseline(tmp_path) == "r1"


def test_dropped_test_that_returns_failing_is_a_regression(tmp_path):
    _run(tmp_path, "r1", {"a": P, "b": P})
    _run(tmp_path, "r2", {"a": P})
    assert _baseline(tmp_path) == "r2"
    assert _run(tmp_path, "r3", {"a": P, "b": F}).regressions == ("b",)


def test_new_failing_test_does_not_hold_the_baseline(tmp_path):
    _run(tmp_path, "r1", {"a": P})
    assert not _run(tmp_path, "r2", {"a": P, "b": F}).has_regressions
    assert _baseline(tmp_path) == "r2"


def test_skipped_entry_counts_as_not_failing(tmp_path):
    _run(tmp_path, "r1", {"a": S})
    _run(tmp_path, "r2", {"a": F})
    assert _baseline(tmp_path) == "r1"


def test_deleting_the_pointer_accepts_the_current_state(tmp_path):
    _run(tmp_path, "r1", {"a": P})
    _run(tmp_path, "r2", {"a": F})
    (regression_dir(tmp_path, "demo") / "baseline.json").unlink()
    _run(tmp_path, "r3", {"a": F})
    assert _baseline(tmp_path) == "r3"
    assert not _run(tmp_path, "r4", {"a": F}).has_regressions


@pytest.mark.parametrize(
    "content", [b"\xff\xfe", b'{"x": 1}', b'{"run_id": "r1", "results": [1]}']
)
@pytest.mark.parametrize("name", ["r1.json", "baseline.json"])
def test_damaged_file_does_not_crash_the_run(tmp_path, name, content):
    _run(tmp_path, "r1", {"a": P})
    (regression_dir(tmp_path, "demo") / name).write_bytes(content)
    _run(tmp_path, "r2", {"a": P})
    assert _baseline(tmp_path) == "r2"


@pytest.mark.parametrize("content", [b'{"run_id": "gone"}', b"{bad", b"\xff\xfe"])
def test_partial_run_does_not_replace_a_damaged_pointer(tmp_path, content):
    _run(tmp_path, "r1", {"a": P})
    pointer = regression_dir(tmp_path, "demo") / "baseline.json"
    pointer.write_bytes(content)
    _run(tmp_path, "r2", {"a": F}, lanes=("unit",))
    assert pointer.read_bytes() == content


def test_old_first_run_baseline_counts_later_passes(tmp_path):
    _run(tmp_path, "r1", {"a": E, "b": P})
    _run(tmp_path, "r2", {"a": P, "b": P})
    # What an installation from before this rule has on disk.
    store.set_baseline(regression_dir(tmp_path, "demo"), "r1")
    assert _run(tmp_path, "r3", {"a": F, "b": P}).regressions == ("a",)
    assert _baseline(tmp_path) == "r1"


def test_test_fixed_while_held_is_protected(tmp_path):
    _run(tmp_path, "r1", {"a": F, "b": P})
    _run(tmp_path, "r2", {"a": P, "b": F})  # a is fixed, b holds the baseline
    assert _run(tmp_path, "r3", {"a": F, "b": P}).regressions == ("a",)
    assert _baseline(tmp_path) == "r1"


def test_pass_seen_only_while_held_keeps_gating(tmp_path):
    _run(tmp_path, "r1", {"a": P})
    _run(tmp_path, "r2", {"a": F, "b": P})  # b's only pass is in a held run
    for run_id in ("r3", "r4"):
        assert _run(tmp_path, run_id, {"a": P, "b": F}).regressions == ("b",)
        assert _baseline(tmp_path) == "r1"


def test_first_run_without_a_baseline(tmp_path):
    first = _run(tmp_path, "r1", {"a": F, "b": P})
    assert not first.has_regressions and first.counts["new"] == 2
    assert _baseline(tmp_path) == "r1"
    for run_id in ("r2", "r3"):
        assert _run(tmp_path, run_id, {"a": F, "b": F}).regressions == ("b",)
        assert _baseline(tmp_path) == "r1"


@pytest.mark.parametrize("name", ["r2.json", "baseline.json"])
def test_damaged_baseline_does_not_swallow_a_break(tmp_path, name):
    _run(tmp_path, "r1", {"a": P})
    _run(tmp_path, "r2", {"a": P})
    (regression_dir(tmp_path, "demo") / name).write_bytes(b"{bad")
    for run_id in ("r3", "r4"):
        assert _run(tmp_path, run_id, {"a": F}).regressions == ("a",)
    _run(tmp_path, "r5", {"a": P})
    assert _baseline(tmp_path) == "r5"


def test_failed_read_of_the_baseline_does_not_swallow_a_break(tmp_path, monkeypatch):
    _run(tmp_path, "r1", {"a": P})
    read_text = Path.read_text

    def fail_r1(self, *args, **kwargs):
        if self.name == "r1.json":
            raise OSError("read failed")
        return read_text(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", fail_r1)
        _run(tmp_path, "r2", {"a": F})
    assert _baseline(tmp_path) == "r1"
    assert _run(tmp_path, "r3", {"a": F}).regressions == ("a",)
