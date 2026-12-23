"""Tests for the handback sender + Triager hook (P4 / #185).

No real AIFactory: every send path injects a fake ``sender_fn`` (or stays
dry-run), so the suite asserts the dry-run/opt-in contract without a network.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from agents.handback import build_correction_request
from agents.handback.send import _tested_sha, send_correction
from agents.handback.trigger import maybe_handback

pytestmark = pytest.mark.usefixtures("trust_identity_file")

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


# ── #1647 step 7: handback-time baseline sha recorded in source.json ─────


def _git_run(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _seed_handback_git(tmp_path: Path) -> tuple[Path, Path, str, str]:
    """Create spec dir + .worktree git repo with handover commit + TFactory test commit."""
    spec = tmp_path / "workspaces" / "demo" / "specs" / "001-login"
    (spec / "context").mkdir(parents=True)
    wt = spec / ".worktree"
    wt.mkdir()
    _git_run(wt, "init", "-q", "-b", "main")
    (wt / "app.py").write_text("VALUE = 1\n")
    _git_run(wt, "add", "-A")
    _git_run(wt, "commit", "-q", "-m", "handover")
    handover_sha = _git_run(wt, "rev-parse", "HEAD")

    (wt / "tests").mkdir()
    (wt / "tests" / "test_gen.py").write_text("def test_gen():\n    assert True\n")
    _git_run(wt, "add", "-A")
    _git_run(wt, "commit", "-q", "-m", "tfactory: add generated test")
    tfactory_sha = _git_run(wt, "rev-parse", "HEAD")

    source = {**SOURCE, "source_sha": handover_sha}
    (spec / "context" / "source.json").write_text(json.dumps(source))
    return spec, wt, handover_sha, tfactory_sha


def test_send_records_handback_sha_and_guard_accepts_earlier_tfactory_commit(
    tmp_path,
) -> None:
    from agents.handback.change_guard import check_correction

    spec, wt, handover_sha, tfactory_sha = _seed_handback_git(tmp_path)

    res = send_correction(
        _request(),
        spec,
        dry_run=False,
        confirm=True,
        sender_fn=lambda p: {"success": True},
    )
    assert res.ok and res.sent

    source = json.loads((spec / "context" / "source.json").read_text())
    assert source["handback_sha"] == tfactory_sha
    assert source["source_sha"] == handover_sha
    assert source["aifactory"] == SOURCE["aifactory"]

    # AIFactory commits a non-test fix after handback.
    (wt / "app.py").write_text("VALUE = 2\n")
    _git_run(wt, "commit", "-q", "-am", "aifactory: fix app")

    guard = check_correction(spec, wt, "")
    assert guard["status"] == "accepted"
    assert guard["base_kind"] == "handback"
    assert guard["base_sha"] == tfactory_sha


def test_send_dry_run_and_failed_send_do_not_record_handback_sha(tmp_path) -> None:
    spec, _, handover_sha, _ = _seed_handback_git(tmp_path)

    dry = send_correction(_request(), spec, dry_run=True, confirm=False)
    assert dry.ok and not dry.sent
    assert "handback_sha" not in json.loads(
        (spec / "context" / "source.json").read_text()
    )

    def _boom(_payload):
        raise ConnectionError("down")

    failed = send_correction(
        _request(), spec, dry_run=False, confirm=True, sender_fn=_boom
    )
    assert not failed.ok and not failed.sent
    source = json.loads((spec / "context" / "source.json").read_text())
    assert source["source_sha"] == handover_sha
    assert "handback_sha" not in source


def test_send_recording_failure_leaves_old_baseline_and_succeeds(
    tmp_path, monkeypatch
) -> None:
    spec, _, handover_sha, _ = _seed_handback_git(tmp_path)
    monkeypatch.setattr(
        "agents.handback.send.os.replace",
        lambda *_a, **_k: (_ for _ in ()).throw(OSError("disk full")),
    )

    res = send_correction(
        _request(),
        spec,
        dry_run=False,
        confirm=True,
        sender_fn=lambda p: {"success": True},
    )
    assert res.ok and res.sent
    source = json.loads((spec / "context" / "source.json").read_text())
    assert source["source_sha"] == handover_sha
    assert "handback_sha" not in source
    assert list((spec / "context").glob("*.tmp")) == []


def test_send_captures_head_before_sender_advances_it(tmp_path) -> None:
    """F2 (#1647): HEAD must be captured before calling sender_fn, and persisted
    only on success."""
    spec, wt, _, pre_send_sha = _seed_handback_git(tmp_path)
    post_send_shas: list[str] = []

    def _advancing_sender(_payload: dict) -> dict:
        (wt / "app.py").write_text("VALUE = 99\n")
        _git_run(wt, "commit", "-q", "-am", "concurrent commit during send")
        post_send_shas.append(_git_run(wt, "rev-parse", "HEAD"))
        return {"success": True}

    res = send_correction(
        _request(),
        spec,
        dry_run=False,
        confirm=True,
        sender_fn=_advancing_sender,
    )
    assert res.ok and res.sent
    assert post_send_shas and post_send_shas[0] != pre_send_sha
    source = json.loads((spec / "context" / "source.json").read_text())
    assert source["handback_sha"] == pre_send_sha


def test_resend_keeps_existing_baseline_until_record_cycle_clears_it(
    tmp_path,
) -> None:
    """F1+F2 (#1647 r4): resend in the same cycle preserves handback_sha and
    guard_base_sha; after record_cycle clears them, the next send records fresh."""
    from agents.handback.loop import record_cycle  # noqa: PLC0415

    spec, wt, _, first_sha = _seed_handback_git(tmp_path)

    res1 = send_correction(
        _request(),
        spec,
        dry_run=False,
        confirm=True,
        sender_fn=lambda _p: {"success": True},
    )
    assert res1.ok and res1.sent
    source = json.loads((spec / "context" / "source.json").read_text())
    assert source["handback_sha"] == first_sha

    # Advance HEAD (simulating a rejected fixer commit) and resend without record_cycle.
    (wt / "app.py").write_text("VALUE = 2\n")
    _git_run(wt, "commit", "-q", "-am", "rejected commit")
    second_sha = _git_run(wt, "rev-parse", "HEAD")
    assert second_sha != first_sha

    res2 = send_correction(
        _request(),
        spec,
        dry_run=False,
        confirm=True,
        sender_fn=lambda _p: {"success": True},
    )
    assert res2.ok and res2.sent
    source = json.loads((spec / "context" / "source.json").read_text())
    assert source["handback_sha"] == first_sha

    # Once record_cycle advances the cycle, the next send records the new HEAD.
    record_cycle(spec, cycle=1, failure_signature={"t_bad"})
    res3 = send_correction(
        _request(),
        spec,
        dry_run=False,
        confirm=True,
        sender_fn=lambda _p: {"success": True},
    )
    assert res3.ok and res3.sent
    source = json.loads((spec / "context" / "source.json").read_text())
    assert source["handback_sha"] == second_sha
