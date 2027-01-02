"""The files under ``findings/`` that belong to one evaluation (#2095).

Some are written only when there is something to say, so an old one would count
for a new evaluation. A new file of that kind belongs in this list.
"""

from __future__ import annotations

import shutil
from pathlib import Path

_FILES = (
    "criterion_conflict.json",
    "dependency_review.json",
    "val3_outcome.json",
    "verification.json",
    "browser_evidence.json",
    "browser_not_run.txt",
    "deploy_verification.json",
    "ci_lane.json",
    "lane_runs.json",
    "runs",
    "_run_artifacts",
    "mutants",
)


def _refuse_link(spec_dir: Path) -> None:
    if (spec_dir / "findings").is_symlink():
        raise OSError(f"{spec_dir.name}/findings is a symbolic link")


def clear(spec_dir: Path) -> None:
    """Remove what an earlier evaluation made; raises ``OSError`` if it cannot."""
    _refuse_link(spec_dir)
    for name in _FILES:
        path = spec_dir / "findings" / name
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)


def drop_missing(src: Path, dst: Path) -> None:
    """After a copy of ``src`` over ``dst``: remove what ``src`` does not have.

    The verdicts too: the evaluator removes them itself, as a rerun keeps them
    until then (#1852).
    """
    _refuse_link(dst)
    for name in (*_FILES, "verdicts.json"):
        top = dst / "findings" / name
        folder = top.is_dir() and not top.is_symlink()
        for path in list(top.rglob("*")) if folder else [top]:
            ours = src / path.relative_to(dst)
            is_folder = path.is_dir() and not path.is_symlink()
            if not is_folder and not (ours.exists() or ours.is_symlink()):
                path.unlink(missing_ok=True)
