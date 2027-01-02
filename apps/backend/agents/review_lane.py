"""TFactory review lane — runs an LLM "staff engineer" reviewer over the build's
code and writes findings to ``findings/review.json``.

A complementary verify signal (alongside unit/api/mutation), opt-in and additive:
it does NOT touch the evaluator/triager/verdict contract. Reuses the same SDK +
session plumbing as the generator (``gen_functional``). The persona prompt is
``prompts/review_lane.md`` (adapted from the vendored ``code-reviewer`` agent).

Entry point: ``run_review_lane(spec_dir, project_dir, mode, verbose) -> bool``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from agents.workspace_status import read_status, worker_ref_lock
from core.file_utils import write_json_atomic

_log = logging.getLogger(__name__)

# Anchor fire-and-forget review tasks so they aren't GC'd mid-flight (mirrors the
# evaluator's _BG_EVALUATOR_TASKS pattern).
_BG_REVIEW_TASKS: set[asyncio.Task] = set()

_PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"


# ``read_status`` is the shared implementation (agents.workspace_status, #451).
# ``_now_iso`` / ``_write_status_patch`` deliberately stay local: this lane uses
# microsecond-precision timestamps (no ``timespec="seconds"``) and wraps the
# stage-event emit in a best-effort guard so a progress-event failure can never
# break the review lane — neither matches the shared helper's behaviour.
def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _read_status(spec_dir: Path) -> dict:
    return read_status(spec_dir)


def _write_status_patch(spec_dir: Path, **fields: object) -> None:
    with worker_ref_lock(spec_dir):
        status = _read_status(spec_dir)
        status.update(fields)
        status["updated_at"] = _now_iso()
        write_json_atomic(spec_dir / "status.json", status)
    # Best-effort push-based progress event; no-op unless opted in.
    try:
        from agents.stage_events import emit_stage_event

        emit_stage_event(spec_dir, status, stage="review")
    except Exception:  # noqa: BLE001 — progress events must never break the lane
        _log.debug("review stage event emit failed (best-effort)", exc_info=True)


def _requirements(spec_dir: Path) -> str:
    """The requirements files this task has; a task handed over has no ``spec.md``."""
    names = ("context/aifactory_spec.md", "context/task_contract.json", "spec.md")
    found = [f"`{spec_dir / n}`" for n in names if (spec_dir / n).is_file()]
    return ", ".join(found) or (
        "this task has no requirements file; say so under `not_checked`"
    )


def _build_prompt(spec_dir: Path, project_dir: Path) -> str:
    """Reviewer contract + context header + the review persona body."""
    # Byte-exact copy of Factory standards/reviewer-contract.md at Factory
    # e3364f948c961fe0d1c090ff26c31e4f5481fd4f (TFactory#1721). It must come
    # first: the contract says to paste it at the top of every review prompt.
    contract = (_PROMPTS_DIR / "reviewer_contract.md").read_text()
    body = (_PROMPTS_DIR / "review_lane.md").read_text()
    header = (
        "## REVIEW CONTEXT\n\n"
        f"- Spec/workspace dir (write `findings/review.json` here): `{spec_dir}`\n"
        f"- The requirements (the review's plan): {_requirements(spec_dir)}\n"
        f"- Project under test (read-only, review the source here): `{project_dir}`\n"
        "- Review only what the change touches. Write the JSON contract below.\n\n"
        "---\n\n"
    )
    return contract + "\n---\n\n" + header + body


# ─── SDK seams (mockable in tests) ──────────────────────────────────────────


async def _invoke_session(client, prompt: str, spec_dir: Path, verbose: bool):
    """Wrap run_agent_session so tests can patch one symbol."""
    from agents.session import run_agent_session
    from task_logger import LogPhase

    async with client:
        return await run_agent_session(
            client,
            prompt,
            spec_dir,
            verbose,
            phase=LogPhase.CODING,
        )


def _findings_count(spec_dir: Path) -> int | None:
    """Read findings/review.json the LLM wrote; None if absent/unparseable."""
    fp = spec_dir / "findings" / "review.json"
    if not fp.exists():
        return None
    try:
        data = json.loads(fp.read_text())
    except (json.JSONDecodeError, OSError):
        return None
    return len(data.get("findings") or [])


async def run_review_lane(
    spec_dir: Path,
    project_dir: Path,
    mode: str = "initial",
    verbose: bool = False,
) -> bool:
    """Run the reviewer persona over the build. Returns True on a completed review.

    Best-effort and additive: any failure is recorded on status and returns False,
    never raising into the verify orchestration.
    """
    spec_dir = Path(spec_dir)
    (spec_dir / "findings").mkdir(parents=True, exist_ok=True)
    # The review lane runs in PARALLEL with the evaluator/triager and is purely
    # additive (#464): it must NOT write the top-level ``status``/``phase`` or it
    # clobbers the verdict-bearing terminal state (the live dogfood run ended at
    # ``reviewed``/``review_initial_complete`` with no verdict because this lane
    # finished last). Its progress lives under ``review_status``/``review_phase``.
    _write_status_patch(
        spec_dir, review_phase=f"review_{mode}_started", review_status="reviewing"
    )

    try:
        from agents.gen_functional import _resolve_client  # reuse the proven seam

        client = await _resolve_client(spec_dir, project_dir)
        await _invoke_session(
            client, _build_prompt(spec_dir, project_dir), spec_dir, verbose
        )
    except Exception as exc:  # noqa: BLE001 — never break verify
        _log.warning("review lane failed: %s", exc)
        _write_status_patch(
            spec_dir,
            review_phase=f"review_{mode}_failed",
            review_status="review_failed",
            review_error=str(exc)[:300],
        )
        return False

    count = _findings_count(spec_dir)
    if count is None:
        # The contract requires the reviewer to write findings/review.json.
        _write_status_patch(
            spec_dir,
            review_phase=f"review_{mode}_failed",
            review_status="review_failed",
            review_error="no_evidence: reviewer wrote no findings/review.json",
        )
        return False

    _write_status_patch(
        spec_dir,
        review_phase=f"review_{mode}_complete",
        review_status="reviewed",
        review_findings_count=count,
    )
    return True


def schedule_review(
    spec_dir: Path,
    project_dir: Path,
    mode: Literal["initial", "rerun"] = "initial",
) -> asyncio.Task | None:
    """Fire-and-forget review lane, gated by ``TFACTORY_REVIEW_LANE``.

    OPT-IN (default OFF): the review lane only runs when ``TFACTORY_REVIEW_LANE``
    is "1", so the default verify path is unchanged. When enabled it runs in
    parallel with the evaluator (both scheduled from gen_functional's success
    path) and writes an additive ``findings/review.json`` — it never blocks or
    feeds the verdict path. Returns the scheduled task, or None when disabled.
    """
    if os.environ.get("TFACTORY_REVIEW_LANE", "0") != "1":
        return None
    task = asyncio.create_task(run_review_lane(spec_dir, project_dir, mode=mode))
    _BG_REVIEW_TASKS.add(task)
    task.add_done_callback(_BG_REVIEW_TASKS.discard)
    return task
