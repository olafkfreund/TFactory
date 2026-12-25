"""Send a correction hand-back to AIFactory (#185).

P4 of epic #182. Wraps the pure builder (``request.py``) with the side-effecting
half: it **always** writes the hand-back artifacts to ``findings/`` and, only
when explicitly opted in, POSTs the fix-request to AIFactory's receiver (P3 —
``POST /api/tasks/{task_id}/apply-correction``).

Two independent gates, mirroring the Triager's ``git_writer`` / ``pr_comment``:

  - ``dry_run`` (default ``True``)  — artifacts written, nothing sent.
  - ``confirm`` (default ``False``) — the second gate the interactive skill (P5)
    flips after showing the operator the preview.

A send only happens when ``dry_run is False and confirm``. Transport failures are
swallowed into a graceful ``SendResult`` — a hand-back must never break the
pipeline (best-effort, like the completion webhook).

``sender_fn`` is the injectable AIFactory client; tests pass a fake so the suite
never touches a real AIFactory. The default posts via stdlib ``urllib`` (no new
dependency).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from collections.abc import Callable
from contextlib import suppress
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from agents import source_identity
from tools.runners.net_guard import assert_safe_target_url
from workspaces.snapshotter import _default_api_url

from . import retry
from .render import render_fix_request_md
from .request import CorrectionRequest

__all__ = ["CONTRACT_VERSION", "SendResult", "default_sender", "send_correction"]

Sender = Callable[[dict], dict]

# Version of the typed handback triage contract (#283), bumped like RFC-0002
# when the shape changes. Published schema:
# apps/backend/contracts/handback-triage-contract.v1.schema.json. AIFactory's
# #467 gate validates the POSTed ``triage`` block against the matching version.
CONTRACT_VERSION = "1.0"

# Path AIFactory POSTs back to when its QA Fixer finishes — closes the loop
# automatically (epic #182). Base URL is this TFactory web-server.
_CALLBACK_PATH = "/api/handback/aifactory-complete"
_SHA_RE = re.compile(r"\A[0-9a-f]{7,40}\Z")
_GIT_ENV_DROP = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")
_MIN_SPEC_PARTS = 4


def _self_callback_url() -> str:
    """This TFactory's inbound completion-webhook URL for AIFactory to call back.

    Base from ``TFACTORY_SELF_API_URL`` (default the local web-server on :3103),
    mirroring the snapshotter's ``TFACTORY_AIFACTORY_API_URL`` default pattern.
    """
    base = (os.environ.get("TFACTORY_SELF_API_URL") or "http://localhost:3103").rstrip(
        "/"
    )
    return f"{base}{_CALLBACK_PATH}"


@dataclass
class SendResult:
    ok: bool
    dry_run: bool
    sent: bool
    task_id: str
    artifact_md: str | None = None
    artifact_json: str | None = None
    response: dict | None = None
    error: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _tested_sha(spec: Path) -> str | None:
    """Return the lower-cased 40-hex ``tested_sha`` from ``status.json``, or ``None``."""
    try:
        data = json.loads((spec / "status.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    sha = data.get("tested_sha")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", sha):
        return None
    return sha.lower()


def _resolve_sut_dir(spec: Path, request: CorrectionRequest) -> Path | None:
    """Return the SUT checkout directory for ``spec``, or ``None`` if unknown."""
    worktree = spec / ".worktree"
    if worktree.is_dir():
        return worktree
    if (
        len(spec.parts) >= _MIN_SPEC_PARTS
        and spec.parent.name == "specs"
        and spec.parents[2].name == "workspaces"
    ):
        root = spec.parents[3]
        project_id = (request.aifactory or {}).get("project_id") or spec.parents[1].name
        try:
            from agents.tools_pkg.tools.task_control import (  # noqa: PLC0415
                ProjectsFileError,
                _load_projects,
            )

            data = _load_projects(root)
        except (ImportError, ProjectsFileError, OSError, ValueError):
            return None
        for proj in data.get("projects", []):
            if proj.get("id") == project_id:
                raw_root = proj.get("root_path")
                if isinstance(raw_root, str) and raw_root.strip():
                    candidate = Path(raw_root).expanduser()
                    if candidate.is_dir():
                        return candidate
    return None


def _git_head_sha(sut_dir: Path) -> str | None:
    """Return the lower-cased HEAD commit SHA of ``sut_dir``, or ``None``."""
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV_DROP}
    try:
        proc = subprocess.run(  # noqa: S603
            ["git", "-C", str(sut_dir), "rev-parse", "--verify", "--quiet", "HEAD"],  # noqa: S607
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            shell=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip().lower()
    return sha if _SHA_RE.match(sha) else None


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """Write ``data`` as JSON to ``path`` atomically (temp file + Path.replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        tmp.replace(path)
    except BaseException:
        with suppress(OSError):
            tmp.unlink()
        raise


def _capture_handback_sha(spec: Path, request: CorrectionRequest) -> str | None:
    """Read the SUT checkout's HEAD before sending, or ``None`` if unavailable."""
    try:
        sut = _resolve_sut_dir(spec, request)
        if sut is None:
            return None
        return _git_head_sha(sut)
    except Exception:  # noqa: BLE001 — baseline capture must never break handback
        return None


def _record_handback_sha(spec: Path, sha: str | None) -> None:
    """Persist a pre-captured ``handback_sha`` in ``context/source.json``.

    Records only when ``context/source.json`` has no baseline yet for the
    current cycle (neither a valid ``handback_sha`` nor ``guard_base_sha``),
    so a resend after a rejected correction keeps the existing baseline intact.

    Best-effort: missing SHA or I/O errors leave the existing baseline
    untouched and never raise.
    """
    if sha is None or not _SHA_RE.match(sha):
        return
    try:
        source_path = spec / "context" / "source.json"
        if source_path.exists():
            raw = json.loads(source_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            source = raw
        else:
            source = {}
        for key in ("handback_sha", "guard_base_sha"):
            existing = source.get(key)
            if isinstance(existing, str) and _SHA_RE.match(existing):
                return
        source["handback_sha"] = sha
        _atomic_write_json(source_path, source)
    except Exception:  # noqa: BLE001 — baseline recording must never break handback
        return


def _correlation_key_for(spec_dir: Path) -> str | None:
    """RFC-0001 correlation key for the hand-back (#249).

    Precedence mirrors the Triager's completion-event key: RFC-0002 contract
    ``correlation_key`` → ``<repo>#<issue>`` from source.json, or synthetic
    ``tf-<project_id>:<spec_id>`` when the repo is unknown (never a bare number,
    #1467; None if no project-scoped key can be built, #1972);
    None when there is no source.json (AIFactory falls back to the echoed
    ``tfactory_task_id``). Best-effort; never raises.
    """
    try:
        from agents.task_contract import read_task_contract

        contract = read_task_contract(spec_dir) or {}
        key = contract.get("correlation_key")
        if isinstance(key, str) and key.strip():
            return key.strip()
    except Exception:  # noqa: BLE001
        pass
    try:
        source = source_identity.load(spec_dir)
        handoff_key = source.get("correlation_key")
        if isinstance(handoff_key, str) and handoff_key.strip():
            return handoff_key.strip()
        issue = source.get("issue_number") or source.get("correlation_id")
        if issue is None:
            return None
        from agents.triager import (  # noqa: PLC0415 - triager is heavy
            _correlation_issue_number,
            _source_repo,
            _synthetic_key,
        )
        from agents.workspace_status import read_status  # noqa: PLC0415

        repo = _source_repo(source)
        if repo:
            # Same normalisation as the completion event (007 -> 7, PROJ-1 kept).
            return f"{repo}#{_correlation_issue_number({}, {'issue_number': issue})}"
        return _synthetic_key(
            spec_dir,
            source.get("spec_id") or spec_dir.name,
            read_status(spec_dir),
            source,
        )
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return None


def _auth_headers(api_url: str) -> dict[str, str]:
    """Bearer token for AIFactory's ``require_task_access("member")`` route (#1445).

    ``APP_API_TOKEN`` is the shared factory credential the pod already mounts;
    TFactory has no other AIFactory call to borrow a chain from. ``api_url`` is
    read back from ``source.json`` on disk, so the token rides only to the
    configured AIFactory origin (``TFACTORY_AIFACTORY_API_URL``), never elsewhere.
    """
    token = os.environ.get("APP_API_TOKEN")
    target, configured = urlsplit(api_url), urlsplit(_default_api_url())
    if not token or target[:2] != configured[:2]:  # (scheme, netloc)
        return {}
    return {"Authorization": f"Bearer {token}"}


def default_sender(payload: dict) -> dict:
    """POST the fix-request to AIFactory's apply-correction route (P3).

    ``payload`` = ``{api_url, task_id, fix_request_md, source, confirm}``.
    Raises on transport error or non-2xx — ``send_correction`` catches it.
    """
    import urllib.error
    import urllib.request

    api_url = (payload.get("api_url") or "").rstrip("/")
    task_id = payload["task_id"]
    if not api_url:
        raise ValueError("no AIFactory api_url in source.json aifactory envelope")

    url = f"{api_url}/api/tasks/{task_id}/apply-correction"
    # SSRF guard (#1117). Honest severity first: ``api_url`` is NOT reachable
    # from any HTTP route. It is written into ``context/source.json`` only by
    # the snapshotter, from ``$TFACTORY_AIFACTORY_API_URL`` (default
    # ``http://localhost:3101``) or an explicit argument that only the demo
    # scripts pass; the two other writers of source.json never set it, and
    # ``POST /api/specs/{p}/{s}/pr`` -- the one route that edits the file --
    # rewrites exactly ``pr_number`` and ``repo_slug``. So this is
    # defence-in-depth on a value read back off disk, not a live SSRF. The
    # bearer token (#1445) is attached only when ``api_url`` matches the
    # configured AIFactory origin; see ``_auth_headers``.
    #
    # Both flags on, because the shipped default IS loopback and an AIFactory
    # on the cluster network is RFC-1918. What the check still buys, and the
    # reason it is worth four lines: a source.json that named
    # 169.254.169.254 would POST the hand-back body at the cloud
    # instance-credentials endpoint, which no posture permits.
    assert_safe_target_url(url, allow_private=True, allow_loopback=True)
    body = json.dumps(
        {
            "fix_request_md": payload["fix_request_md"],
            "source": payload.get("source"),
            "confirm": bool(payload.get("confirm")),
            # Echoed back by AIFactory to the callback URL to close the loop.
            "tfactory_task_id": payload.get("tfactory_task_id"),
            "tfactory_callback_url": payload.get("tfactory_callback_url"),
            # Typed handback triage contract (#283) — the structured report
            # AIFactory's QA-fixer gate (#467) schema-validates before acting,
            # plus the pinned assertion-manifest hash so each round provably
            # tests against the same bar. Both additive; AIFactory accepts the
            # legacy markdown-only POST when they're absent.
            "correlation_key": payload.get("correlation_key"),
            "triage": payload.get("triage"),
            "manifest_hash": payload.get("manifest_hash"),
            # AIFactory rejects a stale commit; null means unknown (AIFactory#2178).
            "tested_sha": payload.get("tested_sha"),
        }
    ).encode()
    headers = {"Content-Type": "application/json", **_auth_headers(api_url)}
    req = urllib.request.Request(url, data=body, method="POST", headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - checked above
        raw = resp.read().decode() or "{}"
    return json.loads(raw)


def post(
    spec: Path,
    payload: dict[str, Any],
    request: CorrectionRequest,
    sender_fn: Sender | None = None,
) -> tuple[dict[str, Any] | None, str, bool]:
    """POST once: ``(response, why not taken or "", worth another try)``."""
    handback_sha = _capture_handback_sha(spec, request)
    try:
        response = (sender_fn or default_sender)(payload)
    except Exception as exc:  # best-effort — never raise into the pipeline
        return None, *retry.failure(exc)
    _record_handback_sha(spec, handback_sha)
    if isinstance(response, dict) and response.get("success") is False:
        return response, response.get("message") or "AIFactory refused it", False
    return response, "", False


def send_correction(
    request: CorrectionRequest,
    spec_dir: Path | str,
    *,
    dry_run: bool = True,
    confirm: bool = False,
    sender_fn: Sender | None = None,
    now: str | None = None,
) -> SendResult:
    """Write the hand-back artifacts and optionally POST them to AIFactory.

    Artifacts (``findings/handback_request.{md,json}``) are **always** written
    when there is something to hand back. A POST happens only when
    ``dry_run is False and confirm`` (and the request is non-empty).
    """
    task_id = request.aifactory_task_id
    spec = Path(spec_dir)

    if request.nothing_to_hand_back:
        # Nothing to do — no artifacts, no send. Caller usually guards on this.
        return SendResult(ok=True, dry_run=dry_run, sent=False, task_id=task_id)

    findings = spec / "findings"
    findings.mkdir(parents=True, exist_ok=True)

    md = render_fix_request_md(request)
    md_path = findings / "handback_request.md"
    md_path.write_text(md)

    # RFC-0001 shared key so AIFactory reconciles the hand-back with the same
    # correlation as the completion event (#249).
    correlation_key = _correlation_key_for(spec)
    tested_sha = _tested_sha(spec)

    # Assertion pinning (#283): pin the suite that just failed as the bar for
    # this spec (idempotent — later cycles reuse the same manifest), and ride
    # its hash on the contract so each round provably tests the same assertions.
    # Best-effort — a missing/odd suite must never block the hand-back.
    manifest_hash: str | None = None
    try:
        from agents.handback.assertion_manifest import pin_manifest

        manifest_hash = pin_manifest(spec, spec / "tests").get("manifest_hash")
    except Exception:  # noqa: BLE001
        manifest_hash = None

    # The typed triage contract (#283) AIFactory's #467 gate validates: the
    # versioned, structured failure report + the pinned manifest hash +
    # correlation key. ``contract_version`` lets the consumer reject a shape it
    # doesn't understand (versioned like RFC-0002).
    triage = {
        "contract_version": CONTRACT_VERSION,
        **request.to_dict(),
        "manifest_hash": manifest_hash,
        "correlation_key": correlation_key,
    }

    json_doc = {
        **request.to_dict(),
        "generated_at": now or _now_iso(),
        "dry_run": dry_run,
        "fix_request_md_path": "findings/handback_request.md",
        "correlation_key": correlation_key,
        "manifest_hash": manifest_hash,
        "tested_sha": tested_sha,
    }
    json_path = findings / "handback_request.json"
    json_path.write_text(json.dumps(json_doc, indent=2))

    result = SendResult(
        ok=True,
        dry_run=dry_run,
        sent=False,
        task_id=task_id,
        artifact_md=str(md_path),
        artifact_json=str(json_path),
    )

    if not (not dry_run and confirm):
        return result  # prepared only — the dry-run / unconfirmed path

    # The one send point for pipeline and CLI (#1825).
    if reason := source_identity.refusal(spec):
        result.ok = False
        result.error = reason
        return result

    payload = {
        "api_url": (request.aifactory or {}).get("api_url"),
        "task_id": task_id,
        "fix_request_md": md,
        "source": request.source_kind,
        "confirm": True,
        # Self-reference so AIFactory can call us back when the fix is done
        # (epic #182 auto-loop). task_id IS the TFactory workspace key.
        "tfactory_task_id": task_id,
        "tfactory_callback_url": _self_callback_url(),
        # RFC-0001 shared correlation key (#249) — reconcile on this end-to-end.
        "correlation_key": correlation_key,
        # Typed handback triage contract + assertion-manifest hash (#283).
        "triage": triage,
        "manifest_hash": manifest_hash,
        "tested_sha": tested_sha,
    }
    retry.discard(spec)  # this send replaces one still waiting
    owned_by = retry.owner(spec)  # before the POST, see retry.queue
    result.response, reason, temporary = post(spec, payload, request, sender_fn)
    if result.response is None and reason:  # nothing came back
        result.ok = False
        result.error = reason
    else:
        result.sent = True
    if temporary:
        try:
            retry.queue(spec, payload, request.aifactory, reason, owned_by)
        except OSError as exc:
            note = f"{reason}; no retry: {exc}"
            retry.record(spec, "failed", note, owned_by=owned_by)
    else:
        state = "failed" if reason else "sent"
        retry.record(spec, state, reason, owned_by=owned_by)
    return result
