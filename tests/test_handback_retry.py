"""A hand-back AIFactory cannot take yet is sent again, within bounds (#1903)."""

import asyncio
import io
import json
import shutil
import sys
from contextlib import suppress
from email.message import Message
from pathlib import Path
from urllib.error import HTTPError

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "apps" / "backend"))
sys.path.insert(0, str(ROOT / "apps" / "web-server"))

from agents import completion_outbox, source_identity  # noqa: E402
from agents.handback import send  # noqa: E402
from agents.handback.request import build_correction_request  # noqa: E402
from agents.handback.rerun import rerun_pipeline  # noqa: E402
from agents.workspace_status import write_status_patch  # noqa: E402
from server.background import completion_relay  # noqa: E402
from server.background.completion_relay import run_one_relay  # noqa: E402

pytestmark = pytest.mark.usefixtures("trust_identity_file")

SOURCE = {"aifactory": {"project_id": "demo", "spec_id": "001"}}
QUEUED = "The task waits in the build queue; nothing was changed. Stop it."


def _http(code: int, detail: str) -> HTTPError:
    body = io.BytesIO(json.dumps({"detail": detail}).encode())
    return HTTPError("http://aif/apply-correction", code, "x", Message(), body)


class Aif:
    """Answers each POST with the next of ``answers``; the last one repeats."""

    def __init__(self, *answers):
        self.answers, self.payloads = list(answers), []

    def __call__(self, payload):
        self.payloads.append(payload)
        answer = self.answers[min(len(self.payloads), len(self.answers)) - 1]
        if isinstance(answer, tuple):
            raise _http(*answer)
        return answer


@pytest.fixture
def spec(tmp_path, monkeypatch):
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("TFACTORY_COMPLETION_OUTBOX_BACKOFF_BASE", "0")
    monkeypatch.delenv("TFACTORY_COMPLETION_WEBHOOK_URL", raising=False)
    path = tmp_path / "workspaces" / "p" / "specs" / "001"
    (path / "context").mkdir(parents=True)
    (path / "context" / "source.json").write_text(json.dumps(SOURCE))
    write_status_patch(path, "triager", notify=False, status="triaged")
    return path


def _send(spec, monkeypatch, aif):
    monkeypatch.setattr(send, "default_sender", aif)
    verdicts = {"verdicts": [{"test_id": "t1", "verdict": "reject", "reasons": ["x"]}]}
    request = build_correction_request(verdicts, None, {"aifactory_task_id": "a1"})
    return send.send_correction(request, spec, dry_run=False, confirm=True)


def _delivery(spec) -> dict:
    status = json.loads((spec / "status.json").read_text())
    return status.get("handback_delivery") or {}


def _waiting(spec) -> list:
    return list((spec.parents[3] / "outbox" / "handback").glob("*.json"))


def test_a_queued_409_then_503_is_sent_until_accepted(spec, monkeypatch):
    aif = Aif((409, QUEUED), (503, "queue unreadable"), {"success": True})
    assert not _send(spec, monkeypatch, aif).sent
    assert _delivery(spec)["state"] == "retrying"
    run_one_relay()
    run_one_relay()
    run_one_relay()
    assert len(aif.payloads) == 3  # nothing more once accepted
    assert aif.payloads[0] == aif.payloads[2]  # same identity: applied at most once
    assert _delivery(spec)["state"] == "sent"
    assert not _waiting(spec)


def test_a_duplicate_answer_ends_the_retries(spec, monkeypatch):
    aif = Aif((409, QUEUED), {"success": True, "duplicate": True})
    _send(spec, monkeypatch, aif)
    run_one_relay()
    run_one_relay()
    assert len(aif.payloads) == 2
    assert _delivery(spec)["state"] == "sent"


@pytest.mark.parametrize(
    "answer",
    [
        (409, "The plan waits for approval"),
        (422, "A triage report is required"),
        {"success": False, "rejected": True, "message": "Stale tested SHA"},
    ],
)
def test_a_final_refusal_is_shown_on_the_task_and_not_retried(
    spec, monkeypatch, answer
):
    aif = Aif(answer)
    _send(spec, monkeypatch, aif)
    run_one_relay()
    assert len(aif.payloads) == 1
    assert _delivery(spec)["state"] == "failed"
    assert _delivery(spec)["reason"]


def test_the_number_of_tries_is_bounded(spec, monkeypatch):
    monkeypatch.setenv("TFACTORY_COMPLETION_OUTBOX_MAX_ATTEMPTS", "3")
    aif = Aif((503, "queue unreadable"))
    _send(spec, monkeypatch, aif)
    for _ in range(6):
        run_one_relay()
    assert len(aif.payloads) == 4  # the first send and three retries
    assert _delivery(spec)["state"] == "failed"
    assert "queue unreadable" in _delivery(spec)["reason"]
    assert not _waiting(spec)


def test_the_entry_has_no_top_level_status(spec, monkeypatch):
    # The outbox retries a final ``status`` for ever: no attempt bound (#1846).
    _send(spec, monkeypatch, Aif((503, "queue unreadable")))
    [entry] = _waiting(spec)
    assert "status" not in json.loads(entry.read_text())["envelope"]


def test_the_time_to_retry_is_bounded(spec, monkeypatch):
    aif = Aif((503, "queue unreadable"))
    _send(spec, monkeypatch, aif)
    [entry] = _waiting(spec)
    doc = json.loads(entry.read_text())
    doc["envelope"]["queued_at"] = "2026-01-01T00:00:00+00:00"
    entry.write_text(json.dumps(doc))
    run_one_relay()
    assert len(aif.payloads) == 1
    assert _delivery(spec)["state"] == "failed"


def test_a_newer_run_stops_the_retry(spec, monkeypatch):
    aif = Aif((409, QUEUED))
    _send(spec, monkeypatch, aif)
    assert _waiting(spec)
    write_status_patch(spec, "planner", notify=False, status="planning")
    run_one_relay()
    assert len(aif.payloads) == 1
    assert not _delivery(spec)  # the old run's note went with it
    assert not _waiting(spec)


def test_a_newer_verdict_stops_the_retry(spec, monkeypatch):
    aif = Aif((409, QUEUED))
    _send(spec, monkeypatch, aif)
    assert _waiting(spec)
    # A rerun that ended again, in the same status, under a new completion id.
    write_status_patch(spec, "planner", notify=False, status="planning")
    write_status_patch(spec, "triager", notify=False, status="triaged")
    run_one_relay()
    assert len(aif.payloads) == 1


def test_a_new_send_replaces_the_waiting_one(spec, monkeypatch):
    _send(spec, monkeypatch, Aif((409, QUEUED)))
    assert _waiting(spec)
    newer = Aif({"success": True})
    _send(spec, monkeypatch, newer)
    run_one_relay()
    assert len(newer.payloads) == 1
    assert not _waiting(spec)


def test_the_retry_is_on_disk_and_outside_the_completion_queue(spec, monkeypatch):
    # A restarted server has only the disk; the completion relay must not see it.
    _send(spec, monkeypatch, Aif((409, QUEUED)))
    assert len(_waiting(spec)) == 1
    assert completion_outbox.pending() == []


class During(Aif):
    """Runs ``hook`` while the ``at``-th POST is in flight."""

    def __init__(self, at, hook, *answers):
        super().__init__(*answers)
        self.at, self.hook = at, hook

    def __call__(self, payload):
        if len(self.payloads) + 1 == self.at:
            hook, self.hook = self.hook, None
            self.payloads.append(payload)
            hook()
            raise _http(503, "busy")
        return super().__call__(payload)


def test_a_relative_spec_path_is_retried_from_another_folder(spec, monkeypatch):
    aif = Aif((409, QUEUED), {"success": True})
    monkeypatch.chdir(spec.parent)
    _send(Path(spec.name), monkeypatch, aif)
    monkeypatch.chdir("/")
    run_one_relay()
    assert len(aif.payloads) == 2
    assert _delivery(spec)["state"] == "sent"


def test_a_send_during_a_retry_keeps_its_own_note(spec, monkeypatch):
    newer = Aif({"success": True})
    aif = During(2, lambda: _send(spec, monkeypatch, newer), (409, QUEUED))
    _send(spec, monkeypatch, aif)
    run_one_relay()
    assert len(newer.payloads) == 1
    assert _delivery(spec)["state"] == "sent"
    assert not _waiting(spec)


def _rerun(spec):
    write_status_patch(spec, "planner", notify=False, status="planning")


@pytest.mark.parametrize("at", [1, 2])
def test_a_run_started_during_a_post_gets_no_note(spec, monkeypatch, at):
    aif = During(at, lambda: _rerun(spec), (409, QUEUED))
    _send(spec, monkeypatch, aif)
    run_one_relay()
    run_one_relay()
    assert len(aif.payloads) == at
    assert _delivery(spec) == {}
    assert not _waiting(spec)


def test_an_unusable_outbox_does_not_stop_the_first_send(spec, monkeypatch):
    (spec.parents[3] / "outbox").write_text("not a folder")
    aif = Aif({"success": True})
    assert _send(spec, monkeypatch, aif).sent
    assert len(aif.payloads) == 1


@pytest.mark.parametrize("answer", [(409, QUEUED), (503, "queue unreadable")])
def test_an_unusable_outbox_shows_a_refusal_as_failed(spec, monkeypatch, answer):
    (spec.parents[3] / "outbox").write_text("not a folder")
    aif = Aif(answer)
    assert not _send(spec, monkeypatch, aif).sent
    assert _delivery(spec)["state"] == "failed"  # nothing is stored to retry
    assert "no retry" in _delivery(spec)["reason"]


def test_a_rerun_removes_the_note(spec, monkeypatch):
    # rerun_pipeline writes status.json itself, not through write_status_patch.
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "0")
    root = spec.parents[3]
    (root / "projects.json").write_text(
        json.dumps({"p": {"name": "p", "path": str(root / "p")}})
    )
    _send(spec, monkeypatch, Aif((409, QUEUED)))
    assert _delivery(spec)["state"] == "retrying"
    rerun_pipeline("p", "001", root=root)
    assert not _delivery(spec)


def test_a_pass_with_nothing_queued_creates_no_folder(spec):
    run_one_relay(completions=False)
    assert not (spec.parents[3] / "outbox").exists()


def _break_status(spec):
    """An OSError on read, as a failing disk gives it."""
    (spec / "status.json").unlink()
    (spec / "status.json").mkdir()


def test_an_unreadable_status_keeps_the_retry(spec, monkeypatch):
    aif = Aif((409, QUEUED))
    _send(spec, monkeypatch, aif)
    _break_status(spec)
    run_one_relay()
    assert len(aif.payloads) == 1
    assert _waiting(spec)


def test_an_unreadable_status_at_send_time_queues_nothing(spec, monkeypatch):
    _break_status(spec)
    _send(spec, monkeypatch, Aif((503, "queue unreadable")))
    assert not _waiting(spec)


def test_a_removed_task_drops_the_retry(spec, monkeypatch):
    aif = Aif((409, QUEUED))
    _send(spec, monkeypatch, aif)
    assert _waiting(spec)
    shutil.rmtree(spec)
    run_one_relay()
    assert len(aif.payloads) == 1
    assert not _waiting(spec)


def test_the_identity_record_is_checked_before_a_retry(spec, monkeypatch):
    aif = Aif((409, QUEUED))
    _send(spec, monkeypatch, aif)
    monkeypatch.setattr(source_identity, "refusal", lambda _: "identity mismatch")
    run_one_relay()
    assert len(aif.payloads) == 1
    assert _delivery(spec) == {"state": "failed", "reason": "identity mismatch"}


def test_the_retry_runs_with_completion_events_off(spec, monkeypatch):
    aif = Aif((409, QUEUED), {"success": True})
    _send(spec, monkeypatch, aif)
    monkeypatch.setattr(completion_relay, "relay_once", pytest.fail)

    async def one_pass():
        task = asyncio.create_task(completion_relay.completion_relay_loop(60, False))
        for _ in range(500):
            if _delivery(spec)["state"] == "sent":
                break
            await asyncio.sleep(0.01)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    asyncio.run(one_pass())
    assert len(aif.payloads) == 2
    assert _delivery(spec)["state"] == "sent"


def test_the_server_starts_the_relay_with_completion_events_off(spec, monkeypatch):
    from server import main
    from server.config import get_settings

    started, logged = [], []
    monkeypatch.setattr(main.logger, "info", lambda msg, *_: logged.append(msg))

    async def loop(interval, completions):
        started.append(completions)

    monkeypatch.setattr(completion_relay, "completion_relay_loop", loop)
    monkeypatch.setattr(get_settings(), "COMPLETION_RELAY_ENABLED", False)
    with TestClient(main.app):
        pass
    assert started == [False]
    assert not [m for m in logged if "Completion relay enabled" in m]


def test_an_older_send_does_not_replace_a_newer_results_retry(spec, monkeypatch):
    newer = Aif((409, QUEUED), {"success": True})

    def next_result():
        _rerun(spec)
        write_status_patch(spec, "triager", notify=False, status="triaged")
        _send(spec, monkeypatch, newer)

    aif = During(1, next_result, (409, QUEUED))
    _send(spec, monkeypatch, aif)
    run_one_relay()
    assert len(newer.payloads) == 2
    assert _delivery(spec)["state"] == "sent"
