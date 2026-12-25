"""Two writers of one file never share a temporary file (#1928)."""

from __future__ import annotations

import json
import os
import threading
from types import SimpleNamespace

import pytest
from agents import evaluator, flaky_history, red_proof
from agents.regression import _io, coverage_trend
from core.file_utils import atomic_write
from emit.docs.targets.repo import RepoDocsTarget
from tests_catalog import io as catalog_io
from tests_catalog.schema import TestsCatalog


def _regression(root, n):
    _io.write_json(root / "run.json", {"writer": n})


def _flaky(root, n):
    flaky_history._write_store(root / "flaky.json", {"writer": {"n": n}})


def _coverage(root, n):
    coverage_trend._write(root / "trend.json", [{"writer": n}])


def _catalog(root, n):
    catalog_io.save_catalog(root, TestsCatalog(version=1, updated_at="", tests=[]))


def _registry(root, n):
    bundle = SimpleNamespace(
        slug=f"plan-{n}",
        plan_id=f"p{n}",
        markdown="page",
        registry_entry={"correlation_key": f"k{n}"},
    )
    result = RepoDocsTarget(root).publish(bundle)
    if result.status != "written":
        raise OSError(result.status)


def _red_proof(root, n):
    # publishes verdicts.json
    evaluator._maybe_stamp_red_proof(root, root, [], root / "verdicts.json")


@pytest.fixture(autouse=True)
def _stub_red_proof(monkeypatch):
    # patched once here: monkeypatch is not thread safe, so never in a writer
    monkeypatch.setenv("TFACTORY_RED_PROOF", "1")
    monkeypatch.setattr(red_proof, "run_red_proof", lambda *a, **k: {"ran": True})
    monkeypatch.setattr(evaluator, "_resolve_runner_fn", lambda *a: None)
    monkeypatch.setattr(evaluator, "_read_plan", lambda *a: {})

    # a failed publish is only logged, so the warning is raised
    def fail(msg, exc):
        raise OSError(msg % exc)

    monkeypatch.setattr(evaluator._eval_log, "warning", fail)


# writer, file it replaces
WRITERS = {
    "regression": (_regression, "run.json"),
    "flaky": (_flaky, "flaky.json"),
    "coverage": (_coverage, "trend.json"),
    "catalog": (_catalog, ".tfactory/tests-catalog.json"),
    "registry": (_registry, "registry.json"),
    "red_proof": (_red_proof, "verdicts.json"),
}


def _seed(root, rel):
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text('{"verdicts": []}')
    return target


def _temp_files(root):
    return [p.name for p in root.rglob("*") if "tmp" in p.name]


@pytest.mark.parametrize("name", WRITERS)
def test_two_writers_both_succeed(name, tmp_path, monkeypatch):
    write, rel = WRITERS[name]
    target = _seed(tmp_path, rel)
    # hold both writers until each has written its temporary file
    barrier = threading.Barrier(2, timeout=10)
    real_replace = os.replace

    def replace(src, dst):
        barrier.wait()
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", replace)
    errors: list[Exception] = []

    def run(n):
        try:
            write(tmp_path, n)
        except Exception as exc:  # noqa: BLE001 - reported below
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(n,)) for n in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert errors == []
    json.loads(target.read_text())
    assert _temp_files(tmp_path) == []


@pytest.mark.parametrize("name", WRITERS)
def test_failed_write_keeps_old_file_and_no_temp(name, tmp_path, monkeypatch):
    write, rel = WRITERS[name]
    target = _seed(tmp_path, rel)

    def replace(src, dst):
        raise OSError("disk says no")

    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(OSError):
        write(tmp_path, 1)

    assert target.read_text() == '{"verdicts": []}'
    assert _temp_files(tmp_path) == []


@pytest.mark.parametrize("error", [OSError, KeyboardInterrupt])
def test_failed_body_keeps_old_file_and_no_temp(error, tmp_path):
    target = _seed(tmp_path, "run.json")

    def write_half() -> None:
        with atomic_write(target) as f:
            f.write("half")
            raise error

    with pytest.raises(error):
        write_half()

    assert target.read_text() == '{"verdicts": []}'
    assert _temp_files(tmp_path) == []


def test_failed_open_leaves_no_temp(tmp_path):
    # open() closes the descriptor before raising; the real error must survive
    target = _seed(tmp_path, "run.json")

    with pytest.raises(LookupError), atomic_write(target, encoding="nope"):
        pass

    assert target.read_text() == '{"verdicts": []}'
    assert _temp_files(tmp_path) == []


def test_publish_creates_a_missing_root(tmp_path):
    # the page is written before the registry, so publish must make the folder
    _registry(tmp_path / "docs", 1)

    assert (tmp_path / "docs" / "plan-1.md").exists()


@pytest.mark.parametrize("name", WRITERS)
def test_file_mode_follows_umask(name, tmp_path):
    write, rel = WRITERS[name]
    target = _seed(tmp_path, rel)
    old = os.umask(0o022)
    try:
        write(tmp_path, 1)
    finally:
        os.umask(old)

    assert target.stat().st_mode & 0o777 == 0o644


def test_atomic_write_stays_private_by_default(tmp_path):
    old = os.umask(0o022)
    try:
        with atomic_write(tmp_path / "secret.json") as f:
            f.write("{}")
    finally:
        os.umask(old)

    assert (tmp_path / "secret.json").stat().st_mode & 0o777 == 0o600
