"""A new commit of the same task is ingested once the earlier run has ended (#1952)."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest

_BACKEND = Path(__file__).parent.parent / "apps" / "backend"
_WEB = Path(__file__).parent.parent / "apps" / "web-server"
for _path in (_BACKEND, _WEB):
    if str(_path) not in sys.path:
        sys.path.insert(0, str(_path))

from agents import source_identity, task_lock  # noqa: E402
from agents.handback.rerun import VerifyJobUnfinishedError  # noqa: E402
from agents.tools_pkg.tools import task_control  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from server.routes import specs  # noqa: E402

SPEC = "## Acceptance Criteria\n- The branch works"
VERDICTS = {"verdicts": [{"test_id": "t1", "verdict": "reject"}]}


def _git(cwd, *args) -> str:
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(origin: Path, text: str) -> str:
    (origin / "file.txt").write_text(text)
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", text)
    return _git(origin, "rev-parse", "HEAD")


@pytest.fixture
def env(tmp_path, monkeypatch):
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "build")
    _git(origin, "config", "user.email", "test@example.test")
    _git(origin, "config", "user.name", "Test")
    first = _commit(origin, "one")
    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", str(origin), str(clone))

    async def ensure(*_a, **_kw):
        return str(clone)

    projects = {"p": {"name": "p", "path": str(clone)}}
    monkeypatch.setattr("server.routes.projects.load_projects", lambda: projects)
    monkeypatch.setattr(specs, "_ensure_project_clone", ensure)
    monkeypatch.setenv("TFACTORY_WORKSPACE_ROOT", str(tmp_path / "ws"))
    monkeypatch.setenv("TFACTORY_AUTO_PLAN", "0")
    spec_dir = tmp_path / "ws" / "workspaces" / "p" / "specs" / "s"
    return origin, first, spec_dir


async def _ingest(sha: str | None):
    return await specs.ingest_spec(
        specs.SpecIngestRequest(
            project_id="p",
            spec_id="s",
            spec_text=SPEC,
            source_branch="build",
            source_sha=sha,
        )
    )


def _json(path: Path) -> dict:
    return json.loads(path.read_text())


def _end(spec_dir: Path, status: str = "triaged") -> None:
    path = spec_dir / "status.json"
    path.write_text(json.dumps({**_json(path), "status": status}))
    (spec_dir / "findings" / "verdicts.json").write_text(json.dumps(VERDICTS))
    (spec_dir / "findings" / "triage_report.md").write_text("first report")
    source = spec_dir / "context" / "source.json"
    source.write_text(
        json.dumps(
            {
                **_json(source),
                "correction_cycle": 2,
                "last_failure_signature": ["t1"],
                "round1_ledger": {"failing": ["t1"]},
            }
        )
    )


async def _refused(sha: str | None) -> str:
    with pytest.raises(HTTPException) as err:
        await _ingest(sha)
    assert err.value.status_code == 409
    return str(err.value.detail)


@pytest.mark.parametrize("ended", [False, True])
async def test_the_same_commit_stays_refused(env, ended):
    _, first, spec_dir = env
    await _ingest(first)
    if ended:
        _end(spec_dir)
    before = (spec_dir / "status.json").read_text()
    await _refused(first)
    await _refused(None)  # a sender that names no commit keeps today's answer
    assert (spec_dir / "status.json").read_text() == before


@pytest.mark.parametrize(
    "status", ["pending", "planning", "triaging", "evaluated", "stalled"]
)
async def test_a_new_commit_waits_for_the_running_attempt(env, status):
    origin, first, spec_dir = env
    await _ingest(first)
    _end(spec_dir, status)
    second = _commit(origin, "two")
    before = (spec_dir / "context" / "source.json").read_text()
    assert not (await _refused(second)).startswith("spec already exists")
    assert (await _refused(first)).startswith("spec already exists")
    assert (spec_dir / "context" / "source.json").read_text() == before
    assert (spec_dir / ".worktree" / "file.txt").read_text() == "one"


async def test_a_new_commit_is_tested_after_the_end(env):
    origin, first, spec_dir = env
    await _ingest(first)
    _end(spec_dir)
    second = _commit(origin, "two")

    result = await _ingest(second)

    assert result["source_sha"] == second
    assert (spec_dir / ".worktree" / "file.txt").read_text() == "two"
    status = _json(spec_dir / "status.json")
    assert status["status"] == "pending"
    assert status["previous_run"]["status"] == "triaged"
    assert status["rerun_count"] == 1
    findings = spec_dir / "findings"
    assert not (findings / "verdicts.json").exists()
    assert not (findings / "triage_report.md").exists()
    assert _json(findings / "previous_run" / "verdicts.json") == VERDICTS
    assert (findings / "previous_run" / "triage_report.md").read_text() == (
        "first report"
    )
    source = _json(spec_dir / "context" / "source.json")
    assert source["correction_cycle"] == 2
    assert source["last_failure_signature"] == ["t1"]
    assert source["round1_ledger"] == {"failing": ["t1"]}
    assert list((spec_dir.parent.parent / ".replaced").iterdir()) == []


@pytest.mark.parametrize("status", ["evaluator_failed", "evaluated_empty", "stuck"])
async def test_a_run_the_evaluator_ended_is_replaced(env, status):
    origin, first, spec_dir = env
    await _ingest(first)
    _end(spec_dir, status)
    second = _commit(origin, "two")
    assert (await _ingest(second))["source_sha"] == second


async def test_a_stopped_attempt_keeps_its_verdicts(env):
    origin, first, spec_dir = env
    await _ingest(first)
    _end(spec_dir, "planner_failed")
    path = spec_dir / "status.json"
    path.write_text(json.dumps({**_json(path), "phase": "stopped"}))

    await _ingest(_commit(origin, "two"))

    kept = spec_dir / "findings" / "previous_run" / "verdicts.json"
    assert _json(kept) == VERDICTS
    assert "rerun_count" not in _json(path)


async def test_the_attached_pr_still_gets_the_verdict(env):
    origin, first, spec_dir = env
    await _ingest(first)
    await specs.attach_pr("p", "s", specs.PrAttachRequest(pr_number=7))
    _end(spec_dir)

    await _ingest(_commit(origin, "two"))

    assert source_identity.load(spec_dir)["pr_number"] == 7


async def test_a_run_with_no_verdict_keeps_the_older_one(env):
    origin, first, spec_dir = env
    await _ingest(first)
    _end(spec_dir)
    await _ingest(_commit(origin, "two"))
    path = spec_dir / "status.json"
    path.write_text(json.dumps({**_json(path), "status": "planner_failed"}))

    await _ingest(_commit(origin, "three"))

    kept = spec_dir / "findings" / "previous_run" / "verdicts.json"
    assert _json(kept) == VERDICTS
    assert _json(spec_dir / "status.json")["previous_run"]["status"] == "triaged"


async def test_a_repeat_of_a_commit_the_branch_has_passed_is_refused(env):
    # The sender names a commit, the branch tip is already newer: the repeat of
    # that send must not start a third run.
    origin, first, spec_dir = env
    _commit(origin, "two")
    result = await _ingest(first)
    assert result["source_sha"] != first
    _end(spec_dir)
    before = (spec_dir / "status.json").read_text()
    await _refused(first)
    assert (spec_dir / "status.json").read_text() == before


async def test_an_older_commit_of_the_tested_tree_is_refused(env):
    # Named the tip the first time, an ancestor of it the second: same tree.
    origin, first, spec_dir = env
    await _ingest(_commit(origin, "two"))
    _end(spec_dir)
    before = _snapshot(spec_dir)
    assert (await _refused(first)).startswith("spec already exists")
    assert _snapshot(spec_dir) == before


async def test_a_live_verify_job_blocks_the_new_commit(env, monkeypatch):
    origin, first, spec_dir = env
    await _ingest(first)
    _end(spec_dir)

    async def running(_spec_dir):
        raise VerifyJobUnfinishedError

    monkeypatch.setattr("agents.handback.rerun.refuse_while_verify_job_runs", running)
    # A repeat still reads as delivered; a new commit says it was not taken.
    assert (await _refused(first)).startswith("spec already exists")
    assert "may still be working" in await _refused(_commit(origin, "two"))
    assert (spec_dir / "findings" / "verdicts.json").exists()


def _snapshot(spec_dir: Path) -> tuple:
    return (
        (spec_dir / "status.json").read_text(),
        (spec_dir / "context" / "source.json").read_text(),
        (spec_dir / "findings" / "verdicts.json").read_text(),
        (spec_dir / ".worktree" / "file.txt").read_text(),
    )


async def _ended(env) -> tuple:
    origin, first, spec_dir = env
    await _ingest(first)
    _end(spec_dir)
    return origin, first, spec_dir


async def test_a_commit_not_pushed_yet_keeps_the_run_until_it_is(env):
    origin, _, spec_dir = await _ended(env)
    _git(origin, "checkout", "-q", "-b", "local")
    later = _commit(origin, "two")
    _git(origin, "checkout", "-q", "build")
    before = _snapshot(spec_dir)

    detail = await _refused(later)

    assert not detail.startswith("spec already exists")
    assert _snapshot(spec_dir) == before
    _git(origin, "merge", "-q", "--ff-only", "local")
    assert (await _ingest(later))["source_sha"] == later


async def test_a_failed_checkout_keeps_the_run_and_a_retry_works(env):
    origin, _, spec_dir = await _ended(env)
    second = _commit(origin, "two")
    before = _snapshot(spec_dir)
    away = origin.with_name("away")
    origin.rename(away)

    assert not (await _refused(second)).startswith("spec already exists")
    assert _snapshot(spec_dir) == before

    away.rename(origin)
    assert (await _ingest(second))["source_sha"] == second


async def test_a_first_commit_not_pushed_yet_is_tested_later(env):
    origin, _, spec_dir = env
    _git(origin, "checkout", "-q", "-b", "local")
    later = _commit(origin, "two")
    _git(origin, "checkout", "-q", "build")
    await _ingest(later)
    _end(spec_dir)
    _git(origin, "merge", "-q", "--ff-only", "local")
    assert (await _ingest(later))["source_sha"] == later


async def test_a_new_commit_the_branch_has_passed_is_tested(env):
    origin, _, spec_dir = await _ended(env)
    second = _commit(origin, "two")
    third = _commit(origin, "three")
    assert (await _ingest(second))["source_sha"] == third


async def test_only_a_full_sha_replaces_a_run(env):
    origin, first, spec_dir = await _ended(env)
    second = _commit(origin, "two")
    before = _snapshot(spec_dir)
    for sha in (second[:12], "build", first.upper()):
        await _refused(sha)
    assert _snapshot(spec_dir) == before
    assert (await _ingest(second.upper()))["source_sha"] == second


async def test_a_run_with_no_identity_record_is_kept(env):
    origin, first, spec_dir = await _ended(env)
    source_identity.record_path(spec_dir).unlink()
    before = _snapshot(spec_dir)
    await _refused(first)
    await _refused(_commit(origin, "two"))
    assert _snapshot(spec_dir) == before


async def test_a_live_planner_blocks_the_new_commit(env, monkeypatch):
    origin, _, spec_dir = await _ended(env)
    before = _snapshot(spec_dir)
    monkeypatch.setattr("agents.planner.live_planner", lambda _d: object())
    detail = await _refused(_commit(origin, "two"))
    assert not detail.startswith("spec already exists")
    assert _snapshot(spec_dir) == before


async def test_a_run_restarted_before_the_move_is_given_back(env, monkeypatch):
    origin, _, spec_dir = await _ended(env)
    move = task_control._move_attempt

    def restarted(source: Path, target: Path) -> bool:
        if source == spec_dir:
            path = source / "status.json"
            path.write_text(json.dumps({**_json(path), "status": "planning"}))
        return move(source, target)

    monkeypatch.setattr(task_control, "_move_attempt", restarted)
    detail = await _refused(_commit(origin, "two"))
    assert not detail.startswith("spec already exists")
    assert _json(spec_dir / "status.json")["status"] == "planning"
    assert (spec_dir / ".worktree" / "file.txt").read_text() == "one"
    assert (spec_dir / "findings" / "verdicts.json").exists()


async def test_a_failed_write_gives_the_ended_run_back(env, monkeypatch):
    origin, first, spec_dir = env
    await _ingest(first)
    _end(spec_dir)
    second = _commit(origin, "two")

    def fail(*_a, **_kw):
        raise OSError("disk full")

    monkeypatch.setattr(task_control, "write_json_atomic", fail)
    with pytest.raises(OSError):
        await _ingest(second)
    assert _json(spec_dir / "status.json")["status"] == "triaged"
    assert (spec_dir / "findings" / "triage_report.md").read_text() == "first report"


@pytest.mark.parametrize("live", ["review_lane", "packed_result"])
async def test_a_run_still_at_work_is_kept_whatever_its_status_says(env, live):
    origin, first, spec_dir = await _ended(env)
    if live == "review_lane":  # it never sets ``status``
        path = spec_dir / "status.json"
        now = datetime.now(UTC).isoformat()
        doc = {**_json(path), "review_status": "reviewing", "updated_at": now}
        path.write_text(json.dumps(doc))
    else:  # the Job has ended, its workspace is not restored yet
        ref = {"workspace_uri": "file:///none", "job_id": "j1"}
        (spec_dir / "worker_ref.json").write_text(json.dumps(ref))
    before = _snapshot(spec_dir)

    assert "may still be working" in await _refused(_commit(origin, "two"))
    assert (await _refused(first)).startswith("spec already exists")
    assert _snapshot(spec_dir) == before


async def test_the_live_work_check_runs_under_the_task_lock(env, monkeypatch):
    origin, _, spec_dir = await _ended(env)
    (spec_dir / "worker_ref.json").write_text("{}")
    # A killed replacement left the old attempt set aside.
    aside = spec_dir.parent.parent / ".replaced" / "s.old"
    aside.parent.mkdir(exist_ok=True)
    task_lock.start(spec_dir, aside)
    spec_dir.rename(aside)
    seen = []

    async def probe(checked):
        with pytest.raises(task_lock.TaskBusyError), task_lock.task_lock(checked):
            pass
        seen.append((checked / "worker_ref.json").exists())

    monkeypatch.setattr("agents.handback.rerun.refuse_while_verify_job_runs", probe)
    await _ingest(_commit(origin, "two"))
    assert seen == [True]


async def test_a_failed_first_ingest_is_announced_after_the_lock(env, monkeypatch):
    origin, first, _ = env
    free = []

    def announce(spec_dir):
        with task_lock.task_lock(spec_dir):
            free.append(_json(spec_dir / "status.json")["status"])

    monkeypatch.setattr("agents.workspace_status.notify_terminal", announce)
    origin.rename(origin.with_name("away"))

    await _ingest(first)

    assert free == ["failed"]


async def test_a_rewritten_source_file_does_not_forget_the_named_commit(env):
    origin, first, spec_dir = env
    _commit(origin, "two")
    await _ingest(first)
    _end(spec_dir)
    source = spec_dir / "context" / "source.json"
    doc = _json(source)
    del doc["requested_sha"]
    source.write_text(json.dumps(doc))
    _commit(origin, "three")

    assert (await _refused(first)).startswith("spec already exists")


async def test_a_stopped_attempt_keeps_its_rerun_count(env):
    origin, first, spec_dir = env
    await _ingest(first)
    path = spec_dir / "status.json"
    doc = {**_json(path), "status": "planner_failed", "phase": "stopped"}
    path.write_text(json.dumps({**doc, "rerun_count": 2}))

    await _ingest(_commit(origin, "two"))

    assert _json(path)["rerun_count"] == 2


async def test_the_reports_of_a_run_with_no_verdict_are_set_aside(env):
    origin, _, spec_dir = await _ended(env)
    (spec_dir / "findings" / "verdicts.json").write_text('{"verdicts": []}')

    await _ingest(_commit(origin, "two"))

    kept = spec_dir / "findings" / "triage_report.md.superseded"
    assert kept.read_text() == "first report"
