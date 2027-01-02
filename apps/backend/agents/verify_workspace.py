"""Packed-workspace round trip for the verify Job (RFC-0017 step 3, TFactory #1159).

The verify Job unpacks its workspace from object storage into an ``emptyDir`` so
it can run on any node. AIFactory's build path uses the same mechanism.

Three moves, all of them thin wrappers over the vendored
``tools.runners.artifact_store`` (there is exactly one packer in this fleet and
this is not it):

``pack_for_dispatch``   control plane, before dispatch — tar the spec tree (and
                        the base clone its linked worktree points at) to MinIO
                        and hand back the ``s3://`` URI.
``restore_workspace``   in-Job, before anything reads the spec — unpack
                        ``WORKSPACE_URI`` into ``WORKSPACE_ROOT``.
``push_back_workspace`` in-Job, after the pipeline — repack that same root so the
                        evidence outlives the pod.

**Why the push-back is the load-bearing half.** ``workdir`` on the packed path is
an ``emptyDir``: it dies with the Job. Screenshots, junit, coverage and
``status.json`` written there are gone unless something explicitly puts them back.
Before packing, they survived incidentally because the PVC outlived the pod.
That omission already cost the AIFactory side one silent data-loss bug.

``pack_for_dispatch`` returns ``None`` on failure; dispatch records a failed verify.
``restore_workspace`` and ``push_back_workspace`` raise. A failed restore means the
Job has no spec to verify, and a failed push-back means the run's evidence is
already gone; both must fail the Job loudly rather than produce a green run with
nothing behind it.

Raising is only half of that, though (#1243): the pod's exit code is not what the
control plane reads. ``verify_pipeline.main`` catches both raises and turns them
into the DURABLE verdict — a terminal job-state row with ``has_verdict=False`` and
the reason — because ``reconcile_and_reap_once`` never probes a Job once a
terminal row exists, so a row that already said ``done`` could not be corrected.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import shutil
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agents import evaluation_files, source_identity, task_lock
from agents.workspace_status import (
    FINAL_STATUSES,
    TERMINAL_STATUSES,
    owe_completion,
    worker_ref_lock,
)
from core.file_utils import write_json_atomic

_log = logging.getLogger(__name__)

# Set on the Job by kube_sandbox.build_job_manifest / verify_dispatch. WORKSPACE_URI
# is the fleet-wide name from apis/concurrency-conventions.md §2; WORKSPACE_ROOT is
# where this service unpacks it (the Job's ``workdir``), because the spec/project
# arguments the pipeline receives are absolute paths under that mount.
ENV_WORKSPACE_URI = "WORKSPACE_URI"
ENV_WORKSPACE_ROOT = "WORKSPACE_ROOT"

_SERVICE = "tfactory"

# #1160 — control-plane restore of a pushed-back workspace.
PUSHED_BACK_MARKER = ".pushed_back.json"
_CEILING_REASON = re.compile(
    r"token_ceiling: run used [0-9]{1,12} tokens, ceiling [0-9]{1,12}"
)
RESTORED_SENTINEL = ".workspace_restored"
_RESTORE_ATTEMPTS = ".workspace_restore_attempts"
ENV_RESTORE_MAX_ATTEMPTS = "TFACTORY_WORKSPACE_RESTORE_MAX_ATTEMPTS"
_RESTORE_MAX_ATTEMPTS_DEFAULT = 20  # ≈5 min at the reconcile loop's 15 s tick
# Never copied back from an archive: the control plane's own bookkeeping, and
# the marker, which vouches for ONE archive — on the PVC the next dispatch
# would pack it and it would vouch for a Job that never pushed back.
_NEVER_RESTORED = frozenset(
    {
        "worker_ref.json",
        ".worker_ref.lock",
        PUSHED_BACK_MARKER,
        RESTORED_SENTINEL,
        _RESTORE_ATTEMPTS,
    }
)


_SOURCE_JSON = Path("context") / "source.json"
_LOOP_KEYS = (
    "correction_cycle",
    "last_failure_signature",
    "round1_ledger",
    "handback_sha",
    "guard_base_sha",
)


def _open_store() -> tuple[Any, Any] | None:
    """``(ArtifactStore, StoreConfig)`` for the configured endpoint, or None.

    Lazy import: the store pulls boto3, and module imports must work without it.
    """
    from tools.runners.artifact_store import (  # noqa: PLC0415 - lazy by design
        ArtifactStore,
        StoreConfig,
    )

    cfg = StoreConfig.from_env()
    if not cfg.endpoint:
        return None
    return ArtifactStore(cfg), cfg


def _workspace_ref(job_id: str, correlation_key: str | int | None, bucket: str) -> Any:
    """The one ``workspace``-role ref for this job.

    Dispatch and push-back deliberately use the SAME key: the Job repacks the root
    it unpacked, so the object is a drop-in replacement for the one it came from
    and a reader needs no second coordinate to find the results.
    """
    from tools.runners.artifact_store import (  # noqa: PLC0415 - lazy by design
        ArtifactRef,
    )

    return ArtifactRef(
        _SERVICE,
        job_id,
        "workspace",
        correlation_key=correlation_key,
        bucket=bucket,
    )


def _git_main_repo(project_dir: Path) -> Path | None:
    """The base clone that owns ``project_dir``, when it is a *linked* worktree.

    TFactory's layout puts the spec tree at ``workspaces/<uuid>/specs/<spec>/.worktree``
    while its clone is a SIBLING at ``workspaces/<project-name>`` (agents.utils
    ``_find_main_repo``). The clone is therefore NOT under the spec tree, so packing
    the spec tree alone ships a worktree whose ``.git`` pointer resolves to nothing
    and every git call in the Job fails. Returns None when ``project_dir`` is a
    plain checkout (its ``.git`` is a directory and travels with it).
    """
    dot_git = project_dir / ".git"
    try:
        if not dot_git.is_file():
            return None
        pointer = dot_git.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not pointer.startswith("gitdir:"):
        return None
    gitdir = Path(pointer.split(":", 1)[1].strip())
    for parent in gitdir.parents:
        if parent.name == ".git":
            return parent.parent
    return None


def _relative_roots(paths: list[Path | None], data_root: Path) -> list[str]:
    """Data-root-relative roots to pack, with nested ones folded into their parent.

    Everything is keyed off the data root so the unpacked tree in the Job has the
    same relative layout: the mount-relative ``--spec`` / ``--project`` paths the
    dispatcher computes stay correct without translation.
    """
    rels: list[str] = []
    for path in paths:
        if path is None:
            continue
        try:
            rel = Path(path).resolve().relative_to(data_root)
        except (ValueError, OSError):
            _log.warning(
                "[verify-workspace] %s is outside the data root %s; not packed",
                path,
                data_root,
            )
            continue
        rels.append(rel.as_posix())
    return sorted(
        {
            rel
            for rel in rels
            if not any(other != rel and rel.startswith(f"{other}/") for other in rels)
        }
    )


def _link_or_copy(src: str, dst: str, *, follow_symlinks: bool = True) -> None:
    """Hardlink a file into the staging tree, copying only when that is impossible.

    The base clone is a whole repo; copying it byte-for-byte just to feed the
    tarball would double the write cost of every dispatch. Hardlinks are free and
    the staging tree is read-only and short-lived.
    """
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst, follow_symlinks=follow_symlinks)


def _stage(rels: list[str], data_root: Path, staging: Path) -> None:
    for rel in rels:
        dest = staging / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(
            data_root / rel,
            dest,
            symlinks=True,
            copy_function=_link_or_copy,
            dirs_exist_ok=True,
        )


def pack_for_dispatch(
    *,
    spec_dir: Path,
    project_dir: Path,
    data_root: str,
    job_id: str,
    correlation_key: str | int | None = None,
) -> str | None:
    """Pack the spec workspace to MinIO; return its ``s3://`` URI, or None.

    None means the packed path is unavailable, so dispatch fails the verify.
    """
    try:
        opened = _open_store()
        if opened is None:
            _log.info(
                "[verify-workspace] S3_ENDPOINT unset; not packing job_id=%s "
                "(dispatch fails the verify)",
                job_id,
            )
            return None
        store, cfg = opened
        root = Path(data_root).resolve()
        rels = _relative_roots(
            [spec_dir, project_dir, _git_main_repo(project_dir)], root
        )
        if not rels:
            _log.warning(
                "[verify-workspace] nothing to pack for job_id=%s under %s",
                job_id,
                root,
            )
            return None

        from tools.runners.artifact_store import (  # noqa: PLC0415 - lazy by design
            pack_workspace,
        )

        with tempfile.TemporaryDirectory(prefix="tf-pack-") as tmp:
            staging = Path(tmp) / "workspace"
            _stage(rels, root, staging)
            uri = pack_workspace(
                store, _workspace_ref(job_id, correlation_key, cfg.bucket), staging
            )
    except Exception:  # noqa: BLE001 - dispatch handles a pack failure
        _log.warning(
            "[verify-workspace] packing failed for job_id=%s; "
            "dispatch fails the verify",
            job_id,
            exc_info=True,
        )
        return None
    _log.info("[verify-workspace] packed %s for job_id=%s to %s", rels, job_id, uri)
    return uri


def restore_workspace(
    *, uri: str | None = None, root: str | None = None
) -> Path | None:
    """In-Job: unpack ``WORKSPACE_URI`` into ``WORKSPACE_ROOT``. Returns the root.

    None (and no side effects) when neither workspace env var is set. Raises
    when the URI is set but cannot be restored:
    without the workspace there is no spec to verify, and a Job that carries on
    would report a verdict about an empty tree.
    """
    uri = (uri if uri is not None else os.environ.get(ENV_WORKSPACE_URI, "")).strip()
    root = (
        root if root is not None else os.environ.get(ENV_WORKSPACE_ROOT, "")
    ).strip()
    if not uri:
        return None
    if not root:
        raise RuntimeError(
            f"{ENV_WORKSPACE_URI} is set but {ENV_WORKSPACE_ROOT} is not; "
            "cannot tell where to unpack the workspace"
        )
    opened = _open_store()
    if opened is None:
        raise RuntimeError(
            f"{ENV_WORKSPACE_URI} is set but S3_ENDPOINT is not; "
            "the packed workspace cannot be fetched"
        )
    store, _cfg = opened

    from tools.runners.artifact_store import (  # noqa: PLC0415 - lazy by design
        unpack_workspace,
    )

    dest = Path(root)
    dest.mkdir(parents=True, exist_ok=True)
    unpack_workspace(store, uri, dest)
    _log.info("[verify-workspace] unpacked %s into %s", uri, dest)
    return dest


def push_back_workspace(
    *,
    root: Path,
    job_id: str,
    correlation_key: str | int | None = None,
) -> str:
    """In-Job: repack ``root`` to the job's workspace key. Returns the URI.

    THE step this whole change exists for. ``root`` is an ``emptyDir`` — every
    screenshot, junit file, coverage report and ``status.json`` the verify just
    produced is deleted with the pod unless this call lands. Raises on any failure
    so the Job fails: a green Job with no evidence is the failure mode that is
    invisible, and it is the one the acceptance for #1159 is written against.
    """
    opened = _open_store()
    if opened is None:
        raise RuntimeError(
            "S3_ENDPOINT is not set; the packed workspace cannot be pushed back "
            f"and the evidence under {root} would be lost with the pod"
        )
    store, cfg = opened

    from tools.runners.artifact_store import (  # noqa: PLC0415 - lazy by design
        pack_workspace,
    )

    uri = pack_workspace(
        store, _workspace_ref(job_id, correlation_key, cfg.bucket), root
    )
    _log.info(
        "[verify-workspace] pushed the workspace back for job_id=%s to %s",
        job_id,
        uri,
    )
    return uri


def mark_pushed_back(
    spec_dir: Path, job_id: str, ceiling_reason: str | None = None
) -> None:
    """In-Job, just before ``push_back_workspace``: vouch for the archive (#1160).

    Dispatch and push-back share one object key, so a Job that died before
    pushing back leaves the PRE-dispatch archive under it. This marker, inside
    the archive and naming the job, is what tells the control plane the object
    is this Job's result. The upload is a single put, so a push-back cut short
    leaves the old object — without this job's marker.

    ``ceiling_reason`` travels in the marker, not in ``status.json``: the marker
    is never restored, so a rerun cannot inherit it (#1718).
    """
    marker = {"job_id": job_id, "pushed_at": datetime.now(UTC).isoformat()}
    if dispatch_id := os.environ.get("TFACTORY_DISPATCH_ID"):
        marker["dispatch_id"] = dispatch_id
    if ceiling_reason:
        marker["ceiling_reason"] = ceiling_reason
    (Path(spec_dir) / PUSHED_BACK_MARKER).write_text(
        json.dumps(marker), encoding="utf-8"
    )


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def pushed_back_ceiling(src: Path) -> str | None:
    """The token-ceiling reason the Job recorded in this archive, if any."""
    reason = _read_json(Path(src) / PUSHED_BACK_MARKER).get("ceiling_reason")
    return _ceiling_sentence(reason)


def recorded_ceiling(status: dict[str, Any]) -> str | None:
    """The token-ceiling reason stored with this final result, if any (#1889)."""
    record, owed = status.get("completion_ceiling"), status.get("completion_id")
    # The status comes back from the sandbox: any value may be anything.
    # str(): an unhashable planted status must not raise.
    if str(status.get("status")) not in FINAL_STATUSES:
        return None
    if not isinstance(owed, str) or not owed:
        return None
    if not isinstance(record, dict) or record.get("id") != owed:
        return None
    return _ceiling_sentence(record.get("reason"))


def restored_ceiling(status: dict[str, Any]) -> str | None:
    """The ceiling a restore kept after announcing the result itself (#1927).

    Only for showing it. A later result owes a new ``completion_id``, so the key
    speaks only while there is none.
    """
    if "completion_id" in status or str(status.get("status")) not in FINAL_STATUSES:
        return None
    return _ceiling_sentence(status.get("restored_ceiling"))


def restored_job_failed(status: dict[str, Any]) -> bool:
    """Whether the restore saw the Job fail after writing this result (#2020).

    The key holds the ``completion_id`` the result still carried, so a later
    result, which owes a new one, is not affected.
    """
    return "restored_job_failed" in status and status[
        "restored_job_failed"
    ] == status.get("completion_id")


def _ceiling_sentence(reason: object) -> str | None:
    # The archive comes from the sandbox and this text goes to the webhook, so
    # only the exact sentence of ``run_guard.ceiling_exceeded`` is taken.
    if isinstance(reason, str) and _CEILING_REASON.fullmatch(reason):
        return reason
    return None


def _keep_loop_state(src: Path, spec_dir: Path) -> None:
    """Put the control plane's correction-loop keys into the unpacked copy.

    Only the control plane writes them (``agents/handback``). A Job that could
    lower the count would lift the cap on paid corrections (#1906). Before the
    copy, and never through a link the Job packed; an unreadable file is dropped,
    so the control plane's own stays.
    """
    path = src / _SOURCE_JSON
    for place in (path.parent, path):
        if place.is_symlink():
            place.unlink()
    if not path.is_file():
        return
    ours, job = _read_json(spec_dir / _SOURCE_JSON), _read_json(path)
    if not job:
        path.unlink()
        return
    merged = {k: v for k, v in job.items() if k not in _LOOP_KEYS}
    merged.update({k: ours[k] for k in _LOOP_KEYS if k in ours})
    if merged != job:
        write_json_atomic(path, merged)


def restore_outcome(spec_dir: Path, job_id: str) -> bool | None:
    """The recorded restore outcome for THIS job, or None if not yet decided.

    Scoped to the job because the spec dir outlives it: a rerun of the same spec
    is a new Job, and an earlier job's sentinel must not skip it.
    """
    data = _read_json(Path(spec_dir) / RESTORED_SENTINEL)
    if data.get("job_id") != job_id:
        return None
    return bool(data.get("restored"))


def _write_sentinel(spec_dir: Path, **fields: Any) -> None:
    fields["at"] = datetime.now(UTC).isoformat()
    write_json_atomic(spec_dir / RESTORED_SENTINEL, fields)


def _copy_spec_tree(src: Path, dst: Path, skip_dir: Path | None) -> int:
    """Copy ``src`` over ``dst``, per file via a temp sibling + rename, so a reader
    never sees a half-written ``status.json``. ``skip_dir`` (relative) is left
    alone entirely — the project worktree, which lives inside the spec dir.

    ``status.json`` goes last: a copy that fails part-way must not leave a final
    status with nobody to announce it."""
    copied = 0
    last: list[Path] = []
    for root, dirs, files in os.walk(src):
        rel_root = Path(root).relative_to(src)
        if skip_dir is not None:
            dirs[:] = [d for d in dirs if rel_root / d != skip_dir]
        for name in files:
            rel = rel_root / name
            if rel_root == Path() and name in _NEVER_RESTORED:
                continue
            if rel == Path("status.json"):
                last.append(rel)
                continue
            _copy_file(src / rel, dst / rel)
            copied += 1
    evaluation_files.drop_missing(src, dst)
    for rel in last:
        _copy_file(src / rel, dst / rel)
        copied += 1
    return copied


def _copy_file(source: Path, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tf-restore")
    shutil.copy2(source, tmp, follow_symlinks=False)
    tmp.replace(target)


def _restore_max_attempts() -> int:
    """``TFACTORY_WORKSPACE_RESTORE_MAX_ATTEMPTS``, never fatal: a malformed value
    falls back to the default instead of raising on every tick and leaving the
    spec never restored. At least 1."""
    raw = os.environ.get(ENV_RESTORE_MAX_ATTEMPTS)
    try:
        return max(1, int(raw)) if raw else _RESTORE_MAX_ATTEMPTS_DEFAULT
    except ValueError:
        _log.warning(
            "[verify-workspace] %s=%r is not an integer; using %d",
            ENV_RESTORE_MAX_ATTEMPTS,
            raw,
            _RESTORE_MAX_ATTEMPTS_DEFAULT,
        )
        return _RESTORE_MAX_ATTEMPTS_DEFAULT


def _archived_terminal_status(src: Path, pushed_at: object) -> dict[str, Any] | None:
    status = _read_json(src / "status.json")
    value = status.get("status")
    when = status.get("updated_at") or pushed_at
    if (
        not isinstance(value, str)
        # The Job is over, so no triager follows a failed evaluator (#1897).
        or value not in TERMINAL_STATUSES | {"evaluator_failed"}
        or not isinstance(when, str)
    ):
        return None
    try:
        if datetime.fromisoformat(when).tzinfo is None:
            return None
    except ValueError:
        return None
    status["updated_at"] = when
    return status


def _refuse_archived_identity(
    src: Path, spec_dir: Path, status: dict[str, Any] | None
) -> None:
    """Restore a disagreeing archive as failed, before the sentinel (#1825).

    Marked in the unpacked copy, so the copy itself lands the failure.
    """
    try:
        source_identity.check(src, record_of=spec_dir)
    except source_identity.IdentityMismatchError as exc:
        failed = {
            "status": "triager_failed",
            "phase": "identity_mismatch",
            "identity_error": ", ".join(exc.fields),
        }
        old = _read_json(src / "status.json")
        doc = {**old, **failed}
        owe_completion(doc, None)  # a new result, whatever the archive said
        write_json_atomic(src / "status.json", doc)
        if status is not None:
            status.update(failed)


def _marker_refusal(
    marker: dict[str, Any], job_id: str, expected_ref: dict[str, Any]
) -> str | None:
    """Why the push-back marker does not vouch for this attempt, or None."""
    if marker.get("job_id") != job_id:
        return "no push-back: the object is still the dispatch-time pack"
    # A marker without dispatch_id is a Job on an older image: accepted.
    if marker.get("dispatch_id") not in (None, expected_ref.get("dispatch_id")):
        return "push-back is from a replaced attempt"
    return None


def _leave_one_announcer(
    src: Path, stage_completion: object, *, job_succeeded: bool = True
) -> None:
    """The restoring side announces this result, so the owed send must not.

    With no announcement the send stays owed. The marker is not restored, so its
    ceiling reason moves into the status first (#1889): for the owed send, or
    for the task routes once announced (#1927). A failed Job is recorded the
    same way (#2020).
    """
    doc = _read_json(src / "status.json")
    read = dict(doc)
    doc.pop("restored_job_failed", None)  # an earlier restore's, or the Job's own
    doc.pop("restored_ceiling", None)  # an earlier restore's
    reason = pushed_back_ceiling(src)
    if stage_completion is not None:
        doc.pop("completion_id", None)
        doc.pop("completion_ceiling", None)
        if reason:
            doc["restored_ceiling"] = reason
    elif reason and not recorded_ceiling(doc):
        doc["completion_ceiling"] = {"id": doc.get("completion_id"), "reason": reason}
    if not job_succeeded and str(doc.get("status")) in FINAL_STATUSES:
        doc["restored_job_failed"] = doc.get("completion_id")
    if doc != read:
        write_json_atomic(src / "status.json", doc)


def _rerun_count(spec_dir: Path) -> int:
    return int(_read_json(spec_dir / "status.json").get("rerun_count") or 0)


def _superseded(spec_dir: Path, src: Path) -> str | None:
    """Why ``src`` is stale: a rerun was accepted since it was packed (#1853)."""
    newer = _rerun_count(spec_dir) > _rerun_count(src)
    return "superseded by a rerun" if newer else None


_UNFINISHED = "missing or invalid terminal archive status"


def _check_archive(
    src: Path, job_id: str, expected_ref: dict[str, Any], *, announced: bool
) -> tuple[str | None, dict[str, Any]]:
    """Why ``src`` cannot be restored, and its final status if it is announced."""
    marker = _read_json(src / PUSHED_BACK_MARKER)
    reason = _marker_refusal(marker, job_id, expected_ref)
    if reason is not None or not announced:
        return reason, {}
    status = _archived_terminal_status(src, marker.get("pushed_at"))
    if status is None:
        return _UNFINISHED, {}
    return None, status


def restore_spec_from_workspace(  # noqa: PLR0911, PLR0913 - distinct restore outcomes and coordinates
    *,
    spec_dir: Path,
    project_dir: Path,
    job_id: str,
    uri: str,
    data_root: str,
    expected_ref: dict[str, Any],
    retry: Path | None = None,
    stage_completion: Callable[
        [Path, dict[str, Any]], Callable[[int], Callable[[], bool]] | None
    ]
    | None = None,
    keep_unfinished: bool = False,
    job_succeeded: bool = True,
) -> bool | None:
    """Control plane: bring a packed Job's spec tree back onto the PVC (#1160).

    Returns True when restored, False when there was nothing to restore (the
    Job never pushed back) or the retry budget is spent, and None when a
    transient failure should be retried on the next tick. Publication retries
    do not count against the archive copy budget. Idempotent: once the
    sentinel exists, returns its outcome without touching anything.

    Only the spec dir comes back, minus the project worktree inside it: the
    archive also carries the worktree and the shared base clone, and one Job's
    copy of either would corrupt them for every other spec.

    An archive with no final status cannot be announced. It is refused, unless
    ``keep_unfinished``: then it is restored and nothing is announced.
    """
    spec_dir = Path(spec_dir)

    def current() -> bool:
        # Called under the stable inode lock after staging, including on errors.
        if json.loads((spec_dir / "worker_ref.json").read_text()) != expected_ref:
            return False
        return (retry is None or not retry.exists()) and restore_outcome(
            spec_dir, job_id
        ) is None

    done = restore_outcome(spec_dir, job_id)
    if done is not None:
        return done
    limit = _restore_max_attempts()
    try:
        root = Path(data_root).resolve()
        rel = spec_dir.resolve().relative_to(root)
        try:
            skip = Path(project_dir).resolve().relative_to(spec_dir.resolve())
        except ValueError:
            skip = None  # the worktree is elsewhere: nothing inside to protect
        opened = _open_store()
        if opened is None:
            raise RuntimeError("S3_ENDPOINT is not set; cannot fetch the workspace")
        store, _cfg = opened

        from tools.runners.artifact_store import (  # noqa: PLC0415 - lazy by design
            unpack_workspace,
        )

        with tempfile.TemporaryDirectory(prefix="tf-restore-") as tmp:
            unpack_workspace(store, uri, tmp)
            src = Path(tmp) / rel
            reason, status = _check_archive(
                src, job_id, expected_ref, announced=stage_completion is not None
            )
            if keep_unfinished and reason == _UNFINISHED:
                reason, stage_completion = None, None
            with task_lock.writer_lock(spec_dir), worker_ref_lock(spec_dir):
                if not current():
                    return None
                reason = _superseded(spec_dir, src) or reason
                if reason is not None:
                    _log.warning(
                        "[verify-workspace] cannot restore job_id=%s: %s",
                        job_id,
                        reason,
                    )
                    _write_sentinel(
                        spec_dir,
                        restored=False,
                        job_id=job_id,
                        reason=reason,
                    )
                    return False
                _keep_loop_state(src, spec_dir)
                _refuse_archived_identity(src, spec_dir, status)
                _leave_one_announcer(src, stage_completion, job_succeeded=job_succeeded)
                # Built before the copy: an error here leaves the spec untouched.
                stage = stage_completion(src, status) if stage_completion else None
                copied = _copy_spec_tree(src, spec_dir, skip)
                finish = None
                if stage is not None:
                    try:
                        finish = stage(copied)
                    except Exception:  # noqa: BLE001 - publication has its own retry
                        _log.exception(
                            "[verify-workspace] could not stage packed completion"
                        )
                        return None
                if finish is None:
                    _write_sentinel(
                        spec_dir, restored=True, job_id=job_id, files=copied
                    )
                    return True
            # The receipt preserves the copied evidence across enqueue failures.
            return finish()
    except task_lock.TaskBusyError:
        return None  # the folder is being changed: next tick, no attempt counted
    except Exception as exc:  # noqa: BLE001 - retried; never swallowed
        with (
            contextlib.suppress(task_lock.TaskBusyError),
            task_lock.writer_lock(spec_dir),
            worker_ref_lock(spec_dir),
        ):
            if current():
                return _record_restore_failure(spec_dir, job_id, limit, exc)
    return None


def _record_restore_failure(
    spec_dir: Path, job_id: str, limit: int, exc: Exception
) -> bool | None:
    """Record a failed restore while the caller still holds the workspace lock."""
    attempts_file = spec_dir / _RESTORE_ATTEMPTS
    prior = _read_json(attempts_file)
    attempts = (
        int(prior.get("attempts") or 0) + 1 if prior.get("job_id") == job_id else 1
    )
    write_json_atomic(attempts_file, {"job_id": job_id, "attempts": attempts})
    _log.error(
        "[verify-workspace] restoring job_id=%s into %s failed (attempt %d/%d)",
        job_id,
        spec_dir,
        attempts,
        limit,
        exc_info=True,
    )
    if attempts >= limit:
        _write_sentinel(
            spec_dir,
            restored=False,
            job_id=job_id,
            error=str(exc),
            attempts=attempts,
        )
        return False
    return None
