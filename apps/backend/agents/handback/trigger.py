"""Best-effort hand-back from the Triager's terminal status (#185 / #85).

When the Triager reaches a terminal status, it calls :func:`maybe_handback`,
which reads the run's failure artifacts, builds a correction request, and —
when there is something to hand back — writes the artifact and (opt-in) sends it
to AIFactory.

Two env gates, mirroring ``TFACTORY_TRIAGER_GIT_WRITE``:

  - ``TFACTORY_HANDBACK_PREPARE`` — **default ON**. Build + write the artifact.
    Set falsy to disable the hand-back entirely.
  - ``TFACTORY_HANDBACK_SEND``    — **default OFF**. Actually POST to AIFactory.

Everything here is best-effort: any failure returns ``None`` and never disturbs
the Triager's own terminal status.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from agents import source_identity
from agents.workspace_status import read_status
from agents.workspace_status import truthy as _truthy

from .loop import judged_this_run
from .request import build_correction_request
from .send import SendResult, send_correction

__all__ = ["handback_restored", "maybe_handback"]

_log = logging.getLogger(__name__)


# ``_truthy`` is the shared env-truthiness check (agents.workspace_status, #451),
# aliased so the existing call sites below stay unchanged.


def _prepare_enabled() -> bool:
    """Default ON — disabled only by an explicit falsy TFACTORY_HANDBACK_PREPARE."""
    val = os.environ.get("TFACTORY_HANDBACK_PREPARE")
    return val is None or _truthy(val)


def _send_enabled() -> bool:
    """Default OFF — operator opts in with TFACTORY_HANDBACK_SEND=1."""
    return _truthy(os.environ.get("TFACTORY_HANDBACK_SEND"))


def _load_json(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def maybe_handback(spec_dir: Path | str, *, sender_fn=None) -> SendResult | None:
    """Prepare (and optionally send) a correction hand-back for a finished task.

    Returns the :class:`SendResult` when a hand-back was prepared, or ``None``
    when there was nothing to hand back or the hand-back is disabled. Never
    raises.
    """
    try:
        if not _prepare_enabled():
            return None

        spec = Path(spec_dir)
        findings = spec / "findings"
        verdicts = _load_json(findings / "verdicts.json")
        if not verdicts or not _load_json(spec / "context" / "source.json"):
            return None
        source = source_identity.load(spec)
        triage = _load_json(findings / "triage_report.json")

        request = build_correction_request(verdicts, triage, source)
        if request.nothing_to_hand_back:
            return None

        send = _send_enabled()
        return send_correction(
            request,
            spec,
            dry_run=not send,
            confirm=send,
            sender_fn=sender_fn,
        )
    except Exception:  # noqa: BLE001 — best-effort, must not break the pipeline
        return None


def _has_links(spec: Path) -> bool:
    """True when a directory the hand-back writes in holds a symlink."""
    return any(
        path.is_symlink()
        for top in (spec / "findings", spec / "context")
        for path in (top, *top.glob("*"))
    )


def handback_restored(spec_dir: Path | str, claim: Path) -> None:
    """Send the hand-back for a verify Job's restored result (#1906).

    The Job gets no send flag: AIFactory's address and token stay on the control
    plane. An unfinished run may carry an earlier run's verdicts, so it is skipped.
    The Job wrote the restored tree: a symlink in it would redirect the control
    plane's writes, so nothing is written or sent. ``claim`` is created before the
    send, so two control-plane processes send one result once.
    """
    spec = Path(spec_dir)
    if not (_send_enabled() and judged_this_run(read_status(spec))):
        return
    if _has_links(spec):
        _log.warning("[handback] not sent, the restored result has a symlink: %s", spec)
        return
    claim.parent.mkdir(parents=True, exist_ok=True)
    try:
        claim.touch(exist_ok=False)
    except FileExistsError:
        return
    maybe_handback(spec)
