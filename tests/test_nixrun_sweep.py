"""#1947: a run sweeps the per-run scratch copies that killed runs left behind."""

from __future__ import annotations

import asyncio
import inspect
import os
import sys
import threading
import time
from pathlib import Path

import pytest
from agents.nix_env import run_pytest_lane_via_nix

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "apps", "web-server"))


def _scratch(parent, name):
    path = parent / name
    (path / "src").mkdir(parents=True)
    (path / "src" / "pkg.py").write_text("x = 1\n")
    return path


def test_lane_run_sweeps_only_old_scratch_folders(tmp_path, monkeypatch):
    ws = tmp_path / "workspaces"
    project = ws / "proj"
    project.mkdir(parents=True)
    spec = tmp_path / "spec"
    spec.mkdir()
    outside = _scratch(tmp_path, "outside")
    stale = _scratch(ws, "_nixrun-0123456789ab")
    (stale / "escape").symlink_to(outside)
    other_name = _scratch(ws, "_nixrun-mine")
    suffixed = _scratch(ws, "_nixrun-0123456789ab-keep")
    link = ws / "_nixrun-aaaaaaaaaaaa"
    link.symlink_to(outside)
    plain_file = ws / "_nixrun-bbbbbbbbbbbb"
    plain_file.write_text("x")
    later = time.time() + 49 * 3600
    monkeypatch.setattr("agents.nix_env.time.time", lambda: later)
    # No nix runner: the lane bails out, but the sweep already ran on the way in.
    monkeypatch.setattr("agents.nix_env.has_nix_env", lambda *a: True)
    monkeypatch.setattr("agents.nix_env.nix_runner_from_env", lambda: object())
    monkeypatch.setattr("agents.nix_env.materialize_flake", lambda *a, **k: None)

    test_file = project / "test_x.py"
    test_file.write_text("def test_ok(): pass\n")
    assert run_pytest_lane_via_nix(spec, project, test_file) is None

    assert not stale.exists()
    assert other_name.is_dir() and suffixed.is_dir() and project.is_dir()
    assert link.is_symlink() and plain_file.is_file()
    assert (outside / "src" / "pkg.py").is_file()


def test_a_new_scratch_with_an_old_mtime_is_kept(tmp_path):
    # copytree copies the checkout's mtime onto the scratch, so mtime is not age.
    fresh = _scratch(tmp_path, "_nixrun-0123456789ab")
    month_ago = time.time() - 30 * 86400
    os.utime(fresh, (month_ago, month_ago))
    from agents.nix_env import _sweep_stale_scratches  # noqa: PLC0415

    _sweep_stale_scratches(tmp_path)

    assert fresh.is_dir()


def test_leftovers_are_swept_without_a_new_lane_run(tmp_path, monkeypatch):
    vol, data, elsewhere = tmp_path / "vol", tmp_path / "data", tmp_path / "elsewhere"
    name = "_nixrun-0123456789ab"
    in_root = _scratch(vol, name)  # a killed regression run
    finished = _scratch(data / "workspaces" / "p" / "specs" / "s", name)
    behind_link = _scratch(elsewhere / "specs" / "s", name)
    (data / "workspaces" / "linked").symlink_to(elsewhere)  # a linked project
    (data / "workspaces" / "q").mkdir()
    (data / "workspaces" / "q" / "specs").symlink_to(elsewhere / "specs")
    behind_spec = _scratch(elsewhere / "one", name)
    (data / "workspaces" / "p" / "specs" / "linked").symlink_to(elsewhere / "one")
    later = time.time() + 49 * 3600
    monkeypatch.setattr("agents.nix_env.time.time", lambda: later)
    from agents.nix_env import sweep_leftover_scratches  # noqa: PLC0415

    sweep_leftover_scratches(vol, data, tmp_path / "missing")

    assert not in_root.exists() and not finished.exists()
    assert behind_link.is_dir() and behind_spec.is_dir()


def test_a_linked_root_or_workspaces_folder_is_not_followed(tmp_path, monkeypatch):
    name = "_nixrun-0123456789ab"
    elsewhere = tmp_path / "elsewhere"
    real = tmp_path / "real"
    in_root = _scratch(real, name)
    in_root_spec = _scratch(real / "workspaces" / "p" / "specs" / "s", name)
    in_spec = _scratch(elsewhere / "p" / "specs" / "s", name)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "workspaces").symlink_to(elsewhere)
    (tmp_path / "linked-root").symlink_to(real)
    later = time.time() + 49 * 3600
    monkeypatch.setattr("agents.nix_env.time.time", lambda: later)
    from agents.nix_env import sweep_leftover_scratches  # noqa: PLC0415

    sweep_leftover_scratches(tmp_path / "data", tmp_path / "linked-root")

    assert in_root.is_dir() and in_root_spec.is_dir() and in_spec.is_dir()


def test_read_only_folders_in_a_scratch_do_not_keep_it(tmp_path, monkeypatch):
    # copytree keeps the checkout's modes, so a scratch can hold read-only folders.
    outside = _scratch(tmp_path, "outside")
    stale = _scratch(tmp_path, "_nixrun-0123456789ab")
    (stale / "src" / "deep").mkdir()
    (stale / "src" / "deep" / "f").write_text("x")
    (stale / "out").symlink_to(outside)
    (stale / "src" / "deep").chmod(0o000)
    (stale / "src").chmod(0o555)
    outside.chmod(0o555)
    later = time.time() + 49 * 3600
    monkeypatch.setattr("agents.nix_env.time.time", lambda: later)
    from agents.nix_env import _sweep_stale_scratches  # noqa: PLC0415

    try:
        _sweep_stale_scratches(tmp_path)

        assert not stale.exists()
        assert outside.stat().st_mode & 0o777 == 0o555
        assert (outside / "src" / "pkg.py").is_file()
    finally:
        outside.chmod(0o755)


def test_a_scratch_younger_than_the_limit_is_kept(tmp_path, monkeypatch):
    young = _scratch(tmp_path, "_nixrun-0123456789ab")
    later = time.time() + 47 * 3600
    monkeypatch.setattr("agents.nix_env.time.time", lambda: later)
    from agents.nix_env import _sweep_stale_scratches  # noqa: PLC0415

    _sweep_stale_scratches(tmp_path)

    assert young.is_dir()


def test_a_missing_folder_and_a_failed_removal_do_not_raise(
    tmp_path, monkeypatch, caplog
):
    from agents.nix_env import _sweep_stale_scratches  # noqa: PLC0415

    _sweep_stale_scratches(tmp_path / "missing")
    stuck = _scratch(tmp_path, "_nixrun-0123456789ab")
    later = time.time() + 49 * 3600
    monkeypatch.setattr("agents.nix_env.time.time", lambda: later)
    monkeypatch.setattr("agents.nix_env.shutil.rmtree", lambda *a, **k: None)

    _sweep_stale_scratches(tmp_path)

    assert stuck.is_dir() and "could not fully remove" in caplog.text


def test_an_unreadable_root_does_not_stop_the_next_one(tmp_path, monkeypatch, caplog):
    from agents import nix_env  # noqa: PLC0415

    swept = []

    def sweep(parent):
        if parent.name == "bad":
            raise PermissionError("no access")
        swept.append(parent.name)

    monkeypatch.setattr(nix_env, "_sweep_stale_scratches", sweep)
    nix_env.sweep_leftover_scratches(tmp_path / "bad", tmp_path / "good")

    assert swept == ["good"] and "could not sweep" in caplog.text


def test_web_server_sweeps_at_start_and_daily(monkeypatch):
    from server import main  # noqa: PLC0415

    calls, sleeps, on_loop = [], [], []

    def fake_sweep(*roots):
        calls.append(roots)
        on_loop.append(threading.current_thread() is threading.main_thread())
        if len(calls) == 1:
            raise RuntimeError("one bad tick must not end the task")

    async def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr("agents.nix_env.sweep_leftover_scratches", fake_sweep)
    monkeypatch.setattr(main.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(
        "server.services.project_workspace_service.workspace_root", lambda: "vol"
    )
    monkeypatch.setattr("agents.liveness_sweep.default_workspace_root", lambda: "data")

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(main._sweep_scratches_daily())

    assert calls == [("vol", "data")] * 2 and sleeps == [86400, 86400]
    assert on_loop == [False, False]


def test_the_lifespan_schedules_the_sweep():
    # Starting the whole app needs a database, so check the wiring in the source.
    from server import main  # noqa: PLC0415

    source = inspect.getsource(main.lifespan)
    assert "create_task(_sweep_scratches_daily())" in source
