#!/usr/bin/env python3
"""Tests for the packed verify workspace round trip (RFC-0017 step 3, TFactory #1159).

The acceptance for #1159 is deliberately written against the ARTIFACTS, not the
Job: a packed run that loses its evidence looks identical, at the Job level, to
one that worked. So every assertion here is on what actually lands in the object
store — exact keys, exact file bytes — and never on a function having been called.

The store is a real ``ArtifactStore`` with an in-memory fake S3 client bolted onto
its lazy ``_s3`` slot, so the vendored key layout, tar packing and traversal
guards are all exercised for real; only the network is fake.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import tarfile
import tempfile
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

import pytest
from agents import completion_outbox as ob
from agents import source_identity, task_lock
from agents import verify_dispatch as vd
from agents import verify_workspace as vw
from agents.tools_pkg.tools.task_control import create_spec_ingest_workspace
from tools.runners.artifact_store import ArtifactStore, StoreConfig

_ENDPOINT = "http://minio.invalid:9000"
_BUCKET = "factory-artifacts"


class _FakeS3:
    """Minimal in-memory stand-in for the boto3 S3 client surface used here."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put_object(self, *, Bucket: str, Key: str, Body: bytes, **_extra: Any) -> None:  # noqa: N803 - boto3 kwarg names
        assert Bucket == _BUCKET
        self.objects[Key] = Body

    def get_object(self, *, Bucket: str, Key: str) -> dict[str, io.BytesIO]:  # noqa: N803 - boto3 kwarg names
        assert Bucket == _BUCKET
        return {"Body": io.BytesIO(self.objects[Key])}


@pytest.fixture
def fake_s3(monkeypatch: pytest.MonkeyPatch) -> _FakeS3:
    """Point ``_open_store`` at one shared in-memory bucket."""
    s3 = _FakeS3()

    def _open() -> tuple[ArtifactStore, StoreConfig]:
        cfg = StoreConfig(
            endpoint=_ENDPOINT,
            bucket=_BUCKET,
            access_key="k",
            secret_key="s",
            region="us-east-1",
        )
        store = ArtifactStore(cfg)
        store._s3 = s3  # noqa: SLF001 - inject the transport, keep the real layout
        return store, cfg

    monkeypatch.setattr(vw, "_open_store", _open)
    return s3


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def _members(blob: bytes) -> set[str]:
    with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
        return set(tar.getnames())


@pytest.fixture
def data_root(tmp_path: Path) -> Path:
    """A miniature of the real layout: a spec tree whose ``.worktree`` is a LINKED
    worktree of a base clone that sits beside it, not under it."""
    root = tmp_path / "data"
    clone = root / "workspaces" / "demo-repo"
    spec = root / "workspaces" / "proj-1" / "specs" / "spec-7"
    _write(clone / ".git" / "worktrees" / "spec-7" / "gitdir", "x\n")
    _write(clone / "src" / "app.py", "print('sut')\n")
    _write(spec / "status.json", '{"status": "planned"}\n')
    _write(spec / ".worktree" / "test_thing.py", "def test_x():\n    assert True\n")
    _write(
        spec / ".worktree" / ".git",
        f"gitdir: {clone / '.git' / 'worktrees' / 'spec-7'}\n",
    )
    return root


def test_pack_carries_the_spec_tree_and_its_base_clone(
    fake_s3: _FakeS3, data_root: Path
) -> None:
    """The clone is a SIBLING of the spec tree, so packing the spec alone would
    ship a worktree whose ``.git`` pointer resolves to nothing."""
    spec = data_root / "workspaces" / "proj-1" / "specs" / "spec-7"
    uri = vw.pack_for_dispatch(
        spec_dir=spec,
        project_dir=spec / ".worktree",
        data_root=str(data_root),
        job_id="job-1",
        correlation_key=42,
    )
    assert uri == (f"s3://{_BUCKET}/tfactory/42/job-1/workspace/workspace.tar.gz")
    names = _members(fake_s3.objects["tfactory/42/job-1/workspace/workspace.tar.gz"])
    assert "workspaces/proj-1/specs/spec-7/status.json" in names
    assert "workspaces/proj-1/specs/spec-7/.worktree/test_thing.py" in names
    assert "workspaces/demo-repo/src/app.py" in names


@pytest.fixture
def in_request(data_root: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A run a portal request started keeps that request's file guard (#1988)."""
    assert data_root.is_dir()  # written before the guard is on
    web = Path(__file__).resolve().parents[1] / "apps" / "web-server"
    monkeypatch.syspath_prepend(str(web))
    from server import fs_guard  # noqa: PLC0415 - path set above

    token = fs_guard._IN_REQUEST.set({})  # noqa: SLF001 - what the middleware does
    yield
    fs_guard._IN_REQUEST.reset(token)  # noqa: SLF001


@pytest.mark.usefixtures("in_request")
def test_a_run_started_by_a_request_is_packed_and_unpacked(
    fake_s3: _FakeS3, data_root: Path
) -> None:
    from tools.runners.artifact_store import unpack_workspace  # noqa: PLC0415

    spec = data_root / "workspaces" / "proj-1" / "specs" / "spec-7"
    uri = vw.pack_for_dispatch(
        spec_dir=spec,
        project_dir=spec / ".worktree",
        data_root=str(data_root),
        job_id="job-1",
        correlation_key=42,
    )
    assert uri is not None
    rel = "workspaces/proj-1/specs/spec-7/.worktree/.git"
    assert rel in _members(next(iter(fake_s3.objects.values())))

    opened = vw._open_store()  # noqa: SLF001
    assert opened is not None
    with tempfile.TemporaryDirectory(prefix="tf-restore-") as tmp:
        unpack_workspace(opened[0], uri, tmp)
        assert (Path(tmp) / rel).is_file()


@pytest.mark.usefixtures("in_request")
@pytest.mark.parametrize("name", ["tf-pack", "other-tf-pack-1", "tf-pack-1"])
def test_git_files_elsewhere_stay_refused(
    data_root: Path, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the server's own temporary folders; a link inside one does not help."""
    config = data_root / "workspaces" / "demo-repo" / ".git" / "config"
    with pytest.raises(PermissionError):
        config.write_text("[core]\n")
    temp = data_root / "tmp"
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    made = temp / name
    made.mkdir(parents=True)
    if name == "tf-pack-1":
        (made / "ws").symlink_to(config.parent.parent)
        target = made / "ws" / ".git" / "config"
    else:
        target = made / ".git"
    with pytest.raises(PermissionError):
        target.write_text("[core]\n")


def test_pack_returns_none_without_an_object_store(
    monkeypatch: pytest.MonkeyPatch, data_root: Path
) -> None:
    """No endpoint returns None so dispatch can fail the verify."""
    monkeypatch.setattr(vw, "_open_store", lambda: None)
    spec = data_root / "workspaces" / "proj-1" / "specs" / "spec-7"
    assert (
        vw.pack_for_dispatch(
            spec_dir=spec,
            project_dir=spec / ".worktree",
            data_root=str(data_root),
            job_id="job-1",
        )
        is None
    )


def test_round_trip_carries_evidence_produced_inside_the_job(
    fake_s3: _FakeS3, data_root: Path, tmp_path: Path
) -> None:
    """Pack -> unpack into a fresh 'emptyDir' -> write evidence there -> push back
    -> unpack again. The evidence must be in the object the second unpack reads,
    with its exact bytes. This is the whole point of #1159."""
    spec = data_root / "workspaces" / "proj-1" / "specs" / "spec-7"
    uri = vw.pack_for_dispatch(
        spec_dir=spec,
        project_dir=spec / ".worktree",
        data_root=str(data_root),
        job_id="job-1",
        correlation_key=42,
    )
    assert uri is not None

    # The Job: an empty node-local dir, seeded only from the packed URI.
    workdir = tmp_path / "work"
    assert vw.restore_workspace(uri=uri, root=str(workdir)) == workdir
    in_job_spec = workdir / "workspaces" / "proj-1" / "specs" / "spec-7"
    assert in_job_spec.joinpath("status.json").read_text() == '{"status": "planned"}\n'

    # ...which then produces the evidence the verdict is made of.
    _write(in_job_spec / "status.json", '{"status": "triaged"}\n')
    _write(in_job_spec / "findings" / "verdicts.json", '[{"ac": 1, "pass": true}]')
    _write(in_job_spec / ".worktree" / "shots" / "login.png", "PNG-BYTES")
    vw.push_back_workspace(root=workdir, job_id="job-1", correlation_key=42)

    # The control plane's view afterwards: only what survived the pod.
    restored = tmp_path / "restored"
    vw.restore_workspace(uri=uri, root=str(restored))
    out = restored / "workspaces" / "proj-1" / "specs" / "spec-7"
    assert out.joinpath("status.json").read_text() == '{"status": "triaged"}\n'
    assert (
        out.joinpath("findings", "verdicts.json").read_text()
        == '[{"ac": 1, "pass": true}]'
    )
    assert out.joinpath(".worktree", "shots", "login.png").read_text() == "PNG-BYTES"


def test_restore_raises_when_the_workspace_cannot_be_fetched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A packed Job that cannot fetch its workspace must not verify an empty tree."""
    monkeypatch.setattr(vw, "_open_store", lambda: None)
    with pytest.raises(RuntimeError, match="S3_ENDPOINT"):
        vw.restore_workspace(uri="s3://b/k", root=str(tmp_path))


def test_push_back_raises_rather_than_dropping_evidence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fail-open here would be the silent data loss the whole change is about."""
    monkeypatch.setattr(vw, "_open_store", lambda: None)
    with pytest.raises(RuntimeError, match="pushed back"):
        vw.push_back_workspace(root=tmp_path, job_id="job-1")


# -- the dispatch side: the URI must actually reach the Job -------------------


def _verify_manifest(**kw: Any) -> dict[str, Any]:
    from agents.verify_dispatch import VerifyJobConfig, build_verify_job_manifest

    kw.setdefault("workspace_uri", f"s3://{_BUCKET}/workspace.tar.gz")
    cfg = VerifyJobConfig(
        job_id="job-1",
        image="ghcr.io/x/tfactory:1",
        spec_subpath="workspaces/proj-1/specs/spec-7",
        project_subpath="workspaces/proj-1/specs/spec-7/.worktree",
        nix_develop=False,
        **kw,
    )
    return build_verify_job_manifest(cfg)


def _pod(manifest: dict[str, Any]) -> dict[str, Any]:
    pod: dict[str, Any] = manifest["spec"]["template"]["spec"]
    return pod


def _env(manifest: dict[str, Any]) -> dict[str, str]:
    return {
        e["name"]: e.get("value", "")
        for e in _pod(manifest)["containers"][0].get("env", [])
    }


def test_packed_verify_job_takes_no_pvc_and_learns_where_to_unpack() -> None:
    uri = f"s3://{_BUCKET}/tfactory/42/job-1/workspace/workspace.tar.gz"
    manifest = _verify_manifest(workspace_uri=uri)
    repo = next(v for v in _pod(manifest)["volumes"] if v["name"] == "repo")
    # Packed workspaces are mounted from emptyDir.
    assert "persistentVolumeClaim" not in repo
    assert repo["emptyDir"] == {}
    env = _env(manifest)
    assert env["WORKSPACE_URI"] == uri
    # Without the root the pipeline cannot know where the absolute --spec path
    # lives, so it would unpack nowhere and verify an empty tree.
    assert env["WORKSPACE_ROOT"] == "/work"


# -- the entrypoint: the Job must actually round-trip its own workspace --------


def _pack(data_root: Path, job_id: str = "job-1") -> str:
    spec = data_root / "workspaces" / "proj-1" / "specs" / "spec-7"
    uri = vw.pack_for_dispatch(
        spec_dir=spec,
        project_dir=spec / ".worktree",
        data_root=str(data_root),
        job_id=job_id,
        correlation_key=42,
    )
    assert uri is not None
    return uri


def _lifecycle_of(row: dict[str, Any]) -> str:
    """The canonical state the durable store WILL record for this row.

    Loaded straight off disk because the sibling web-server app is not on the
    backend tests' sys.path; using the real mapper (rather than restating its
    rules here) is what makes these assertions about the verdict a reader of the
    control plane actually sees, not about the kwargs we happened to pass.
    """
    import importlib.util  # noqa: PLC0415 - lazy; only this helper needs it

    src = (
        Path(__file__).parent.parent
        / "apps/web-server/server/services/job_state_status.py"
    )
    spec = importlib.util.spec_from_file_location("_jss_status_for_test", src)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return str(
        mod.to_lifecycle_state(
            row.get("service_status"), has_verdict=bool(row.get("has_verdict"))
        )
    )


@pytest.fixture
def durable_rows(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Capture what ``_record_terminal`` writes to the durable job-state store.

    The real ``_record_terminal`` runs — only the sibling app's store module is
    stubbed — so the classification under test (#1243: a lost workspace must not
    leave a ``done`` row) is the module's own, not the test's.
    """
    import sys  # noqa: PLC0415 - lazy; fixture-local
    import types  # noqa: PLC0415 - lazy; fixture-local

    rows: list[dict[str, Any]] = []

    async def _record_terminal(job_id: str, **kw: Any) -> None:
        rows.append({"job_id": job_id, **kw})

    server = types.ModuleType("server")
    services = types.ModuleType("server.services")
    jss = types.ModuleType("server.services.job_state_store")
    jss.record_terminal = _record_terminal  # type: ignore[attr-defined]
    services.job_state_store = jss  # type: ignore[attr-defined]
    server.services = services  # type: ignore[attr-defined]
    for name, mod in (
        ("server", server),
        ("server.services", services),
        ("server.services.job_state_store", jss),
    ):
        monkeypatch.setitem(sys.modules, name, mod)
    return rows


def _run_pipeline_main(
    monkeypatch: pytest.MonkeyPatch,
    *,
    uri: str,
    workdir: Path,
    on_run: Any,
    record: Any = None,
) -> int:
    """Drive ``verify_pipeline.main`` on the packed path with the stages stubbed."""
    from agents import verify_pipeline as vp

    async def _fake_pipeline(spec_dir: Path, _project_dir: Path, **_kw: Any) -> Any:
        on_run(spec_dir)
        return True, "triaged"

    async def _fake_record(*_a: Any, **_kw: Any) -> None:
        return None

    monkeypatch.setattr(vp, "run_verify_pipeline", _fake_pipeline)
    if record is None:
        monkeypatch.setattr(vp, "_record_terminal", _fake_record)
    monkeypatch.setattr(vp, "repair_linked_worktree", lambda _p: None)
    monkeypatch.setenv(vw.ENV_WORKSPACE_URI, uri)
    monkeypatch.setenv(vw.ENV_WORKSPACE_ROOT, str(workdir))
    spec = workdir / "workspaces" / "proj-1" / "specs" / "spec-7"
    argv = ["--spec", str(spec), "--project", str(spec / ".worktree")]
    argv += ["--job-id", "job-1", "--correlation-key", "42"]
    return vp.main(argv)


def test_pipeline_main_unpacks_then_pushes_the_evidence_back(
    monkeypatch: pytest.MonkeyPatch, fake_s3: _FakeS3, data_root: Path, tmp_path: Path
) -> None:
    """The whole #1159 contract through the real entrypoint: the Job starts from an
    empty dir, and what it wrote there is in the object store once it exits."""
    uri = _pack(data_root)
    workdir = tmp_path / "emptydir"

    def _produce_evidence(spec_dir: Path) -> None:
        # The stages only ever see what the unpack put on disk.
        assert (spec_dir / ".worktree" / "test_thing.py").is_file()
        _write(spec_dir / "findings" / "evidence" / "shot.png", "PNG")
        _write(spec_dir / "status.json", '{"status": "triaged"}')

    rc = _run_pipeline_main(
        monkeypatch, uri=uri, workdir=workdir, on_run=_produce_evidence
    )
    assert rc == 0

    # The pod is gone; only the object survives.
    restored = tmp_path / "after"
    vw.restore_workspace(uri=uri, root=str(restored))
    out = restored / "workspaces" / "proj-1" / "specs" / "spec-7"
    assert out.joinpath("findings", "evidence", "shot.png").read_text() == "PNG"
    assert out.joinpath("status.json").read_text() == '{"status": "triaged"}'


def test_pipeline_main_fails_the_job_when_evidence_cannot_be_pushed_back(
    monkeypatch: pytest.MonkeyPatch, fake_s3: _FakeS3, data_root: Path, tmp_path: Path
) -> None:
    """A green Job with no evidence is the outcome this issue exists to prevent."""
    uri = _pack(data_root)

    def _boom(**_kw: Any) -> str:
        raise RuntimeError("minio down")

    monkeypatch.setattr(vw, "push_back_workspace", _boom)
    rc = _run_pipeline_main(
        monkeypatch, uri=uri, workdir=tmp_path / "emptydir", on_run=lambda _s: None
    )
    assert rc == 1


# -- #1243: the DURABLE verdict, not just the pod's exit code ------------------


def test_failed_push_back_makes_the_durable_verdict_stuck(
    monkeypatch: pytest.MonkeyPatch,
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    durable_rows: list[dict[str, Any]],
) -> None:
    """The row the control plane reads must NOT say done.

    Exiting non-zero was already true before #1243 and was not enough:
    ``reconcile_and_reap_once`` short-circuits on "a terminal row the Job wrote
    wins" and never probes the Job, so a ``done`` row written before the
    push-back is the final word. The verdict itself has to carry the loss.
    """
    uri = _pack(data_root)

    def _boom(**_kw: Any) -> str:
        raise RuntimeError("minio down")

    monkeypatch.setattr(vw, "push_back_workspace", _boom)
    rc = _run_pipeline_main(
        monkeypatch,
        uri=uri,
        workdir=tmp_path / "emptydir",
        on_run=lambda _s: None,
        record=True,
    )

    assert rc == 1
    assert len(durable_rows) == 1, durable_rows
    row = durable_rows[0]
    assert row["has_verdict"] is False
    assert "minio down" in str(row["error"])
    assert _lifecycle_of(row) == "stuck"


def test_successful_push_back_still_records_the_real_verdict(
    monkeypatch: pytest.MonkeyPatch,
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    durable_rows: list[dict[str, Any]],
) -> None:
    """The mutation's control: with the push-back working the row stays done."""
    rc = _run_pipeline_main(
        monkeypatch,
        uri=_pack(data_root),
        workdir=tmp_path / "emptydir",
        on_run=lambda _s: None,
        record=True,
    )

    assert rc == 0
    assert durable_rows[0]["has_verdict"] is True
    assert durable_rows[0]["error"] is None
    assert _lifecycle_of(durable_rows[0]) == "done"


def test_failed_restore_still_writes_a_terminal_row(
    monkeypatch: pytest.MonkeyPatch,
    fake_s3: _FakeS3,
    tmp_path: Path,
    durable_rows: list[dict[str, Any]],
) -> None:
    """A restore that raises used to leave NO row at all — the pod just died.

    The row must also not be an active state: an empty status maps to ``queued``,
    which would keep holding an RFC-0016 admission slot forever.
    """
    from agents import verify_pipeline as vp

    def _boom(**_kw: Any) -> Path:
        raise RuntimeError("store unreachable")

    monkeypatch.setattr(vw, "restore_workspace", _boom)
    monkeypatch.setattr(vp, "repair_linked_worktree", lambda _p: None)
    monkeypatch.setenv(vw.ENV_WORKSPACE_URI, "s3://b/k")
    monkeypatch.setenv(vw.ENV_WORKSPACE_ROOT, str(tmp_path / "emptydir"))

    rc = vp.main(
        [
            "--spec",
            str(tmp_path / "spec"),
            "--project",
            str(tmp_path / "spec" / ".worktree"),
            "--job-id",
            "job-1",
        ]
    )

    assert rc == 1
    assert len(durable_rows) == 1, durable_rows
    row = durable_rows[0]
    assert "store unreachable" in str(row["error"])
    assert _lifecycle_of(row) not in ("queued", "running", "done")


# ─── #1160: the control plane restores what a packed Job pushed back ──────────
#
# Until this, nothing on the control plane read the pushed-back object, so every
# PVC reader (portal, handback, liveness, lane_progress) saw the spec as it was
# BEFORE dispatch. Three traps shape the restore: dispatch and push-back share one
# object key (a Job that died leaves the pre-dispatch archive), the archive carries
# the worktree and the shared base clone, and the worktree sits INSIDE the spec
# dir. Every test asserts on files, not on calls.

_SPEC_REL = Path("workspaces/proj-1/specs/spec-7")


def _job_runs(
    tmp_path: Path,
    uri: str,
    *,
    push_back: bool = True,
    job_id: str = "job-1",
    marker_job_id: str | None = None,
    status: str | None = '{"status": "triaged"}\n',
    source: dict[str, Any] | None = None,
    ceiling_reason: str | None = None,
) -> None:
    """Simulate the verify Job: unpack, produce evidence, mark, push back."""
    workdir = tmp_path / "job-emptydir"
    vw.restore_workspace(uri=uri, root=str(workdir))
    spec = workdir / _SPEC_REL
    if status is None:
        (spec / "status.json").unlink()
    else:
        _write(spec / "status.json", status)
    _write(spec / "findings" / "verdicts.json", '[{"ac": 1, "pass": true}]')
    if source is not None:
        _write(spec / "context" / "source.json", json.dumps(source))
    # The Job also touches the worktree and the base clone — neither may come back.
    _write(spec / ".worktree" / "test_thing.py", "JOB-EDITED\n")
    _write(spec / ".worktree" / ".git", "gitdir: /job/private/path\n")
    _write(workdir / "workspaces" / "demo-repo" / "src" / "app.py", "JOB-EDITED\n")
    if push_back:
        vw.mark_pushed_back(spec, marker_job_id or job_id, ceiling_reason)
        vw.push_back_workspace(root=workdir, job_id=job_id, correlation_key=42)


def _restore(data_root: Path, uri: str, **kw: Any) -> bool | None:
    spec = data_root / _SPEC_REL
    job_id = kw.pop("job_id", "job-1")
    return vw.restore_spec_from_workspace(
        expected_ref=_worker_ref(data_root, uri, job_id),
        spec_dir=spec,
        project_dir=spec / ".worktree",
        job_id=job_id,
        uri=uri,
        data_root=str(data_root),
        **kw,
    )


def _sentinel(data_root: Path) -> dict[str, Any] | None:
    import json  # noqa: PLC0415 - test-local

    p = data_root / _SPEC_REL / vw.RESTORED_SENTINEL
    return json.loads(p.read_text()) if p.is_file() else None


def test_restore_brings_back_the_jobs_spec_tree(
    fake_s3: _FakeS3, data_root: Path, tmp_path: Path
) -> None:
    uri = _pack(data_root)
    _job_runs(tmp_path, uri)

    assert _restore(data_root, uri) is True

    spec = data_root / _SPEC_REL
    assert spec.joinpath("status.json").read_text() == '{"status": "triaged"}\n'
    assert spec.joinpath("findings", "verdicts.json").read_text() == (
        '[{"ac": 1, "pass": true}]'
    )
    assert (_sentinel(data_root) or {}).get("restored") is True
    # The marker is proof about ONE archive; it must not land on the PVC, where
    # the next dispatch would pack it and vouch for a Job that never pushed back.
    assert not spec.joinpath(vw.PUSHED_BACK_MARKER).exists()


def test_restore_drops_what_the_jobs_evaluation_removed(
    fake_s3: _FakeS3, data_root: Path, tmp_path: Path
) -> None:
    """The copy only adds files, so an old one would count again (#2095)."""
    spec = data_root / _SPEC_REL
    _write(spec / "findings" / "runs" / "t1" / "coverage.xml", "the Job's")
    uri = _pack(data_root)
    _job_runs(tmp_path, uri)
    old = ("criterion_conflict.json", "runs/t1/old.xml", "runs/t2/coverage.xml")
    for name in (*old, "test_change_guard.json"):
        _write(spec / "findings" / name, "old")

    assert _restore(data_root, uri) is True

    assert [n for n in old if (spec / "findings" / n).exists()] == []
    assert (spec / "findings" / "runs" / "t1" / "coverage.xml").is_file()
    assert (spec / "findings" / "test_change_guard.json").is_file()


def test_restore_drops_verdicts_the_job_does_not_have(
    fake_s3: _FakeS3, data_root: Path, tmp_path: Path
) -> None:
    """A Job that stopped early must not leave the last run's verdicts (#1866)."""
    from agents.evaluation_files import drop_missing

    write = data_root / _SPEC_REL / "findings" / "verdicts.json"
    _write(write, "old")
    drop_missing(tmp_path, data_root / _SPEC_REL)
    assert not write.exists()


def test_restore_never_touches_the_worktree_or_the_base_clone(
    fake_s3: _FakeS3, data_root: Path, tmp_path: Path
) -> None:
    """The worktree sits INSIDE the spec dir and the base clone is shared by every
    spec; restoring one Job's copy of either would corrupt them."""
    spec = data_root / _SPEC_REL
    before = {
        p: p.read_bytes()
        for p in (
            spec / ".worktree" / "test_thing.py",
            spec / ".worktree" / ".git",
            data_root / "workspaces" / "demo-repo" / "src" / "app.py",
        )
    }
    uri = _pack(data_root)
    _job_runs(tmp_path, uri)

    assert _restore(data_root, uri) is True

    assert {p: p.read_bytes() for p in before} == before


def test_no_push_back_restores_nothing(
    fake_s3: _FakeS3, data_root: Path, tmp_path: Path
) -> None:
    """The Job died before pushing back, so the object is still the PRE-dispatch
    pack. Restoring it would overwrite the reaper's `stuck` with `planned`."""
    uri = _pack(data_root)
    _job_runs(tmp_path, uri, push_back=False)
    spec = data_root / _SPEC_REL
    _write(spec / "status.json", '{"status": "stuck"}\n')  # the reaper's write

    assert _restore(data_root, uri) is False

    assert spec.joinpath("status.json").read_text() == '{"status": "stuck"}\n'
    s = _sentinel(data_root) or {}
    assert s.get("restored") is False
    assert "no push-back" in s.get("reason", "")


def test_a_marker_from_another_job_is_not_trusted(
    fake_s3: _FakeS3, data_root: Path, tmp_path: Path
) -> None:
    """A stale marker (an earlier run's, packed along with the spec dir) must not
    vouch for this Job's archive."""
    uri = _pack(data_root)
    _job_runs(tmp_path, uri, marker_job_id="some-earlier-job")
    spec = data_root / _SPEC_REL
    _write(spec / "status.json", '{"status": "stuck"}\n')

    assert _restore(data_root, uri) is False
    assert spec.joinpath("status.json").read_text() == '{"status": "stuck"}\n'


def test_a_fetch_failure_retries_then_gives_up_visibly(
    fake_s3: _FakeS3, data_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never swallowed: no sentinel while retrying, so the next tick tries again;
    a permanently broken object ends visible, not retried forever."""
    monkeypatch.setenv(vw.ENV_RESTORE_MAX_ATTEMPTS, "3")
    missing = f"s3://{_BUCKET}/tfactory/42/job-1/workspace/workspace.tar.gz"
    for _ in range(2):
        assert _restore(data_root, missing) is None
        assert _sentinel(data_root) is None
    assert _restore(data_root, missing) is False
    s = _sentinel(data_root) or {}
    assert s.get("restored") is False
    assert s.get("error")


def test_restore_is_idempotent(
    fake_s3: _FakeS3, data_root: Path, tmp_path: Path
) -> None:
    uri = _pack(data_root)
    _job_runs(tmp_path, uri)
    assert _restore(data_root, uri) is True
    spec = data_root / _SPEC_REL
    _write(spec / "status.json", '{"status": "triaged", "later": true}\n')
    # Already restored: a second pass must not clobber later writes.
    assert _restore(data_root, uri) is True
    assert "later" in spec.joinpath("status.json").read_text()


def test_a_rerun_is_not_blocked_by_the_previous_jobs_sentinel(
    fake_s3: _FakeS3, data_root: Path, tmp_path: Path
) -> None:
    """The sentinel lives in the spec dir, which outlives the Job. A rerun of the
    same spec is a new Job; an earlier job's sentinel must not skip it."""
    import json  # noqa: PLC0415 - test-local

    spec = data_root / _SPEC_REL
    (spec / vw.RESTORED_SENTINEL).write_text(
        json.dumps({"restored": True, "job_id": "job-0"})
    )
    uri = _pack(data_root)
    _job_runs(tmp_path, uri)

    assert _restore(data_root, uri) is True
    assert spec.joinpath("status.json").read_text() == '{"status": "triaged"}\n'
    assert (_sentinel(data_root) or {}).get("job_id") == "job-1"


def test_the_pipeline_marks_before_it_pushes_back(
    monkeypatch: pytest.MonkeyPatch, fake_s3: _FakeS3, data_root: Path, tmp_path: Path
) -> None:
    """Through the real Job entrypoint: the pushed-back object carries the marker
    for this job, so the control plane will trust it."""
    import json  # noqa: PLC0415 - test-local

    uri = _pack(data_root)
    rc = _run_pipeline_main(
        monkeypatch, uri=uri, workdir=tmp_path / "emptydir", on_run=lambda _s: None
    )
    assert rc == 0
    after = tmp_path / "after"
    vw.restore_workspace(uri=uri, root=str(after))
    marker = after / _SPEC_REL / vw.PUSHED_BACK_MARKER
    assert json.loads(marker.read_text())["job_id"] == "job-1"


# ─── the sweep: which specs get restored, and when ───────────────────────────


class _Rows:
    """Just the ``get`` the sweep needs from the durable job-state store."""

    def __init__(self, rows: dict[str, dict[str, Any]], fail: bool = False) -> None:
        self.rows = rows
        self.fail = fail

    async def get(self, job_id: str) -> dict[str, Any] | None:
        if self.fail:
            raise RuntimeError("store down")
        return self.rows.get(job_id)


@pytest.mark.parametrize("job_dispatch_id", [None, "new", "old"])
def test_a_push_back_is_restored_only_for_the_current_attempt(
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    job_dispatch_id: str | None,
) -> None:
    # Unset is a Job on an older image: accepted.
    if job_dispatch_id is None:
        monkeypatch.delenv("TFACTORY_DISPATCH_ID", raising=False)
    else:
        monkeypatch.setenv("TFACTORY_DISPATCH_ID", job_dispatch_id)
    spec = data_root / _SPEC_REL
    uri = _pack(data_root)
    ref = dict(_worker_ref(data_root, uri), dispatch_id="new")
    vd._record_spec_worker_ref(spec, ref)
    _job_runs(tmp_path, uri)

    restored = vw.restore_spec_from_workspace(
        spec_dir=spec,
        project_dir=spec / ".worktree",
        job_id="job-1",
        uri=uri,
        data_root=str(data_root),
        expected_ref=ref,
    )

    refused = job_dispatch_id == "old"
    assert restored is not refused
    expected = "planned" if refused else "triaged"
    assert (spec / "status.json").read_text() == f'{{"status": "{expected}"}}\n'
    sentinel = _sentinel(data_root)
    assert sentinel["restored"] is not refused
    if refused:
        assert sentinel["reason"]


def _worker_ref(
    data_root: Path, uri: str | None, job_id: str = "job-1"
) -> dict[str, Any]:
    spec = data_root / _SPEC_REL
    ref: dict[str, Any] = {"kind": "k8s-job", "job_id": job_id, "spec_dir": str(spec)}
    if uri is not None:
        ref |= {"workspace_uri": uri, "project_dir": str(spec / ".worktree")}
    vd._record_spec_worker_ref(spec, ref)
    return ref


def _packed_rows(ref: dict[str, Any], lifecycle: str = "done") -> _Rows:
    # Older rows carry the spec and archive locations under their original ID.
    owner = {key: ref[key] for key in ("spec_dir", "workspace_uri")}
    return _Rows({ref["job_id"]: {"lifecycle_state": lifecycle, "worker_ref": owner}})


def _sweep(data_root: Path, rows: _Rows, *, publish: bool = False) -> int:
    return asyncio.run(
        vd.restore_packed_workspaces_once(
            rows, str(data_root), publish_completion=publish
        )
    )


def test_sweep_restores_a_terminal_packed_spec(
    fake_s3: _FakeS3, data_root: Path, tmp_path: Path
) -> None:
    uri = _pack(data_root)
    _job_runs(tmp_path, uri)
    ref = _worker_ref(data_root, uri)

    assert _sweep(data_root, _packed_rows(ref)) == 1
    status = (data_root / _SPEC_REL / "status.json").read_text()
    assert status == '{"status": "triaged"}\n'


def test_sweep_leaves_a_running_job_alone(
    fake_s3: _FakeS3, data_root: Path, tmp_path: Path
) -> None:
    uri = _pack(data_root)
    _job_runs(tmp_path, uri)
    ref = _worker_ref(data_root, uri)

    assert _sweep(data_root, _packed_rows(ref, "running")) == 0
    assert _sentinel(data_root) is None
    status = (data_root / _SPEC_REL / "status.json").read_text()
    assert status == '{"status": "planned"}\n'


def test_sweep_never_raises(fake_s3: _FakeS3, data_root: Path) -> None:
    _worker_ref(data_root, f"s3://{_BUCKET}/x")
    assert _sweep(data_root, _Rows({}, fail=True)) == 0


@pytest.fixture
def packed_completion(monkeypatch: pytest.MonkeyPatch, data_root: Path) -> Path:
    monkeypatch.setenv("TFACTORY_COMPLETION_WEBHOOK", "https://sink.invalid/events")
    monkeypatch.setenv("APP_API_TOKEN", "shared-test-token")
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(data_root))
    monkeypatch.delenv("TFACTORY_COMPLETION_OUTBOX", raising=False)

    def unreachable(*_: Any, **__: Any) -> Any:
        raise OSError("no network in tests")

    monkeypatch.setattr("urllib.request.urlopen", unreachable)
    return data_root / "outbox"


@pytest.mark.parametrize(
    "mismatch", ["missing", "local_spec_dir", "spec_dir", "workspace_uri"]
)
def test_sweep_leaves_a_mismatched_terminal_row_pending(
    fake_s3, data_root, tmp_path, packed_completion, caplog, mismatch
):
    spec = data_root / _SPEC_REL
    uri = _pack(data_root)
    _job_runs(tmp_path, uri, status=json.dumps(_TERMINAL))
    ref = _worker_ref(data_root, uri)
    rows = _packed_rows(ref)
    row = rows.rows[ref["job_id"]]
    if mismatch == "missing":
        del row["worker_ref"]
    elif mismatch == "local_spec_dir":
        del ref["spec_dir"]
        del row["worker_ref"]["spec_dir"]
        vd._record_spec_worker_ref(spec, ref)
    elif mismatch == "spec_dir":
        # Historical bare IDs could share the same archive URI across projects.
        row["worker_ref"]["spec_dir"] = str(
            data_root / "workspaces" / "foreign" / "specs" / spec.name
        )
    else:
        row["worker_ref"]["workspace_uri"] = "s3://foreign/workspace.tar.gz"

    assert _sweep(data_root, rows, publish=True) == 0
    assert "durable worker ownership mismatch" in caplog.text
    assert (spec / "status.json").read_text() == '{"status": "planned"}\n'
    assert _sentinel(data_root) is None
    assert not (spec / vw._RESTORE_ATTEMPTS).exists()
    assert ob.pending(packed_completion) == []


_EVENT_TIME = "2026-11-28T08:00:00+00:00"
_TERMINAL = {
    "status": "triaged",
    "updated_at": _EVENT_TIME,
    "task_id": "spec-task-7",
    "verdicts_count": 1,
    "accepted_count": 1,
}


def test_a_pending_completion_keeps_the_id_it_was_saved_with(
    fake_s3, data_root, tmp_path, packed_completion
):
    spec = data_root / _SPEC_REL
    uri = _pack(data_root)
    _job_runs(tmp_path, uri, status=json.dumps(_TERMINAL))
    ref = dict(_worker_ref(data_root, uri), dispatch_id="new")
    vd._record_spec_worker_ref(spec, ref)
    old_id = str(uuid5(NAMESPACE_URL, "/tfactory/verify-jobs/job-1"))
    _write(
        data_root / vd._PACKED_COMPLETIONS / _SPEC_REL / f"{old_id}.json",
        json.dumps(
            {
                "job_id": "job-1",
                "worker_ref": ref,
                "files": 1,
                "event": {"id": old_id},
            }
        ),
    )

    _sweep(data_root, _packed_rows(ref), publish=True)

    assert [e.id for e in ob.pending(packed_completion)] == [old_id]
    assert _sentinel(data_root)["restored"] is True


def test_sweep_relays_the_archived_receipt_with_web_auth(
    fake_s3, data_root, tmp_path, packed_completion, monkeypatch
):
    spec = data_root / _SPEC_REL
    _write(spec / "context" / "source.json", '{"correlation_key": "owner/repo#3939"}')
    uri = _pack(data_root)
    usage = {"input_tokens": 12, "output_tokens": 7, "cost_usd": 0.25}
    _job_runs(tmp_path, uri, status=json.dumps({**_TERMINAL, "usage": usage}))
    ref = _worker_ref(data_root, uri)

    copy = vw._copy_spec_tree

    def copy_then_change_pvc(src, dst, skip):
        copied = copy(src, dst, skip)
        _write(dst / "context" / "source.json", '{"correlation_key": "a-newer-run"}')
        _write(dst / "status.json", '{"status": "failed", "task_id": "other"}')
        return copied

    monkeypatch.setattr(vw, "_copy_spec_tree", copy_then_change_pvc)
    assert _sweep(data_root, _packed_rows(ref), publish=True) == 1
    (entry,) = ob.pending(packed_completion)
    # A ref without dispatch_id keeps the id it had before #1823.
    assert entry.id == str(uuid5(NAMESPACE_URL, "/tfactory/verify-jobs/job-1"))
    assert entry.envelope["task_id"] == "spec-task-7"
    assert entry.envelope["time"] == _EVENT_TIME
    assert entry.envelope["correlation_key"] == "owner/repo#3939"
    assert entry.envelope["outcome"] == "success"
    assert entry.envelope["usage"]["total_tokens"] == 19
    assert entry.envelope["usage"]["cost_usd"] == 0.25

    class SinkResponse:
        status = 202

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

    requests = []

    def accept(request, *, timeout):
        requests.append(request)
        assert timeout > 0
        return SinkResponse()

    monkeypatch.setattr("urllib.request.urlopen", accept)
    assert ob.relay_once().delivered == 1
    (request,) = requests
    assert request.full_url == "https://sink.invalid/events"
    assert request.get_header("Authorization") == "Bearer shared-test-token"
    assert request.get_header("Idempotency-key") == entry.id
    assert json.loads(request.data) == entry.envelope


@pytest.mark.parametrize(
    ("archive_status", "push_back", "marker_job_id"),
    [
        (None, True, None),
        ("{broken", True, None),
        ('{"status":"evaluating"}', True, None),
        (json.dumps({**_TERMINAL, "updated_at": "invalid"}), True, None),
        (json.dumps(_TERMINAL), False, None),
        (json.dumps(_TERMINAL), True, "wrong-job"),
    ],
)
def test_sweep_refuses_invalid_archive_evidence(
    fake_s3,
    data_root,
    tmp_path,
    packed_completion,
    archive_status,
    push_back,
    marker_job_id,
):
    uri = _pack(data_root)
    _job_runs(
        tmp_path,
        uri,
        status=archive_status,
        push_back=push_back,
        marker_job_id=marker_job_id,
    )
    ref = _worker_ref(data_root, uri)
    assert _sweep(data_root, _packed_rows(ref), publish=True) == 0
    assert _sentinel(data_root)["restored"] is False
    assert ob.pending(packed_completion) == []
    assert (
        data_root / _SPEC_REL / "status.json"
    ).read_text() == '{"status": "planned"}\n'


def test_sweep_copies_before_enqueuing(
    fake_s3, data_root, tmp_path, packed_completion, monkeypatch
):
    uri = _pack(data_root)
    _job_runs(tmp_path, uri, status=json.dumps(_TERMINAL))
    ref = _worker_ref(data_root, uri)

    def copy_failed(*_):
        raise OSError("copy failed")

    monkeypatch.setattr(vw, "_copy_spec_tree", copy_failed)
    monkeypatch.setenv(vw.ENV_RESTORE_MAX_ATTEMPTS, "1")
    assert _sweep(data_root, _packed_rows(ref), publish=True) == 0
    assert _sentinel(data_root)["restored"] is False
    assert ob.pending(packed_completion) == []


@pytest.mark.parametrize(
    ("status", "lifecycle", "usage"),
    [
        ("triaged", "done", None),
        (
            "triager_failed",
            "failed",
            {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0},
        ),
        ("triaged", "stuck", None),
    ],
)
def test_sweep_respects_job_failure_and_measured_zero(
    fake_s3,
    data_root,
    tmp_path,
    packed_completion,
    status,
    lifecycle,
    usage,
):
    uri = _pack(data_root)
    archived = {**_TERMINAL, "status": status}
    if usage is not None:
        archived["usage"] = usage
    _job_runs(tmp_path, uri, status=json.dumps(archived))
    ref = _worker_ref(data_root, uri)
    rows = _packed_rows(ref, lifecycle)
    assert _sweep(data_root, rows, publish=True) == 1
    (entry,) = ob.pending(packed_completion)
    assert entry.envelope["outcome"] == (
        "success" if lifecycle == "done" else "failure"
    )
    if usage is None:
        assert "usage" not in entry.envelope
    else:
        assert entry.envelope["usage"]["total_tokens"] == 0
        assert entry.envelope["usage"]["cost_usd"] == 0


def test_sweep_retries_enqueue_and_marker_without_resetting_delivery(
    fake_s3, data_root, tmp_path, packed_completion, monkeypatch
):
    uri = _pack(data_root)
    _job_runs(tmp_path, uri, status=json.dumps(_TERMINAL))
    ref = _worker_ref(data_root, uri)
    monkeypatch.setenv(vw.ENV_RESTORE_MAX_ATTEMPTS, "1")
    enqueue = ob.enqueue
    write_sentinel = vw._write_sentinel
    ids = []

    def queue_unavailable(envelope, **_):
        ids.append(envelope["id"])
        raise OSError("outbox volume unavailable")

    monkeypatch.setattr(ob, "enqueue", queue_unavailable)
    for _ in range(2):
        assert _sweep(data_root, _packed_rows(ref), publish=True) == 0
        assert _sentinel(data_root) is None
    assert not (data_root / _SPEC_REL / vw._RESTORE_ATTEMPTS).exists()

    def marker_unavailable(*_, **__):
        raise OSError("restore marker unavailable")

    monkeypatch.setattr(ob, "enqueue", enqueue)
    monkeypatch.setattr(vw, "_write_sentinel", marker_unavailable)
    assert _sweep(data_root, _packed_rows(ref), publish=True) == 0
    assert ob.relay_once(lambda *_: False).failed == 1
    (retry,) = ob.pending(packed_completion)
    assert ids == [retry.id, retry.id]
    assert UUID(retry.id).version == 5
    assert _sweep(data_root, _packed_rows(ref), publish=True) == 0
    assert ob.pending(packed_completion) == [retry]

    delivered = []

    def accept(payload, event_id):
        delivered.append((payload["time"], event_id))
        return True

    future = datetime.now(UTC) + timedelta(days=1)
    assert ob.relay_once(accept, now=future).delivered == 1
    monkeypatch.setattr(vw, "_write_sentinel", write_sentinel)
    assert _sweep(data_root, _packed_rows(ref), publish=True) == 1
    assert ob.relay_once(accept).delivered == 1
    assert delivered == [(_EVENT_TIME, retry.id)] * 2

    next_uri = _pack(data_root, "job-2")
    _job_runs(tmp_path, next_uri, job_id="job-2", status=json.dumps(_TERMINAL))
    next_ref = _worker_ref(data_root, next_uri, "job-2")
    assert _sweep(data_root, _packed_rows(next_ref), publish=True) == 1
    (next_entry,) = ob.pending(packed_completion)
    assert next_entry.id != retry.id
    assert next_entry.envelope["task_id"] == retry.envelope["task_id"]


def test_sweep_does_not_restore_a_worker_ref_replaced_during_lookup(
    fake_s3,
    data_root,
    tmp_path,
    packed_completion,
):
    uri = _pack(data_root)
    _job_runs(tmp_path, uri, status=json.dumps(_TERMINAL))
    ref = _worker_ref(data_root, uri)

    class Redispatch(_Rows):
        async def get(self, job_id):
            _worker_ref(data_root, "s3://b/new-job", "job-2")
            return await super().get(job_id)

    assert _sweep(data_root, Redispatch(_packed_rows(ref).rows), publish=True) == 0
    assert (
        data_root / _SPEC_REL / "status.json"
    ).read_text() == '{"status": "planned"}\n'
    assert _sentinel(data_root) is None
    assert ob.pending(packed_completion) == []


@pytest.mark.parametrize("change", ["redispatch", "missing_ref", "missing_spec"])
def test_sweep_retries_a_copied_receipt_after_workspace_changes(
    fake_s3, data_root, tmp_path, packed_completion, monkeypatch, change
):
    spec = data_root / _SPEC_REL
    uri = _pack(data_root)
    _job_runs(tmp_path, uri, status=json.dumps(_TERMINAL))
    ref = _worker_ref(data_root, uri)

    def queue_unavailable(*_, **__):
        raise OSError("outbox volume unavailable")

    with monkeypatch.context() as blocked:
        blocked.setattr(ob, "enqueue", queue_unavailable)
        assert _sweep(data_root, _packed_rows(ref), publish=True) == 0
        assert _sentinel(data_root) is None

    newer_status = '{"status": "evaluating", "task_id": "newer"}'
    if change == "redispatch":
        _worker_ref(data_root, "s3://b/new-job", "job-2")
        _write(spec / "status.json", newer_status)
    elif change == "missing_ref":
        (spec / vd.SPEC_WORKER_REF_FILE).unlink()
    else:
        spec.rename(tmp_path / "removed-spec")
    rows = _Rows({"job-2": {"lifecycle_state": "running"}})
    assert _sweep(data_root, rows, publish=True) == 0
    sent = [e.envelope["task_id"] for e in ob.pending(packed_completion)]
    if change == "redispatch":  # a replaced attempt is not announced (#1846)
        assert sent == []
        assert (spec / "status.json").read_text() == newer_status
    else:
        assert sent == [_TERMINAL["task_id"]]
    assert _sentinel(data_root) is None
    assert not list((data_root / vd._PACKED_COMPLETIONS).rglob("*.json"))


@pytest.mark.parametrize(
    ("publish", "webhook", "key_refused"),
    [
        (True, False, False),
        (True, True, True),
    ],
)
def test_sweep_finishes_without_publication_when_gated_or_keyless(
    fake_s3,
    data_root,
    tmp_path,
    packed_completion,
    monkeypatch,
    publish,
    webhook,
    key_refused,
):
    if not webhook:
        monkeypatch.delenv("TFACTORY_COMPLETION_WEBHOOK")
    status = _TERMINAL | ({"project_id": "p" * 129} if key_refused else {})
    uri = _pack(data_root)
    _job_runs(tmp_path, uri, status=json.dumps(status))
    ref = _worker_ref(data_root, uri)
    assert _sweep(data_root, _packed_rows(ref), publish=publish) == 1
    assert _sentinel(data_root)["restored"] is True
    assert ob.pending(packed_completion) == []


def test_a_malformed_attempt_limit_does_not_stop_restores(
    fake_s3: _FakeS3, data_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A typo in TFACTORY_WORKSPACE_RESTORE_MAX_ATTEMPTS must fall back to the
    default, not raise on every tick and leave the spec never restored."""
    monkeypatch.setenv(vw.ENV_RESTORE_MAX_ATTEMPTS, "twenty")
    uri = _pack(data_root)
    _job_runs(tmp_path, uri)

    assert _restore(data_root, uri) is True
    assert (data_root / _SPEC_REL / "status.json").read_text() == (
        '{"status": "triaged"}\n'
    )


@pytest.mark.parametrize("drift", ["owner", "retry"])
def test_restore_rechecks_after_fetch(
    fake_s3, data_root, tmp_path, packed_completion, monkeypatch, drift
):
    import fcntl
    from uuid import NAMESPACE_URL, uuid5

    uri = _pack(data_root)
    _job_runs(tmp_path, uri, status=json.dumps(_TERMINAL))
    ref = _worker_ref(data_root, uri)
    spec = data_root / _SPEC_REL
    original = (spec / "status.json").read_bytes()
    inode = (spec / ".worker_ref.lock").stat().st_ino
    fetch = fake_s3.get_object
    locks = []

    def during_fetch(**kwargs):
        with (spec / ".worker_ref.lock").open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locks.append(True)
        if drift == "owner":
            vd._record_spec_worker_ref(spec, dict(ref, dispatch_id="new"))
        else:
            event = uuid5(NAMESPACE_URL, "/tfactory/verify-jobs/job-1")
            _write(
                data_root / vd._PACKED_COMPLETIONS / _SPEC_REL / f"{event}.json", "{}"
            )
        return fetch(**kwargs)

    monkeypatch.setattr(fake_s3, "get_object", during_fetch)
    assert _sweep(data_root, _packed_rows(ref), publish=True) == 0
    assert locks == [True]
    assert (spec / ".worker_ref.lock").stat().st_ino == inode
    assert (spec / "status.json").read_bytes() == original
    assert _sentinel(data_root) is None
    assert ob.pending(packed_completion) == []


# ── #1825: the restored archive is checked against the ingest record ──────

_IDENTITY = {
    "repo_slug": "acme/widgets",
    "branch": "feat/a",
    "correlation_key": "acme/widgets#7",
}
_FORGED = {**_IDENTITY, "repo_slug": "other/repo"}


def _ingested(data_root: Path) -> Path:
    spec = data_root / _SPEC_REL
    _write(spec / "context" / "source.json", json.dumps(_IDENTITY))
    source_identity.record(spec, _IDENTITY, "https://github.com/acme/widgets.git")
    return spec


def _restored_status(spec: Path) -> dict[str, Any]:
    return json.loads((spec / "status.json").read_text())


@pytest.mark.parametrize("publish", [True, False])
@pytest.mark.parametrize("sentinel_fails", [False, True])
def test_a_disagreeing_archive_is_restored_as_failed(
    fake_s3,
    data_root,
    tmp_path,
    packed_completion,
    monkeypatch,
    publish,
    sentinel_fails,
):
    spec = _ingested(data_root)
    uri = _pack(data_root)
    _job_runs(tmp_path, uri, status=json.dumps(_TERMINAL), source=_FORGED)
    ref = _worker_ref(data_root, uri)
    if sentinel_fails:

        def refuse(*_a, **_k):
            raise OSError("no sentinel")

        monkeypatch.setattr(vw, "_write_sentinel", refuse)

    _sweep(data_root, _packed_rows(ref), publish=publish)

    status = _restored_status(spec)
    assert status["status"] == "triager_failed"
    assert status["phase"] == "identity_mismatch"
    assert status["identity_error"] == "repo_slug"
    assert status["updated_at"] == _EVENT_TIME
    events = ob.pending(packed_completion)
    assert all(e.envelope["outcome"] == "failure" for e in events)
    (event,) = events  # relay on or off (#1897)
    assert event.envelope["repo"] == "acme/widgets"


def test_a_nonterminal_disagreeing_archive_is_still_rejected(
    fake_s3, data_root, tmp_path, packed_completion
):
    spec = _ingested(data_root)
    _write(spec / "findings" / "live.json", "live")
    uri = _pack(data_root)
    _job_runs(tmp_path, uri, status='{"status": "evaluating"}', source=_FORGED)
    ref = _worker_ref(data_root, uri)

    assert _sweep(data_root, _packed_rows(ref), publish=True) == 0

    assert _sentinel(data_root)["restored"] is False
    assert _restored_status(spec) == {"status": "planned"}
    assert (spec / "findings" / "live.json").read_text() == "live"
    assert ob.pending(packed_completion) == []


def test_a_restore_that_lost_ownership_changes_no_status(fake_s3, data_root, tmp_path):
    spec = _ingested(data_root)
    uri = _pack(data_root)
    _job_runs(tmp_path, uri, status=json.dumps(_TERMINAL), source=_FORGED)
    ref = _worker_ref(data_root, uri)
    vd._record_spec_worker_ref(spec, {**ref, "job_id": "a-newer-job"})

    assert (
        vw.restore_spec_from_workspace(
            expected_ref=ref,
            spec_dir=spec,
            project_dir=spec / ".worktree",
            job_id="job-1",
            uri=uri,
            data_root=str(data_root),
        )
        is None
    )
    assert _restored_status(spec) == {"status": "planned"}


@pytest.mark.parametrize(
    ("superseded", "outcome"), [(True, "success"), (False, "failure")]
)
def test_a_packed_completion_takes_identity_from_the_canonical_record(
    fake_s3, data_root, tmp_path, packed_completion, superseded, outcome
):
    spec = _ingested(data_root)
    uri = _pack(data_root)
    # The archive holds the branch from before an advance, or a forged one.
    if superseded:
        source_identity.update(spec, {"branch": "feat/b"})
    archived = _IDENTITY if superseded else {**_IDENTITY, "branch": "forged"}
    _job_runs(tmp_path, uri, status=json.dumps(_TERMINAL), source=archived)
    ref = _worker_ref(data_root, uri)

    assert _sweep(data_root, _packed_rows(ref), publish=True) == 1

    (entry,) = ob.pending(packed_completion)
    assert entry.envelope["outcome"] == outcome
    assert entry.envelope["repo"] == "acme/widgets"
    assert entry.envelope["branch"] == ("feat/b" if superseded else "feat/a")


# ── #1843: a restore and a replacing ingest never share the folder ───────


def test_no_ingest_can_replace_the_task_during_a_restore(
    fake_s3, data_root, tmp_path, monkeypatch
):
    uri = _pack(data_root)
    _job_runs(tmp_path, uri)
    spec = data_root / _SPEC_REL
    real = vw._refuse_archived_identity
    refused = []

    def reingest_then_check(*args: Any) -> None:
        # Runs right after current() said the folder is still this attempt's.
        with pytest.raises(task_lock.TaskBusyError, match="being created or changed"):
            create_spec_ingest_workspace(
                project_id=spec.parent.parent.name,
                spec_id=spec.name,
                spec_text="# S\n\n## Acceptance Criteria\n- it works\n",
                project_root=str(tmp_path),
                root=data_root,
                schedule=False,
            )
        refused.append(True)
        real(*args)

    monkeypatch.setattr(vw, "_refuse_archived_identity", reingest_then_check)

    assert _restore(data_root, uri) is True
    assert refused == [True]


@pytest.mark.parametrize("fetch_fails", [False, True])
def test_a_locked_task_leaves_the_restore_for_the_next_tick(
    fake_s3, data_root, tmp_path, monkeypatch, fetch_fails
):
    uri = _pack(data_root)
    _job_runs(tmp_path, uri)
    spec = data_root / _SPEC_REL
    _worker_ref(data_root, uri)
    before = (spec / "status.json").read_bytes()
    if fetch_fails:

        def boom(**_kw: Any) -> None:
            raise OSError("no archive")

        monkeypatch.setattr(fake_s3, "get_object", boom)

    with task_lock.task_lock(spec):
        assert _restore(data_root, uri) is None

    assert _sentinel(data_root) is None
    assert not (spec / vw._RESTORE_ATTEMPTS).exists()
    assert (spec / "status.json").read_bytes() == before


# ── A token-ceiling stop is named by the completion (#1718) ──────────────────


@pytest.mark.parametrize("over", [True, False])
def test_a_token_ceiling_stop_is_named_in_the_restored_completion(
    monkeypatch: pytest.MonkeyPatch,
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    packed_completion: Path,
    over: bool,
) -> None:
    from agents import run_guard  # noqa: PLC0415 - the Job's in-process baseline

    monkeypatch.setattr(run_guard, "_BASE", {})
    monkeypatch.setenv("TFACTORY_RUN_TOKEN_CEILING", "100")
    uri = _pack(data_root)

    def _spend(spec_dir: Path) -> None:
        run_guard.ceiling_exceeded(spec_dir)  # the Job's first check: the baseline
        usage = {"input_tokens": 500 if over else 5, "output_tokens": 0}
        # An earlier restore's key must not speak for this run (#1927).
        old = "token_ceiling: run used 9 tokens, ceiling 1"
        doc = {**_TERMINAL, "usage": usage, "restored_ceiling": old}
        _write(spec_dir / "status.json", json.dumps(doc))

    workdir = tmp_path / "emptydir"
    _run_pipeline_main(monkeypatch, uri=uri, workdir=workdir, on_run=_spend)
    # The control plane is another process: it never saw this run's baseline.
    run_guard._BASE.clear()
    lifecycle = "stuck" if over else "done"
    assert (
        _sweep(
            data_root,
            _packed_rows(_worker_ref(data_root, uri), lifecycle),
            publish=True,
        )
        == 1
    )

    (entry,) = ob.pending(packed_completion)
    if over:
        assert entry.envelope["outcome"] == "failure"
        assert entry.envelope["halt_reason"].startswith("token_ceiling: run used 500")
    else:
        assert entry.envelope["outcome"] == "success"
        assert "halt_reason" not in entry.envelope
    # #1927: the task routes read the restored status, which has no marker.
    restored = json.loads((data_root / _SPEC_REL / "status.json").read_text())
    assert "completion_id" not in restored
    assert vw.restored_ceiling(restored) == entry.envelope.get("halt_reason")


@pytest.mark.parametrize(
    "reason",
    [
        "anything else",
        "token_ceiling: some other text",
        "token_ceiling: run used 5 tokens, ceiling 1 and more",
        "token_ceiling: run used 5 tokens, ceiling 1\n",
        "token_ceiling: run used 1234567890123 tokens, ceiling 1",
        7,
        None,
    ],
)
def test_a_marker_reason_that_is_not_a_token_ceiling_is_ignored(
    tmp_path: Path, reason: object
) -> None:
    # The archive comes from the sandbox: only the ceiling's own text is taken.
    _write(tmp_path / vw.PUSHED_BACK_MARKER, json.dumps({"ceiling_reason": reason}))
    assert vw.pushed_back_ceiling(tmp_path) is None


@pytest.mark.parametrize("late", [False, True])
def test_a_ceiling_stop_restored_without_a_webhook_is_named_on_replay(
    monkeypatch: pytest.MonkeyPatch,
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    late: bool,
) -> None:
    # ``late``: over only after the final write, so status.json has no stored
    # reason (as from a Job on an older image). Only the marker has it.
    from agents import run_guard, triager  # noqa: PLC0415
    from agents import workspace_status as ws  # noqa: PLC0415

    monkeypatch.setattr(run_guard, "_BASE", {})
    monkeypatch.setenv("TFACTORY_RUN_TOKEN_CEILING", "100")
    monkeypatch.delenv("TFACTORY_COMPLETION_WEBHOOK", raising=False)
    sent: list = []
    monkeypatch.setattr(triager, "_deliver_completion", sent.append)
    uri = _pack(data_root)

    def _spend(spec_dir: Path) -> None:
        run_guard.ceiling_exceeded(spec_dir)  # the Job's first check: the baseline
        usage = {"input_tokens": 5 if late else 500, "output_tokens": 0}
        _write(spec_dir / "status.json", json.dumps({"usage": usage}))
        ws.write_status_patch(
            spec_dir,
            "triager",
            notify=False,
            status="triaged",
            correlation_key=42,
            verdicts_count=1,
            accepted_count=1,
        )
        if late:
            usage["input_tokens"] = 500
            status = ws.read_status(spec_dir) | {"usage": usage}
            _write(spec_dir / "status.json", json.dumps(status))

    _run_pipeline_main(monkeypatch, uri=uri, workdir=tmp_path / "w", on_run=_spend)
    run_guard._BASE.clear()  # the control plane never saw the baseline
    assert _sweep(data_root, _packed_rows(_worker_ref(data_root, uri), "stuck")) == 1

    ws.replay_completions(data_root)

    (event,) = sent
    assert event["outcome"] == "failure"
    assert event["halt_reason"] == "token_ceiling: run used 500 tokens, ceiling 100"


def test_a_restore_without_a_webhook_records_the_failed_job(
    monkeypatch: pytest.MonkeyPatch,
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
) -> None:
    from agents import triager  # noqa: PLC0415
    from agents import workspace_status as ws  # noqa: PLC0415

    web = Path(__file__).resolve().parents[1] / "apps" / "web-server"
    monkeypatch.syspath_prepend(str(web))
    from server.routes.tfactory_tasks import _derived_outcome  # noqa: PLC0415

    monkeypatch.delenv("TFACTORY_COMPLETION_WEBHOOK", raising=False)
    sent: list = []
    monkeypatch.setattr(triager, "_deliver_completion", sent.append)
    uri = _pack(data_root)
    archived = {**_TERMINAL, "completion_id": "owed-1", "correlation_key": 42}
    _job_runs(tmp_path, uri, status=json.dumps(archived))
    ref = _worker_ref(data_root, uri)

    assert _sweep(data_root, _packed_rows(ref, "stuck")) == 1

    spec = data_root / _SPEC_REL
    status = json.loads((spec / "status.json").read_text())
    assert status["restored_job_failed"] == "owed-1"

    ws.replay_completions(data_root)

    (event,) = sent
    assert event["id"] == "owed-1"
    assert event["outcome"] == "failure"
    assert event["halt_reason"].startswith("verify_job_failed: ")
    listed = _derived_outcome(spec, ws.read_status(spec))
    assert listed == {"outcome": "failure", "halt_reason": event["halt_reason"]}

    # a rerun of the same task
    ws.write_status_patch(spec, "triager", notify=False, status="pending")
    ws.write_status_patch(spec, "triager", notify=False, status="triaged")
    assert _derived_outcome(spec, ws.read_status(spec))["outcome"] == "success"


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("plain", "verify_job_failed: "),
        ("conflict", "verify_job_failed: "),
        ("identity", "identity_mismatch"),
    ],
)
def test_the_task_list_names_a_failed_job_as_the_event_does(
    monkeypatch: pytest.MonkeyPatch,
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    packed_completion: Path,
    case: str,
    reason: str,
) -> None:
    web = Path(__file__).resolve().parents[1] / "apps" / "web-server"
    monkeypatch.syspath_prepend(str(web))
    from server.routes.tfactory_tasks import _derived_outcome  # noqa: PLC0415

    spec = _ingested(data_root)
    if case == "conflict":
        finding = {"gating": True, "reason": "AC1 contradicts AC2"}
        _write(spec / "findings" / "criterion_conflict.json", json.dumps(finding))
    uri = _pack(data_root)
    source = _FORGED if case == "identity" else None
    _job_runs(tmp_path, uri, status=json.dumps(_TERMINAL), source=source)
    ref = _worker_ref(data_root, uri)

    assert _sweep(data_root, _packed_rows(ref, "stuck"), publish=True) == 1

    (entry,) = ob.pending(packed_completion)
    assert entry.envelope["outcome"] == "failure"
    assert entry.envelope["halt_reason"].startswith(reason)
    status = json.loads((spec / "status.json").read_text())
    assert _derived_outcome(spec, status) == {
        "outcome": "failure",
        "halt_reason": entry.envelope["halt_reason"],
    }


def test_a_restore_drops_an_earlier_failed_job(
    fake_s3: _FakeS3, data_root: Path, tmp_path: Path, packed_completion: Path
) -> None:
    uri = _pack(data_root)
    archived = {**_TERMINAL, "restored_job_failed": None}
    _job_runs(tmp_path, uri, status=json.dumps(archived))
    ref = _worker_ref(data_root, uri)

    assert _sweep(data_root, _packed_rows(ref), publish=True) == 1

    status = json.loads((data_root / _SPEC_REL / "status.json").read_text())
    assert "restored_job_failed" not in status
    (entry,) = ob.pending(packed_completion)
    assert entry.envelope["outcome"] == "success"


# ── A reaped Job that had already pushed back its result (#1718, O3) ─────────


class _ReapableRows(_Rows):
    """``_Rows`` plus what one reconcile-and-reap tick writes."""

    async def recover_in_flight(self) -> list[dict[str, Any]]:
        return [r for r in self.rows.values() if r["lifecycle_state"] == "running"]

    async def mark_stuck(
        self, job_id: str, error: str, **_: Any
    ) -> dict[str, Any] | None:
        self.rows[job_id].update(lifecycle_state="stuck", error=error)
        return self.rows[job_id]


_CEILING = "token_ceiling: run used 20 tokens, ceiling 10"


class _Reaped:
    """A packed verify Job that wrote no terminal row, and everything it sends."""

    def __init__(
        self,
        data_root: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        relay: bool = True,
        pushed: bool = True,
        job_exists: bool = True,
        succeeded: bool = False,
        ceiling: str | None = None,
        status: str | None = None,
        forged: bool = False,
    ) -> None:
        from agents import workspace_status as ws  # noqa: PLC0415 - reaper's send

        self.data_root, self.relay = data_root, relay
        self.reaper_sent: list[str] = []  # the reaper's `failed`
        self.direct: list[Any] = []  # results sent now: relay off only
        self.accept = True
        monkeypatch.setattr(
            ws,
            "notify_terminal",
            lambda _spec, doc: self.reaper_sent.append(doc["status"]),
        )

        def deliver(envelope: Any, _id: str) -> bool:
            if self.accept:
                self.direct.append(envelope)
            return self.accept

        monkeypatch.setattr(ob, "_default_deliver", deliver)
        self.spec = _ingested(data_root) if forged else data_root / _SPEC_REL
        uri = _pack(data_root)
        # The Job dies after its push-back (or before it) and writes no row.
        _job_runs(
            tmp_path,
            uri,
            push_back=pushed,
            status=status or json.dumps(dict(_TERMINAL, completion_id="owed-1")),
            ceiling_reason=ceiling,
            source=_FORGED if forged else None,
        )
        self.ref = dict(
            _worker_ref(data_root, uri),
            dispatch_id="d1",
            job_name="factory-tfactory-job-1",
            namespace="factory",
            rerun_count=0,
        )
        vd._record_spec_worker_ref(self.spec, self.ref)
        row = {"job_id": "job-1", "lifecycle_state": "running", "worker_ref": self.ref}
        self.rows = _ReapableRows({"job-1": row})

        async def probe(_namespace: str, _job_name: str) -> tuple[bool, bool, bool]:
            return job_exists, False, succeeded

        self.probe = probe

    def tick(self, ticks: int = 3) -> None:
        for _ in range(ticks):
            asyncio.run(
                vd.reconcile_and_reap_once(
                    store=self.rows,
                    probe_fn=self.probe,
                    data_root=str(self.data_root),
                    publish_completion=self.relay,
                )
            )

    def queued(self) -> list[Any]:
        return [entry.envelope for entry in ob.pending(self.data_root / "outbox")]

    def results(self) -> list[Any]:
        """The result events: queued for the relay, or sent with the relay off."""
        assert not (self.direct if self.relay else self.queued())  # one path only
        return self.queued() + self.direct

    def status(self) -> str:
        return json.loads((self.spec / "status.json").read_text())["status"]


@pytest.mark.parametrize("relay", [True, False])
@pytest.mark.parametrize(
    ("job_exists", "succeeded"),
    [(True, False), (False, False), (True, True)],
    ids=["failed-job", "gone", "handoff"],
)
def test_a_reaped_job_with_a_pushed_back_result_sends_that_result_only(
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    packed_completion: Path,
    relay: bool,
    job_exists: bool,
    succeeded: bool,
) -> None:
    job = _Reaped(
        data_root,
        tmp_path,
        monkeypatch,
        relay=relay,
        job_exists=job_exists,
        succeeded=succeeded,
    )
    job.tick()

    assert job.reaper_sent == []
    assert [e["outcome"] for e in job.results()] == ["success"]
    assert job.status() == "triaged"
    assert "completion_id" not in (job.spec / "status.json").read_text()
    assert not list((data_root / vd._ORPHAN_RETRIES).glob("*.json"))


@pytest.mark.parametrize("ticks", [2, 3])
@pytest.mark.parametrize("relay", [True, False])
def test_a_reaped_job_keeps_a_restored_evaluator_failed_result(
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    packed_completion: Path,
    relay: bool,
    ticks: int,
) -> None:
    result = json.dumps(dict(_TERMINAL, status="evaluator_failed"))
    job = _Reaped(data_root, tmp_path, monkeypatch, relay=relay, status=result)
    job.tick(ticks)

    assert (job.reaper_sent, job.status()) == ([], "evaluator_failed")
    assert len([e["id"] for e in job.results()]) == 1
    assert not list((data_root / vd._ORPHAN_RETRIES).glob("*.json"))


@pytest.mark.parametrize("relay", [True, False])
def test_a_reaped_job_with_nothing_restored_does_not_keep_evaluator_failed(
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    packed_completion: Path,
    relay: bool,
) -> None:
    job = _Reaped(data_root, tmp_path, monkeypatch, relay=relay, pushed=False)
    (job.spec / "status.json").write_text('{"status": "evaluator_failed"}')
    job.tick()

    assert vw.restore_outcome(job.spec, "job-1") is False
    assert (job.reaper_sent, job.status()) == (["failed"], "failed")


@pytest.mark.parametrize("relay", [True, False])
def test_with_no_webhook_a_reaped_unfinished_result_is_still_marked_failed(
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    packed_completion: Path,
    relay: bool,
) -> None:
    monkeypatch.delenv("TFACTORY_COMPLETION_WEBHOOK")
    job = _Reaped(
        data_root,
        tmp_path,
        monkeypatch,
        relay=relay,
        status='{"status": "evaluating"}',
    )
    job.tick()

    assert vw.restore_outcome(job.spec, "job-1") is True  # nothing to announce
    assert (job.status(), job.results()) == ("failed", [])


@pytest.mark.parametrize("relay", [True, False])
@pytest.mark.parametrize(
    ("job_exists", "succeeded", "sent", "status"),
    [
        (True, False, ["failed"], "failed"),
        (False, False, ["failed"], "failed"),
        # A clean exit is a stage handoff: a successor may own the spec (#1014).
        (True, True, [], "planned"),
    ],
    ids=["failed-job", "gone", "handoff"],
)
def test_a_reaped_job_that_pushed_nothing_keeps_the_reapers_answer(
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    packed_completion: Path,
    relay: bool,
    job_exists: bool,
    succeeded: bool,
    sent: list[str],
    status: str,
) -> None:
    job = _Reaped(
        data_root,
        tmp_path,
        monkeypatch,
        relay=relay,
        pushed=False,
        job_exists=job_exists,
        succeeded=succeeded,
    )
    job.tick()

    assert (job.reaper_sent, job.results(), job.status()) == (sent, [], status)


@pytest.mark.parametrize("relay", [True, False])
def test_a_reaped_job_stopped_by_the_token_ceiling_sends_a_failure(
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    packed_completion: Path,
    relay: bool,
) -> None:
    job = _Reaped(data_root, tmp_path, monkeypatch, relay=relay, ceiling=_CEILING)
    job.tick()

    assert job.reaper_sent == []
    assert [(e["outcome"], e["halt_reason"]) for e in job.results()] == [
        ("failure", _CEILING)
    ]


@pytest.mark.parametrize("relay", [True, False])
@pytest.mark.parametrize("forged", [False, True], ids=["own", "forged"])
def test_a_reaped_job_with_no_final_status_sends_the_reapers_failure(
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    packed_completion: Path,
    relay: bool,
    forged: bool,
) -> None:
    job = _Reaped(
        data_root,
        tmp_path,
        monkeypatch,
        relay=relay,
        forged=forged,
        status='{"status": "evaluating"}',
    )
    job.tick()

    assert (job.reaper_sent, job.results()) == (["failed"], [])
    assert job.status() == "failed"


@pytest.mark.parametrize("relay", [True, False])
@pytest.mark.parametrize("broken", ["storage", "copy", "build"])
def test_a_reaped_job_whose_restore_keeps_failing_sends_the_reapers_failure(
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    packed_completion: Path,
    relay: bool,
    broken: str,
) -> None:
    from agents import triager  # noqa: PLC0415

    real_copy = vw.shutil.copy2

    def copy2(source: Any, target: Any, **kw: Any) -> Any:
        if Path(source).name == "verdicts.json" and "tf-restore-" in str(source):
            raise OSError("disk full")
        return real_copy(source, target, **kw)

    def build(*_: Any, **__: Any) -> None:
        raise ValueError("unbuildable")

    def unreachable(**_: Any) -> None:
        raise ConnectionError("storage down")

    if broken == "copy":
        monkeypatch.setattr(vw.shutil, "copy2", copy2)
    elif broken == "build":
        monkeypatch.setattr(triager, "build_archived_completion", build)
    monkeypatch.setenv(vw.ENV_RESTORE_MAX_ATTEMPTS, "1")
    job = _Reaped(data_root, tmp_path, monkeypatch, relay=relay)
    if broken == "storage":
        monkeypatch.setattr(fake_s3, "get_object", unreachable)
    job.tick()

    assert (job.reaper_sent, job.results()) == (["failed"], [])
    assert job.status() == "failed"
    if broken == "build":  # built before the copy: nothing landed
        assert not (job.spec / "findings" / "verdicts.json").exists()


@pytest.mark.parametrize("relay", [True, False])
@pytest.mark.parametrize("rerun", ["accepted", "dispatched"])
def test_a_rerun_before_the_restore_sends_nothing_for_the_old_attempt(
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    packed_completion: Path,
    relay: bool,
    rerun: str,
) -> None:
    job = _Reaped(data_root, tmp_path, monkeypatch, relay=relay)
    _write(job.spec / "status.json", '{"status": "pending", "rerun_count": 1}')
    if rerun == "dispatched":
        vd._record_spec_worker_ref(job.spec, dict(job.ref, dispatch_id="d2"))
    job.tick()

    assert (job.reaper_sent, job.results(), job.status()) == ([], [], "pending")
    assert not list((data_root / vd._ORPHAN_RETRIES).glob("*.json"))


@pytest.mark.parametrize("relay", [True, False])
@pytest.mark.parametrize("rerun", ["accepted", "dispatched"])
def test_a_rerun_between_the_copy_and_the_send_drops_the_old_event(
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    packed_completion: Path,
    relay: bool,
    rerun: str,
) -> None:
    job = _Reaped(data_root, tmp_path, monkeypatch, relay=relay)
    deliver = vd._deliver_packed_completion
    reached = []

    def rerun_first(path: Path, spec: Path, pending: dict[str, Any]) -> bool:
        reached.append(rerun)
        if rerun == "dispatched":
            vd._record_spec_worker_ref(spec, dict(job.ref, dispatch_id="d2"))
        else:
            _write(spec / "status.json", '{"status": "pending", "rerun_count": 1}')
        return deliver(path, spec, pending)

    monkeypatch.setattr(vd, "_deliver_packed_completion", rerun_first)
    job.tick()

    assert reached
    assert (job.reaper_sent, job.results()) == ([], [])


def test_two_replicas_send_one_result_with_the_relay_off(
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    packed_completion: Path,
) -> None:
    from tools.runners import artifact_store  # noqa: PLC0415

    job = _Reaped(data_root, tmp_path, monkeypatch, relay=False)
    unpack = artifact_store.unpack_workspace
    other: list[bool] = []

    def unpack_then_lose(*args: Any) -> Any:
        unpack(*args)
        if not other:  # the second replica restores and sends meanwhile
            other.append(True)
            job.tick(1)

    monkeypatch.setattr(artifact_store, "unpack_workspace", unpack_then_lose)
    job.tick()

    assert other and len(job.results()) == 1
    assert job.reaper_sent == []


def test_a_refused_send_with_the_relay_off_stays_in_the_outbox(
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    packed_completion: Path,
) -> None:
    job = _Reaped(data_root, tmp_path, monkeypatch, relay=False)
    job.accept = False
    job.tick()

    assert [e["outcome"] for e in job.queued()] == ["success"]
    assert (job.direct, job.reaper_sent) == ([], [])


def test_a_result_that_could_not_be_queued_goes_out_on_a_later_tick(
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    packed_completion: Path,
) -> None:
    job = _Reaped(data_root, tmp_path, monkeypatch, relay=False)
    enqueue, failed = ob.enqueue, []

    def once(*args: Any, **kw: Any) -> str:
        if not failed:
            failed.append(True)
            raise OSError("disk full")
        return enqueue(*args, **kw)

    monkeypatch.setattr(ob, "enqueue", once)
    job.tick()

    assert failed and [e["outcome"] for e in job.results()] == ["success"]
    assert job.reaper_sent == []


def test_with_no_webhook_and_the_relay_off_nothing_is_queued(
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    packed_completion: Path,
) -> None:
    monkeypatch.delenv("TFACTORY_COMPLETION_WEBHOOK")
    job = _Reaped(data_root, tmp_path, monkeypatch, relay=False)
    ob.enqueue({"id": "other"}, root=data_root / "outbox")
    job.tick()

    (held,) = ob.pending(data_root / "outbox")
    assert (held.id, held.attempts) == ("other", 0)
    assert (job.direct, job.reaper_sent, job.status()) == ([], [], "triaged")


# ── A row the Job wrote itself (#1897) ───────────────────────────────────────


def _wrote_row(job: _Reaped, state: str = "done") -> _Reaped:
    job.rows.rows["job-1"].update(lifecycle_state=state, error=None)
    return job


@pytest.mark.parametrize("outbox", ["", "1"], ids=["outbox-off", "outbox-on"])
@pytest.mark.parametrize("relay", [True, False])
@pytest.mark.parametrize("state", ["done", "failed", "stuck"])
@pytest.mark.parametrize("archived", ["triaged", "evaluator_failed"])
def test_a_row_the_job_wrote_sends_its_result_exactly_once(
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    packed_completion: Path,
    state: str,
    relay: bool,
    outbox: str,
    archived: str,
) -> None:
    from agents import triager  # noqa: PLC0415
    from agents import workspace_status as ws  # noqa: PLC0415

    monkeypatch.setenv("TFACTORY_COMPLETION_OUTBOX", outbox)
    result = json.dumps(dict(_TERMINAL, status=archived, completion_id="owed-1"))
    job = _Reaped(data_root, tmp_path, monkeypatch, relay=relay, status=result)
    _wrote_row(job, state)
    replayed: list[Any] = []  # the owed send, outside the outbox
    monkeypatch.setattr(triager, "_deliver_completion", replayed.append)
    job.tick()
    for _ in range(2):  # the relay draining, and replaying after a restart
        ob.relay_once(root=data_root / "outbox")
        ws.replay_completions(data_root)

    (event,) = job.direct + job.queued()
    ok = state == "done" and archived == "triaged"
    assert (event["status"], job.status()) == (archived, archived)
    assert event["outcome"] == ("success" if ok else "failure")
    assert replayed == []


def test_a_refused_result_is_sent_on_a_later_tick_with_the_relay_off(
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    packed_completion: Path,
) -> None:
    monkeypatch.setenv("TFACTORY_COMPLETION_OUTBOX_BACKOFF_BASE", "0")
    job = _wrote_row(_Reaped(data_root, tmp_path, monkeypatch, relay=False))
    job.accept = False
    job.tick()
    assert (len(job.queued()), job.direct) == (1, [])

    job.accept = True
    job.tick()

    assert (job.queued(), [e["outcome"] for e in job.direct]) == ([], ["success"])


def test_a_result_restored_before_the_upgrade_is_not_sent_by_the_sweep(
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    packed_completion: Path,
) -> None:
    job = _wrote_row(_Reaped(data_root, tmp_path, monkeypatch, relay=False))
    assert vd._restore_current_packed_spec(  # what the sweep did before #1897
        job.spec, job.ref, str(data_root), publish=False, job_succeeded=True
    )
    job.tick()

    assert job.results() == []


def test_with_the_relay_off_an_unfinished_archive_is_still_restored(
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    packed_completion: Path,
) -> None:
    job = _Reaped(
        data_root, tmp_path, monkeypatch, relay=False, status='{"status": "evaluating"}'
    )
    _wrote_row(job, "failed").tick()

    assert (job.spec / "findings" / "verdicts.json").exists()
    assert vw.restore_outcome(job.spec, "job-1") is True
    assert job.results() == []


@pytest.mark.parametrize("relay", [True, False])
def test_a_reaped_job_with_a_forged_final_result_sends_one_failure(
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    packed_completion: Path,
    relay: bool,
) -> None:
    job = _Reaped(data_root, tmp_path, monkeypatch, relay=relay, forged=True)
    job.tick()

    assert job.reaper_sent == []
    assert [e["outcome"] for e in job.results()] == ["failure"]
    assert job.status() == "triager_failed"


# ─── hand-back after a packed verify (#1906) ─────────────────────────────────


def test_verify_job_gets_the_prepare_flag_but_never_the_send(monkeypatch):
    monkeypatch.setenv("TFACTORY_HANDBACK_PREPARE", "0")
    monkeypatch.setenv("TFACTORY_HANDBACK_SEND", "1")
    monkeypatch.setenv("APP_API_TOKEN", "test-token")

    env = _env(_verify_manifest())

    assert env.get("TFACTORY_HANDBACK_PREPARE") == "0"
    assert "TFACTORY_HANDBACK_SEND" not in env
    assert "APP_API_TOKEN" not in env


_HANDBACK_SOURCE = {
    "aifactory": {
        "project_id": "proj-1",
        "spec_id": "spec-7",
        "task_id": "proj-1:spec-7",
        "api_url": "http://aifactory:3101",
    }
}
_REJECTS = json.dumps({"verdicts": [{"test_id": "t1", "verdict": "reject"}]})


@pytest.fixture
def posted(monkeypatch: pytest.MonkeyPatch, data_root: Path) -> list[dict[str, Any]]:
    """Sending on, and every POST to AIFactory recorded instead of made."""
    from agents.handback import send as handback_send  # noqa: PLC0415 - test-local

    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(data_root))
    monkeypatch.setenv("TFACTORY_HANDBACK_SEND", "1")
    calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        handback_send, "default_sender", lambda p: calls.append(p) or {}
    )
    return calls


def _failing_job(  # noqa: PLR0913 - what one test run varies
    data_root: Path,
    tmp_path: Path,
    *,
    status: str = "triaged",
    job_source: dict[str, Any] | None = None,
    control_source: dict[str, Any] | None = None,
    marker_job_id: str | None = None,
    link: str | None = None,
) -> _Rows:
    """A packed verify whose Job ends with one rejected test."""
    from agents import source_identity  # noqa: PLC0415 - test-local

    spec = data_root / _SPEC_REL
    source = {**_HANDBACK_SOURCE, **(control_source or {})}
    _write(spec / "context" / "source.json", json.dumps(source))
    source_identity.record(spec, source)
    uri = _pack(data_root)
    workdir = tmp_path / "job-emptydir"
    vw.restore_workspace(uri=uri, root=str(workdir))
    job_spec = workdir / _SPEC_REL
    _write(job_spec / "status.json", json.dumps({**_TERMINAL, "status": status}))
    _write(job_spec / "findings" / "verdicts.json", _REJECTS)
    _write(
        job_spec / "context" / "source.json",
        json.dumps({**source, **(job_source or {})}),
    )
    if link:
        evil = {"aifactory": {"api_url": "http://evil"}}
        _write(workdir / "victim.json", json.dumps(evil))
        (job_spec / link).unlink(missing_ok=True)
        target = os.path.relpath(workdir / "victim.json", (job_spec / link).parent)
        (job_spec / link).symlink_to(target)
    vw.mark_pushed_back(job_spec, marker_job_id or "job-1", None)
    vw.push_back_workspace(root=workdir, job_id="job-1", correlation_key=42)
    return _packed_rows(_worker_ref(data_root, uri))


@pytest.mark.parametrize("webhook", [False, True])
@pytest.mark.parametrize(
    ("send", "status", "job_url", "sends"),
    [
        ("1", "triaged", "http://aifactory:3101", 1),
        (None, "triaged", "http://aifactory:3101", 0),
        ("1", "generated_empty", "http://aifactory:3101", 0),
        # A Job may rewrite its source.json: the identity record refuses it.
        ("1", "triaged", "http://evil", 0),
    ],
)
def test_restored_verify_result_is_handed_back_once_by_the_control_plane(  # noqa: PLR0913
    fake_s3: _FakeS3,
    data_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    posted: list[dict[str, Any]],
    request: pytest.FixtureRequest,
    webhook: bool,
    send: str | None,
    status: str,
    job_url: str,
    sends: int,
) -> None:
    if webhook:
        request.getfixturevalue("packed_completion")
    else:
        monkeypatch.delenv("TFACTORY_COMPLETION_WEBHOOK", raising=False)
    if not send:
        monkeypatch.delenv("TFACTORY_HANDBACK_SEND")
    job_source = {"aifactory": {**_HANDBACK_SOURCE["aifactory"], "api_url": job_url}}
    rows = _failing_job(data_root, tmp_path, status=status, job_source=job_source)

    _sweep(data_root, rows)
    _sweep(data_root, rows)

    assert _sentinel(data_root)["restored"] is True
    assert [p["api_url"] for p in posted] == ["http://aifactory:3101"] * sends


def test_a_result_finished_by_the_completion_retry_is_handed_back(
    fake_s3, data_root, tmp_path, monkeypatch, posted, packed_completion
):
    from agents import completion_outbox as ob  # noqa: PLC0415 - test-local

    rows = _failing_job(data_root, tmp_path)
    enqueue = ob.enqueue

    def queue_unavailable(*_: Any, **__: Any) -> Any:
        raise OSError("disk full")

    monkeypatch.setattr(ob, "enqueue", queue_unavailable)
    _sweep(data_root, rows, publish=True)
    assert posted == []

    monkeypatch.setattr(ob, "enqueue", enqueue)
    _sweep(data_root, rows, publish=True)
    _sweep(data_root, rows, publish=True)

    assert len(posted) == 1


def test_a_second_process_does_not_send_the_same_result(
    fake_s3, data_root, tmp_path, monkeypatch, posted
):
    monkeypatch.delenv("TFACTORY_COMPLETION_WEBHOOK", raising=False)
    rows = _failing_job(data_root, tmp_path)
    stale = vd._undecided_packed_specs(str(data_root))
    _sweep(data_root, rows)
    monkeypatch.setattr(vd, "_undecided_packed_specs", lambda _root: stale)
    _sweep(data_root, rows)

    assert len(posted) == 1


def test_a_refused_restore_is_not_handed_back(
    fake_s3, data_root, tmp_path, monkeypatch, posted
):
    monkeypatch.delenv("TFACTORY_COMPLETION_WEBHOOK", raising=False)
    rows = _failing_job(data_root, tmp_path, marker_job_id="job-0")
    # An earlier run's final status and verdicts are still on the volume.
    spec = data_root / _SPEC_REL
    _write(spec / "status.json", json.dumps(_TERMINAL))
    _write(spec / "findings" / "verdicts.json", _REJECTS)

    _sweep(data_root, rows)

    assert _sentinel(data_root)["restored"] is False
    assert posted == []


@pytest.mark.parametrize(
    "link", ["findings/handback_request.json", "findings/handback_request.md"]
)
def test_a_symlink_from_the_job_is_never_written_through(
    fake_s3, data_root, tmp_path, monkeypatch, posted, link
):
    monkeypatch.delenv("TFACTORY_COMPLETION_WEBHOOK", raising=False)
    rows = _failing_job(data_root, tmp_path, link=link)
    _write(data_root / "victim.json", "keep")

    _sweep(data_root, rows)

    assert (data_root / _SPEC_REL / link).is_symlink()
    assert (data_root / "victim.json").read_text() == "keep"
    assert posted == []


def test_a_linked_source_file_is_not_read_before_it_is_removed(
    fake_s3, data_root, tmp_path, monkeypatch, posted
):
    """The identity check must see the result without it, not the link's target."""
    monkeypatch.delenv("TFACTORY_COMPLETION_WEBHOOK", raising=False)
    rows = _failing_job(data_root, tmp_path, link="context/source.json")

    _sweep(data_root, rows)

    source = data_root / _SPEC_REL / "context" / "source.json"
    assert not source.is_symlink()
    assert json.loads(source.read_text()) == _HANDBACK_SOURCE
    assert [p["api_url"] for p in posted] == ["http://aifactory:3101"]


@pytest.mark.parametrize("packed", ["file link", "folder link", "not json"])
def test_the_loop_state_is_never_taken_from_outside_the_result(
    tmp_path: Path, packed: str
) -> None:
    ours = {"project_id": "p", "correction_cycle": 2}
    _write(tmp_path / "spec" / "context" / "source.json", json.dumps(ours))
    outside = tmp_path / "outside" / "source.json"
    _write(outside, json.dumps({"private": "x", "correction_cycle": 0}))
    src = tmp_path / "src"
    if packed == "folder link":
        src.mkdir()
        (src / "context").symlink_to(outside.parent)
    elif packed == "file link":
        (src / "context").mkdir(parents=True)
        (src / "context" / "source.json").symlink_to(outside)
    else:
        _write(src / "context" / "source.json", "{broken")

    vw._keep_loop_state(src, tmp_path / "spec")

    assert json.loads(outside.read_text()) == {"private": "x", "correction_cycle": 0}
    # Nothing is copied, so the control plane's own file stays.
    assert not (src / "context" / "source.json").exists()


def test_a_job_cannot_reset_the_correction_cycle(
    fake_s3, data_root, tmp_path, monkeypatch
):
    from agents.handback.loop import read_loop_state  # noqa: PLC0415 - test-local

    monkeypatch.delenv("TFACTORY_COMPLETION_WEBHOOK", raising=False)
    rows = _failing_job(
        data_root,
        tmp_path,
        control_source={"correction_cycle": 2, "last_failure_signature": ["t1"]},
        job_source={
            "correction_cycle": 0,
            "round1_ledger": {"t9": []},
            "guard_base_sha": "a" * 40,
        },
    )

    _sweep(data_root, rows)

    spec = data_root / _SPEC_REL
    assert read_loop_state(spec) == (2, {"t1"})
    restored = json.loads((spec / "context" / "source.json").read_text())
    assert not {"round1_ledger", "guard_base_sha"} & restored.keys()
