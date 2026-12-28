"""CI-native verify lane (#1649): run the repository's own trusted CI workflow.

Opt-in twice: the operator sets ``TFACTORY_CI_NATIVE_LANE=1`` and the
repository lists ``ci`` in ``verify.lanes`` of ``.factory.yml`` on its default
branch. The lane then dispatches the workflow named there on the default
branch with the candidate commit as an input, waits for that one run, and
records what the run proved in ``findings/ci_lane.json``. TFactory never reads
or copies the CI secrets; it only reads the run's jobs and JUnit artifact.

The same policy decides whether the Jobs lane may receive broker credentials
(``tools.runners.sandbox_credentials.set_jobs_lane_policy``). That decision is
held in process memory, never in the workspace: the candidate's ``build:``
steps run as host subprocesses and can rewrite any workspace file.

Everything GitHub returns about a run, and every byte of the artifact, is
untrusted input. Reasons written to the record are fixed strings plus a status
code or a policy-named job: never a response body, header or URL.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import math
import os
import re
import zipfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import yaml  # type: ignore[import-untyped]
from agents import safe_xml, source_identity
from core.file_utils import write_json_atomic
from repo_ref import is_github

logger = logging.getLogger(__name__)

#: GitHub's contents listing returns at most this many entries.
_LISTING_CAP = 1000


class _RedactQuery(logging.Filter):
    """httpx logs full URLs at INFO; the artifact Location carries a signed query."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = re.sub(r"\?[^\s\"]*", "?<redacted>", record.getMessage())
        record.args = ()
        return True


logging.getLogger("httpx").addFilter(_RedactQuery())

_FLAG_ENV = "TFACTORY_CI_NATIVE_LANE"
_TIMEOUT_ENV = "TFACTORY_CI_NATIVE_TIMEOUT_S"
_DEFAULT_TIMEOUT_S = 1800
_POLL_INTERVAL_S = 15
_HTTP_TIMEOUT_S = 10.0
_POLICY_FILE = ".factory.yml"
_POLICY_MAX_BYTES = 64 * 1024
_ARTIFACT_MAX_BYTES = 20 * 1024 * 1024
_XML_MAX_BYTES = 5 * 1024 * 1024
_XML_MAX_FILES = 50
_LANES = frozenset({"ci", "jobs"})
_CLOUD_PROVIDERS = frozenset({"gcp", "aws", "azure", "kubernetes"})
_SHA_RE = re.compile(r"[0-9a-f]{40}")
# The slug becomes a URL path segment: refuse anything that is not owner/name.
# "_" in the owner: GitHub Enterprise Managed User logins carry it.
_SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*/[A-Za-z0-9_.-]+")
_WORKFLOW_RE = re.compile(r"[A-Za-z0-9._-]+\.ya?ml")
_JOBS_DENIED = "jobs lane not allowed by policy"

#: ``ci_run`` recorded by this process, keyed by the resolved spec directory.
_CI_RUNS: dict[str, dict[str, Any]] = {}
#: ``jobs_lane`` of the same record, under the same key.
_JOBS_LANES: dict[str, dict[str, Any]] = {}

Sleep = Callable[[float], Awaitable[object]]


class _BlockedError(Exception):
    """A named fail-closed case; ``str(exc)`` is the record's reason."""


@dataclass
class _GitHubClient:
    """GitHub's REST API for one repository, with the token kept out of repr."""

    _repo: str
    _token: str = field(repr=False)
    _base_url: str = "https://api.github.com"
    _transport: httpx.AsyncBaseTransport | None = None

    @property
    def repo(self) -> str:
        return self._repo

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=self._base_url,
            timeout=_HTTP_TIMEOUT_S,
            transport=self._transport,
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "Authorization": f"Bearer {self._token}",
            },
            follow_redirects=False,
        )

    def download_client(self) -> httpx.AsyncClient:
        """For the artifact's signed URL: no token, no redirects."""
        return httpx.AsyncClient(
            timeout=_HTTP_TIMEOUT_S, transport=self._transport, follow_redirects=False
        )


def _key(spec_dir: Path | str) -> str:
    # Same key as the Jobs lane gate: symlinks are not followed.
    return os.path.abspath(spec_dir)  # noqa: PTH100 - owner decision, see above


def _set_gate(spec_dir: Path, refs: frozenset[str] | None) -> None:
    # Looked up on the module at call time so there is exactly one mapping.
    from tools.runners import sandbox_credentials  # noqa: PLC0415

    sandbox_credentials.set_jobs_lane_policy(spec_dir, refs)


def _record(sha: str) -> dict[str, Any]:
    return {
        "status": "blocked",
        "reason": "",
        "run_id": None,
        "url": None,
        "sha": sha,
        "workflow": None,
        "workflow_sha": None,
        "jobs": {},
        "junit": None,
    }


def _flag_on() -> bool:
    """The operator's opt-in: off means the lane neither runs nor reports."""
    return os.environ.get(_FLAG_ENV) == "1"


def _eligible_source(spec_dir: Path) -> tuple[str, str] | None:
    """``(repo_slug, source_sha)`` when the lane applies to this spec."""
    if not _flag_on():
        return None
    source = source_identity.load(spec_dir)
    if source.get("identity_missing") or not is_github(source.get("provider")):
        return None
    slug, sha = source.get("repo_slug"), source.get("source_sha")
    if not isinstance(slug, str) or not isinstance(sha, str):
        return None
    if not _SLUG_RE.fullmatch(slug) or slug.split("/")[1] in (".", ".."):
        return None
    sha = sha.lower()
    return (slug, sha) if _SHA_RE.fullmatch(sha) else None


class _UniqueKeyLoader(yaml.SafeLoader):  # type: ignore[misc, unused-ignore]
    """``SafeLoader`` keeps the last duplicate key, which could drop ``ci``."""

    def compose_mapping_node(self, anchor: str | None) -> yaml.MappingNode:
        node = super().compose_mapping_node(anchor)
        # Text only: differently tagged keys (and a mapping used as a key) can
        # construct to the same string.
        keys = [k.value for k, _ in node.value if isinstance(k, yaml.ScalarNode)]
        if len(keys) != len(node.value) or len(set(keys)) != len(keys):
            raise yaml.YAMLError("duplicate or non-scalar key")
        return node


def _str_list(value: object) -> list[str] | None:
    if not isinstance(value, list):
        return None
    if not all(isinstance(item, str) and item.strip() for item in value):
        return None
    return list(value)


def _validate_policy(doc: object) -> dict[str, Any] | None:
    """The validated ``verify`` block, or ``None`` when it does not list ``ci``.

    Raises :class:`_BlockedError` for anything malformed.
    """
    invalid = _BlockedError("policy invalid")
    if not isinstance(doc, dict):
        raise invalid
    verify = doc.get("verify", {})
    if not isinstance(verify, dict):
        raise invalid
    lanes = _str_list(verify.get("lanes", []))
    if lanes is None or not set(lanes) <= _LANES:
        raise invalid
    if "ci" not in lanes:
        return None
    ci = verify.get("ci")
    if not isinstance(ci, dict):
        raise invalid
    workflow, artifact = ci.get("workflow"), ci.get("junit_artifact")
    required = _str_list(ci.get("required_jobs"))
    if not isinstance(workflow, str) or not _WORKFLOW_RE.fullmatch(workflow):
        raise invalid
    if not required or not isinstance(artifact, str) or not artifact.strip():
        raise invalid
    secrets: list[str] = []
    if "jobs" in lanes:
        jobs = verify.get("jobs", {})
        found = _str_list(jobs.get("secrets", [])) if isinstance(jobs, dict) else None
        if found is None:
            raise invalid
        for ref in found:
            scheme, _, rest = ref.partition(":")
            if scheme == "cloud" and rest not in _CLOUD_PROVIDERS:
                raise invalid
        secrets = found
    return {
        "workflow": workflow,
        "required_jobs": required,
        "junit_artifact": artifact,
        "secrets": secrets,
    }


async def _load_policy(api: httpx.AsyncClient, repo: str) -> dict[str, Any] | None:
    """The policy on the default branch, read through the API, plus ``branch``."""
    resp = await api.get(f"/repos/{repo}")
    if resp.status_code != httpx.codes.OK:
        raise _BlockedError(f"repo {resp.status_code}")
    branch = resp.json().get("default_branch")
    if not isinstance(branch, str) or not branch:
        raise _BlockedError("repo invalid")
    # A 200 listing without the entry is the only proof of "no policy": GitHub
    # answers 404 for content the token may not read.
    resp = await api.get(f"/repos/{repo}/contents", params={"ref": branch})
    if resp.status_code != httpx.codes.OK:
        raise _BlockedError(f"policy {resp.status_code}")
    listing = resp.json()
    if not isinstance(listing, list):
        raise _BlockedError("policy invalid")
    names = [e.get("name") if isinstance(e, dict) else None for e in listing]
    # An unnamed entry could be the policy file, so it cannot prove absence.
    if not all(isinstance(name, str) and name for name in names):
        raise _BlockedError("policy invalid")
    if _POLICY_FILE not in names:
        if len(listing) >= _LISTING_CAP:  # GitHub truncates here: absence is unproven
            raise _BlockedError("policy invalid")
        return None
    resp = await api.get(
        f"/repos/{repo}/contents/{_POLICY_FILE}",
        params={"ref": branch},
        headers={"Accept": "application/vnd.github.raw+json"},
    )
    if resp.status_code != httpx.codes.OK:
        raise _BlockedError(f"policy {resp.status_code}")
    if len(resp.content) > _POLICY_MAX_BYTES:
        raise _BlockedError("policy invalid")
    try:
        doc = yaml.load(resp.content, Loader=_UniqueKeyLoader)  # noqa: S506
    except (yaml.YAMLError, UnicodeDecodeError):
        raise _BlockedError("policy invalid") from None
    policy = _validate_policy(doc)
    if policy is not None:
        policy["branch"] = branch
    return policy


def _poll_count() -> int:
    try:
        timeout = int(os.environ.get(_TIMEOUT_ENV, ""))
    except ValueError:
        timeout = _DEFAULT_TIMEOUT_S
    if timeout <= 0:
        timeout = _DEFAULT_TIMEOUT_S
    # Counted in sleep intervals, not wall-clock time.
    return math.ceil(timeout / _POLL_INTERVAL_S)


def _untrusted(run: dict[str, Any], workflow: str, branch: str, sha: str) -> str:
    """Why the run is not the one this lane dispatched; empty when it is."""
    base = f".github/workflows/{workflow}"
    if run.get("path") not in (base, f"{base}@{branch}", f"{base}@refs/heads/{branch}"):
        return "untrusted run: path"
    if run.get("head_branch") != branch:
        return "untrusted run: branch"
    if run.get("event") != "workflow_dispatch":
        return "untrusted run: event"
    title = run.get("display_title")
    if not isinstance(title, str) or sha not in title:
        return "untrusted run: commit"
    return ""


def _parse_junit(data: bytes) -> dict[str, int]:
    """Sum the counters of every ``testsuite`` in the zip's ``.xml`` members."""
    totals = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0, "files": 0}
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        members = [
            info
            for info in archive.infolist()
            if not info.is_dir() and info.filename.lower().endswith(".xml")
        ]
        if len(members) > _XML_MAX_FILES:
            raise ValueError("too many junit members")
        for info in members:
            if info.file_size > _XML_MAX_BYTES:
                raise ValueError("junit member too large")
            with archive.open(info) as member:
                # The declared size is the archive's claim; bound the read too.
                raw = member.read(_XML_MAX_BYTES + 1)
            if len(raw) > _XML_MAX_BYTES:
                raise ValueError("junit member too large")
            for element in safe_xml.fromstring(raw).iter():
                if element.tag.rpartition("}")[2] != "testsuite":
                    continue
                for counter in ("tests", "failures", "errors", "skipped"):
                    value = int(element.get(counter, "0") or "0")
                    if value < 0:
                        raise ValueError("negative junit counter")
                    totals[counter] += value
            totals["files"] += 1
    return totals


async def _fetch_junit(
    gh: _GitHubClient, api: httpx.AsyncClient, artifact_id: int
) -> dict[str, int]:
    resp = await api.get(f"/repos/{gh.repo}/actions/artifacts/{artifact_id}/zip")
    location = resp.headers.get("location", "")
    if resp.status_code != httpx.codes.FOUND or urlsplit(location).scheme != "https":
        raise ValueError("junit download refused")
    data = bytearray()
    async with gh.download_client() as plain, plain.stream("GET", location) as blob:
        if blob.status_code != httpx.codes.OK:
            raise ValueError("junit download failed")
        async for chunk in blob.aiter_bytes():
            data += chunk
            if len(data) > _ARTIFACT_MAX_BYTES:
                raise ValueError("junit artifact too large")
    return _parse_junit(bytes(data))


async def _run_ci(  # noqa: PLR0911, PLR0912, PLR0915 - one linear sequence of gates
    gh: _GitHubClient,
    api: httpx.AsyncClient,
    rec: dict[str, Any],
    policy: dict[str, Any],
    sleep: Sleep,
) -> None:
    repo, workflow, branch = gh.repo, policy["workflow"], policy["branch"]
    sha = rec["sha"]
    rec["workflow"] = workflow

    def done(status: str, reason: str = "") -> None:
        rec.update(status=status, reason=reason)

    resp = await api.post(
        f"/repos/{repo}/actions/workflows/{workflow}/dispatches",
        json={
            "ref": branch,
            "inputs": {"candidate_sha": sha},
            "return_run_details": True,
        },
    )
    if not resp.is_success:
        return done("blocked", f"dispatch {resp.status_code}")
    try:
        run_id = (
            resp.json().get("workflow_run_id")
            if resp.status_code == httpx.codes.OK
            else None
        )
    except ValueError:
        run_id = None
    # The id from the dispatch answer IS the run: no list of runs is searched,
    # so a concurrent dispatch for the same commit cannot be picked up.
    if not isinstance(run_id, int) or isinstance(run_id, bool):
        return done("blocked", "dispatch returned no run id")
    rec.update(run_id=run_id, url=f"https://github.com/{repo}/actions/runs/{run_id}")
    base = f"/repos/{repo}/actions/runs/{run_id}"

    run: dict[str, Any] = {}
    for _ in range(_poll_count()):
        resp = await api.get(base)
        if resp.status_code != httpx.codes.OK:
            return done("blocked", f"run {resp.status_code}")
        run = resp.json()
        if run.get("status") == "completed":
            break
        await sleep(_POLL_INTERVAL_S)
    else:
        if run.get("status") == "waiting":
            return done("blocked", "run waiting for approval")
        return done("timeout", "run not completed")

    if reason := _untrusted(run, workflow, branch, sha):
        return done("blocked", reason)
    head_sha = run.get("head_sha")
    rec["workflow_sha"] = head_sha if isinstance(head_sha, str) else None

    if run.get("conclusion") != "success":
        resp = await api.get(f"{base}/approvals")
        if resp.status_code != httpx.codes.OK:
            raise _BlockedError(f"approvals {resp.status_code}")
        try:
            approvals = resp.json()
        except ValueError:
            raise _BlockedError("approvals invalid") from None
        if not isinstance(approvals, list) or any(
            not isinstance(a, dict) or a.get("state") not in ("approved", "rejected")
            for a in approvals
        ):
            raise _BlockedError("approvals invalid")
        if any(a["state"] == "rejected" for a in approvals):
            return done("blocked", "approval rejected")

    resp = await api.get(f"{base}/jobs", params={"filter": "latest", "per_page": 100})
    if resp.status_code != httpx.codes.OK:
        return done("blocked", f"jobs {resp.status_code}")
    body = resp.json()
    listed, total = body.get("jobs"), body.get("total_count")
    if (
        not isinstance(listed, list)
        or type(total) is not int  # a JSON boolean is an int to isinstance
        or total < len(listed)
        or not all(
            isinstance(j, dict) and isinstance(j.get("name"), str) for j in listed
        )
    ):
        return done("blocked", "job list invalid")
    # Not paged: an unread page could hold a failed job with a required name.
    if total > len(listed):
        return done("blocked", "job list truncated")
    jobs = [(job["name"], str(job.get("conclusion"))) for job in listed]
    rec["jobs"] = {
        name: min(
            (conclusion for job_name, conclusion in jobs if job_name == name),
            key=lambda conclusion: (conclusion == "success", conclusion),
            default="missing",
        )
        for name in policy["required_jobs"]
    }
    for name, conclusion in rec["jobs"].items():
        if conclusion != "success":
            return done("failed", f"required job not successful: {name}")

    resp = await api.get(f"{base}/artifacts", params={"per_page": 100})
    if resp.status_code != httpx.codes.OK:
        return done("blocked", f"artifacts {resp.status_code}")
    artifact = next(
        (
            a
            for a in resp.json().get("artifacts", [])
            if isinstance(a, dict)
            and a.get("name") == policy["junit_artifact"]
            and not a.get("expired")
        ),
        None,
    )
    if artifact is None or not isinstance(artifact.get("id"), int):
        return done("failed", "junit artifact missing")
    size = artifact.get("size_in_bytes")
    if isinstance(size, int) and size > _ARTIFACT_MAX_BYTES:
        return done("failed", "junit artifact too large")
    try:
        junit = await _fetch_junit(gh, api, artifact["id"])
    except httpx.HTTPError:
        raise  # transport trouble is not a verdict: fail closed in phase B
    except Exception:  # noqa: BLE001 - untrusted bytes: any failure is "unreadable"
        return done("failed", "junit unreadable")
    rec["junit"] = junit
    if junit["tests"] <= 0:
        return done("failed", "junit empty")
    if junit["failures"] or junit["errors"]:
        return done("failed", "junit reports failures")
    return done("passed")


async def _phase_b(
    spec_dir: Path,
    repo: str,
    ci_run: dict[str, Any],
    transport: httpx.AsyncBaseTransport | None,
    sleep: Sleep,
) -> dict[str, Any] | None:
    """Return the Jobs lane policy, or ``None`` when the repo did not opt in."""
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        raise _BlockedError("no token")
    gh = _GitHubClient(_repo=repo, _token=token, _transport=transport)
    async with gh.client() as api:
        try:
            policy = await _load_policy(api, repo)
        except httpx.HTTPError:
            raise _BlockedError("policy unreachable") from None
        if policy is None:
            return None
        secrets = sorted(set(policy["secrets"]))
        # Before the dispatch: the gate must hold whatever the run does.
        _set_gate(spec_dir, frozenset(secrets))
        jobs_lane = {
            "allowed": bool(secrets),
            "secrets": secrets,
            "reason": "" if secrets else _JOBS_DENIED,
        }
        try:
            await _run_ci(gh, api, ci_run, policy, sleep)
        except httpx.HTTPError:
            raise _BlockedError("github unreachable") from None
        return jobs_lane


def _deny(spec_dir: Path, ci_run: dict[str, Any], exc: Exception) -> dict[str, Any]:
    """Fail closed: empty grant, ``blocked`` record; return the Jobs lane entry."""
    reason = (
        str(exc)
        if isinstance(exc, _BlockedError)
        else f"lane error: {type(exc).__name__}"
    )
    logger.warning("ci-native lane blocked: %s", reason)
    _set_gate(spec_dir, frozenset())
    ci_run.update(status="blocked", reason=reason)
    return {"allowed": False, "secrets": [], "reason": reason}


def _finish(
    spec_dir: Path, ci_run: dict[str, Any], jobs_lane: dict[str, Any]
) -> dict[str, Any]:
    document = {"ci_run": ci_run, "jobs_lane": jobs_lane}
    _CI_RUNS[_key(spec_dir)] = ci_run
    findings = spec_dir / "findings"
    try:
        findings.mkdir(parents=True, exist_ok=True)
        write_json_atomic(findings / "ci_lane.json", document)
    except Exception as exc:  # noqa: BLE001 - no record on disk: no grant
        document["jobs_lane"] = _deny(spec_dir, ci_run, exc)
    _JOBS_LANES[_key(spec_dir)] = document["jobs_lane"]
    try:
        from agents.workspace_status import write_status_patch  # noqa: PLC0415

        write_status_patch(spec_dir, "ci_native_lane", ci_run=ci_run)
    except Exception:  # noqa: BLE001 - the file and the gate entry stand
        logger.warning("ci-native lane: status.json patch failed", exc_info=True)
    return document


async def maybe_run_ci_native_lane(
    spec_dir: Path,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    sleep: Sleep = asyncio.sleep,
) -> dict[str, Any] | None:
    """Run the lane when both opt-ins hold; return the written document.

    Returns ``None`` when it did nothing. Never raises.
    """
    spec_dir = Path(spec_dir)
    try:
        # Drop a leftover entry, flag or not (ignored while evaluations overlap).
        _set_gate(spec_dir, None)
        _CI_RUNS.pop(_key(spec_dir), None)
        _JOBS_LANES.pop(_key(spec_dir), None)
        source = _eligible_source(spec_dir)
    except Exception:  # noqa: BLE001 - not eligible: today's behaviour
        return None
    if source is None:
        return None
    repo, sha = source
    ci_run = _record(sha)

    try:
        try:
            jobs_lane = await _phase_b(spec_dir, repo, ci_run, transport, sleep)
            if jobs_lane is None:
                return None
        except Exception as exc:  # noqa: BLE001 - fail closed from here on
            jobs_lane = _deny(spec_dir, ci_run, exc)
        return _finish(spec_dir, ci_run, jobs_lane)
    except Exception:  # noqa: BLE001 - the lane never breaks the evaluator
        logger.warning("ci-native lane: could not record the result", exc_info=True)
        return None


def read_ci_run(spec_dir: Path, *, memory_only: bool = False) -> dict[str, Any] | None:
    """The ``ci_run`` this process recorded, else the one in the findings file."""
    recorded = _CI_RUNS.get(_key(spec_dir))
    if recorded is not None:
        return dict(recorded)
    if memory_only:
        return None
    try:
        document = json.loads(
            (Path(spec_dir) / "findings" / "ci_lane.json").read_text("utf-8")
        )
    except (OSError, ValueError):
        return None
    ci_run = document.get("ci_run") if isinstance(document, dict) else None
    return ci_run if isinstance(ci_run, dict) else None


def _jobs_lane_line(spec_dir: Path) -> str:
    """Whether the policy left the Jobs lane any credentials; no ref is printed."""
    # Memory only: the file may be rewritten, or left by an earlier run.
    jobs_lane = _JOBS_LANES.get(_key(spec_dir))
    if jobs_lane is None:
        return ""
    if jobs_lane.get("allowed") is True:
        return "- Jobs lane credentials: limited to the policy's secret refs"
    return f"- Jobs lane credentials: withheld ({jobs_lane.get('reason')})"


def report_section(spec_dir: Path) -> str:
    """Markdown for the triage report; empty with the flag off or no record."""
    ci_run = read_ci_run(spec_dir) if _flag_on() else None
    if ci_run is None:
        return ""
    lines = ["## CI-native lane", "", f"- Status: `{ci_run.get('status')}`"]
    if ci_run.get("reason"):
        lines.append(f"- Reason: {ci_run['reason']}")
    if ci_run.get("sha"):
        lines.append(f"- Commit: `{ci_run['sha']}`")
    if ci_run.get("workflow"):
        lines.append(f"- Workflow: `{ci_run['workflow']}`")
    if ci_run.get("url"):
        lines.append(f"- Run: {ci_run['url']}")
    jobs = ci_run.get("jobs")
    if isinstance(jobs, dict) and jobs:
        lines.append(
            "- Jobs: " + ", ".join(f"`{name}` {state}" for name, state in jobs.items())
        )
    junit = ci_run.get("junit")
    if isinstance(junit, dict):
        lines.append(
            "- JUnit: "
            + ", ".join(
                f"{junit.get(key)} {key}"
                for key in ("tests", "failures", "errors", "skipped")
            )
        )
    if line := _jobs_lane_line(spec_dir):
        lines.append(line)
    return "\n".join(lines) + "\n"


__all__ = ["maybe_run_ci_native_lane", "read_ci_run", "report_section"]
