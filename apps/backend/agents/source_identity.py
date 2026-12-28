"""Repository identity recorded at ingest, outside the task workspace (#1825).

``context/source.json`` lives in the workspace, so anything that works there can
rewrite it. Ingest records the identity keys at
``<root>/identity/<project_id>/<spec_id>.json`` and every reader takes them from
that record. A file value the record never held stops the run; with no record,
no identity is used at all.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from agents.workspace_status import worker_ref_lock, write_status_patch
from core.child_env import git_env
from core.file_utils import write_json_atomic

#: The verify Job's copy of the record; control-plane dispatch sets it (D6).
ENV = "TFACTORY_SOURCE_IDENTITY"

_KEYS = (
    "provider",
    "repo_slug",
    "repo",
    "branch",
    "source_branch",
    "source_sha",
    "requested_sha",
    "source_ref",
    "sha",
    "origin",
)
_AI = "aifactory."
_AI_KEYS = ("project_id", "spec_id", "task_id", "api_url")
_GITHUB_ORIGIN_RE = re.compile(r"github\.com/([^/]+/[^/]+)")
_DEFAULT_PORTS = {"https": 443, "http": 80, "ssh": 22, "git": 9418}
# ``[user@]host:path``, as git reads it: a colon before the first slash, and
# the first colon ends the host, so a user part cannot hold one.
_SCP_RE = re.compile(r"^(?:[^/@:]*@)?([^/:@]{2,}):(.*)$")
# The transports whose host and path say what git opens; ``file`` is apart.
_TRANSPORTS = ("https", "http", "ssh", "git", "git+ssh", "ssh+git")
# ``name::address`` hands the address to a remote helper.
_HELPER_RE = re.compile(r"^[^/:\[]+::")
# A bracket before the first colon and slash.
_BRACKETED_RE = re.compile(r"^[^/:]*[\[\]][^/]*:")
# ``[user@][ipv6]:path``. Any other bracketed host is ambiguous, so refused.
_SCP6_RE = re.compile(r"^(?:[^/@:\[\]]*@)?\[([0-9A-Fa-f:.]+)\]:(.*)$")


class IdentityMismatchError(Exception):
    """The workspace disagrees with the ingest record; names fields, not values."""

    def __init__(self, fields: list[str]) -> None:
        self.fields = fields
        self.detail = f"identity_mismatch: {', '.join(fields)}"
        super().__init__(self.detail)


def record_path(spec_dir: Path | str) -> Path:
    """Where ``spec_dir``'s record lives. Raises outside the workspaces layout."""
    path = Path(os.path.abspath(spec_dir))  # noqa: PTH100 - no symlink resolution
    parts = path.parts
    if parts[-4:-3] != ("workspaces",) or parts[-2:-1] != ("specs",):
        raise ValueError("spec dir is not under workspaces/<project>/specs/")
    return path.parents[3] / "identity" / parts[-3] / f"{path.name}.json"


def _ipv6_scp(text: str) -> tuple[str, str]:
    """Host and path of ``[user@][ipv6]:path``; two empty strings if it is not one."""
    match = _SCP6_RE.match(text)
    try:
        ipaddress.IPv6Address(match.group(1) if match else "")
    except ValueError:
        match = None
    return (f"[{match.group(1).lower()}]", match.group(2)) if match else ("", "")


def normalize_remote(url: str | None) -> str | None:
    """``host/path`` of a git URL: no user info, scheme or ``.git``.

    A local path (or ``file://``) stays an absolute path, suffix included; a
    relative one is ``None``, so it never equals a repository on a host. The
    path is lower-cased only for github.com, which ignores case there. A URL
    that cannot be read the way git reads it is ``None``, so it is refused.
    """
    text = url or ""
    # Surrounding whitespace can be part of the path git opens: refuse, never trim.
    if not text or text != text.strip() or _HELPER_RE.match(text):
        return None
    scheme, sep, rest = text.partition("://")
    if sep and scheme == "file":
        # As git does: percent-decode everything, then the path starts at the
        # first "/" ("#" and "?" belong to it) and any host is ignored.
        try:
            rest = unquote(rest, errors="strict")
        except ValueError:
            rest = ""  # not UTF-8: no path, so refused below
        authority, slash, tail = rest.partition("/")
        unclear = "[" in authority or "\0" in rest
        host, path = "", "" if unclear else slash + tail
    elif sep:
        try:
            parts = urlsplit(text)
            port = parts.port
        except ValueError:
            return None
        # Only for http(s) does git leave the URL alone. Elsewhere it decodes
        # "%", in the host and the path, and keeps "?" and "#" in the path.
        lossy = scheme not in ("http", "https") and re.search("[%?#]", text)
        # Exact case, as git matches it: "SSH://" runs a helper named SSH.
        # Without a host, git reads one from "https:///host/path".
        if lossy or scheme not in _TRANSPORTS or not parts.hostname:
            return None
        host, path = parts.hostname.lower(), parts.path
        # IPv6: without brackets a port reads as address.
        host = f"[{host}]" if ":" in host else host
        if host and port and port != _DEFAULT_PORTS.get(scheme):
            host = f"{host}:{port}"
    elif _BRACKETED_RE.match(text):
        host, path = _ipv6_scp(text)
    elif match := _SCP_RE.match(text):
        host, path = match.group(1).lower(), match.group(2)
    else:
        host, path = "", text
    path = path.rstrip("/")
    if not host:
        return path if path.startswith("/") else None
    path = path.removesuffix(".git").strip("/")
    if host == "github.com":
        path = path.lower()
    return f"{host}/{path}" if path else None


def _remote_urls(repo_dir: Path | str, *extra: str) -> list[str]:
    """``origin``'s URLs as git will use them (``insteadOf`` applied); [] on error."""
    try:
        proc = subprocess.run(  # noqa: S603 - fixed argv
            ["git", "-C", str(repo_dir), "remote", "get-url", *extra, "origin"],  # noqa: S607
            capture_output=True,
            timeout=60,
            check=False,
            env=git_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    # Bytes, split on "\n" only: text mode would turn a URL's own "\r" into one.
    return proc.stdout.decode(errors="surrogateescape").removesuffix("\n").split("\n")


def origin_url(repo_dir: Path | str) -> str | None:
    """The push URL of the base clone's ``origin``, for a project with no clone URL."""
    repo_dir = Path(repo_dir).expanduser()
    if not repo_dir.is_dir():
        return None
    urls = _remote_urls(repo_dir, "--push")
    return urls[0] if urls else None


def check_push_target(repo_dir: Path | str, origin: str | None) -> None:
    """Every fetch and push URL of ``origin`` must be the recorded repository."""
    if origin:
        fetch = _remote_urls(repo_dir, "--all")
        push = _remote_urls(repo_dir, "--push", "--all")
        if fetch and push and all(normalize_remote(u) == origin for u in fetch + push):
            return
    raise IdentityMismatchError(["origin"])


def comment_repo(source: dict[str, Any]) -> str | None:
    """The ``gh -R`` target from loaded identity: the slug, else the origin."""
    if slug := source.get("repo_slug"):
        return str(slug)
    origin = str(source.get("origin") or "")
    if not origin or origin.startswith("/"):
        return None
    return origin.removeprefix("github.com/")


def event_repo(source: dict[str, Any]) -> str | None:
    """The ``repo`` of a completion event and a task list row (#1828).

    Only the recorded checkout ``origin``, when it is a GitHub ``owner/name``.
    Never what the ingest caller named: CFactory decides who sees the task
    from this value.
    """
    origin = source.get("origin")
    match = _GITHUB_ORIGIN_RE.fullmatch(origin) if isinstance(origin, str) else None
    return match[1] if match else None


def _identity_of(source: dict[str, Any]) -> dict[str, Any]:
    """The non-empty identity values of a source document, under flat keys."""
    ai = source.get("aifactory")
    ai = ai if isinstance(ai, dict) else {}
    values = {key: source.get(key) for key in _KEYS}
    values.update({f"{_AI}{key}": ai.get(key) for key in _AI_KEYS})
    return {key: value for key, value in values.items() if value not in (None, "")}


def _read_file(spec_dir: Path) -> dict[str, Any]:
    try:
        data = json.loads((spec_dir / "context" / "source.json").read_text("utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _read_record(spec_dir: Path) -> dict[str, Any] | None:
    """The record, ``None`` when confirmed absent; raises when unreadable.

    Inside a verify Job (the env is set, or the workspace was unpacked) no file
    is read: only the control plane's copy counts.
    """
    spec_dir = Path(os.path.abspath(spec_dir))  # noqa: PTH100 - for its names
    env = os.environ.get(ENV)
    if env is not None or os.environ.get("WORKSPACE_URI"):
        doc = json.loads(env) if env else None
        if doc is None:
            return None
        if not isinstance(doc, dict):
            raise ValueError("identity env is not an object")
        bound = (doc.get("project_id"), doc.get("spec_id"))
        if bound != (spec_dir.parent.parent.name, spec_dir.name):
            return None
        rec = doc.get("record")
    else:
        try:
            path = record_path(spec_dir)
        except ValueError:
            return None
        try:
            rec = json.loads(path.read_text("utf-8"))
        except FileNotFoundError:
            return None
    if not (
        isinstance(rec, dict)
        and isinstance(rec.get("values"), dict)
        and isinstance(rec.get("superseded"), dict)
        and all(isinstance(old, list) for old in rec["superseded"].values())
    ):
        raise ValueError("identity record is malformed")
    return rec


def record(
    spec_dir: Path | str, source: dict[str, Any], origin_url: str | None = None
) -> None:
    """Record ``source``'s identity at ingest, from the values in memory."""
    path = record_path(spec_dir)
    values = _identity_of(source)
    values.pop("origin", None)
    if origin := normalize_remote(origin_url):
        values["origin"] = origin
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, {"values": values, "superseded": {}})


def check(spec_dir: Path | str, record_of: Path | str | None = None) -> None:
    """Raise :class:`IdentityMismatchError` if the file holds a value never recorded.

    The file is read before the record: a value in the file was in the record
    first, so a concurrent :func:`update` cannot look forged.
    """
    spec_dir = Path(spec_dir)
    values = _identity_of(_read_file(spec_dir))
    try:
        rec = _read_record(Path(record_of or spec_dir))
    except (OSError, ValueError):
        raise IdentityMismatchError(["record"]) from None
    if rec is None:
        return
    bad = sorted(
        key
        for key, value in values.items()
        if value != rec["values"].get(key)
        and value not in rec["superseded"].get(key, [])
    )
    if bad:
        raise IdentityMismatchError(bad)


def load(spec_dir: Path | str, record_of: Path | str | None = None) -> dict[str, Any]:
    """``source.json`` with its identity keys replaced by the record's.

    With no readable record the keys are removed and ``identity_missing`` is
    set. Never raises.
    """
    spec_dir = Path(spec_dir)
    source = _read_file(spec_dir)
    for key in (*_KEYS, "identity_missing"):
        source.pop(key, None)
    ai = source.get("aifactory")
    ai = (
        {k: v for k, v in ai.items() if k not in _AI_KEYS}
        if isinstance(ai, dict)
        else {}
    )
    try:
        rec = _read_record(Path(record_of or spec_dir))
    except (OSError, ValueError):
        rec = None
    if rec is None:
        source["identity_missing"] = True
    else:
        for key, value in rec["values"].items():
            if key.startswith(_AI):
                ai[key.removeprefix(_AI)] = value
            else:
                source[key] = value
    if ai or "aifactory" in source:
        source["aifactory"] = ai
    return source


def refusal(spec_dir: Path | str) -> str | None:
    """Why nothing may be sent for this task, or ``None`` when it may."""
    try:
        check(spec_dir)
    except IdentityMismatchError as exc:
        return str(exc)
    if load(spec_dir).get("identity_missing"):
        return "no ingest identity record"
    return None


def read_for_update(spec_dir: Path | str) -> dict[str, Any]:
    """``source.json`` as :func:`update` rewrites it: ``{}`` when absent.

    Raises :class:`IdentityMismatchError` unless it is a readable JSON object, so
    a caller that acts before updating can refuse first.
    """
    try:
        source = json.loads(
            (Path(spec_dir) / "context" / "source.json").read_text("utf-8")
        )
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        source = None
    if not isinstance(source, dict):
        raise IdentityMismatchError(["source.json"])
    return source


def update(
    spec_dir: Path | str,
    keys: dict[str, Any],
    extra: dict[str, Any] | None = None,
) -> None:
    """A control-plane change: record first (old values kept), then the file.

    ``keys`` are identity values, dropped when there is no record (none is ever
    created here); ``extra`` are non-identity fields for the file. A file that
    exists but cannot be read is left alone and nothing is written. Takes
    ``worker_ref_lock``, which is not reentrant.
    """
    spec_dir = Path(spec_dir)
    with worker_ref_lock(spec_dir):
        try:
            rec = _read_record(spec_dir)
        except (OSError, ValueError):
            raise IdentityMismatchError(["record"]) from None
        source_path = spec_dir / "context" / "source.json"
        source = read_for_update(spec_dir)
        if rec is not None and keys:
            for key, value in keys.items():
                old = rec["values"].get(key)
                if old not in (None, "") and old != value:
                    rec["superseded"].setdefault(key, []).append(old)
                rec["values"][key] = value
            write_json_atomic(record_path(spec_dir), rec)
            source.update(keys)
        source.update(extra or {})
        source_path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(source_path, source)


def fail(spec_dir: Path, stage: str, fields: list[str]) -> None:
    """Mark ``stage`` failed on a mismatch. Takes ``worker_ref_lock``."""
    write_status_patch(
        spec_dir,
        stage,
        status=f"{stage}_failed",
        phase="identity_mismatch",
        identity_error=", ".join(fields),
    )


def halt(spec_dir: Path, stage: str) -> bool:
    """The stage gate: True (and ``<stage>_failed``) when the file disagrees."""
    try:
        check(spec_dir)
    except IdentityMismatchError as exc:
        fail(spec_dir, stage, exc.fields)
        return True
    return False


def job_env(spec_dir: Path | str) -> str:
    """The verify Job's ``ENV`` value; raises when the record is unreadable."""
    spec_dir = Path(os.path.abspath(spec_dir))  # noqa: PTH100 - for its names
    rec = _read_record(spec_dir)
    if rec is None:
        return "null"
    return json.dumps(
        {
            "project_id": spec_dir.parent.parent.name,
            "spec_id": spec_dir.name,
            "record": rec,
        }
    )
