"""CI-native verify lane (#1649).

Every test talks to a fake GitHub through ``httpx.MockTransport``: no network,
no waiting (``sleep`` is a no-op and the deadline is counted in polls).
"""

from __future__ import annotations

import asyncio
import io
import json
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from agents import ci_native_lane as lane
from tools.runners import sandbox_credentials

from tests.test_evaluator import (
    _install_runner_mock,
    _make_test_plan,
    _write_test_file,
)

SHA = "a" * 40
REPO = "o/r"
TOKEN = "ghs_test_token_value"  # noqa: S105 - fake
RUNS = f"/repos/{REPO}/actions/runs/123"
POLICY = """
verify:
  lanes: [ci, jobs]
  ci:
    workflow: factory-verify.yml
    required_jobs: [test]
    junit_artifact: junit
  jobs:
    secrets: [env:A]
"""
CI_ONLY = POLICY.replace("[ci, jobs]", "[ci]")


def _zip(xml: str = '<testsuite tests="10" failures="0" errors="0" skipped="1"/>'):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("junit.xml", xml)
    return buf.getvalue()


def _run(**over: Any) -> dict[str, Any]:
    return {
        "status": "completed",
        "conclusion": "success",
        "path": ".github/workflows/factory-verify.yml",
        "head_branch": "main",
        "head_sha": "b" * 40,
        "event": "workflow_dispatch",
        "display_title": f"factory-verify {SHA}",
        **over,
    }


class FakeGitHub:
    """Answers the lane's requests; ``routes`` overrides a path's response."""

    def __init__(self, policy: str | None = POLICY, **routes: Any) -> None:
        self.requests: list[httpx.Request] = []
        self.routes: dict[str, Any] = {
            f"/repos/{REPO}": {"default_branch": "main"},
            f"/repos/{REPO}/contents": [{"name": "README.md"}]
            + ([{"name": ".factory.yml"}] if policy is not None else []),
            f"/repos/{REPO}/contents/.factory.yml": httpx.Response(
                200, text=policy or ""
            ),
            f"/repos/{REPO}/actions/workflows/factory-verify.yml/dispatches": {
                "workflow_run_id": 123
            },
            RUNS: _run(),
            f"{RUNS}/approvals": [],
            f"{RUNS}/jobs": {
                "total_count": 1,
                "jobs": [{"name": "test", "conclusion": "success"}],
            },
            f"{RUNS}/artifacts": {
                "artifacts": [{"id": 7, "name": "junit", "size_in_bytes": 100}]
            },
            f"/repos/{REPO}/actions/artifacts/7/zip": httpx.Response(
                302, headers={"Location": "https://blob.example/a.zip?sig=x"}
            ),
            "/a.zip": httpx.Response(200, content=_zip()),
            **routes,
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.routes.get(request.url.path, httpx.Response(404))
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return httpx.Response(
                answer.status_code, headers=answer.headers, content=answer.content
            )
        return httpx.Response(200, json=answer)

    def paths(self, method: str | None = None) -> list[str]:
        return [r.url.path for r in self.requests if method in (None, r.method)]


@pytest.fixture
def gate_calls(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Path, Any]]:
    calls: list[tuple[Path, Any]] = []
    monkeypatch.setattr(
        sandbox_credentials,
        "set_jobs_lane_policy",
        lambda spec_dir, refs: calls.append((spec_dir, refs)),
        raising=False,
    )
    return calls


@pytest.fixture
def spec_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seal_identity) -> Path:
    (tmp_path / "context").mkdir()
    (tmp_path / "context" / "source.json").write_text(
        json.dumps(
            {
                "provider": "github",
                "repo_slug": REPO,
                "source_sha": SHA,
                "source_branch": "feature/candidate-branch",
            }
        )
    )
    seal_identity(tmp_path)
    (tmp_path / "status.json").write_text(json.dumps({"status": "generated"}))
    monkeypatch.setenv("TFACTORY_CI_NATIVE_LANE", "1")
    monkeypatch.setenv("GITHUB_TOKEN", TOKEN)
    monkeypatch.setenv("TFACTORY_CI_NATIVE_TIMEOUT_S", "45")
    monkeypatch.setattr(lane, "_CI_RUNS", {})
    monkeypatch.setattr(lane, "_JOBS_LANES", {}, raising=False)
    return tmp_path


async def _noop(_seconds: float) -> None:
    return None


async def _go(spec_dir: Path, gh: FakeGitHub) -> dict[str, Any] | None:
    return await lane.maybe_run_ci_native_lane(
        spec_dir, transport=httpx.MockTransport(gh), sleep=_noop
    )


def _file(spec_dir: Path) -> Path:
    return spec_dir / "findings" / "ci_lane.json"


async def test_flag_unset_does_nothing(spec_dir, gate_calls, monkeypatch):
    monkeypatch.delenv("TFACTORY_CI_NATIVE_LANE")
    gh = FakeGitHub()
    assert await _go(spec_dir, gh) is None
    assert gh.requests == [] and not _file(spec_dir).exists()
    assert gate_calls == [(spec_dir, None)]


@pytest.mark.parametrize("policy", [None, "verify:\n  lanes: [jobs]\n", "other: 1\n"])
async def test_repository_not_opted_in_is_todays_behaviour(
    spec_dir, gate_calls, policy
):
    gh = FakeGitHub(policy)
    assert await _go(spec_dir, gh) is None
    assert gh.paths("POST") == [] and not _file(spec_dir).exists()
    assert gate_calls == [(spec_dir, None)]


@pytest.mark.parametrize(
    ("route", "answer", "reason"),
    [
        (f"/repos/{REPO}/contents", httpx.Response(404), "policy 404"),
        (f"/repos/{REPO}/contents/.factory.yml", httpx.Response(404), "policy 404"),
        (f"/repos/{REPO}/contents/.factory.yml", httpx.Response(500), "policy 500"),
        (f"/repos/{REPO}", httpx.Response(404), "repo 404"),
        (f"/repos/{REPO}", httpx.ConnectError("down"), "policy unreachable"),
        (
            f"/repos/{REPO}/contents/.factory.yml",
            httpx.Response(200, text="verify: [unclosed"),
            "policy invalid",
        ),
        (
            f"/repos/{REPO}/contents/.factory.yml",
            httpx.Response(200, text="verify:\n  lanes: [ci]\n  ci: {workflow: ../x}"),
            "policy invalid",
        ),
        (
            f"/repos/{REPO}/contents/.factory.yml",
            httpx.Response(200, text="#" * (64 * 1024 + 1)),
            "policy invalid",
        ),
    ],
)
async def test_policy_failures_fail_closed(spec_dir, gate_calls, route, answer, reason):
    gh = FakeGitHub(**{route: answer})
    doc = await _go(spec_dir, gh)
    assert doc["ci_run"]["status"] == "blocked" and doc["ci_run"]["reason"] == reason
    assert doc["jobs_lane"]["allowed"] is False
    assert gate_calls[-1] == (spec_dir, frozenset())
    assert gh.paths("POST") == []
    assert json.loads(_file(spec_dir).read_text()) == doc


async def test_no_token_fails_closed(spec_dir, gate_calls, monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN")
    gh = FakeGitHub()
    doc = await _go(spec_dir, gh)
    assert (doc["ci_run"]["status"], doc["ci_run"]["reason"]) == ("blocked", "no token")
    assert doc["jobs_lane"]["allowed"] is False and gh.requests == []
    assert gate_calls[-1] == (spec_dir, frozenset())


async def test_unexpected_error_fails_closed_with_class_name_only(spec_dir, gate_calls):
    gh = FakeGitHub(**{RUNS: ["not", "a", "run"]})
    doc = await _go(spec_dir, gh)
    assert doc["ci_run"]["reason"] == "lane error: AttributeError"
    assert gate_calls[-1] == (spec_dir, frozenset())


async def test_happy_path(spec_dir, gate_calls):
    gh = FakeGitHub()
    doc = await _go(spec_dir, gh)
    assert doc["ci_run"] == {
        "status": "passed",
        "reason": "",
        "run_id": 123,
        "url": f"https://github.com/{REPO}/actions/runs/123",
        "sha": SHA,
        "workflow": "factory-verify.yml",
        "workflow_sha": "b" * 40,
        "jobs": {"test": "success"},
        "junit": {"tests": 10, "failures": 0, "errors": 0, "skipped": 1, "files": 1},
    }
    assert doc["jobs_lane"] == {"allowed": True, "secrets": ["env:A"], "reason": ""}
    (post,) = [r for r in gh.requests if r.method == "POST"]
    assert json.loads(post.content) == {
        "ref": "main",
        "inputs": {"candidate_sha": SHA},
        "return_run_details": True,
    }
    for request in gh.requests:
        assert "candidate-branch" not in str(request.url)
        assert b"candidate-branch" not in request.content
        assert not request.url.path.endswith("/actions/runs")
    assert RUNS in gh.paths("GET")
    assert json.loads((spec_dir / "status.json").read_text())["ci_run"] == doc["ci_run"]
    assert lane.read_ci_run(spec_dir, memory_only=True) == doc["ci_run"]
    # The gate is set before the dispatch, from the policy's refs.
    assert gate_calls == [(spec_dir, None), (spec_dir, frozenset({"env:A"}))]
    policy_read = gh.paths().index(f"/repos/{REPO}/contents/.factory.yml")
    assert policy_read < gh.paths().index(post.url.path)


@pytest.mark.parametrize(
    "answer",
    [httpx.Response(204), {"id": 5}, {"workflow_run_id": "123"}],
)
async def test_dispatch_without_run_id_is_blocked(spec_dir, gate_calls, answer):
    route = f"/repos/{REPO}/actions/workflows/factory-verify.yml/dispatches"
    gh = FakeGitHub(**{route: answer})
    doc = await _go(spec_dir, gh)
    assert doc["ci_run"]["status"] == "blocked"
    assert doc["ci_run"]["reason"] == "dispatch returned no run id"
    assert not any("/actions/runs" in p for p in gh.paths())


@pytest.mark.parametrize("code", [403, 404])
async def test_dispatch_refused_is_blocked(spec_dir, gate_calls, code):
    route = f"/repos/{REPO}/actions/workflows/factory-verify.yml/dispatches"
    gh = FakeGitHub(**{route: httpx.Response(code, text="secret body")})
    doc = await _go(spec_dir, gh)
    assert doc["ci_run"]["status"] == "blocked"
    assert doc["ci_run"]["reason"] == f"dispatch {code}"
    assert gh.paths()[-1] == route
    assert "secret body" not in _file(spec_dir).read_text()


@pytest.mark.parametrize(
    ("over", "status"),
    [
        ({"display_title": "factory-verify " + "c" * 40}, "blocked"),
        ({"path": ".github/workflows/other.yml"}, "blocked"),
        ({"head_branch": "feature"}, "blocked"),
        ({"event": "push"}, "blocked"),
        ({"path": ".github/workflows/factory-verify.yml@main"}, "passed"),
        ({"path": ".github/workflows/factory-verify.yml@refs/heads/main"}, "passed"),
        ({"path": ".github/workflows/factory-verify.yml@feature"}, "blocked"),
    ],
)
async def test_trust_check(spec_dir, gate_calls, over, status):
    doc = await _go(spec_dir, FakeGitHub(**{RUNS: _run(**over)}))
    assert doc["ci_run"]["status"] == status


@pytest.mark.parametrize(
    ("jobs", "state"),
    [([], "missing"), ([{"name": "test", "conclusion": "failure"}], "failure")],
)
async def test_required_job_not_successful_fails(spec_dir, gate_calls, jobs, state):
    doc = await _go(
        spec_dir,
        FakeGitHub(**{f"{RUNS}/jobs": {"total_count": len(jobs), "jobs": jobs}}),
    )
    assert doc["ci_run"]["status"] == "failed"
    assert doc["ci_run"]["jobs"] == {"test": state}
    assert doc["ci_run"]["reason"] == "required job not successful: test"


@pytest.mark.parametrize(
    "conclusions", [("failure", "success"), ("success", "failure")]
)
async def test_all_jobs_with_required_name_must_succeed(
    spec_dir, gate_calls, conclusions
):
    jobs = [{"name": "test", "conclusion": state} for state in conclusions]
    doc = await _go(
        spec_dir,
        FakeGitHub(**{f"{RUNS}/jobs": {"total_count": len(jobs), "jobs": jobs}}),
    )
    assert doc["ci_run"]["status"] == "failed"
    assert doc["ci_run"]["jobs"] == {"test": "failure"}


async def test_truncated_job_list_is_blocked(spec_dir, gate_calls):
    page = [{"name": "test", "conclusion": "success"}] * 100
    jobs = {"total_count": 101, "jobs": page}
    gh = FakeGitHub(**{f"{RUNS}/jobs": jobs})
    doc = await _go(spec_dir, gh)
    assert (doc["ci_run"]["status"], doc["ci_run"]["reason"]) == (
        "blocked",
        "job list truncated",
    )
    assert f"{RUNS}/artifacts" not in gh.paths()


@pytest.mark.parametrize(
    ("route", "answer", "reason"),
    [
        (f"{RUNS}/artifacts", {"artifacts": []}, "junit artifact missing"),
        (
            f"{RUNS}/artifacts",
            {"artifacts": [{"id": 7, "name": "junit", "size_in_bytes": 21 << 20}]},
            "junit artifact too large",
        ),
        (
            "/a.zip",
            httpx.Response(200, content=_zip('<testsuite tests="2" failures="1"/>')),
            "junit reports failures",
        ),
        (
            "/a.zip",
            httpx.Response(200, content=_zip('<testsuite tests="0"/>')),
            "junit empty",
        ),
        ("/a.zip", httpx.Response(200, content=b"not a zip"), "junit unreadable"),
        (
            "/a.zip",
            httpx.Response(
                200,
                content=_zip(
                    '<!DOCTYPE x [<!ENTITY a "b">]><testsuite tests="1">&a;</testsuite>'
                ),
            ),
            "junit unreadable",
        ),
        (
            f"/repos/{REPO}/actions/artifacts/7/zip",
            httpx.Response(302, headers={"Location": "http://blob.example/a.zip"}),
            "junit unreadable",
        ),
    ],
)
async def test_junit_failures(spec_dir, gate_calls, route, answer, reason):
    gh = FakeGitHub(**{route: answer})
    doc = await _go(spec_dir, gh)
    assert (doc["ci_run"]["status"], doc["ci_run"]["reason"]) == ("failed", reason)
    if "http://" in str(getattr(answer, "headers", {}).get("Location", "")):
        assert "/a.zip" not in gh.paths()


async def test_junit_sums_namespaced_and_nested_suites(spec_dir, gate_calls):
    xml = (
        '<testsuites xmlns="urn:j"><testsuite tests="3" skipped="1"/>'
        '<testsuite tests="4" errors="0"/></testsuites>'
    )
    gh = FakeGitHub(**{"/a.zip": httpx.Response(200, content=_zip(xml))})
    doc = await _go(spec_dir, gh)
    assert doc["ci_run"]["junit"] == {
        "tests": 7,
        "failures": 0,
        "errors": 0,
        "skipped": 1,
        "files": 1,
    }


@pytest.mark.parametrize(("count", "status"), [(50, "passed"), (51, "failed")])
async def test_junit_report_count_limit(spec_dir, gate_calls, count, status):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for i in range(count):
            xml = f'<testsuite tests="1" failures="{int(i == 50)}"/>'
            archive.writestr(f"junit-{i}.xml", xml)
    gh = FakeGitHub(**{"/a.zip": httpx.Response(200, content=data.getvalue())})
    doc = await _go(spec_dir, gh)
    assert doc["ci_run"]["status"] == status
    if status == "failed":
        assert doc["ci_run"]["reason"] == "junit unreadable"


async def test_artifact_download_carries_no_token(spec_dir, gate_calls):
    gh = FakeGitHub()
    await _go(spec_dir, gh)
    (download,) = [r for r in gh.requests if r.url.host == "blob.example"]
    assert "authorization" not in download.headers
    api = [r for r in gh.requests if r.url.host == "api.github.com"]
    assert all(r.headers["authorization"] == f"Bearer {TOKEN}" for r in api)


@pytest.mark.parametrize(
    ("run_status", "status"), [("waiting", "blocked"), ("in_progress", "timeout")]
)
async def test_deadline(spec_dir, gate_calls, run_status, status):
    gh = FakeGitHub(**{RUNS: _run(status=run_status, conclusion=None)})
    doc = await _go(spec_dir, gh)
    assert doc["ci_run"]["status"] == status
    # 45 s at a 15 s interval: three polls, then stop.
    assert gh.paths().count(RUNS) == 3


async def test_rejected_approval_is_blocked(spec_dir, gate_calls):
    gh = FakeGitHub(
        **{
            RUNS: _run(conclusion="failure"),
            f"{RUNS}/approvals": [{"state": "rejected"}],
        }
    )
    doc = await _go(spec_dir, gh)
    assert (doc["ci_run"]["status"], doc["ci_run"]["reason"]) == (
        "blocked",
        "approval rejected",
    )


@pytest.mark.parametrize(
    ("approvals", "reason"),
    [
        (httpx.Response(403), "approvals 403"),
        (httpx.Response(200, text="invalid JSON"), "approvals invalid"),
        ({}, "approvals invalid"),
        ([{}], "approvals invalid"),
    ],
)
async def test_unverifiable_approval_history_is_blocked(
    spec_dir, gate_calls, approvals, reason
):
    gh = FakeGitHub(
        **{RUNS: _run(conclusion="failure"), f"{RUNS}/approvals": approvals}
    )
    doc = await _go(spec_dir, gh)
    assert (doc["ci_run"]["status"], doc["ci_run"]["reason"]) == ("blocked", reason)
    assert gate_calls[-1] == (spec_dir, frozenset())
    assert f"{RUNS}/jobs" not in gh.paths()


@pytest.mark.parametrize(
    ("policy", "allowed", "refs"),
    [
        (CI_ONLY, False, frozenset()),
        (POLICY, True, frozenset({"env:A"})),
        (POLICY.replace("[env:A]", "[]"), False, frozenset()),
    ],
)
async def test_jobs_lane_gate(spec_dir, gate_calls, policy, allowed, refs):
    doc = await _go(spec_dir, FakeGitHub(policy))
    assert doc["jobs_lane"]["allowed"] is allowed
    assert doc["jobs_lane"]["reason"] == (
        "" if allowed else "jobs lane not allowed by policy"
    )
    assert gate_calls[-1] == (spec_dir, refs)


async def test_token_is_not_in_repr_or_record(spec_dir, gate_calls):
    client = lane._GitHubClient(_repo=REPO, _token=TOKEN)
    assert TOKEN not in repr(client)
    await _go(spec_dir, FakeGitHub())
    assert TOKEN not in _file(spec_dir).read_text()
    assert TOKEN not in (spec_dir / "status.json").read_text()


async def test_stored_record_is_never_reused(spec_dir, gate_calls):
    _file(spec_dir).parent.mkdir()
    stale = {"ci_run": {"status": "passed", "sha": SHA}, "jobs_lane": {}}
    _file(spec_dir).write_text(json.dumps(stale))
    gh = FakeGitHub()
    doc = await _go(spec_dir, gh)
    assert len(gh.paths("POST")) == 1

    # The findings file is writable by build steps: memory does not follow it.
    _file(spec_dir).write_text(json.dumps({"ci_run": {"status": "failed"}}))
    assert lane.read_ci_run(spec_dir, memory_only=True) == doc["ci_run"]
    assert lane.read_ci_run(spec_dir) == doc["ci_run"]

    # A later evaluation that finds no policy leaves nothing behind in memory.
    assert await _go(spec_dir, FakeGitHub(None)) is None
    assert lane.read_ci_run(spec_dir, memory_only=True) is None
    assert gate_calls[-1] == (spec_dir, None)


@pytest.mark.parametrize(
    "source",
    [
        {"provider": "gitlab", "repo_slug": REPO, "source_sha": SHA},
        {"repo_slug": REPO, "source_sha": "abc"},
        {"source_sha": SHA},
        {"repo_slug": "../..", "source_sha": SHA},
        {"repo_slug": "o/r/contents?x", "source_sha": SHA},
    ],
)
async def test_ineligible_spec_does_nothing(
    spec_dir, gate_calls, source, seal_identity
):
    (spec_dir / "context" / "source.json").write_text(json.dumps(source))
    seal_identity(spec_dir)
    gh = FakeGitHub()
    assert await _go(spec_dir, gh) is None
    assert gh.requests == [] and not _file(spec_dir).exists()


async def test_report_section(spec_dir, gate_calls):
    assert lane.report_section(spec_dir) == ""
    await _go(spec_dir, FakeGitHub())
    section = lane.report_section(spec_dir)
    assert section.startswith("## CI-native lane\n")
    for expected in (
        "`passed`",
        f"https://github.com/{REPO}/actions/runs/123",
        "`test` success",
        "10 tests",
        "0 failures",
        "1 skipped",
        f"Commit: `{SHA}`",
    ):
        assert expected in section
    # With no in-memory record the file is the fallback.
    lane._CI_RUNS.clear()
    assert lane.report_section(spec_dir) == section


# --- round trip against the real Jobs lane gate (step 3) --------------------


@pytest.fixture
def real_gate(spec_dir, monkeypatch):
    import tfactory_secrets.broker as broker_mod
    import tfactory_secrets.egress as egress_mod

    built: list[object] = []

    class _Broker:
        def __init__(self, *a, **k) -> None:
            built.append(self)

        def resolve_cloud(self, provider):
            return type("S", (), {"available": True, "env_vars": {"K": "v"}})()

        def resolve_ref(self, ref):
            return type("R", (), {"value": "v"})()

    monkeypatch.setattr(egress_mod, "egress_enabled", lambda *a, **k: True)
    monkeypatch.setattr(broker_mod, "CredentialBroker", _Broker)
    yield built
    sandbox_credentials.set_jobs_lane_policy(spec_dir, None)


def _denied(spec_dir, built) -> bool:
    spec = sandbox_credentials.TargetCredentialSpec(
        name="login", ref="env:A", as_secret="P"
    )
    a = sandbox_credentials.resolve_sandbox_credentials(spec_dir, spec_dir, "host")
    b = sandbox_credentials.resolve_test_target_credentials(
        [spec], spec_dir, spec_dir, "host"
    )
    return a.env == {} and b.env == {} and not built


@pytest.mark.parametrize("failure", ["ci_only", "no_token", "transport"])
async def test_lane_denies_jobs_credentials_end_to_end(
    spec_dir, real_gate, monkeypatch, failure
):
    gh = FakeGitHub(policy=CI_ONLY)
    if failure == "no_token":
        monkeypatch.delenv("GITHUB_TOKEN")
    if failure == "transport":
        gh = FakeGitHub(
            **{f"/repos/{REPO}/contents/.factory.yml": httpx.ConnectError("x")}
        )
    await _go(spec_dir, gh)
    _file(spec_dir).unlink(missing_ok=True)  # the grant is not in the workspace
    assert _denied(spec_dir, real_gate)


async def test_second_evaluation_without_policy_is_unrestricted(spec_dir, real_gate):
    await _go(spec_dir, FakeGitHub(policy=CI_ONLY))
    assert _denied(spec_dir, real_gate)
    await _go(spec_dir, FakeGitHub(policy=None))  # repo no longer opted in
    spec = sandbox_credentials.TargetCredentialSpec(
        name="login", ref="env:A", as_secret="P"
    )
    creds = sandbox_credentials.resolve_test_target_credentials(
        [spec], spec_dir, spec_dir, "host"
    )
    assert creds.env == {"P": "v"}


@pytest.mark.parametrize("relative", [False, True])
async def test_retargeted_spec_dir_keeps_the_restriction(
    spec_dir, real_gate, monkeypatch, relative
):
    if relative:
        monkeypatch.chdir(spec_dir.parent)
    path = Path(spec_dir.name) if relative else spec_dir
    doc = await _go(path, FakeGitHub(policy=CI_ONLY))
    # What a host-run build step can do between the lane and the resolvers.
    moved = spec_dir.rename(spec_dir.with_name(f"{spec_dir.name}-moved"))
    spec_dir.symlink_to(moved, target_is_directory=True)
    assert _denied(path, real_gate)
    assert _denied(spec_dir, real_gate)  # either spelling finds the entry
    assert lane.read_ci_run(path, memory_only=True) == doc["ci_run"]


async def test_spec_dir_that_is_a_symlink_is_restricted(
    spec_dir, real_gate, seal_identity
):
    link = spec_dir.with_name(f"{spec_dir.name}-link")
    link.symlink_to(spec_dir, target_is_directory=True)
    seal_identity(link)
    await _go(link, FakeGitHub(policy=CI_ONLY))
    assert _denied(link, real_gate)


@pytest.mark.parametrize(
    "second_policy", [None, CI_ONLY, POLICY], ids=["no-policy", "ci-only", "grants"]
)
async def test_overlapping_evaluation_never_lifts_the_restriction(
    spec_dir, real_gate, monkeypatch, second_policy
):
    """Owner decision 2026-12-22: an overlap may narrow the restriction, not lift it."""
    from agents import services_gate, utils
    from agents.evaluator import run_evaluator

    restricted, finish_first = asyncio.Event(), asyncio.Event()
    during_second: list[bool] = []
    real_lane = lane.maybe_run_ci_native_lane
    first_gh, second_gh = FakeGitHub(policy=CI_ONLY), FakeGitHub(policy=second_policy)

    def probe(request: httpx.Request) -> httpx.Response:
        during_second.append(_denied(spec_dir, real_gate))
        return second_gh(request)

    handlers = iter([first_gh, probe])

    async def lane_then_fail(path):
        handler = next(handlers)
        await real_lane(path, transport=httpx.MockTransport(handler), sleep=_noop)
        if handler is first_gh:
            restricted.set()
            await finish_first.wait()
        raise RuntimeError("evaluation failed")

    monkeypatch.setattr(lane, "maybe_run_ci_native_lane", lane_then_fail)
    monkeypatch.setattr(utils, "repair_linked_worktree", lambda *_: None)
    monkeypatch.setattr(services_gate, "halt_if_services_declared", lambda *_: False)

    first = asyncio.create_task(run_evaluator(spec_dir, spec_dir))
    # A timeout, not a hang, if run_evaluator stops calling the lane.
    await asyncio.wait_for(restricted.wait(), 10)
    with pytest.raises(RuntimeError):
        await run_evaluator(spec_dir, spec_dir)
    assert during_second and all(during_second)
    assert _denied(spec_dir, real_gate)  # the first is still running
    finish_first.set()
    with pytest.raises(RuntimeError):
        await first
    assert not _denied(spec_dir, real_gate)  # removed, though both raised


async def test_triage_report_leads_with_ci_section(spec_dir):
    from agents.triager import _render_and_write_report

    def write(dedup=None):
        return _render_and_write_report(
            spec_dir, "initial", [], [], [], [], dedup, [], []
        )

    class _Dedup:
        collisions = ()

    dedup = _Dedup()
    _, md = write(dedup)
    assert "## CI-native lane" not in md
    await _go(spec_dir, FakeGitHub())
    _, md = write(dedup)
    assert md.lstrip().startswith("## CI-native lane")
    assert "## CI-native lane" in (spec_dir / "findings/triage_report.md").read_text()


async def test_artifact_download_transport_error_fails_closed(spec_dir, gate_calls):
    gh = FakeGitHub(**{"/a.zip": httpx.ConnectError("boom")})
    doc = await _go(spec_dir, gh)
    assert doc["ci_run"]["status"] == "blocked"
    assert gate_calls[-1][1] == frozenset()


@pytest.mark.parametrize("route", [RUNS, "/a.zip"])
async def test_post_dispatch_transport_error_retains_run_identity(
    spec_dir, gate_calls, route
):
    doc = await _go(spec_dir, FakeGitHub(**{route: httpx.ConnectError("boom")}))
    ci_run = doc["ci_run"]
    assert (ci_run["status"], ci_run["reason"]) == ("blocked", "github unreachable")
    assert ci_run["run_id"] == 123
    assert ci_run["url"] == f"https://github.com/{REPO}/actions/runs/123"
    assert ci_run["workflow"] == "factory-verify.yml"
    assert ci_run["workflow_sha"] == ("b" * 40 if route == "/a.zip" else None)
    assert doc["jobs_lane"]["allowed"] is False
    assert gate_calls[-1] == (spec_dir, frozenset())


async def test_truncated_root_listing_is_not_proof_of_absence(spec_dir, gate_calls):
    listing = [{"name": f"f{i}"} for i in range(lane._LISTING_CAP)]
    doc = await _go(spec_dir, FakeGitHub(**{f"/repos/{REPO}/contents": listing}))
    assert doc["ci_run"]["status"] == "blocked"
    assert gate_calls[-1][1] == frozenset()


async def test_signed_query_is_not_logged(spec_dir, gate_calls, caplog):
    caplog.set_level("INFO", logger="httpx")
    await _go(spec_dir, FakeGitHub())
    assert "sig=x" not in caplog.text


async def test_lane_record_reaches_terminal_row_not_the_file(
    spec_dir, gate_calls, monkeypatch
):
    import sys
    import types

    from agents import verify_pipeline as vp

    await _go(spec_dir, FakeGitHub())
    _file(spec_dir).write_text(json.dumps({"ci_run": {"status": "failed"}}))
    rows: list[dict] = []

    async def record_terminal(job_id, **kw):
        rows.append(kw["result"])

    jss = types.ModuleType("server.services.job_state_store")
    jss.record_terminal = record_terminal
    for name, mod in (
        ("server", types.ModuleType("server")),
        ("server.services", types.ModuleType("server.services")),
        ("server.services.job_state_store", jss),
    ):
        monkeypatch.setitem(sys.modules, name, mod)
    sys.modules["server"].services = sys.modules["server.services"]
    sys.modules["server.services"].job_state_store = jss
    await vp._record_terminal("j", final_status="completed", spec_dir=spec_dir)
    assert rows[-1]["ci_run"]["status"] == "passed"


async def test_negative_junit_counter_is_unreadable(spec_dir, gate_calls):
    xml = '<testsuites><testsuite tests="2" failures="1"/><testsuite tests="1" failures="-1"/></testsuites>'
    gh = FakeGitHub(**{"/a.zip": httpx.Response(200, content=_zip(xml))})
    doc = await _go(spec_dir, gh)
    assert doc["ci_run"]["status"] == "failed"


@pytest.mark.parametrize("broken", ["mkdir", "write"])
async def test_record_write_failure_is_blocked(
    spec_dir, gate_calls, monkeypatch, broken
):
    if broken == "mkdir":
        (spec_dir / "findings").write_text("not a directory")
    else:

        def fail(*_a: Any, **_k: Any) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(lane, "write_json_atomic", fail)
    doc = await _go(spec_dir, FakeGitHub())
    assert doc["ci_run"]["status"] == "blocked"
    assert doc["ci_run"]["reason"].startswith("lane error: ")
    assert doc["jobs_lane"] == {
        "allowed": False,
        "secrets": [],
        "reason": doc["ci_run"]["reason"],
    }
    assert gate_calls[-1] == (spec_dir, frozenset())
    assert lane.read_ci_run(spec_dir, memory_only=True) == doc["ci_run"]
    withheld = f"- Jobs lane credentials: withheld ({doc['ci_run']['reason']})"
    assert withheld in lane.report_section(spec_dir).splitlines()


@pytest.mark.parametrize(
    "entry", [{}, {"name": None}, {"name": ""}, {"name": 7}, "README.md"]
)
async def test_malformed_listing_is_blocked(spec_dir, gate_calls, entry):
    gh = FakeGitHub(**{f"/repos/{REPO}/contents": [{"name": "README.md"}, entry]})
    doc = await _go(spec_dir, gh)
    assert doc is not None and doc["ci_run"]["reason"] == "policy invalid"
    assert gate_calls[-1] == (spec_dir, frozenset())
    assert gh.paths("POST") == []


async def test_uppercase_source_sha_does_not_skip_the_lane(
    spec_dir, gate_calls, seal_identity
):
    path = spec_dir / "context" / "source.json"
    source = json.loads(path.read_text())
    path.write_text(json.dumps({**source, "source_sha": SHA.upper()}))
    seal_identity(spec_dir)
    gh = FakeGitHub()
    doc = await _go(spec_dir, gh)
    assert doc is not None and doc["ci_run"]["sha"] == SHA
    assert doc["ci_run"]["status"] == "passed"
    (post,) = [r for r in gh.requests if r.method == "POST"]
    assert json.loads(post.content)["inputs"] == {"candidate_sha": SHA}


@pytest.mark.parametrize(
    "policy",
    [
        POLICY + "verify:\n  lanes: [jobs]\n",
        POLICY.replace("lanes: [ci, jobs]", "lanes: [ci, jobs]\n  lanes: [jobs]"),
        '<<: {verify: {lanes: [ci]}, "verify": {lanes: [jobs]}}\n',
    ],
)
async def test_duplicate_policy_key_is_blocked(spec_dir, gate_calls, policy):
    gh = FakeGitHub(policy)
    doc = await _go(spec_dir, gh)
    assert doc is not None and doc["ci_run"]["reason"] == "policy invalid"
    assert gate_calls[-1] == (spec_dir, frozenset())
    assert gh.paths("POST") == []


async def test_owner_with_underscore_does_not_skip_the_lane(
    spec_dir, gate_calls, seal_identity
):
    path = spec_dir / "context" / "source.json"
    source = json.loads(path.read_text())
    path.write_text(json.dumps({**source, "repo_slug": "dev_corp/r"}))
    seal_identity(spec_dir)
    gh = FakeGitHub()
    await _go(spec_dir, gh)
    assert gh.paths()[0] == "/repos/dev_corp/r"


@pytest.mark.parametrize(
    "body",
    [
        {"jobs": [{"name": "test", "conclusion": "success"}]},
        {"total_count": "1", "jobs": [{"name": "test", "conclusion": "success"}]},
        {"total_count": 2, "jobs": [{"name": "test", "conclusion": "success"}, "x"]},
        {"total_count": 2, "jobs": [{"name": "test", "conclusion": "success"}, {}]},
        {"total_count": 0},
    ],
)
async def test_unprovable_job_list_is_blocked(spec_dir, gate_calls, body):
    doc = await _go(spec_dir, FakeGitHub(**{f"{RUNS}/jobs": body}))
    assert doc["ci_run"]["status"] == "blocked"
    assert doc["ci_run"]["reason"] == "job list invalid"


@pytest.mark.parametrize("value", [None, "", "0", "true"])
async def test_report_ignores_the_record_with_the_flag_off(
    spec_dir, gate_calls, monkeypatch, value
):
    await _go(spec_dir, FakeGitHub())
    lane._CI_RUNS.clear()  # the findings file is the only source
    section = lane.report_section(spec_dir)
    assert section.startswith("## CI-native lane\n")
    if value is None:
        monkeypatch.delenv("TFACTORY_CI_NATIVE_LANE")
    else:
        monkeypatch.setenv("TFACTORY_CI_NATIVE_LANE", value)
    assert _file(spec_dir).exists()
    assert lane.report_section(spec_dir) == ""
    monkeypatch.setenv("TFACTORY_CI_NATIVE_LANE", "1")
    assert lane.report_section(spec_dir) == section


@pytest.mark.parametrize(
    "later",
    [
        "!!value verify:\n  lanes: [jobs]\n",
        "? !!str {=: verify}\n: {lanes: [jobs]}\n",
    ],
)
async def test_keys_that_construct_alike_are_blocked(spec_dir, gate_calls, later):
    gh = FakeGitHub(POLICY + later)
    doc = await _go(spec_dir, gh)
    assert doc is not None and doc["ci_run"]["reason"] == "policy invalid"
    assert gate_calls[-1] == (spec_dir, frozenset())


@pytest.mark.parametrize("total", [True, -1, 0])
async def test_inconsistent_job_count_is_blocked(spec_dir, gate_calls, total):
    body = {"total_count": total, "jobs": [{"name": "test", "conclusion": "success"}]}
    doc = await _go(spec_dir, FakeGitHub(**{f"{RUNS}/jobs": body}))
    assert doc["ci_run"]["status"] == "blocked"
    assert doc["ci_run"]["reason"] == "job list invalid"


async def test_a_task_without_an_identity_record_has_no_ci_lane(
    spec_dir, gate_calls, monkeypatch
):
    monkeypatch.delenv("TFACTORY_SOURCE_IDENTITY")
    gh = FakeGitHub()
    assert await _go(spec_dir, gh) is None
    assert gh.requests == []


@pytest.mark.parametrize(
    ("github", "listed"),
    [
        ({}, {"AGENT_OK"}),
        ({"policy": None}, set()),
        ({f"/repos/{REPO}/contents/.factory.yml": httpx.ConnectError("x")}, set()),
    ],
    ids=["listed", "missing-policy", "unreadable-policy"],
)
async def test_evaluator_client_gets_only_listed_credentials(
    spec_dir, monkeypatch, tmp_path, github, listed
):
    """#1826: the grant of the real lane reaches the agent client it covers."""
    import tfactory_secrets.broker as broker_mod
    from agents import evaluator, services_gate, utils
    from core import client as client_mod

    config = tmp_path / "credentials.json"
    config.write_text(
        json.dumps(
            {
                "credentials": {
                    "ok": {"ref": "env:A", "as": "AGENT_OK"},
                    "no": {"ref": "env:B", "as": "AGENT_NO"},
                }
            }
        )
    )
    config.chmod(0o600)
    monkeypatch.setattr(broker_mod, "CREDENTIALS_CONFIG_PATH", config)
    monkeypatch.setenv("TFACTORY_EGRESS_ENABLED", "1")
    monkeypatch.setenv("A", "fake-allowed")
    monkeypatch.setenv("B", "fake-denied")

    real_lane = lane.maybe_run_ci_native_lane

    async def mocked_lane(path):
        gh = httpx.MockTransport(FakeGitHub(**github))
        await real_lane(path, transport=gh, sleep=_noop)

    monkeypatch.setattr(lane, "maybe_run_ci_native_lane", mocked_lane)
    monkeypatch.setattr(utils, "repair_linked_worktree", lambda *_: None)
    monkeypatch.setattr(services_gate, "halt_if_services_declared", lambda *_: False)

    options: list[Any] = []
    monkeypatch.setattr(
        client_mod, "ClaudeSDKClient", lambda **k: options.append(k["options"])
    )
    monkeypatch.setattr(client_mod, "require_auth_token", lambda: "fake-token")
    # create_client writes this into os.environ; setenv makes teardown restore it.
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "fake-token")
    # The assertion below reads these names, so the runner's own must not leak in.
    for dest in ("AGENT_OK", "AGENT_NO"):
        monkeypatch.delenv(dest, raising=False)

    # Only the session is faked: the judge resolves its client for real.
    async def no_session(*_args):
        return "complete", "ok", {}

    monkeypatch.setattr(evaluator, "_invoke_session", no_session)
    _install_runner_mock(monkeypatch)
    (spec_dir / "test_plan.json").write_text(json.dumps(_make_test_plan(1)))
    _write_test_file(spec_dir, "tests/test_0.py")
    project_dir = tmp_path / "project"
    project_dir.mkdir()

    broker_mod.reset_config_cache()
    try:
        # False: the faked session writes no verdicts.
        assert await evaluator.run_evaluator(spec_dir, project_dir) is False
    finally:
        broker_mod.reset_config_cache()
    assert options
    for opts in options:
        # by name: CI runners export their own AGENT_* variables
        assert opts.env.keys() & {"AGENT_OK", "AGENT_NO"} == listed
        assert opts.env.get("AGENT_OK", "fake-allowed") == "fake-allowed"


# --- the report says what the Jobs lane was granted --------------------------

_GRANTED = "- Jobs lane credentials: limited to the policy's secret refs"


_DENIED = "- Jobs lane credentials: withheld (jobs lane not allowed by policy)"


@pytest.mark.parametrize(
    ("policy", "line"),
    [
        (POLICY, _GRANTED),
        (CI_ONLY, _DENIED),
        (POLICY.replace("[env:A]", "[]"), _DENIED),
    ],
)
async def test_report_says_what_the_jobs_lane_got(spec_dir, gate_calls, policy, line):
    await _go(spec_dir, FakeGitHub(policy))
    assert line in lane.report_section(spec_dir).splitlines()


async def test_report_says_credentials_were_withheld_on_a_blocked_lane(
    spec_dir, gate_calls, monkeypatch
):
    monkeypatch.delenv("GITHUB_TOKEN")
    await _go(spec_dir, FakeGitHub())
    section = lane.report_section(spec_dir)
    assert "- Jobs lane credentials: withheld (no token)" in section.splitlines()


async def test_report_takes_no_jobs_line_from_the_file(spec_dir, gate_calls):
    await _go(spec_dir, FakeGitHub())
    assert _GRANTED in lane.report_section(spec_dir).splitlines()
    lane._CI_RUNS.clear()
    lane._JOBS_LANES.clear()  # as in another process
    section = lane.report_section(spec_dir)
    assert "`passed`" in section and "Jobs lane" not in section


async def test_report_drops_the_jobs_line_of_an_earlier_run(spec_dir, gate_calls):
    await _go(spec_dir, FakeGitHub())
    assert "Jobs lane" in lane.report_section(spec_dir)
    assert await _go(spec_dir, FakeGitHub("other: 1\n")) is None
    assert "Jobs lane" not in lane.report_section(spec_dir)
