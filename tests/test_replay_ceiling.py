"""#1889: a replayed completion repeats the token-ceiling stop first reported."""

import json

import pytest
from agents import run_guard, triager
from agents import verify_workspace as vw
from agents import workspace_status as ws


@pytest.fixture
def sent(monkeypatch):
    """Every payload handed to delivery; the first send fails (no outbox)."""
    payloads: list = []

    def deliver(payload):
        payloads.append(payload)
        return len(payloads) > 1

    monkeypatch.setattr(triager, "_deliver_completion", deliver)
    monkeypatch.setattr(run_guard, "_BASE", {})
    monkeypatch.setenv("TFACTORY_RUN_TOKEN_CEILING", "100")
    return payloads


def _spend(spec, tokens):
    path = spec / "status.json"
    status = json.loads(path.read_text()) if path.exists() else {}
    status["usage"] = {"input_tokens": tokens, "output_tokens": 0}
    status.setdefault("correlation_key", 42)
    path.write_text(json.dumps(status))


def _run(tmp_path, tokens, **fields):
    spec = tmp_path / "workspaces" / "p" / "specs" / "s"
    spec.mkdir(parents=True)
    _spend(spec, 0)
    run_guard.ceiling_exceeded(spec)  # the run's baseline
    _spend(spec, tokens)
    ws.write_status_patch(
        spec,
        "triager",
        status="triaged",
        verdicts_count=1,
        accepted_count=1,
        **fields,
    )
    return spec


@pytest.mark.parametrize("tokens", [500, 5])
def test_a_replay_in_a_new_process_repeats_the_first_report(tmp_path, sent, tokens):
    _run(tmp_path, tokens)
    run_guard._BASE.clear()  # the web server restarted

    ws.replay_completions(tmp_path)

    first, replay = sent
    assert replay["id"] == first["id"]
    assert replay["outcome"] == first["outcome"]
    assert replay.get("halt_reason") == first.get("halt_reason")
    if tokens > 100:
        assert (
            replay["halt_reason"] == "token_ceiling: run used 500 tokens, ceiling 100"
        )


_SENTENCE = "token_ceiling: run used 500 tokens, ceiling 100"


@pytest.mark.parametrize(
    ("completion_id", "record"),
    [
        ("r2", {"id": "r1", "reason": _SENTENCE}),  # a newer result
        ("r1", {"id": "r1", "reason": "sandbox text"}),
        (None, {"id": None, "reason": _SENTENCE}),  # planted
        ("", {"id": "", "reason": _SENTENCE}),
        (7, {"id": 7, "reason": _SENTENCE}),
        ("r1", "text"),
        ("r1", [_SENTENCE]),
        ("r1", None),
    ],
)
def test_a_bad_stored_reason_is_ignored(completion_id, record):
    status = {
        "status": "triaged",
        "completion_id": completion_id,
        "completion_ceiling": record,
    }
    assert vw.recorded_ceiling(status) is None


@pytest.mark.parametrize("state", ["evaluating", None, ["triaged"]])
def test_a_stored_reason_needs_a_final_status(state):
    record = {"id": "r1", "reason": _SENTENCE}
    status = {"status": state, "completion_id": "r1", "completion_ceiling": record}
    assert vw.recorded_ceiling(status) is None


def test_a_stored_reason_only_speaks_for_its_own_result(tmp_path, sent):
    spec = _run(tmp_path, 500)
    run_guard._BASE.clear()
    status = ws.read_status(spec)

    own = triager._build_completion_envelope(spec, status)
    newer = triager._build_completion_envelope(spec, status | {"completion_id": "r2"})

    assert own["halt_reason"] == _SENTENCE
    assert not str(newer.get("halt_reason", "")).startswith("token_ceiling")


def test_usage_written_with_the_final_status_is_counted(tmp_path, sent):
    _run(tmp_path, 5, usage={"input_tokens": 500, "output_tokens": 0})
    run_guard._BASE.clear()

    ws.replay_completions(tmp_path)

    first, replay = sent
    assert first["halt_reason"] == replay.get("halt_reason") == _SENTENCE


def _restore_status(tmp_path, doc, marker_reason, stage_completion=None):
    (tmp_path / "status.json").write_text(json.dumps(doc))
    marker = {"ceiling_reason": marker_reason}
    (tmp_path / vw.PUSHED_BACK_MARKER).write_text(json.dumps(marker))
    vw._leave_one_announcer(tmp_path, stage_completion)
    return json.loads((tmp_path / "status.json").read_text())


@pytest.mark.parametrize("owed", ["r1", None])
def test_a_published_restore_keeps_only_a_display_reason(tmp_path, owed):
    doc = {
        "status": "triaged",
        "completion_id": owed,
        "completion_ceiling": {"id": owed, "reason": _SENTENCE},
    }
    restored = _restore_status(tmp_path, doc, _SENTENCE, stage_completion=print)
    assert restored == {"status": "triaged", "restored_ceiling": _SENTENCE}  # #1927


def test_a_restore_keeps_the_stored_reason_over_the_marker(tmp_path):
    record = {"id": "r1", "reason": _SENTENCE}
    doc = {"status": "triaged", "completion_id": "r1", "completion_ceiling": record}
    later = "token_ceiling: run used 900 tokens, ceiling 100"
    assert _restore_status(tmp_path, doc, later)["completion_ceiling"] == record


def test_a_restore_without_a_marker_reason_adds_nothing(tmp_path):
    doc = {"status": "triaged", "completion_id": "r1"}
    assert _restore_status(tmp_path, doc, None) == doc
    earlier = {**doc, "restored_ceiling": _SENTENCE}  # #1927: from an earlier run
    assert _restore_status(tmp_path, earlier, None) == doc


def test_a_later_status_write_does_not_add_a_reason(tmp_path, sent):
    spec = _run(tmp_path, 5)  # first reported as success
    _spend(spec, 500)

    ws.write_status_patch(spec, "triager", phase="x", notify=False)

    assert "completion_ceiling" not in ws.read_status(spec)


def test_a_published_restore_with_nothing_to_drop_leaves_the_file(tmp_path):
    (tmp_path / "status.json").write_text('{"status": "triaged"}\n')
    vw._leave_one_announcer(tmp_path, print)
    assert (tmp_path / "status.json").read_text() == '{"status": "triaged"}\n'
