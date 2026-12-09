"""Tests for the handback sender + Triager hook (P4 / #185).

No real AIFactory: every send path injects a fake ``sender_fn`` (or stays
dry-run), so the suite asserts the dry-run/opt-in contract without a network.
"""

from __future__ import annotations

import json

import pytest
from agents.handback import build_correction_request
from agents.handback.send import _tested_sha, send_correction
from agents.handback.trigger import maybe_handback

SOURCE = {
    "aifactory": {
        "project_id": "demo",
        "spec_id": "001-login",
        "api_url": "http://localhost:3101",
        "task_id": "demo:001-login",
    }
}
VERDICTS = {
    "verdicts": [
        {"test_id": "t_ok", "verdict": "accept"},
        {"test_id": "t_bad", "verdict": "reject", "reasons": ["boom"], "lane": "api"},
    ]
}
TRIAGE = {"rejected": [{"test_id": "t_bad", "test_file": "tests/test_x.py"}]}


def _request():
    return build_correction_request(VERDICTS, TRIAGE, SOURCE)


# ── send_correction: artifacts always; POST only when dry_run=False+confirm ──


def test_dry_run_writes_artifacts_and_does_not_send(tmp_path) -> None:
    calls = []
    res = send_correction(
        _request(),
        tmp_path,
        dry_run=True,
        confirm=False,
        sender_fn=lambda p: calls.append(p) or {},
        now="2026-06-03T00:00:00+00:00",
    )
    assert res.ok and not res.sent and res.dry_run
    assert calls == []  # sender never invoked on the dry-run path
    assert (tmp_path / "findings" / "handback_request.md").exists()
    doc = json.loads((tmp_path / "findings" / "handback_request.json").read_text())
    assert doc["generated_at"] == "2026-06-03T00:00:00+00:00"
    assert doc["dry_run"] is True
    assert doc["aifactory_task_id"] == "demo:001-login"
    assert doc["failing_tests"][0]["test_id"] == "t_bad"


def test_confirmed_live_send_calls_sender_with_payload(tmp_path) -> None:
    captured = {}

    def fake(payload):
        captured.update(payload)
        return {"success": True, "task_id": "demo:001-login", "status": "qa_fixing"}

    res = send_correction(
        _request(), tmp_path, dry_run=False, confirm=True, sender_fn=fake
    )
    assert res.ok and res.sent
    assert res.response["status"] == "qa_fixing"
    assert captured["task_id"] == "demo:001-login"
    assert captured["api_url"] == "http://localhost:3101"
    assert captured["confirm"] is True
    assert "QA Fix Request" in captured["fix_request_md"]


def test_send_payload_carries_self_callback(tmp_path, monkeypatch) -> None:
    """The handback payload self-references TFactory so AIFactory can call back."""
    monkeypatch.setenv("TFACTORY_SELF_API_URL", "http://tfactory.local:3103")
    captured = {}
    send_correction(
        _request(),
        tmp_path,
        dry_run=False,
        confirm=True,
        sender_fn=lambda p: captured.update(p) or {},
    )
    assert captured["tfactory_task_id"] == "demo:001-login"
    assert (
        captured["tfactory_callback_url"]
        == "http://tfactory.local:3103/api/handback/aifactory-complete"
    )


def test_send_payload_carries_tested_sha(tmp_path) -> None:
    upper_sha = "A1B2C3D4" * 5
    writer_sha = "f" * 40
    (tmp_path / "status.json").write_text(
        json.dumps(
            {
                "tested_sha": upper_sha,
                "git_writer": {"commit_sha": writer_sha},
            }
        )
    )
    captured = {}
    send_correction(
        _request(),
        tmp_path,
        dry_run=False,
        confirm=True,
        sender_fn=lambda p: captured.update(p) or {},
    )
    expected = upper_sha.lower()
    assert captured["tested_sha"] == expected
    assert captured["tested_sha"] != writer_sha
    doc = json.loads((tmp_path / "findings" / "handback_request.json").read_text())
    assert doc["tested_sha"] == expected


@pytest.mark.parametrize(
    "status_content",
    [
        None,
        json.dumps({"other": "value"}),
        json.dumps({"tested_sha": "a" * 39}),
        json.dumps([]),
        json.dumps({"tested_sha": 12345}),
    ],
    ids=["no_file", "no_key", "short_39", "non_dict", "non_string"],
)
def test_tested_sha_is_none_when_unknown(tmp_path, status_content) -> None:
    if status_content is not None:
        (tmp_path / "status.json").write_text(status_content)
    assert _tested_sha(tmp_path) is None


def test_default_sender_forwards_callback_fields(monkeypatch) -> None:
    """default_sender includes the self-reference in the POST body to AIFactory."""
    from agents.handback import send as send_mod

    sent_body = {}

    class _Resp:
        def read(self):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=0):
        sent_body.update(json.loads(req.data.decode()))
        return _Resp()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    send_mod.default_sender(
        {
            "api_url": "http://localhost:3101",
            "task_id": "demo:001-login",
            "fix_request_md": "# fix",
            "source": "triage",
            "confirm": True,
            "tfactory_task_id": "demo:001-login",
            "tfactory_callback_url": "http://tfactory.local:3103/api/handback/aifactory-complete",
            "tested_sha": "a" * 40,
        }
    )
    assert sent_body["tfactory_task_id"] == "demo:001-login"
    assert sent_body["tfactory_callback_url"].endswith(
        "/api/handback/aifactory-complete"
    )
    assert sent_body["tested_sha"] == "a" * 40


@pytest.mark.parametrize(
    ("token", "api_url", "expected"),
    [
        ("tok", "http://localhost:3101", "Bearer tok"),
        (None, "http://localhost:3101", None),
        # The token never leaves the configured origin.
        ("tok", "http://127.0.0.1:3101", None),
    ],
    ids=["token", "no_token", "foreign_origin"],
)
def test_default_sender_auth_header(monkeypatch, token, api_url, expected) -> None:
    """#1445: the bearer token rides only to the configured AIFactory origin."""
    import io

    from agents.handback import send as send_mod

    monkeypatch.delenv("APP_API_TOKEN", raising=False)
    if token:
        monkeypatch.setenv("APP_API_TOKEN", token)
    monkeypatch.setenv("TFACTORY_AIFACTORY_API_URL", "http://localhost:3101")
    seen = {}

    def fake_urlopen(req, timeout=0):
        seen["auth"] = req.get_header("Authorization")
        return io.BytesIO(b"{}")

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    send_mod.default_sender(
        {"api_url": api_url, "task_id": "x", "fix_request_md": "m", "confirm": True}
    )
    assert seen["auth"] == expected


def test_not_confirmed_does_not_send_even_if_not_dry_run(tmp_path) -> None:
    calls = []
    res = send_correction(
        _request(),
        tmp_path,
        dry_run=False,
        confirm=False,
        sender_fn=lambda p: calls.append(p) or {},
    )
    assert not res.sent and calls == []


def test_unreachable_sender_is_graceful(tmp_path) -> None:
    def boom(payload):
        raise ConnectionError("AIFactory down")

    res = send_correction(
        _request(), tmp_path, dry_run=False, confirm=True, sender_fn=boom
    )
    assert res.ok is False and res.sent is False
    assert "ConnectionError" in res.error
    # Artifact still written despite the failed send.
    assert (tmp_path / "findings" / "handback_request.md").exists()


def test_nothing_to_hand_back_writes_nothing(tmp_path) -> None:
    req = build_correction_request(
        {"verdicts": [{"test_id": "a", "verdict": "accept"}]}, None, SOURCE
    )
    res = send_correction(req, tmp_path, dry_run=True)
    assert res.ok and not res.sent
    assert not (tmp_path / "findings").exists()


# ── maybe_handback (the Triager hook) ────────────────────────────────────


def _seed_workspace(tmp_path):
    (tmp_path / "findings").mkdir(parents=True)
    (tmp_path / "context").mkdir(parents=True)
    (tmp_path / "findings" / "verdicts.json").write_text(json.dumps(VERDICTS))
    (tmp_path / "findings" / "triage_report.json").write_text(json.dumps(TRIAGE))
    (tmp_path / "context" / "source.json").write_text(json.dumps(SOURCE))


def test_hook_prepares_by_default_but_does_not_send(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("TFACTORY_HANDBACK_PREPARE", raising=False)
    monkeypatch.delenv("TFACTORY_HANDBACK_SEND", raising=False)
    _seed_workspace(tmp_path)
    calls = []
    res = maybe_handback(tmp_path, sender_fn=lambda p: calls.append(p) or {})
    assert res is not None and res.sent is False  # prepared, not sent
    assert calls == []
    assert (tmp_path / "findings" / "handback_request.md").exists()


def test_hook_sends_when_opted_in(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("TFACTORY_HANDBACK_SEND", "1")
    _seed_workspace(tmp_path)
    calls = []
    res = maybe_handback(
        tmp_path, sender_fn=lambda p: calls.append(p) or {"success": True}
    )
    assert res is not None and res.sent is True
    assert len(calls) == 1


def test_hook_disabled_by_prepare_flag(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("TFACTORY_HANDBACK_PREPARE", "0")
    _seed_workspace(tmp_path)
    assert maybe_handback(tmp_path) is None
    assert not (tmp_path / "findings" / "handback_request.md").exists()


def test_hook_noop_when_no_failures(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("TFACTORY_HANDBACK_SEND", raising=False)
    (tmp_path / "findings").mkdir(parents=True)
    (tmp_path / "context").mkdir(parents=True)
    (tmp_path / "findings" / "verdicts.json").write_text(
        json.dumps({"verdicts": [{"test_id": "a", "verdict": "accept"}]})
    )
    (tmp_path / "context" / "source.json").write_text(json.dumps(SOURCE))
    assert maybe_handback(tmp_path) is None


def test_hook_noop_when_artifacts_missing(tmp_path) -> None:
    assert maybe_handback(tmp_path) is None  # no verdicts/source → None, no raise


# ── CLI: python -m agents.handback <spec_dir> [--send] ───────────────────


from agents.handback.__main__ import main as handback_main  # noqa: E402


def test_cli_preview_writes_artifact_and_no_send(tmp_path, capsys) -> None:
    _seed_workspace(tmp_path)
    rc = handback_main([str(tmp_path)])  # no --send → dry-run
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True and out["sent"] is False
    assert (tmp_path / "findings" / "handback_request.md").exists()


def test_cli_nothing_to_hand_back(tmp_path, capsys) -> None:
    (tmp_path / "findings").mkdir(parents=True)
    (tmp_path / "context").mkdir(parents=True)
    (tmp_path / "findings" / "verdicts.json").write_text(
        json.dumps({"verdicts": [{"test_id": "a", "verdict": "accept"}]})
    )
    (tmp_path / "context" / "source.json").write_text(json.dumps(SOURCE))
    rc = handback_main([str(tmp_path)])
    assert rc == 0
    assert "Nothing to hand back" in capsys.readouterr().out


def test_cli_missing_artifacts_errors(tmp_path) -> None:
    assert handback_main([str(tmp_path)]) == 2
