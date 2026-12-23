"""#1846: a saved final result stays owed until a receiver accepts its event."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import sys
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

_ROOT = Path(__file__).parent.parent
for _p in ("apps/backend", "apps/web-server"):
    sys.path.insert(0, str(_ROOT / _p))

from agents import (  # noqa: E402
    completion_outbox,
    liveness,
    liveness_sweep,
    source_identity,
    task_lock,
    verify_dispatch,
    verify_workspace,
)
from agents import workspace_status as ws  # noqa: E402
from agents.tools_pkg.tools.task_control import (  # noqa: E402
    create_spec_ingest_workspace,
)
from server.background.completion_relay import run_one_relay  # noqa: E402


@pytest.fixture
def sink(tmp_path, monkeypatch):
    state = types.SimpleNamespace(got=[], code=200, delay=0.0, hold=None)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            state.got.append((state.code, json.loads(body)))
            time.sleep(state.delay)
            if state.hold:
                state.hold.wait(20)
            self.send_response(state.code)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.delenv("TFACTORY_COMPLETION_OUTBOX", raising=False)
    monkeypatch.setenv("TFACTORY_COMPLETION_OUTBOX_BACKOFF_BASE", "0")
    url = f"http://127.0.0.1:{server.server_port}/events"
    monkeypatch.setenv("TFACTORY_COMPLETION_WEBHOOK", url)
    state.accepted = lambda: [e for code, e in state.got if code == 200]
    yield state
    server.shutdown()


@pytest.fixture
def spec(tmp_path):
    folder = tmp_path / "workspaces" / "proj" / "specs" / "s1"
    folder.mkdir(parents=True)
    doc = {"status": "evaluating", "project_id": "proj", "spec_id": "s1"}
    (folder / "status.json").write_text(json.dumps(doc))
    return folder


def _doc(spec):
    return json.loads((spec / "status.json").read_text())


def _put(spec, status):
    ws.write_status_patch(spec, "triager", status=status)


def test_kill_before_the_send_is_replayed(sink, spec):
    pid = os.fork()
    if pid == 0:
        ws.notify_terminal = lambda *a: os._exit(77)
        _put(spec, "triaged")
        os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 77
    run_one_relay()
    run_one_relay()
    assert [e["status"] for e in sink.accepted()] == ["triaged"]


@pytest.mark.parametrize("code", [401, 404, 503])
def test_refused_send_stays_owed(sink, spec, code, caplog):
    sink.code = code
    _put(spec, "triaged")
    run_one_relay()
    assert "1 completion events are still waiting" in caplog.text
    sink.code = 200
    run_one_relay()
    assert [e["status"] for e in sink.accepted()] == ["triaged"]


@pytest.mark.parametrize("code", [400, 422])
def test_rejected_body_is_not_resent(sink, spec, code, caplog):
    sink.code = code
    _put(spec, "triaged")
    run_one_relay()
    assert len(sink.got) == 1
    assert _doc(spec)["completion_sent"] == _doc(spec)["completion_id"]
    assert f"rejected with HTTP {code}" in caplog.text


def test_relay_off_saves_the_result_and_keeps_it_owed(sink, spec):
    """With no relay loop nothing resends; switching it on later sends it."""
    sink.code = 503
    _put(spec, "triaged")
    sink.code = 200
    assert _doc(spec)["status"] == "triaged" and sink.accepted() == []
    assert "completion_sent" not in _doc(spec)
    run_one_relay()
    assert len(sink.accepted()) == 1


def test_same_result_keeps_one_id(sink, spec):
    _put(spec, "triaged")
    ws.notify_terminal(spec)
    _put(spec, "triaged")
    doc = _doc(spec)
    doc.pop("completion_sent")  # the mark was lost after the send
    (spec / "status.json").write_text(json.dumps(doc))
    run_one_relay()
    assert len({e["id"] for e in sink.accepted()}) == 1
    assert len(sink.accepted()) >= 2


def test_new_attempt_gets_a_new_id(sink, spec):
    for status in ("triaged", "pending", "triaged"):
        _put(spec, status)
    ids = [e["id"] for e in sink.accepted()]
    assert len(set(ids)) == 2 and _doc(spec)["completion_sent"] == ids[1]


@pytest.mark.parametrize("outbox", ["0", "1"])
def test_replaced_attempt_is_not_sent(sink, spec, monkeypatch, outbox):
    monkeypatch.setenv("TFACTORY_COMPLETION_OUTBOX", outbox)
    sink.code = 503
    _put(spec, "triager_failed")
    _put(spec, "pending")
    sink.code = 200
    run_one_relay()
    assert sink.accepted() == []


@pytest.mark.parametrize("outbox", ["0", "1"])
def test_queued_older_event_is_dropped(sink, spec, monkeypatch, outbox):
    sink.code = 503
    _put(spec, "triaged")
    old = dict(sink.got[0][1], id="queued-earlier")
    completion_outbox.enqueue(old)
    monkeypatch.setenv("TFACTORY_COMPLETION_OUTBOX", outbox)
    _put(spec, "pending")
    _put(spec, "failed")
    sink.code = 200
    run_one_relay()
    run_one_relay()
    assert [e["status"] for e in sink.accepted()] == ["failed"]


def test_old_result_stays_quiet_and_a_new_one_is_replayed(sink, spec):
    doc = dict(_doc(spec), status="triaged")  # finished before the upgrade
    (spec / "status.json").write_text(json.dumps(doc))
    run_one_relay()
    assert sink.got == []
    _put(spec, "pending")
    sink.code = 503
    _put(spec, "failed")
    sink.code = 200
    run_one_relay()
    assert [e["status"] for e in sink.accepted()] == ["failed"]


def test_concurrent_passes_send_once(sink, spec):
    sink.code = 503
    _put(spec, "triaged")
    sink.code = 200
    kids = []
    for _ in range(4):
        pid = os.fork()
        if pid == 0:
            run_one_relay()
            os._exit(0)
        kids.append(pid)
    for pid in kids:
        os.waitpid(pid, 0)
    assert len(sink.accepted()) == 1


def _mark_stalled(spec):
    verdict = types.SimpleNamespace(stalled=True, idle_seconds=999.0)
    liveness.mark_stalled(spec, verdict)


def _reap(spec):
    ref = {"spec_dir": str(spec), "job_id": "j1"}
    verify_dispatch._mark_spec_reaped(
        {"job_id": "j1", "worker_ref": ref}, "gone", allow_absent=True
    )


def _stall(spec):
    doc = dict(_doc(spec), status="planning")
    (spec / "status.json").write_text(json.dumps(doc))
    _mark_stalled(spec)


@pytest.mark.parametrize("writer", [_stall, _reap])
def test_every_final_writer_owes_its_event(sink, spec, writer, monkeypatch):
    monkeypatch.setattr(ws, "notify_terminal", lambda *a: None)
    writer(spec)
    run_one_relay()
    assert [e["status"] for e in sink.accepted()] == ["failed"]


def _failed_ingest(tmp_path):
    create_spec_ingest_workspace(
        project_id="proj",
        spec_id="s2",
        spec_text="# C\n\n## Acceptance Criteria\n- Totals include tax\n",
        root=tmp_path,
        schedule=False,
        target_paths=["x.py"],
        project_root=str(tmp_path / "nope"),
        source_branch="b",
    )


def test_failed_ingest_owes_its_event(sink, tmp_path, monkeypatch):
    monkeypatch.setattr(ws, "notify_terminal", lambda *a: None)
    _failed_ingest(tmp_path)
    run_one_relay()
    owed = _doc(tmp_path / "workspaces" / "proj" / "specs" / "s2")["completion_id"]
    assert [e["id"] for e in sink.accepted()] == [owed]


def test_orphan_sweep_owes_its_event(sink, spec, tmp_path):
    doc = dict(_doc(spec), status="planning", updated_at="2026-01-01T00:00:00+00:00")
    (spec / "status.json").write_text(json.dumps(doc))
    sink.code = 503  # unreachable while the sweep runs
    liveness_sweep.reconcile_inline_orphans(tmp_path, legacy_seconds=0)
    sink.code = 200
    run_one_relay()
    assert [e["status"] for e in sink.accepted()] == ["failed"]


def test_needs_human_handback_is_owed(sink, spec, monkeypatch):
    from server.routes import handback

    monkeypatch.setattr(ws, "notify_terminal", lambda *a: None)
    asyncio.run(handback._mark_stuck(spec, "cap"))
    run_one_relay()
    assert [(e["status"], e["phase"]) for e in sink.accepted()] == [
        ("stuck", "needs_human")
    ]


def _killed(child):
    pid = os.fork()
    if pid == 0:
        try:
            child()
        finally:
            os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 77


def test_kill_during_the_send_is_replayed(sink, spec):
    sink.hold, sink.code = threading.Event(), 503
    pid = os.fork()
    if pid == 0:
        _put(spec, "triaged")
        os._exit(0)
    for _ in range(1000):
        if sink.got:
            break
        time.sleep(0.01)
    assert sink.got  # the child waits for the answer
    os.kill(pid, signal.SIGKILL)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == -signal.SIGKILL
    sink.hold.set()
    sink.hold, sink.code = None, 200
    run_one_relay()
    assert [e["id"] for e in sink.accepted()] == [_doc(spec)["completion_id"]]


def test_kill_after_acceptance_resends_the_same_id(sink, spec):
    def child():
        task_lock.writer_lock = lambda *_: os._exit(77)  # the mark is next
        _put(spec, "triaged")

    _killed(child)
    run_one_relay()
    ids = [e["id"] for e in sink.accepted()]
    assert len(ids) == 2 and len(set(ids)) == 1


def test_replacement_ingest_gets_a_new_id(sink, tmp_path):
    ids = []
    for _ in range(2):
        _failed_ingest(tmp_path)
        spec = tmp_path / "workspaces" / "proj" / "specs" / "s2"
        ids.append(_doc(spec)["completion_id"])
        assert _doc(spec)["completion_sent"] == ids[-1]  # marked by its sender
        stopped = dict(_doc(spec), status="planner_failed", phase="stopped")
        (spec / "status.json").write_text(json.dumps(stopped))
    assert len(set(ids)) == 2
    assert [e["id"] for e in sink.accepted()] == ids


def test_uncommitted_creation_is_not_replayed(sink, spec, monkeypatch):
    with monkeypatch.context() as quiet:
        quiet.setattr(ws, "notify_terminal", lambda *a: None)
        _put(spec, "failed")
    task_lock.start(spec)
    run_one_relay()
    assert sink.got == []
    task_lock.finish(spec)
    run_one_relay()
    assert [e["status"] for e in sink.accepted()] == ["failed"]


def test_replay_never_sends_a_document_without_a_mark(sink, spec, monkeypatch):
    """The folder can be replaced between the scan and the send lock."""
    doc = dict(_doc(spec), status="triaged")  # what is there now: unmarked
    (spec / "status.json").write_text(json.dumps(doc))
    real, scanned = ws.read_status, [dict(doc, completion_id="gone")]
    monkeypatch.setattr(
        ws, "read_status", lambda *a, **k: scanned.pop() if scanned else real(*a, **k)
    )
    run_one_relay()
    assert sink.got == []


def test_needs_human_stays_with_the_stuck_result(sink, spec):
    ws.write_status_patch(spec, "handback", status="stuck", needs_human=True)
    ws.notify_terminal(spec)
    _put(spec, "pending")
    _put(spec, "triaged")
    phases = [(e["status"], e["phase"]) for e in sink.accepted()]
    assert phases[0] == ("stuck", "needs_human") and phases[-1][1] != "needs_human"


@pytest.mark.parametrize("archived", ["triaged", "triager_failed"])
def test_identity_refusal_owes_its_own_event(tmp_path, monkeypatch, archived):
    def refuse(*a, **k):
        raise source_identity.IdentityMismatchError(["source_sha"])

    monkeypatch.setattr(source_identity, "check", refuse)
    old = {"status": archived, "completion_id": "old", "completion_sent": "old"}
    (tmp_path / "status.json").write_text(json.dumps(old))
    verify_workspace._refuse_archived_identity(tmp_path, tmp_path, None)
    assert _doc(tmp_path)["completion_id"] != "old"


def test_shutdown_drain_owes_its_event(sink, spec, tmp_path):
    doc = dict(_doc(spec), status="planning", owner_instance="me")
    (spec / "status.json").write_text(json.dumps(doc))
    sink.code = 503  # unreachable while the sweep runs
    liveness_sweep.drain_own_inline_stages(tmp_path, timeout=0, instance_id="me")
    sink.code = 200
    run_one_relay()
    assert [e["status"] for e in sink.accepted()] == ["failed"]


def test_two_sweeps_make_one_event(sink, spec, tmp_path):
    doc = dict(_doc(spec), status="planning")
    (spec / "status.json").write_text(json.dumps(doc))
    kids = []
    for _ in range(2):
        pid = os.fork()
        if pid == 0:
            liveness_sweep.reconcile_inline_orphans(tmp_path, legacy_seconds=0)
            os._exit(0)
        kids.append(pid)
    for pid in kids:
        os.waitpid(pid, 0)
    run_one_relay()
    assert len({e["id"] for e in sink.accepted()}) == 1


def test_final_event_outlasts_the_outbox_attempt_limit(sink, spec, monkeypatch):
    monkeypatch.setenv("TFACTORY_COMPLETION_OUTBOX", "1")
    monkeypatch.setenv("TFACTORY_COMPLETION_OUTBOX_MAX_ATTEMPTS", "2")
    sink.code = 503
    _put(spec, "triaged")
    for _ in range(4):
        completion_outbox.relay_once()
    sink.code = 200
    completion_outbox.relay_once()
    assert [e["id"] for e in sink.accepted()] == [_doc(spec)["completion_id"]]


@pytest.mark.parametrize("code", [400, 422])
def test_rejected_outbox_entry_stops_with_a_warning(sink, spec, code, caplog):
    sink.code = code
    completion_outbox.enqueue({"id": "bad", "status": "triaged"})
    completion_outbox.relay_once()
    completion_outbox.relay_once()
    assert len(sink.got) == 1 and completion_outbox.pending() == []
    assert "dead-lettered bad" in caplog.text


def test_backoff_does_not_overflow():
    assert completion_outbox.backoff_seconds(100_000) == 3600.0


def test_dropped_entry_is_not_recreated_by_a_failing_delivery(sink):
    """The boundary of O5: a delivery in progress cannot be recalled."""
    completion_outbox.enqueue({"id": "older", "status": "triaged"})

    def overtaken(envelope, _id):
        completion_outbox.discard_superseded(dict(envelope, id="newer"))
        return False

    completion_outbox.relay_once(overtaken)
    assert completion_outbox.pending() == []


def _handback(spec):
    from server.routes import handback

    asyncio.run(handback._mark_stuck(spec, "cap"))


def _orphan(spec):
    liveness_sweep.reconcile_inline_orphans(spec.parents[3], legacy_seconds=0)


@pytest.mark.parametrize("writer", [_mark_stalled, _orphan, _handback])
def test_a_failed_write_leaves_the_status_readable(sink, spec, monkeypatch, writer):
    doc = dict(_doc(spec), status="planning")
    (spec / "status.json").write_text(json.dumps(doc))
    real = Path.write_text

    def torn(path, text, *a, **k):
        if path.name != "status.json":
            return real(path, text, *a, **k)
        real(path, text[:10])
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_text", torn)
    with contextlib.suppress(OSError):  # some writers report it, some do not
        writer(spec)
    assert _doc(spec)["spec_id"] == "s1"


def test_late_send_of_a_replaced_attempt_is_dropped(sink, spec, monkeypatch):
    """It waited in the executor while the folder was replaced."""
    waiting = []
    with monkeypatch.context() as quiet:
        quiet.setattr(ws, "notify_terminal", lambda *a: waiting.append(a))
        _put(spec, "failed")
    fresh = {"status": "pending", "project_id": "proj", "spec_id": "s1"}
    (spec / "status.json").write_text(json.dumps(fresh))
    ws.notify_terminal(*waiting[0])
    assert sink.got == []


def test_dropping_an_event_waits_for_a_retry_write(sink, monkeypatch):
    old = {"id": "old", "status": "failed", "correlation_key": "k"}
    completion_outbox.enqueue(old)
    real, threads = completion_outbox._atomic_write, []

    def slow(*args):
        drop = threading.Thread(
            target=completion_outbox.discard_superseded, args=(dict(old, id="new"),)
        )
        drop.start()
        drop.join(0.5)
        threads.append(drop)
        real(*args)

    monkeypatch.setattr(completion_outbox, "_atomic_write", slow)
    completion_outbox.relay_once(deliver=lambda *a: False)
    threads[0].join()
    assert completion_outbox.pending() == []


def test_a_malformed_status_does_not_stop_the_others(sink, spec, monkeypatch):
    with monkeypatch.context() as quiet:
        quiet.setattr(ws, "notify_terminal", lambda *a: None)
        _put(spec, "failed")
    for name, text in (("a", "[]"), ("z", "null")):
        (spec.parent / name).mkdir()
        (spec.parent / name / "status.json").write_text(text)
    run_one_relay()
    assert [e["status"] for e in sink.accepted()] == ["failed"]


def test_handback_posts_its_stage_event_off_the_event_loop(sink, spec, monkeypatch):
    from agents import stage_events

    seen = []
    monkeypatch.setattr(
        stage_events,
        "emit_stage_event",
        lambda *a, **k: seen.append(threading.get_ident()),
    )
    _handback(spec)
    assert seen and threading.get_ident() not in seen
