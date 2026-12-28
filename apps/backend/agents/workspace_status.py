"""Shared spec-workspace status helpers (factory-agents dedup, #451).

Several agent modules (``planner.py``, ``evaluator.py``, ``triager.py``,
``gen_functional.py``, ``review_lane.py`` and friends) independently
reimplemented the same small primitives for reading and patching a spec's
``status.json``:

- ``now_iso`` — tz-aware ISO-8601 timestamp (seconds resolution).
- ``read_status`` / ``write_status_patch`` — read and merge-patch a spec's
  ``status.json``, emitting a best-effort stage event on every write (#95).
- ``truthy`` — the canonical env-var truthiness check.

This module is the single home for those, so every agent shares one
implementation instead of copying it. The behaviour is identical to the
previous per-module copies; callers keep their own ``stage`` discriminator by
passing it in. This mirrors PFactory's ``agents/agent_infra.py`` (#205); the
eventual goal is to consume the shared ``factory-agents`` module directly.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
import weakref
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from core.file_utils import write_json_atomic

if TYPE_CHECKING:
    from pathlib import Path

_log = logging.getLogger(__name__)

__all__ = [
    "INLINE_STATUSES",
    "INSTANCE_ID",
    "STOP_ACCEPTED",
    "TERMINAL_STATUSES",
    "anchor_stage_task",
    "mark_instance_registered",
    "notify_terminal",
    "now_iso",
    "read_status",
    "stop_accepted",
    "truthy",
    "write_status_patch",
]

# Statuses after which no further verify stage runs, so CFactory is notified
# when one is written (#1366). ``evaluator_failed`` is excluded: in kubejob mode
# the Triager still runs after it and notifies.
TERMINAL_STATUSES = frozenset(
    {
        "triaged",
        "triaged_empty",
        "triager_failed",
        "failed",
        "planner_failed",
        "gen_functional_failed",
        "generated_empty",
    }
)


# Identity of THIS process (#1599). Inline stages (planner / gen_functional) run
# in the control-plane process, so a stage records who owns it and a peer replica
# only reaps it once the owner's heartbeat is gone. Per process, not per pod: a
# container restart inside the same pod gets a new id.
INSTANCE_ID = f"{os.environ.get('HOSTNAME') or 'local'}-{uuid.uuid4().hex[:8]}"
INLINE_STATUSES = frozenset({"planning", "generating"})
_registered = False  # set once this process has published a heartbeat


def mark_instance_registered() -> None:
    global _registered  # noqa: PLW0603 - process-wide flag by design
    _registered = True


def now_iso() -> str:
    """Tz-aware ISO-8601 timestamp at seconds resolution."""
    return datetime.now(UTC).isoformat(timespec="seconds")


# Planner and generator tasks whose stop stands: nothing they produce later is
# recorded or starts a stage (#1785, #1995).
STOP_ACCEPTED: weakref.WeakSet[asyncio.Task[Any]] = weakref.WeakSet()


def stop_accepted() -> bool:
    """Whether the caller is a task that outlived an accepted stop."""
    try:
        return asyncio.current_task() in STOP_ACCEPTED
    except RuntimeError:  # no running loop, so not such a task
        return False


def truthy(env_val: str | None) -> bool:
    """Canonical env-var truthiness check ("1"/"true"/"yes"/"on")."""
    if env_val is None:
        return False
    return env_val.strip().lower() in ("1", "true", "yes", "on")


def read_status(spec_dir: Path, *, strict_io: bool = False) -> dict[str, Any]:
    """Read ``status.json`` or return an empty dict if missing/corrupt."""
    status_path = spec_dir / "status.json"
    try:
        parsed = json.loads(status_path.read_text())
    except (json.JSONDecodeError, FileNotFoundError):
        return {}
    except OSError:
        if strict_io:
            raise
        return {}
    return parsed if isinstance(parsed, dict) else {}


_WORKSPACE_LOCK_MODE = 0o600


@contextmanager
def worker_ref_lock(spec_dir: Path) -> Iterator[None]:
    """Serialize writers running as the workspace owner on a stable inode."""
    import fcntl  # noqa: PLC0415 - POSIX lock needed only when writing

    path = spec_dir / ".worker_ref.lock"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, _WORKSPACE_LOCK_MODE)
    with os.fdopen(fd, "wb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
        except OSError as exc:
            raise OSError(f"cannot lock {path}: {exc}") from exc
        if os.fstat(lock.fileno()).st_mode & 0o777 != _WORKSPACE_LOCK_MODE:
            os.fchmod(lock.fileno(), _WORKSPACE_LOCK_MODE)
        yield


def write_status_patch(
    spec_dir: Path,
    stage: str,
    *,
    condition: Callable[[dict[str, Any]], bool] | None = None,
    notify: bool = True,
    **fields: object,
) -> None:
    """Atomically merge ``fields`` if the locked snapshot satisfies ``condition``.

    ``stage`` is the discriminator forwarded to the best-effort push-based
    progress event (#95); the event is a no-op unless opted in via env var.
    """
    if fields.get("status") in INLINE_STATUSES or fields.get("verify_pending"):
        # Unregistered process: clear any inherited owner (a rerun of a spec a dead
        # web pod owned) so the stage falls under the legacy rule, not that owner.
        fields = {**fields, "owner_instance": INSTANCE_ID if _registered else None}
    with worker_ref_lock(spec_dir):
        status = read_status(spec_dir, strict_io=True)
        if condition is not None and not condition(status):
            return
        previous = status.get("status")
        if "status" in fields:  # the marker belongs to one hand-off (#1857)
            status.pop("verify_pending", None)
            if fields["status"] != previous:  # so does the hand-back note (#1903)
                status.pop("handback_delivery", None)
        status.update(fields)
        owed = status.get("completion_id")
        owe_completion(status, previous)
        if status.get("completion_id") != owed:
            _record_ceiling(spec_dir, status)
        status["updated_at"] = now_iso()
        write_json_atomic(spec_dir / "status.json", status)
    # Lazy import: stage_events imports this module at top-level, so importing
    # it here at top-level would be circular.
    from agents.stage_events import (  # noqa: PLC0415
        emit_stage_event,
    )

    emit_stage_event(spec_dir, status, stage=stage)
    if notify and fields.get("status") in TERMINAL_STATUSES:
        notify_terminal(spec_dir, status)


def _record_ceiling(spec_dir: Path, status: dict[str, Any]) -> None:
    """Keep the ceiling stop with the result it stopped (#1889).

    The usage baseline lives in this process, so a replay elsewhere cannot work
    the reason out again. The id keeps it from speaking for a later result.
    """
    from agents.run_guard import ceiling_exceeded  # noqa: PLC0415

    if reason := ceiling_exceeded(spec_dir, status):
        status["completion_ceiling"] = {
            "id": status["completion_id"],
            "reason": reason,
        }


def patch_status_if(
    spec_dir: Path,
    stage: str,
    still: Callable[[dict[str, Any]], bool],
    **fields: Any,
) -> bool:
    """:func:`write_status_patch` if ``still`` holds under the lock; False when it
    does not, or when the status cannot be read or written."""
    matched: list[bool] = []

    def condition(status: dict[str, Any]) -> bool:
        matched.append(still(status))
        return matched[0]

    try:
        write_status_patch(spec_dir, stage, condition=condition, **fields)
    except (json.JSONDecodeError, OSError):
        return False
    return matched[:1] == [True]


FINAL_STATUSES = TERMINAL_STATUSES | {"evaluator_failed", "stuck"}


def owe_completion(status: dict[str, Any], previous: object) -> None:
    """A new final result owes one completion event, under one id (#1846)."""
    if status.get("status") in FINAL_STATUSES and status["status"] != previous:
        status["completion_id"] = str(uuid.uuid4())


def replay_completions(root: Path) -> None:
    """Send every final result that no receiver has accepted yet (#1846)."""
    waiting = 0
    for path in root.glob("workspaces/*/specs/*/status.json"):
        status = read_status(path.parent)
        if status.get("completion_id") != status.get("completion_sent"):
            _send_completion(path.parent, None)
            status = read_status(path.parent)
            waiting += status.get("status") in FINAL_STATUSES and status.get(
                "completion_id"
            ) != status.get("completion_sent")
    if waiting:
        _log.warning("%d completion events are still waiting to be sent", waiting)


def notify_terminal(spec_dir: Path, status: dict[str, Any] | None = None) -> None:
    """Send the CFactory completion event for ``spec_dir``'s status; never raises.

    The send is a blocking POST (and an outbox relay pass), so on a thread with a
    running event loop it goes to the default executor: an unreachable CFactory
    must not freeze the API and its background loops (#1366). Writers pass their committed
    snapshot; once another attempt has replaced it, it is not sent (#1846).
    """
    try:
        if status is None:
            status = read_status(spec_dir)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            _send_completion(spec_dir, status)
        else:
            loop.run_in_executor(None, _send_completion, spec_dir, status)
    except Exception:  # noqa: BLE001 — notification is best-effort
        _log.debug("terminal notify failed for %s", spec_dir, exc_info=True)


def _send_completion(spec_dir: Path, status: dict[str, Any] | None) -> None:
    try:
        import fcntl  # noqa: PLC0415

        # Lazy import: triager imports this module at top-level.
        from agents.triager import _notify_completion  # noqa: PLC0415

        # One sender per task, outside the task folder so a re-ingest keeps it.
        locks = spec_dir.parent.parent / ".completion-locks"
        locks.mkdir(exist_ok=True)
        with (locks / spec_dir.name).open("ab") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            from agents import task_lock  # noqa: PLC0415

            current = read_status(spec_dir)
            marker = task_lock.read_marker(spec_dir)
            if marker is not None and not marker["done"]:
                return  # the creation is not committed: recovery may remove it
            owed = current.get("completion_id")
            if not owed:  # written before #1846: only a live notification sends it
                # A marked snapshot belongs to an attempt this folder replaced.
                if status is not None and not (current and "completion_id" in status):
                    _notify_completion(spec_dir, status)
                return
            if current.get("status") not in FINAL_STATUSES:
                return  # replaced by a new attempt
            if current.get("completion_sent") == owed:
                return
            if not _notify_completion(spec_dir, current):
                return
            # rerun and dismiss write under the task lock; busy means resend later.
            with task_lock.writer_lock(spec_dir), worker_ref_lock(spec_dir):
                latest = read_status(spec_dir, strict_io=True)
                if latest.get("completion_id") == owed:
                    latest["completion_sent"] = owed
                    write_json_atomic(spec_dir / "status.json", latest)
    except Exception:  # noqa: BLE001 — notification is best-effort
        _log.debug("terminal notify failed for %s", spec_dir, exc_info=True)


def anchor_stage_task(
    task: asyncio.Task[Any],
    anchor_set: set[asyncio.Task[Any]],
    *,
    spec_dir: Path,
    stage: str,
    failed_status: str,
) -> asyncio.Task[Any]:
    """Anchor a fire-and-forget stage task AND capture its failure (#714).

    The verify stages fire the next stage as a detached asyncio task, anchoring
    it in a module-level set so it isn't GC'd mid-flight. The old done-callback
    only discarded the anchor — so an unexpected exception in the background
    stage (one the stage's own ``try/except`` didn't catch: a crash inside its
    ``except`` handler, or before its guard) was SILENTLY swallowed. The spec
    then dead-ended at the previous status with no verdict and no log — exactly
    the #714 "stops after review, no Evaluator/Triager, no VAL verdict" stall.

    Capture it instead: log the traceback and record ``status=<failed_status>``
    with the reason, so a crashing stage fails LOUD (a real terminal status the
    reaper/cockpit can see) rather than stranding the verify. A cancelled task
    (event-loop shutdown) is not a failure — it is only discarded.
    """
    anchor_set.add(task)

    def _on_done(finished: asyncio.Task[Any]) -> None:
        anchor_set.discard(finished)
        try:
            exc = finished.exception()
        except asyncio.CancelledError:
            return  # loop shutdown, not a stage failure
        if exc is None:
            return
        _log.error("stage %s task crashed: %r", stage, exc, exc_info=exc)
        try:
            write_status_patch(
                spec_dir,
                stage,
                status=failed_status,
                condition=None,
                notify=True,
                **{f"{stage}_error": f"{stage} task crashed: {exc!r}"[:500]},
            )
            if failed_status not in TERMINAL_STATUSES:
                notify_terminal(spec_dir)
        except Exception:  # noqa: BLE001 — the safety net must never re-raise
            _log.exception("failed to record %s crash status", stage)

    task.add_done_callback(_on_done)
    return task
