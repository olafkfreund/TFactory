"""Send a hand-back again when AIFactory cannot take it yet (#1903).

A retry is one entry per task in ``<outbox>/handback/``, driven by the
completion outbox's own backoff and attempt bound (#281). It holds the exact
payload of the first send, so AIFactory's receipt sees one hand-back. What became
of it is written to the task's ``status.json`` as ``handback_delivery``.
"""

from __future__ import annotations

import hashlib
import json
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.error import HTTPError

from agents import completion_outbox, source_identity
from agents.workspace_status import read_status, write_status_patch

__all__ = ["discard", "failure", "owner", "queue", "record", "relay"]

# The attempt bound is the outbox's; this one covers a server that was down.
_MAX_AGE = timedelta(hours=24)
# AIFactory#2472: the only 409 that passes by itself.
_QUEUED = "waits in the build queue"


def failure(exc: Exception) -> tuple[str, bool]:
    """``(reason, worth another try)`` for a POST that raised."""
    if not isinstance(exc, HTTPError):
        return f"{type(exc).__name__}: {exc}", False
    detail = ""
    with suppress(Exception):
        detail = exc.read().decode(errors="replace")[:300]
    temporary = exc.code == HTTPStatus.SERVICE_UNAVAILABLE or (
        exc.code == HTTPStatus.CONFLICT and _QUEUED in detail
    )
    return f"HTTP {exc.code}: {detail or exc.reason}", temporary


def _root() -> Path:
    root: Path = completion_outbox.outbox_root(
        completion_outbox.outbox_root() / "handback"
    )
    return root


def _entry_id(spec: Path) -> str:
    return hashlib.sha256(str(spec.resolve()).encode()).hexdigest()


def owner(spec: Path) -> list[Any] | None:
    """What a newer run or result changes (``completion_id``, #1846).

    ``None`` when the status cannot be read.
    """
    try:
        status = read_status(spec, strict_io=True)
    except (OSError, ValueError):
        return None
    return [status.get("status"), status.get("completion_id")]


def _waiting_since(spec: Path) -> str | None:
    try:
        text = (_root() / f"{_entry_id(spec)}.json").read_text()
    except FileNotFoundError:
        return None
    return str(json.loads(text)["envelope"]["queued_at"])


def record(
    spec: Path,
    state: str,
    reason: str = "",
    *,
    owned_by: list[Any] | None = None,
    waiting: tuple[str | None, ...] | None = None,
) -> None:
    """Show on the task what became of its hand-back; never raises.

    Nothing is written when the task is no longer ``owned_by`` that run and
    result, or the waiting entry's ``queued_at`` is not one of ``waiting``.
    """
    note = {"state": state, "reason": reason}

    def still(status: dict[str, Any]) -> bool:  # checked under the status lock
        now = [status.get("status"), status.get("completion_id")]
        if owned_by is not None and now != owned_by:
            return False
        if waiting is not None and _waiting_since(spec) not in waiting:
            return False
        return status.get("handback_delivery") != note

    with suppress(Exception):
        if (spec / "status.json").exists():
            write_status_patch(
                spec,
                "triager",
                notify=False,
                condition=still,
                handback_delivery=note,
            )


def queue(
    spec: Path,
    payload: dict[str, Any],
    aifactory: dict[str, Any] | None,
    reason: str,
    owned_by: list[Any] | None,
) -> None:
    """Keep ``payload`` for the relay; it replaces what waited for this task.

    ``owned_by`` is :func:`owner` from before the POST: a result that landed
    during it must not inherit the older correction.
    """
    if owned_by is None:
        raise OSError("status.json is unreadable")
    if owner(spec) != owned_by:
        return
    queued_at = datetime.now(UTC).isoformat()
    completion_outbox.enqueue(
        {
            "id": _entry_id(spec),
            "spec_dir": str(spec.resolve()),  # the relay has another cwd
            "payload": payload,
            "aifactory": aifactory,
            "owner": owned_by,
            "queued_at": queued_at,
        },
        root=_root(),
    )
    record(spec, "retrying", reason, owned_by=owned_by, waiting=(queued_at,))


def discard(spec: Path) -> None:
    """Drop what waits for this task; never stops the send that replaces it."""
    with suppress(OSError):
        root = _root()
        with completion_outbox._state_lock(
            root
        ):  # or a failing delivery writes it back
            (root / f"{_entry_id(spec)}.json").unlink(missing_ok=True)


def _deliver(envelope: dict[str, Any], _entry_id: str) -> bool:
    """True when the entry is finished; raising asks for another try."""
    from agents.handback.send import post  # noqa: PLC0415 - send imports this

    spec = Path(envelope["spec_dir"])
    if owner(spec) not in (envelope["owner"], None):  # also: folder gone
        return True  # a newer run or result owns the task now
    if owner(spec) is None:
        raise OSError("status.json is unreadable")
    mine = {"owned_by": envelope["owner"], "waiting": (envelope["queued_at"],)}
    queued_at = datetime.fromisoformat(envelope["queued_at"])
    if datetime.now(UTC) - queued_at > _MAX_AGE:
        reason = "gave up: AIFactory did not take it within 24 hours"
        record(spec, "failed", reason, **mine)
        return True
    if refused := source_identity.refusal(spec):
        record(spec, "failed", refused, **mine)
        return True
    request: Any = SimpleNamespace(aifactory=envelope["aifactory"])
    _, reason, temporary = post(spec, envelope["payload"], request)
    if temporary:
        record(spec, "retrying", reason, **mine)
        raise RuntimeError(reason)
    record(spec, "failed" if reason else "sent", reason, **mine)
    return True


def _gave_up(entry: completion_outbox.OutboxEntry) -> None:
    spec = Path(entry.envelope["spec_dir"])
    record(
        spec,
        "failed",
        f"gave up after {entry.attempts} tries: {entry.last_error}",
        owned_by=entry.envelope["owner"],
        # None: the entry is in dead/ now; another time means a newer send.
        waiting=(None, entry.envelope["queued_at"]),
    )


def relay() -> None:
    """One pass over the waiting hand-backs; creates nothing if none waited."""
    if (completion_outbox.outbox_root(create=False) / "handback").is_dir():
        completion_outbox.relay_once(_deliver, root=_root(), on_dead=_gave_up)
