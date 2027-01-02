"""Worktree endpoints — extracted from routes/tasks.py (#360 god-file split).

A focused sub-router carved out of routes/tasks.py: all per-task git-worktree
operations (merge-preview / status / diff / conflict resolution / create-PR /
merge / abort / discard). Behaviour and paths are unchanged; main.py mounts this
router under the same /api/tasks prefix. Shared helpers still live in
routes/tasks.py and are imported here.

    GET  /api/tasks/{task_id}/worktree/merge-preview | status | diff
    POST /api/tasks/{task_id}/worktree/resolve-conflicts | resolve-uncommitted
                                | resolve-git-merge | abort-merge | create-pr
                                | merge | discard
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from pathlib import Path
from typing import Any

from factory_common.logsafe import sanitize_log
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from ..paths import get_data_dir, get_data_file
from ._specpath import safe_component, safe_spec_dir
from .execution import ingest_only_dir
from .project_authz import authorized_task_ref, require_task_access

router = APIRouter()
logger = logging.getLogger(__name__)


# ============================================
# Worktree Merge Routes
# ============================================


_INGESTED_NO_WORKTREE = (
    "An ingested test task has no worktree to merge; nothing was changed. Commit "
    "its accepted tests with POST /api/tfactory/tasks/{spec_id}/merge."
)


def _ingested_refusal(task_id: str, request: Request | None) -> dict[str, Any] | None:
    """The answer to approve on an ingested task: no status of one is merged here."""
    ref = authorized_task_ref(task_id, request) if request else task_id
    if ingest_only_dir(ref) is None:
        return None
    return {"success": False, "error": _INGESTED_NO_WORKTREE}


class CreatePRFromTaskOptions(BaseModel):
    title: str | None = None
    body: str | None = None
    draft: bool = False
    baseBranch: str | None = None
    targetRepo: str | None = None  # "owner/repo" for cross-fork PRs


class WorktreeMergeOptions(BaseModel):
    noCommit: bool | None = False
    merge_method: str | None = None


class ConflictResolveOptions(BaseModel):
    """Options for conflict resolution."""

    useAI: bool = True
    strategy: str | None = None


@router.get(
    "/{task_id}/worktree/merge-preview",
    dependencies=[Depends(require_task_access("viewer"))],
)
async def get_worktree_merge_preview(task_id: str):
    """
    Preview what will happen when merging the worktree.
    Returns conflict info and files that will be merged.
    """
    import subprocess

    if ":" not in task_id:
        raise HTTPException(
            status_code=400,
            detail="Task ID must include project ID (format: project_id:spec_id)",
        )
    project_id, spec_id = task_id.split(":", 1)
    spec_id = safe_component(spec_id)

    # Find the task's spec directory and worktree
    projects_data_dir = get_data_dir()
    projects_file = projects_data_dir / "projects.json"

    if not projects_file.exists():
        return {"success": False, "error": "No projects configured"}

    projects_data = json.loads(projects_file.read_text())

    project_path = _exact_project_path(projects_data, project_id)
    if not project_path:
        return {"success": False, "error": f"Task {task_id} not found"}

    spec_dir = safe_spec_dir(project_path, spec_id)
    if not spec_dir.exists():
        return {"success": False, "error": f"Task {task_id} not found"}

    # Find the worktree
    worktree_path = project_path / ".tfactory" / "worktrees" / "tasks" / spec_id

    if not worktree_path.exists():
        return {"success": False, "error": "No worktree found for this task"}

    # Get the branch name from the worktree
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            check=True,
        )
        worktree_branch = result.stdout.strip()
    except subprocess.CalledProcessError:
        return {"success": False, "error": "Could not determine worktree branch"}

    # Get the base branch (usually develop or main)
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=project_path,
            capture_output=True,
            text=True,
            check=True,
        )
        base_branch = result.stdout.strip()
    except subprocess.CalledProcessError:
        base_branch = "develop"

    # Get list of changed files
    try:
        result = subprocess.run(
            ["git", "diff", "--name-status", f"{base_branch}...{worktree_branch}"],
            cwd=project_path,
            capture_output=True,
            text=True,
            check=True,
        )
        changed_files = []
        for line in result.stdout.strip().split("\n"):
            if line:
                parts = line.split("\t")
                if len(parts) >= 2:
                    status = parts[0]
                    filename = parts[1]
                    changed_files.append(
                        {
                            "path": filename,
                            "status": "added"
                            if status == "A"
                            else "modified"
                            if status == "M"
                            else "deleted"
                            if status == "D"
                            else status,
                        }
                    )
    except subprocess.CalledProcessError:
        changed_files = []

    # Check for potential conflicts using merge-tree (dry run)
    # Git 2.38+ uses new merge-tree format with --write-tree mode by default
    has_conflicts = False
    conflicting_files = []
    try:
        # Use --write-tree explicitly for git 2.38+ behavior
        result = subprocess.run(
            ["git", "merge-tree", "--write-tree", base_branch, worktree_branch],
            cwd=project_path,
            capture_output=True,
            text=True,
        )
        # Git 2.38+: Return code 1 means conflicts exist
        # stdout format: "<tree_oid>\nCONFLICT (type): description"
        if result.returncode == 1:
            has_conflicts = True
            # Parse CONFLICT lines to get conflicting files
            for line in result.stdout.split("\n"):
                if line.startswith("CONFLICT"):
                    # Extract filename from "CONFLICT (content): Merge conflict in path/file"
                    if " in " in line:
                        file_path = line.split(" in ")[-1].strip()
                        if file_path:
                            conflicting_files.append(file_path)
        # Fallback: Check for CONFLICT keyword even on return code 0
        # (some edge cases may not set return code correctly)
        elif "CONFLICT" in result.stdout or "CONFLICT" in result.stderr:
            has_conflicts = True
            for line in (result.stdout + result.stderr).split("\n"):
                if line.startswith("CONFLICT") and " in " in line:
                    file_path = line.split(" in ")[-1].strip()
                    if file_path:
                        conflicting_files.append(file_path)
        # Legacy fallback: Check for conflict markers (older git versions < 2.38)
        elif "<<<<<<" in result.stdout:
            has_conflicts = True
    except subprocess.CalledProcessError:
        # Command failed - treat as conflicts present. The exception's captured
        # output is logged server-side only; it is never surfaced in the API
        # response (avoids leaking command/stack-trace text to clients).
        logger.exception(
            "git merge-tree failed while computing merge preview for task %s",
            sanitize_log(task_id),
        )
        has_conflicts = True

    # Filter out gitignored files from conflict list (e.g. build artifacts)
    if conflicting_files:
        try:
            result = subprocess.run(
                ["git", "check-ignore"] + conflicting_files,
                cwd=project_path,
                capture_output=True,
                text=True,
            )
            ignored = set(result.stdout.strip().splitlines())
            conflicting_files = [f for f in conflicting_files if f not in ignored]
            if not conflicting_files:
                has_conflicts = False
        except Exception:
            pass  # If check-ignore fails, keep the original list

    # Check if there's an active merge in progress (MERGE_HEAD exists)
    # This is different from the merge-tree dry run above - this means a real merge
    # is in progress with unresolved conflict markers in files
    merge_in_progress = False
    merge_head_file = project_path / ".git" / "MERGE_HEAD"
    if merge_head_file.exists():
        merge_in_progress = True

    # Get commit counts
    try:
        result = subprocess.run(
            ["git", "rev-list", "--count", f"{base_branch}..{worktree_branch}"],
            cwd=project_path,
            capture_output=True,
            text=True,
            check=True,
        )
        commits_ahead = int(result.stdout.strip())
    except (subprocess.CalledProcessError, ValueError):
        commits_ahead = 0

    try:
        result = subprocess.run(
            ["git", "rev-list", "--count", f"{worktree_branch}..{base_branch}"],
            cwd=project_path,
            capture_output=True,
            text=True,
            check=True,
        )
        commits_behind = int(result.stdout.strip())
    except (subprocess.CalledProcessError, ValueError):
        commits_behind = 0

    # Detect uncommitted changes in the main project that could conflict
    uncommitted_files = []
    uncommitted_conflicting_files = []
    try:
        # Get uncommitted files in main project
        result = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=project_path,
            capture_output=True,
            text=True,
            check=True,
        )
        for line in result.stdout.strip().split("\n"):
            if line:
                # Format: "XY filename" or "XY original -> renamed"
                parts = line[3:].split(" -> ")
                filename = parts[-1].strip()  # Use renamed name if present
                if filename:
                    uncommitted_files.append(filename)

        # Get files modified in task branch (for conflict detection)
        if uncommitted_files:
            task_files_result = subprocess.run(
                ["git", "diff", "--name-only", f"{base_branch}...{worktree_branch}"],
                cwd=project_path,
                capture_output=True,
                text=True,
            )
            if task_files_result.returncode == 0:
                task_files = set(task_files_result.stdout.strip().split("\n"))
                # Find files that overlap (uncommitted in main AND modified in task)
                uncommitted_conflicting_files = list(
                    set(uncommitted_files) & task_files
                )

                # Filter out gitignored files (e.g. build artifacts)
                if uncommitted_conflicting_files:
                    try:
                        ignored_result = subprocess.run(
                            ["git", "check-ignore"] + uncommitted_conflicting_files,
                            cwd=project_path,
                            capture_output=True,
                            text=True,
                        )
                        ignored = set(ignored_result.stdout.strip().splitlines())
                        uncommitted_conflicting_files = [
                            f for f in uncommitted_conflicting_files if f not in ignored
                        ]
                    except Exception:
                        pass
    except subprocess.CalledProcessError:
        pass  # Non-fatal - continue without uncommitted detection

    # Run semantic conflict detection using backend merge system
    semantic_conflicts = []
    semantic_stats = {
        "totalFiles": len(changed_files),
        "conflictFiles": 0,
        "totalConflicts": 0,
        "autoMergeable": 0,
        "aiResolved": 0,
        "humanRequired": 0,
    }

    try:
        from ..services.conflict_service import get_conflict_service

        conflict_service = get_conflict_service(project_path)
        semantic_result = await conflict_service.detect_conflicts(
            task_id=task_id,
            worktree_path=worktree_path,
            base_branch=base_branch,
        )

        if semantic_result.get("success"):
            semantic_conflicts = semantic_result.get("conflicts", [])
            semantic_stats = semantic_result.get("stats", semantic_stats)

    except Exception as e:
        # Log but don't fail - semantic detection is optional enhancement
        import logging

        logging.getLogger(__name__).warning(f"Semantic conflict detection failed: {e}")

    # Merge results: combine git conflicts with semantic conflicts
    all_conflicts = semantic_conflicts.copy()

    # Determine overall merge status
    total_conflicts = len(all_conflicts)
    auto_mergeable = sum(1 for c in all_conflicts if c.get("canAutoMerge", False))
    has_any_conflicts = has_conflicts or total_conflicts > 0
    can_merge = not has_conflicts and (
        total_conflicts == 0 or total_conflicts == auto_mergeable
    )

    # Build preview response with all merge information
    preview_data = {
        "files": [f["path"] for f in changed_files],
        "conflicts": all_conflicts,  # Semantic conflicts from merge system
        "summary": {
            "totalFiles": len(changed_files),
            "conflictFiles": semantic_stats.get("conflictFiles", 0),
            "totalConflicts": total_conflicts,
            "autoMergeable": auto_mergeable,
            "aiResolved": semantic_stats.get("aiResolved", 0),
            "humanRequired": total_conflicts - auto_mergeable,
        },
        "gitConflicts": {
            "hasConflicts": has_conflicts,
            "commitsAhead": commits_ahead,
            "commitsBehind": commits_behind,
            "conflictingFiles": conflicting_files,
            "needsRebase": commits_behind > 0,
            "baseBranch": base_branch,
            "specBranch": worktree_branch,
            "mergeInProgress": merge_in_progress,
        },
        "uncommittedChanges": {
            "hasChanges": len(uncommitted_files) > 0,
            "files": uncommitted_files,
            "count": len(uncommitted_files),
            "conflictingFiles": uncommitted_conflicting_files,
            "hasConflicts": len(uncommitted_conflicting_files) > 0,
        }
        if uncommitted_files
        else None,
    }

    return {
        "success": True,
        "data": {
            "canMerge": can_merge,
            "hasConflicts": has_any_conflicts,
            "changedFiles": changed_files,
            "conflicts": all_conflicts,
            "stats": preview_data["summary"],
            "gitConflicts": preview_data["gitConflicts"],
            "worktreeBranch": worktree_branch,
            "baseBranch": base_branch,
            "preview": preview_data,
        },
    }


@router.post(
    "/{task_id}/worktree/resolve-conflicts",
    dependencies=[Depends(require_task_access("member"))],
)
async def resolve_worktree_conflicts(
    task_id: str, options: ConflictResolveOptions = None
):
    """
    Resolve merge conflicts between the worktree branch and the base branch using AI.

    This endpoint performs a real git merge and resolves any conflict markers
    using AI. Process:
    1. Gets the worktree branch name
    2. Starts a git merge of the worktree branch into the current branch
    3. If conflicts arise, uses AI to resolve each conflicted file
    4. Stages resolved files and commits the merge
    """
    import logging

    logger = logging.getLogger(__name__)

    if options is None:
        options = ConflictResolveOptions()

    # Parse task_id to get spec_id
    # task_id could be "project_id:spec_id" or just "spec_id"
    if ":" in task_id:
        project_id, spec_id = task_id.split(":", 1)
        spec_id = safe_component(spec_id)
        # Look up project path
        projects_file = get_data_file("projects.json")
        if not projects_file.exists():
            return {"success": False, "error": "Projects file not found"}

        projects_data = json.loads(projects_file.read_text())

        # Handle dict format where keys are project IDs
        if isinstance(projects_data, dict):
            project = projects_data.get(project_id)
            if not project:
                return {"success": False, "error": f"Project not found: {project_id}"}
            project_path = Path(project["path"])
        else:
            # Handle list format where each item has an "id" field
            project = None
            for p in projects_data:
                if isinstance(p, dict) and p.get("id") == project_id:
                    project = p
                    break
            if not project:
                return {"success": False, "error": f"Project not found: {project_id}"}
            project_path = Path(project["path"])
    else:
        return {
            "success": False,
            "error": "Task ID must include project ID (format: project_id:spec_id)",
        }

    spec_dir = safe_spec_dir(project_path, spec_id)
    worktree_path = project_path / ".tfactory" / "worktrees" / "tasks" / spec_id

    if not spec_dir.exists():
        return {"success": False, "error": f"Task {task_id} not found"}

    if not worktree_path.exists():
        return {"success": False, "error": "No worktree found for this task"}

    # Get worktree branch name
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            check=True,
        )
        worktree_branch = result.stdout.strip()
    except subprocess.CalledProcessError:
        return {"success": False, "error": "Could not determine worktree branch"}

    # Check if a merge is already in progress
    merge_head = project_path / ".git" / "MERGE_HEAD"
    if merge_head.exists():
        logger.info(
            f"Merge already in progress for {sanitize_log(task_id)}, resolving existing conflicts"
        )
    else:
        # Start the git merge (allow conflicts)
        logger.info(
            "Starting git merge of %s into current branch for task %s",
            sanitize_log(worktree_branch),
            sanitize_log(task_id),
        )
        merge_result = subprocess.run(
            ["git", "merge", worktree_branch, "--no-commit", "--no-ff"],
            cwd=project_path,
            capture_output=True,
            text=True,
        )

        if merge_result.returncode == 0:
            # Clean merge, no conflicts - commit it
            logger.info(f"Clean merge for {sanitize_log(task_id)}, committing")
            commit_result = subprocess.run(
                ["git", "commit", "-m", f"Merge {worktree_branch} into current branch"],
                cwd=project_path,
                capture_output=True,
                text=True,
            )
            return {
                "success": True,
                "data": {
                    "resolved": [],
                    "remaining": [],
                    "stats": {"message": "Clean merge - no conflicts"},
                },
            }
        elif merge_result.returncode != 1 and "CONFLICT" not in merge_result.stdout:
            # Unexpected error (not a conflict)
            logger.error(f"Git merge failed unexpectedly: {merge_result.stderr}")
            return {
                "success": False,
                "error": f"Git merge failed: {merge_result.stderr.strip()}",
            }
        else:
            logger.info(
                f"Merge has conflicts for {sanitize_log(task_id)}, resolving with AI"
            )

    if not options.useAI:
        return {
            "success": False,
            "error": "Conflicts detected but AI resolution is disabled",
            "data": {
                "resolved": [],
                "remaining": [],
                "stats": {
                    "message": "Merge started with conflicts, AI resolution disabled"
                },
            },
        }

    # Get list of conflicted files
    conflicted_files = []
    try:
        result = subprocess.run(
            ["git", "diff", "--name-only", "--diff-filter=U"],
            cwd=project_path,
            capture_output=True,
            text=True,
        )
        if result.returncode == 0 and result.stdout.strip():
            conflicted_files = [f for f in result.stdout.strip().split("\n") if f]
    except subprocess.CalledProcessError:
        pass

    # Fallback: check git status for unmerged files
    if not conflicted_files:
        try:
            result = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=project_path,
                capture_output=True,
                text=True,
            )
            if result.returncode == 0:
                for line in result.stdout.strip().split("\n"):
                    if line and line[:2] in ("UU", "AA", "DD", "AU", "UA", "DU", "UD"):
                        file_path = line[3:].strip()
                        if file_path:
                            conflicted_files.append(file_path)
        except subprocess.CalledProcessError:
            pass

    if not conflicted_files:
        # No conflicts found - the merge may have already been resolved
        # Try to commit
        commit_result = subprocess.run(
            ["git", "commit", "--no-edit"],
            cwd=project_path,
            capture_output=True,
            text=True,
        )
        return {
            "success": True,
            "data": {
                "resolved": [],
                "remaining": [],
                "stats": {"message": "No conflicted files found"},
            },
        }

    logger.info(f"Found {len(conflicted_files)} conflicted files: {conflicted_files}")

    # Resolve each conflicted file using AI
    resolved_files = []
    failed_files = []

    from ..services.conflict_service import get_conflict_service

    conflict_service = get_conflict_service(project_path)

    for file_path in conflicted_files:
        try:
            full_path = project_path / file_path
            if not full_path.exists():
                logger.warning(f"Conflicted file not found: {full_path}")
                failed_files.append({"file": file_path, "error": "File not found"})
                continue

            content = full_path.read_text()

            if "<<<<<<< " not in content:
                logger.info(f"File {file_path} has no conflict markers, staging")
                subprocess.run(
                    ["git", "add", file_path],
                    cwd=project_path,
                    capture_output=True,
                    text=True,
                )
                resolved_files.append(file_path)
                continue

            # Use AI to resolve conflict markers
            merge_result = await conflict_service.resolve_conflict_markers(
                file_path=file_path,
                content=content,
            )

            if merge_result.get("success"):
                resolved_content = merge_result.get("content", "")

                # Clean up any remaining markers
                if (
                    "<<<<<<< " in resolved_content
                    or "=======" in resolved_content
                    or ">>>>>>> " in resolved_content
                ):
                    logger.warning(
                        f"AI resolution for {file_path} still has markers, cleaning up"
                    )
                    resolved_content = _clean_conflict_markers(resolved_content)

                full_path.write_text(resolved_content)
                logger.info(f"Wrote resolved content to {full_path}")

                result = subprocess.run(
                    ["git", "add", file_path],
                    cwd=project_path,
                    capture_output=True,
                    text=True,
                )
                if result.returncode == 0:
                    resolved_files.append(file_path)
                    logger.info(f"Staged resolved file: {file_path}")
                else:
                    failed_files.append(
                        {
                            "file": file_path,
                            "error": f"Failed to stage: {result.stderr}",
                        }
                    )
            else:
                error_msg = merge_result.get("error", "AI resolution failed")
                logger.error(f"AI resolution failed for {file_path}: {error_msg}")
                failed_files.append({"file": file_path, "error": error_msg})

        except Exception:
            logger.exception("Failed to resolve %s", file_path)
            failed_files.append({"file": file_path, "error": "Failed to resolve file"})

    if failed_files:
        return {
            "success": len(resolved_files) > 0,
            "data": {
                "resolved": resolved_files,
                "failed": failed_files,
                "remaining": [f["file"] for f in failed_files],
                "stats": {
                    "message": f"Resolved {len(resolved_files)} files, {len(failed_files)} failed"
                },
            },
            "error": f"{len(failed_files)} files could not be resolved",
        }

    # All conflicts resolved - commit the merge
    try:
        commit_msg = f"Merge {worktree_branch} (AI-resolved conflicts)"
        result = subprocess.run(
            ["git", "commit", "-m", commit_msg],
            cwd=project_path,
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            logger.warning(f"Merge commit failed: {result.stderr}")
            return {
                "success": True,
                "data": {
                    "resolved": resolved_files,
                    "remaining": [],
                    "stats": {
                        "message": f"Resolved {len(resolved_files)} files but commit failed: {result.stderr.strip()}"
                    },
                },
            }
    except Exception as e:
        logger.warning(f"Merge commit failed: {e}")

    return {
        "success": True,
        "data": {
            "resolved": resolved_files,
            "remaining": [],
            "stats": {
                "message": f"Successfully resolved and merged {len(resolved_files)} conflicting files"
            },
        },
    }


@router.post(
    "/{task_id}/worktree/resolve-uncommitted",
    dependencies=[Depends(require_task_access("member"))],
)
async def resolve_uncommitted_conflicts(task_id: str):
    """
    Resolve conflicts between uncommitted local changes and task branch changes using AI.

    This endpoint:
    1. Stashes uncommitted changes in the main project
    2. For each conflicting file, gets the stash, task branch, and base versions
    3. Uses AI to intelligently merge the three versions
    4. Writes merged content to working directory
    5. Drops the stash after successful merge
    """
    import logging

    logger = logging.getLogger(__name__)
    logger.info(f"Resolving uncommitted conflicts for task {sanitize_log(task_id)}")

    if ":" not in task_id:
        raise HTTPException(
            status_code=400,
            detail="Task ID must include project ID (format: project_id:spec_id)",
        )
    project_id, spec_id = task_id.split(":", 1)
    spec_id = safe_component(spec_id)

    # Find the task's project
    projects_data_dir = get_data_dir()
    projects_file = projects_data_dir / "projects.json"

    if not projects_file.exists():
        return {"success": False, "error": "No projects configured"}

    projects_data = json.loads(projects_file.read_text())

    project_path = _exact_project_path(projects_data, project_id)
    if not project_path or not safe_spec_dir(project_path, spec_id).exists():
        return {"success": False, "error": f"Task {task_id} not found"}

    worktree_path = project_path / ".tfactory" / "worktrees" / "tasks" / spec_id

    if not worktree_path or not worktree_path.exists():
        return {"success": False, "error": "No worktree found for this task"}

    # Get branch names
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=project_path,
            capture_output=True,
            text=True,
            check=True,
        )
        base_branch = result.stdout.strip()

        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            check=True,
        )
        spec_branch = result.stdout.strip()
    except subprocess.CalledProcessError:
        return {"success": False, "error": "Could not determine branches"}

    # Get uncommitted files that conflict with task
    uncommitted_files = []
    try:
        result = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=project_path,
            capture_output=True,
            text=True,
            check=True,
        )
        for line in result.stdout.strip().split("\n"):
            if line:
                parts = line[3:].split(" -> ")
                filename = parts[-1].strip()
                if filename:
                    uncommitted_files.append(filename)
    except subprocess.CalledProcessError:
        return {"success": False, "error": "Could not get uncommitted files"}

    # Get task branch files
    try:
        result = subprocess.run(
            ["git", "diff", "--name-only", f"{base_branch}...{spec_branch}"],
            cwd=project_path,
            capture_output=True,
            text=True,
        )
        task_files = set(result.stdout.strip().split("\n"))
    except subprocess.CalledProcessError:
        task_files = set()

    # Find conflicting files
    conflicting_files = list(set(uncommitted_files) & task_files)

    if not conflicting_files:
        return {
            "success": True,
            "data": {"message": "No conflicting files found", "resolved": []},
        }

    # Stash uncommitted changes (include untracked files)
    stash_message = f"tfactory-temp-{task_id}"
    stash_created = False
    try:
        # First try with --include-untracked to catch new files
        result = subprocess.run(
            ["git", "stash", "push", "--include-untracked", "-m", stash_message],
            cwd=project_path,
            capture_output=True,
            text=True,
        )
        if result.returncode == 0 and "No local changes to save" not in result.stdout:
            stash_created = True
            logger.info(f"Stashed changes: {result.stdout.strip()}")
        elif result.returncode != 0:
            # Fallback: try without --include-untracked (for older git or if no untracked)
            result = subprocess.run(
                ["git", "stash", "push", "-m", stash_message],
                cwd=project_path,
                capture_output=True,
                text=True,
            )
            if (
                result.returncode == 0
                and "No local changes to save" not in result.stdout
            ):
                stash_created = True
                logger.info(f"Stashed changes (fallback): {result.stdout.strip()}")
            elif result.returncode != 0 and "No local changes to save" not in (
                result.stderr + result.stdout
            ):
                return {
                    "success": False,
                    "error": f"Failed to stash changes: {result.stderr or result.stdout}",
                }
    except subprocess.CalledProcessError:
        logger.exception(
            "Failed to stash changes before resolving uncommitted conflicts"
        )
        return {"success": False, "error": "Failed to stash changes"}

    resolved_files = []
    failed_files = []

    try:
        for file_path in conflicting_files:
            try:
                # Get base version (from base branch)
                base_content = ""
                try:
                    result = subprocess.run(
                        ["git", "show", f"{base_branch}:{file_path}"],
                        cwd=project_path,
                        capture_output=True,
                        text=True,
                    )
                    if result.returncode == 0:
                        base_content = result.stdout
                except Exception:
                    pass

                # Get local version (uncommitted changes)
                # If we stashed, get from stash; otherwise read from working directory
                local_content = ""
                try:
                    if stash_created:
                        result = subprocess.run(
                            ["git", "show", f"stash@{{0}}:{file_path}"],
                            cwd=project_path,
                            capture_output=True,
                            text=True,
                        )
                        if result.returncode == 0:
                            local_content = result.stdout
                    else:
                        # Read directly from working directory
                        working_file = project_path / file_path
                        if working_file.exists():
                            local_content = working_file.read_text()
                except Exception:
                    pass

                # Get task branch version
                task_content = ""
                try:
                    result = subprocess.run(
                        ["git", "show", f"{spec_branch}:{file_path}"],
                        cwd=project_path,
                        capture_output=True,
                        text=True,
                    )
                    if result.returncode == 0:
                        task_content = result.stdout
                except Exception:
                    pass

                # Use AI to merge the three versions
                from ..services.conflict_service import get_conflict_service

                conflict_service = get_conflict_service(project_path)
                merge_result = await conflict_service.ai_merge_three_way(
                    file_path=file_path,
                    base_content=base_content,
                    local_content=local_content,
                    task_content=task_content,
                    local_label="your uncommitted changes",
                    task_label=f"task {task_id} changes",
                )

                if merge_result.get("success"):
                    # Write merged content to working directory
                    full_path = project_path / file_path
                    full_path.parent.mkdir(parents=True, exist_ok=True)
                    full_path.write_text(merge_result.get("content", ""))
                    resolved_files.append(file_path)
                else:
                    failed_files.append(
                        {
                            "file": file_path,
                            "error": merge_result.get("error", "Unknown error"),
                        }
                    )

            except Exception:
                logger.exception("Failed to resolve %s", file_path)
                failed_files.append(
                    {"file": file_path, "error": "Failed to resolve file"}
                )

    finally:
        # Drop the stash only if we created one
        if stash_created:
            try:
                subprocess.run(
                    ["git", "stash", "drop"],
                    cwd=project_path,
                    capture_output=True,
                    text=True,
                )
                logger.info("Dropped stash after merge")
            except Exception:
                logger.warning("Failed to drop stash - may need manual cleanup")

    if failed_files:
        return {
            "success": len(resolved_files) > 0,
            "data": {
                "resolved": resolved_files,
                "failed": failed_files,
                "message": f"Resolved {len(resolved_files)} files, {len(failed_files)} failed",
            },
            "error": f"{len(failed_files)} files could not be resolved",
        }

    return {
        "success": True,
        "data": {
            "resolved": resolved_files,
            "failed": [],
            "message": f"Successfully resolved {len(resolved_files)} conflicting files",
        },
    }


@router.post(
    "/{task_id}/worktree/resolve-git-merge",
    dependencies=[Depends(require_task_access("member"))],
)
async def resolve_git_merge_conflicts(task_id: str):
    """
    Resolve files with git merge conflict markers using AI.

    This endpoint handles the case where a git merge is in progress and files
    contain conflict markers (<<<<<<< HEAD, =======, >>>>>>> branch).

    Unlike resolve_uncommitted_conflicts (which uses stash), this works directly
    with files that already have conflict markers from an in-progress merge.

    Process:
    1. Check if merge is in progress (.git/MERGE_HEAD exists)
    2. Get list of unresolved conflicted files
    3. For each file, use AI to resolve the conflict markers
    4. Write resolved content and stage the file
    5. Return success (user can then commit the merge)
    """
    import logging

    logger = logging.getLogger(__name__)
    logger.info(f"Resolving git merge conflicts for task {sanitize_log(task_id)}")

    if ":" not in task_id:
        raise HTTPException(
            status_code=400,
            detail="Task ID must include project ID (format: project_id:spec_id)",
        )
    project_id, spec_id = task_id.split(":", 1)
    spec_id = safe_component(spec_id)

    # Find the task's project
    projects_data_dir = get_data_dir()
    projects_file = projects_data_dir / "projects.json"

    if not projects_file.exists():
        return {"success": False, "error": "No projects configured"}

    projects_data = json.loads(projects_file.read_text())

    project_path = _exact_project_path(projects_data, project_id)
    if not project_path or not safe_spec_dir(project_path, spec_id).exists():
        return {"success": False, "error": f"Task {task_id} not found"}

    worktree_path = project_path / ".tfactory" / "worktrees" / "tasks" / spec_id

    # Determine which path to work with (main project or worktree)
    # Check both locations for merge in progress
    work_path = None
    merge_head_main = project_path / ".git" / "MERGE_HEAD"
    merge_head_worktree = (
        worktree_path / ".git" if worktree_path and worktree_path.exists() else None
    )

    if merge_head_main.exists():
        work_path = project_path
        logger.info(f"Found merge in progress in main project: {project_path}")
    elif merge_head_worktree and (merge_head_worktree / "MERGE_HEAD").exists():
        work_path = worktree_path
        logger.info(
            f"Found merge in progress in worktree: {sanitize_log(worktree_path)}"
        )
    else:
        # No merge in progress - check if there are files with conflict markers anyway
        # This can happen if the merge state was cleared but files still have markers
        logger.info("No MERGE_HEAD found, checking for conflict markers in files...")
        work_path = project_path  # Default to main project

    # Get list of files with unresolved conflicts
    conflicted_files = []
    try:
        result = subprocess.run(
            ["git", "diff", "--name-only", "--diff-filter=U"],
            cwd=work_path,
            capture_output=True,
            text=True,
        )
        if result.returncode == 0 and result.stdout.strip():
            conflicted_files = [f for f in result.stdout.strip().split("\n") if f]
            logger.info(
                f"Found {len(conflicted_files)} conflicted files: {conflicted_files}"
            )
    except subprocess.CalledProcessError as e:
        logger.warning(f"git diff --diff-filter=U failed: {e}")

    # If no conflicted files from git, scan for files with conflict markers
    if not conflicted_files:
        logger.info(
            "No files from git diff --diff-filter=U, scanning for conflict markers..."
        )
        try:
            result = subprocess.run(
                ["git", "status", "--porcelain"],
                cwd=work_path,
                capture_output=True,
                text=True,
            )
            if result.returncode == 0:
                for line in result.stdout.strip().split("\n"):
                    if line and (
                        line.startswith("UU")
                        or line.startswith("AA")
                        or line.startswith("DD")
                        or line.startswith("AU")
                        or line.startswith("UA")
                        or line.startswith("DU")
                        or line.startswith("UD")
                    ):
                        # Status codes indicate conflicts
                        file_path = line[3:].strip()
                        if file_path:
                            conflicted_files.append(file_path)
        except subprocess.CalledProcessError:
            pass

    if not conflicted_files:
        return {
            "success": True,
            "data": {
                "resolved": [],
                "failed": [],
                "message": "No conflicted files found",
            },
        }

    # Resolve each conflicted file using AI
    resolved_files = []
    failed_files = []

    from ..services.conflict_service import get_conflict_service

    conflict_service = get_conflict_service(project_path)

    for file_path in conflicted_files:
        try:
            full_path = work_path / file_path
            if not full_path.exists():
                logger.warning(f"Conflicted file not found: {sanitize_log(full_path)}")
                failed_files.append({"file": file_path, "error": "File not found"})
                continue

            # Read file content with conflict markers
            content = full_path.read_text()

            # Check if file actually has conflict markers
            if "<<<<<<< " not in content:
                logger.info(f"File {file_path} has no conflict markers, skipping")
                # Stage it anyway since git thinks it's conflicted
                subprocess.run(
                    ["git", "add", file_path],
                    cwd=work_path,
                    capture_output=True,
                    text=True,
                )
                resolved_files.append(file_path)
                continue

            # Use AI to resolve conflict markers
            merge_result = await conflict_service.resolve_conflict_markers(
                file_path=file_path,
                content=content,
            )

            if merge_result.get("success"):
                resolved_content = merge_result.get("content", "")

                # Verify no conflict markers remain
                if (
                    "<<<<<<< " in resolved_content
                    or "=======" in resolved_content
                    or ">>>>>>> " in resolved_content
                ):
                    logger.warning(
                        f"AI resolution for {file_path} still contains conflict markers"
                    )
                    # Try to clean up obvious marker remnants
                    resolved_content = _clean_conflict_markers(resolved_content)

                # Write resolved content
                full_path.write_text(resolved_content)
                logger.info(f"Wrote resolved content to {sanitize_log(full_path)}")

                # Stage the file
                result = subprocess.run(
                    ["git", "add", file_path],
                    cwd=work_path,
                    capture_output=True,
                    text=True,
                )
                if result.returncode == 0:
                    resolved_files.append(file_path)
                    logger.info(f"Staged resolved file: {file_path}")
                else:
                    logger.warning(f"Failed to stage {file_path}: {result.stderr}")
                    failed_files.append(
                        {
                            "file": file_path,
                            "error": f"Failed to stage: {result.stderr}",
                        }
                    )
            else:
                error_msg = merge_result.get("error", "AI resolution failed")
                logger.error(f"AI resolution failed for {file_path}: {error_msg}")
                failed_files.append({"file": file_path, "error": error_msg})

        except Exception:
            logger.exception("Failed to resolve %s", file_path)
            failed_files.append({"file": file_path, "error": "Failed to resolve file"})

    if failed_files:
        return {
            "success": len(resolved_files) > 0,
            "data": {
                "resolved": resolved_files,
                "failed": failed_files,
                "message": f"Resolved {len(resolved_files)} files, {len(failed_files)} failed",
            },
            "error": f"{len(failed_files)} files could not be resolved",
        }

    # All conflicts resolved successfully - auto-commit the merge
    commit_result = None
    try:
        # Get the branch being merged for the commit message
        merge_head_file = work_path / ".git" / "MERGE_HEAD"
        merge_branch = "task branch"
        if merge_head_file.exists():
            merge_commit = merge_head_file.read_text().strip()[:8]
            # Try to get branch name from the merge
            result = subprocess.run(
                ["git", "name-rev", "--name-only", merge_commit],
                cwd=work_path,
                capture_output=True,
                text=True,
            )
            if result.returncode == 0 and result.stdout.strip():
                merge_branch = result.stdout.strip()

        # Commit the merge
        commit_msg = f"Merge {merge_branch} (AI-resolved conflicts)"
        result = subprocess.run(
            ["git", "commit", "-m", commit_msg],
            cwd=work_path,
            capture_output=True,
            text=True,
        )
        if result.returncode == 0:
            commit_result = "Merge committed successfully"
            logger.info(f"Auto-committed merge: {commit_msg}")
        else:
            commit_result = f"Commit failed: {result.stderr}"
            logger.warning(f"Failed to auto-commit merge: {result.stderr}")
    except Exception:
        commit_result = "Commit error: an unexpected error occurred"
        logger.exception("Error during auto-commit")

    return {
        "success": True,
        "data": {
            "resolved": resolved_files,
            "failed": [],
            "message": f"Successfully resolved {len(resolved_files)} conflicted files",
            "commit": commit_result,
        },
    }


def _clean_conflict_markers(content: str) -> str:
    """
    Clean up any remaining conflict markers from content.
    This is a fallback if AI resolution leaves some markers.
    """
    import re

    # Pattern to match conflict blocks
    # <<<<<<< ... ======= ... >>>>>>>
    pattern = r"<<<<<<<[^\n]*\n(.*?)=======\n(.*?)>>>>>>>[^\n]*\n?"

    def replace_conflict(match):
        # Prefer the second version (usually "theirs"/incoming changes)
        # This is a simple heuristic - the AI should have already merged properly
        ours = match.group(1)
        theirs = match.group(2)
        # If theirs is empty, use ours
        if not theirs.strip():
            return ours
        return theirs

    cleaned = re.sub(pattern, replace_conflict, content, flags=re.DOTALL)
    return cleaned


@router.post(
    "/{task_id}/worktree/abort-merge",
    dependencies=[Depends(require_task_access("member"))],
)
async def abort_worktree_merge(task_id: str):
    """
    Abort a failed merge in the worktree or main project.

    This resets the git state when a merge has left the repository in an
    unmerged/conflicted state. It runs `git merge --abort` in both the
    worktree and the main project to ensure a clean state.
    """
    import logging

    logger = logging.getLogger(__name__)
    logger.info(f"Aborting merge for task {sanitize_log(task_id)}")

    # Parse task_id to get spec_id
    # task_id could be "project_id:spec_id" or just "spec_id"
    if ":" in task_id:
        project_id, spec_id = task_id.split(":", 1)
        spec_id = safe_component(spec_id)
        # Look up project path
        projects_file = get_data_file("projects.json")
        if not projects_file.exists():
            return {"success": False, "error": "Projects file not found"}

        projects_data = json.loads(projects_file.read_text())

        # Handle dict format where keys are project IDs
        if isinstance(projects_data, dict):
            project = projects_data.get(project_id)
            if not project:
                return {"success": False, "error": f"Project not found: {project_id}"}
            project_path = Path(project["path"])
        else:
            # Handle list format where each item has an "id" field
            project = None
            for p in projects_data:
                if isinstance(p, dict) and p.get("id") == project_id:
                    project = p
                    break
            if not project:
                return {"success": False, "error": f"Project not found: {project_id}"}
            project_path = Path(project["path"])
    else:
        return {
            "success": False,
            "error": "Task ID must include project ID (format: project_id:spec_id)",
        }

    spec_dir = safe_spec_dir(project_path, spec_id)
    if not spec_dir.exists():
        return {"success": False, "error": f"Task {task_id} not found"}

    worktree_path = project_path / ".tfactory" / "worktrees" / "tasks" / spec_id

    aborted_locations = []
    errors = []

    # Try to abort merge in worktree first
    if worktree_path and worktree_path.exists():
        try:
            # Check if worktree is in a merge state
            merge_head = worktree_path / ".git" / "MERGE_HEAD"
            if merge_head.exists() or (worktree_path / "MERGE_HEAD").exists():
                result = subprocess.run(
                    ["git", "merge", "--abort"],
                    cwd=worktree_path,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                if result.returncode == 0:
                    aborted_locations.append("worktree")
                    logger.info(
                        f"Aborted merge in worktree: {sanitize_log(worktree_path)}"
                    )
                else:
                    logger.warning(
                        f"Failed to abort merge in worktree: {result.stderr}"
                    )
                    errors.append(f"Worktree: {result.stderr.strip()}")
        except subprocess.TimeoutExpired:
            errors.append("Worktree: git merge --abort timed out")
        except Exception:
            logger.exception("Error aborting merge in worktree")
            errors.append("Worktree: failed to abort merge")

    # Try to abort merge in main project
    if project_path and project_path.exists():
        try:
            # Check if main project is in a merge state
            git_dir = project_path / ".git"
            merge_head = (
                git_dir / "MERGE_HEAD"
                if git_dir.is_dir()
                else project_path / ".git" / "MERGE_HEAD"
            )
            if merge_head.exists():
                result = subprocess.run(
                    ["git", "merge", "--abort"],
                    cwd=project_path,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                if result.returncode == 0:
                    aborted_locations.append("main project")
                    logger.info(f"Aborted merge in main project: {project_path}")
                else:
                    logger.warning(
                        f"Failed to abort merge in main project: {result.stderr}"
                    )
                    errors.append(f"Main project: {result.stderr.strip()}")
        except subprocess.TimeoutExpired:
            errors.append("Main project: git merge --abort timed out")
        except Exception:
            logger.exception("Error aborting merge in main project")
            errors.append("Main project: failed to abort merge")

    if aborted_locations:
        return {
            "success": True,
            "data": {
                "abortedIn": aborted_locations,
                "message": f"Merge aborted in: {', '.join(aborted_locations)}",
            },
        }
    elif errors:
        return {"success": False, "error": "; ".join(errors)}
    else:
        return {
            "success": True,
            "data": {"abortedIn": [], "message": "No active merge found to abort"},
        }


@router.post(
    "/{task_id}/worktree/create-pr",
    dependencies=[Depends(require_task_access("admin"))],
)
async def create_pr_from_task(
    task_id: str,
    options: CreatePRFromTaskOptions = None,
    request: Request = None,  # type: ignore[assignment]
):
    """
    Push the worktree branch and create a GitHub Pull Request.
    Does NOT delete the worktree or branch after PR creation.
    """
    import subprocess

    if refusal := _ingested_refusal(task_id, request):
        return refusal
    if options is None:
        options = CreatePRFromTaskOptions()

    # Parse task_id to get spec_id
    # task_id could be "project_id:spec_id" or just "spec_id"
    if ":" in task_id:
        project_id, spec_id = task_id.split(":", 1)
        spec_id = safe_component(spec_id)
        # Look up project path
        projects_file = get_data_file("projects.json")
        if not projects_file.exists():
            return {"success": False, "error": "Projects file not found"}

        projects_data = json.loads(projects_file.read_text())

        # Handle dict format where keys are project IDs
        if isinstance(projects_data, dict):
            project = projects_data.get(project_id)
            if not project:
                return {"success": False, "error": f"Project not found: {project_id}"}
            project_path = Path(project["path"])
        else:
            # Handle list format where each item has an "id" field
            project = None
            for p in projects_data:
                if isinstance(p, dict) and p.get("id") == project_id:
                    project = p
                    break
            if not project:
                return {"success": False, "error": f"Project not found: {project_id}"}
            project_path = Path(project["path"])
    else:
        return {
            "success": False,
            "error": "Task ID must include project ID (format: project_id:spec_id)",
        }

    spec_dir = safe_spec_dir(project_path, spec_id)
    if not spec_dir.exists():
        return {"success": False, "error": f"Task {task_id} not found"}

    # Find the worktree
    worktree_path = project_path / ".tfactory" / "worktrees" / "tasks" / spec_id

    if not worktree_path.exists():
        return {"success": False, "error": "No worktree found for this task"}

    # Get the branch name from the worktree
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            check=True,
        )
        worktree_branch = result.stdout.strip()
    except subprocess.CalledProcessError:
        logger.exception("Could not determine worktree branch")
        return {"success": False, "error": "Could not determine worktree branch"}

    # Get the base branch (from options or detect from main project)
    base_branch = options.baseBranch
    if not base_branch:
        try:
            result = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=project_path,
                capture_output=True,
                text=True,
                check=True,
            )
            base_branch = result.stdout.strip()
        except subprocess.CalledProcessError:
            base_branch = "main"

    # Fetch latest base branch from remote
    try:
        subprocess.run(
            ["git", "fetch", "origin", base_branch],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception:
        pass  # Non-fatal — rebase will use whatever is available

    # Stash any uncommitted changes before rebasing
    stashed = False
    try:
        stash_result = subprocess.run(
            ["git", "stash", "push", "-m", "tfactory-pre-rebase"],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            timeout=10,
        )
        # "No local changes to save" means nothing was stashed
        stashed = (
            stash_result.returncode == 0
            and "No local changes" not in stash_result.stdout
        )
    except Exception:
        pass

    # Rebase onto latest base branch to minimize conflicts (best-effort)
    rebase_failed = False
    try:
        result = subprocess.run(
            ["git", "rebase", f"origin/{base_branch}"],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if result.returncode != 0:
            # Abort the failed rebase to leave worktree clean
            subprocess.run(
                ["git", "rebase", "--abort"],
                cwd=worktree_path,
                capture_output=True,
                text=True,
                timeout=10,
            )
            rebase_failed = True
    except subprocess.TimeoutExpired:
        subprocess.run(
            ["git", "rebase", "--abort"],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            timeout=10,
        )
        rebase_failed = True
    except Exception:
        rebase_failed = True

    # Restore stashed changes
    if stashed:
        subprocess.run(
            ["git", "stash", "pop"],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            timeout=10,
        )

    # Push the branch to remote
    # Use --force-with-lease after successful rebase (rebase rewrites history)
    push_cmd = ["git", "push", "-u", "origin", worktree_branch]
    if not rebase_failed:
        push_cmd = [
            "git",
            "push",
            "--force-with-lease",
            "-u",
            "origin",
            worktree_branch,
        ]
    try:
        result = subprocess.run(
            push_cmd, cwd=worktree_path, capture_output=True, text=True, timeout=60
        )
        if result.returncode != 0:
            return {
                "success": False,
                "error": f"Failed to push branch: {result.stderr.strip()}",
            }
    except subprocess.TimeoutExpired:
        return {"success": False, "error": "Push timed out"}
    except Exception:
        logger.exception("Failed to push branch")
        return {"success": False, "error": "Failed to push branch"}

    # Load task title/description for PR defaults
    pr_title = options.title
    pr_body = options.body

    if not pr_title or not pr_body:
        # Try requirements.json first
        req_file = spec_dir / "requirements.json"
        spec_file = spec_dir / "spec.md"

        if req_file.exists():
            try:
                reqs = json.loads(req_file.read_text())
                if not pr_title:
                    pr_title = reqs.get("title") or reqs.get("taskTitle") or task_id
                if not pr_body:
                    pr_body = (
                        reqs.get("description") or reqs.get("taskDescription") or ""
                    )
            except (json.JSONDecodeError, KeyError):
                pass

        if not pr_title:
            pr_title = task_id
        if not pr_body and spec_file.exists():
            try:
                pr_body = spec_file.read_text()[:2000]
            except Exception:
                pr_body = ""

    # Route PR creation through the configured git provider. When the project
    # is on GitLab or Azure DevOps the gh CLI path can't open the PR (we
    # pushed to the GitLab `origin`, not to a GitHub remote). Only fall back
    # to `gh pr create` when the project is actually a GitHub project.
    from .github import _get_project_provider, _use_provider_api, run_gh_command

    if _use_provider_api(project_id):
        try:
            provider = _get_project_provider(project_id)
            provider_type_value = getattr(
                provider.provider_type, "value", str(provider.provider_type)
            )
            if provider_type_value == "github":
                # The provider abstraction picks GitHub when a custom token is
                # configured; the gh CLI path below already handles GitHub, so
                # let it run.
                pass
            else:
                created = await provider.create_pr(
                    source_branch=worktree_branch,
                    target_branch=base_branch,
                    title=pr_title,
                    body=pr_body or "",
                    draft=bool(options.draft),
                )
                return {
                    "success": True,
                    "data": {
                        "prUrl": created.get("web_url") or "",
                        "prNumber": created.get("number"),
                        "branch": worktree_branch,
                        "baseBranch": base_branch,
                        "provider": provider_type_value,
                    },
                }
        except AttributeError:
            # Provider hasn't implemented create_pr yet — surface a clear error
            # instead of silently falling through to gh CLI (which would hit
            # the wrong remote and produce GraphQL noise).
            return {
                "success": False,
                "error": f"Provider {provider_type_value!r} does not support PR creation yet",
            }
        except Exception:
            logger.exception("Failed to create PR via provider")
            return {"success": False, "error": "Failed to create PR"}

    # Create the PR using gh CLI (GitHub-only path)
    head_ref = worktree_branch
    gh_args = [
        "pr",
        "create",
        "--head",
        head_ref,
        "--base",
        base_branch,
        "--title",
        pr_title,
        "--body",
        pr_body or "",
    ]

    if options.targetRepo:
        # Cross-fork PR: need owner:branch format for --head
        try:
            origin_url_result = subprocess.run(
                ["git", "remote", "get-url", "origin"],
                cwd=str(worktree_path),
                capture_output=True,
                text=True,
                timeout=5,
            )
            if origin_url_result.returncode == 0:
                import re as _re

                m = _re.search(
                    r"[:/]([^/]+)/[^/]+?(?:\.git)?$", origin_url_result.stdout.strip()
                )
                if m:
                    fork_owner = m.group(1)
                    # Update --head to owner:branch format required by gh for cross-repo PRs
                    head_idx = gh_args.index("--head") + 1
                    gh_args[head_idx] = f"{fork_owner}:{worktree_branch}"
        except Exception:
            pass  # Fall back to plain branch name
        gh_args.extend(["--repo", options.targetRepo])

    if options.draft:
        gh_args.append("--draft")

    gh_result = run_gh_command(gh_args, cwd=str(project_path))

    if not gh_result["success"]:
        return {
            "success": False,
            "error": f"Failed to create PR: {gh_result.get('error', 'unknown error')}",
        }

    # Parse PR URL from output
    pr_url = gh_result.get("output", "").strip()
    pr_number = None
    if pr_url:
        # gh pr create outputs the PR URL, extract number from it
        import re as _re

        match = _re.search(r"/pull/(\d+)", pr_url)
        if match:
            pr_number = int(match.group(1))

    return {
        "success": True,
        "data": {
            "prUrl": pr_url,
            "prNumber": pr_number,
            "branch": worktree_branch,
            "baseBranch": base_branch,
        },
    }


@router.post(
    "/{task_id}/worktree/merge", dependencies=[Depends(require_task_access("admin"))]
)
async def merge_worktree(
    task_id: str,
    options: WorktreeMergeOptions = None,
    request: Request = None,  # type: ignore[assignment]
):
    """
    Merge the worktree branch into the base branch.
    """
    import subprocess

    if refusal := _ingested_refusal(task_id, request):
        return refusal
    if options is None:
        options = WorktreeMergeOptions()
    if options.merge_method not in (None, "merge"):
        return {
            "success": False,
            "error": f"merge_method {options.merge_method!r} is not supported for a "
            "task worktree; only 'merge' is. Nothing was changed.",
        }

    # Parse task_id to get spec_id
    # task_id could be "project_id:spec_id" or just "spec_id"
    if ":" in task_id:
        project_id, spec_id = task_id.split(":", 1)
        spec_id = safe_component(spec_id)
        # Look up project path
        projects_file = get_data_file("projects.json")
        if not projects_file.exists():
            return {"success": False, "error": "Projects file not found"}

        projects_data = json.loads(projects_file.read_text())

        # Handle dict format where keys are project IDs
        if isinstance(projects_data, dict):
            project = projects_data.get(project_id)
            if not project:
                return {"success": False, "error": f"Project not found: {project_id}"}
            project_path = Path(project["path"])
        else:
            # Handle list format where each item has an "id" field
            project = None
            for p in projects_data:
                if isinstance(p, dict) and p.get("id") == project_id:
                    project = p
                    break
            if not project:
                return {"success": False, "error": f"Project not found: {project_id}"}
            project_path = Path(project["path"])
    else:
        return {
            "success": False,
            "error": "Task ID must include project ID (format: project_id:spec_id)",
        }

    spec_dir = safe_spec_dir(project_path, spec_id)
    if not spec_dir.exists():
        return {"success": False, "error": f"Task {task_id} not found"}

    # Find the worktree
    worktree_path = project_path / ".tfactory" / "worktrees" / "tasks" / spec_id

    if not worktree_path.exists():
        return {"success": False, "error": "No worktree found for this task"}

    # Get the branch name from the worktree
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            check=True,
        )
        worktree_branch = result.stdout.strip()
    except subprocess.CalledProcessError:
        logger.exception("Could not determine worktree branch")
        return {"success": False, "error": "Could not determine worktree branch"}

    # Get the current branch in main repo
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=project_path,
            capture_output=True,
            text=True,
            check=True,
        )
        base_branch = result.stdout.strip()
    except subprocess.CalledProcessError:
        base_branch = "develop"

    # Clean up internal auto-generated files that can block merge
    # These are untracked files created by agents in worktrees that would
    # collide with the same untracked files in the main working directory.
    _INTERNAL_MERGE_BLOCKERS = [
        ".tfactory-security.json",
        ".tfactory-status",
    ]
    for fname in _INTERNAL_MERGE_BLOCKERS:
        blocker = project_path / fname
        if blocker.exists():
            try:
                blocker.unlink()
                logger.info(f"Removed merge-blocking file: {fname}")
            except OSError:
                pass

    # Perform the merge
    try:
        merge_cmd = ["git", "merge", worktree_branch]
        if options.noCommit:
            merge_cmd.append("--no-commit")

        result = subprocess.run(
            merge_cmd, cwd=project_path, capture_output=True, text=True, check=True
        )

        # Clean up worktree after successful merge
        worktree_deleted = False
        branch_deleted = False
        try:
            # Remove git worktree
            cleanup_result = subprocess.run(
                ["git", "worktree", "remove", str(worktree_path), "--force"],
                cwd=project_path,
                capture_output=True,
                text=True,
            )
            worktree_deleted = cleanup_result.returncode == 0

            # Delete the branch (it's merged now)
            branch_result = subprocess.run(
                ["git", "branch", "-d", worktree_branch],
                cwd=project_path,
                capture_output=True,
                text=True,
            )
            branch_deleted = branch_result.returncode == 0
        except Exception as e:
            logger.warning(f"Failed to cleanup worktree after merge: {e}")
            # Don't fail the merge just because cleanup failed

        return {
            "success": True,
            "data": {
                "success": True,  # Frontend checks this for merge result display
                "merged": True,
                "message": f"Successfully merged {worktree_branch} into {base_branch}",
                "output": result.stdout,
                "worktreeDeleted": worktree_deleted,
                "branchDeleted": branch_deleted,
            },
        }
    except subprocess.CalledProcessError as e:
        # Check if it's a conflict
        if "CONFLICT" in e.stdout or "CONFLICT" in e.stderr:
            return {
                "success": False,
                "error": "Merge conflicts detected. Please resolve manually.",
                "conflicts": True,
                "output": e.stdout + e.stderr,
            }
        return {
            "success": False,
            "error": f"Merge failed: {e.stderr or e.stdout}",
            "output": e.stdout + e.stderr,
        }


def _exact_project_path(projects_data: Any, project_id: str) -> Path | None:
    """The project's path by exact id (dict or list ``projects.json``); no spec scan."""
    if isinstance(projects_data, dict):
        project = projects_data.get(project_id)
    else:
        project = next(
            (
                p
                for p in projects_data
                if isinstance(p, dict) and p.get("id") == project_id
            ),
            None,
        )
    return (
        Path(project["path"])
        if isinstance(project, dict) and project.get("path")
        else None
    )


@router.get(
    "/{task_id}/worktree/status",
    dependencies=[Depends(require_task_access("viewer"))],
)
async def get_worktree_status(task_id: str):
    """
    Get the status of a task's worktree.
    Returns information about the worktree including changed files count,
    additions/deletions, and whether it exists.
    """
    import subprocess

    # Exact project_id:spec_id only: a bare id or unknown prefix must not scan
    # other projects for the spec (cross-org read, #958/#1466).
    if ":" not in task_id:
        raise HTTPException(
            status_code=400,
            detail="Task ID must include project ID (format: project_id:spec_id)",
        )
    project_id, spec_id = task_id.split(":", 1)
    spec_id = safe_component(spec_id)

    # Find project path
    projects_data_dir = get_data_dir()
    projects_file = projects_data_dir / "projects.json"

    if not projects_file.exists():
        return {
            "success": True,
            "data": {
                "exists": False,
            },
        }

    projects_data = json.loads(projects_file.read_text())

    project_path = _exact_project_path(projects_data, project_id)
    if not project_path:
        return {
            "success": True,
            "data": {
                "exists": False,
            },
        }

    # Check for worktree
    worktree_path = project_path / ".tfactory" / "worktrees" / "tasks" / spec_id

    if not worktree_path.exists():
        return {
            "success": True,
            "data": {
                "exists": False,
            },
        }

    # Get worktree branch
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            check=True,
        )
        worktree_branch = result.stdout.strip()
    except subprocess.CalledProcessError:
        worktree_branch = f"tfactory/{spec_id}"

    # Get base branch from main project
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=project_path,
            capture_output=True,
            text=True,
            check=True,
        )
        base_branch = result.stdout.strip()
    except subprocess.CalledProcessError:
        base_branch = "develop"

    # Count commits ahead
    try:
        result = subprocess.run(
            ["git", "rev-list", "--count", f"{base_branch}..{worktree_branch}"],
            cwd=project_path,
            capture_output=True,
            text=True,
            check=True,
        )
        commit_count = int(result.stdout.strip())
    except (subprocess.CalledProcessError, ValueError):
        commit_count = 0

    # Get changed files stats
    files_changed = 0
    additions = 0
    deletions = 0

    try:
        result = subprocess.run(
            ["git", "diff", "--stat", f"{base_branch}...{worktree_branch}"],
            cwd=project_path,
            capture_output=True,
            text=True,
            check=True,
        )
        # Parse the last line for summary (e.g., "5 files changed, 100 insertions(+), 20 deletions(-)")
        lines = result.stdout.strip().split("\n")
        if lines:
            summary_line = lines[-1]
            import re

            files_match = re.search(r"(\d+) files? changed", summary_line)
            if files_match:
                files_changed = int(files_match.group(1))
            insert_match = re.search(r"(\d+) insertions?\(\+\)", summary_line)
            if insert_match:
                additions = int(insert_match.group(1))
            del_match = re.search(r"(\d+) deletions?\(-\)", summary_line)
            if del_match:
                deletions = int(del_match.group(1))
    except subprocess.CalledProcessError:
        pass

    return {
        "success": True,
        "data": {
            "exists": True,
            "worktreePath": str(worktree_path),
            "branch": worktree_branch,
            "baseBranch": base_branch,
            "commitCount": commit_count,
            "filesChanged": files_changed,
            "additions": additions,
            "deletions": deletions,
        },
    }


@router.get(
    "/{task_id}/worktree/diff",
    dependencies=[Depends(require_task_access("viewer"))],
)
async def get_worktree_diff(task_id: str):
    """
    Get the diff details for a task's worktree.
    Returns detailed file-by-file changes between the worktree branch and base branch.
    """
    import subprocess

    # Exact project_id:spec_id only: a bare id or unknown prefix must not scan
    # other projects for the spec (cross-org read, #958/#1466).
    if ":" not in task_id:
        raise HTTPException(
            status_code=400,
            detail="Task ID must include project ID (format: project_id:spec_id)",
        )
    project_id, spec_id = task_id.split(":", 1)
    spec_id = safe_component(spec_id)

    # Find project path
    projects_data_dir = get_data_dir()
    projects_file = projects_data_dir / "projects.json"

    if not projects_file.exists():
        return {"success": False, "error": "No projects configured"}

    projects_data = json.loads(projects_file.read_text())

    project_path = _exact_project_path(projects_data, project_id)
    if not project_path:
        return {"success": False, "error": f"Project not found for task {task_id}"}

    # Check for worktree
    worktree_path = project_path / ".tfactory" / "worktrees" / "tasks" / spec_id

    if not worktree_path.exists():
        return {"success": False, "error": "No worktree found for this task"}

    # Get worktree branch
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=worktree_path,
            capture_output=True,
            text=True,
            check=True,
        )
        worktree_branch = result.stdout.strip()
    except subprocess.CalledProcessError:
        worktree_branch = f"tfactory/{spec_id}"

    # Get base branch from main project
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--abbrev-ref", "HEAD"],
            cwd=project_path,
            capture_output=True,
            text=True,
            check=True,
        )
        base_branch = result.stdout.strip()
    except subprocess.CalledProcessError:
        base_branch = "develop"

    # Get detailed diff with numstat
    files = []
    try:
        result = subprocess.run(
            ["git", "diff", "--numstat", f"{base_branch}...{worktree_branch}"],
            cwd=project_path,
            capture_output=True,
            text=True,
            check=True,
        )
        for line in result.stdout.strip().split("\n"):
            if line:
                parts = line.split("\t")
                if len(parts) >= 3:
                    added = parts[0]
                    deleted = parts[1]
                    path = parts[2]
                    # Handle binary files (show as -)
                    additions = int(added) if added != "-" else 0
                    deletions = int(deleted) if deleted != "-" else 0
                    files.append(
                        {
                            "path": path,
                            "status": "modified",  # Will be refined below
                            "additions": additions,
                            "deletions": deletions,
                        }
                    )
    except subprocess.CalledProcessError:
        pass

    # Get file statuses (A/M/D/R)
    try:
        result = subprocess.run(
            ["git", "diff", "--name-status", f"{base_branch}...{worktree_branch}"],
            cwd=project_path,
            capture_output=True,
            text=True,
            check=True,
        )
        status_map = {}
        for line in result.stdout.strip().split("\n"):
            if line:
                parts = line.split("\t")
                if len(parts) >= 2:
                    status_code = parts[0][0]  # First char (R100 -> R)
                    filename = parts[-1]  # Last part is the filename
                    status = "modified"
                    if status_code == "A":
                        status = "added"
                    elif status_code == "D":
                        status = "deleted"
                    elif status_code == "R":
                        status = "renamed"
                    elif status_code == "M":
                        status = "modified"
                    status_map[filename] = status

        # Update files with proper status
        for f in files:
            if f["path"] in status_map:
                f["status"] = status_map[f["path"]]
    except subprocess.CalledProcessError:
        pass

    # Filter out internal tfactory files and agent artifacts (not relevant for user review)
    INTERNAL_FILES = {".tfactory-security.json", ".tfactory-status"}
    INTERNAL_PREFIXES = (".tfactory/", "VERIFICATION_REPORT", "LANGUAGE_CHOICE")
    files = [
        f
        for f in files
        if f["path"] not in INTERNAL_FILES
        and not any(f["path"].startswith(p) for p in INTERNAL_PREFIXES)
    ]

    # Fallback: if git diff shows no user-facing files but worktree has changes,
    # list files that exist in worktree but not in the main project
    if not files and worktree_path.exists():
        for f in worktree_path.iterdir():
            # Skip internal files, directories, and dotfiles
            if f.name.startswith(".") or f.name.startswith("__") or f.is_dir():
                continue
            if f.name in INTERNAL_FILES or any(
                f.name.startswith(p) for p in INTERNAL_PREFIXES
            ):
                continue
            # Check if this file exists in the main project
            main_file = project_path / f.name
            if not main_file.exists():
                # New file created by the agent
                try:
                    content = f.read_text(errors="replace")
                    line_count = content.count("\n") + (
                        1 if content and not content.endswith("\n") else 0
                    )
                    # Generate a unified diff for display
                    diff_lines = ["--- /dev/null", f"+++ b/{f.name}"]
                    diff_lines.append(f"@@ -0,0 +1,{line_count} @@")
                    for line in content.splitlines():
                        diff_lines.append(f"+{line}")
                    synthetic_diff = "\n".join(diff_lines) + "\n"
                except OSError:
                    line_count = 0
                    synthetic_diff = ""
                files.append(
                    {
                        "path": f.name,
                        "status": "added",
                        "additions": line_count,
                        "deletions": 0,
                        "diff": synthetic_diff,
                    }
                )

    # Get actual diff content for each file
    for f in files:
        try:
            result = subprocess.run(
                ["git", "diff", f"{base_branch}...{worktree_branch}", "--", f["path"]],
                cwd=project_path,
                capture_output=True,
                text=True,
                check=True,
            )
            f["diff"] = result.stdout
        except subprocess.CalledProcessError:
            # If diff fails for a file, leave diff empty
            f["diff"] = ""

    # Generate summary
    total_additions = sum(f["additions"] for f in files)
    total_deletions = sum(f["deletions"] for f in files)
    summary = f"{len(files)} files changed, +{total_additions} -{total_deletions}"

    return {
        "success": True,
        "data": {
            "files": files,
            "summary": summary,
        },
    }


@router.post(
    "/{task_id}/worktree/discard", dependencies=[Depends(require_task_access("member"))]
)
async def discard_worktree(task_id: str):
    """
    Discard/delete the worktree for a task.
    Removes the worktree directory and optionally the branch.
    """
    # Parse task_id to get spec_id
    # task_id could be "project_id:spec_id" or just "spec_id"
    if ":" in task_id:
        project_id, spec_id = task_id.split(":", 1)
        spec_id = safe_component(spec_id)
        # Look up project path
        projects_file = get_data_file("projects.json")
        if not projects_file.exists():
            return {"success": False, "error": "Projects file not found"}

        import json

        projects_data = json.loads(projects_file.read_text())

        # Handle dict format where keys are project IDs
        if isinstance(projects_data, dict):
            project = projects_data.get(project_id)
            if not project:
                return {"success": False, "error": f"Project not found: {project_id}"}
            project_path = Path(project["path"])
        else:
            # Handle list format where each item has an "id" field
            project = None
            for p in projects_data:
                if isinstance(p, dict) and p.get("id") == project_id:
                    project = p
                    break
            if not project:
                return {"success": False, "error": f"Project not found: {project_id}"}
            project_path = Path(project["path"])
    else:
        # task_id is just the spec_id, need to find project from context
        return {
            "success": False,
            "error": "Task ID must include project ID (format: project_id:spec_id)",
        }

    # Find the worktree
    worktree_path = project_path / ".tfactory" / "worktrees" / "tasks" / spec_id

    if not worktree_path.exists():
        return {"success": False, "error": "No worktree found for this task"}

    try:
        # Get the branch name before removing worktree
        branch_name = f"tfactory/{spec_id}"

        # Remove worktree using git command
        result = subprocess.run(
            ["git", "worktree", "remove", "--force", str(worktree_path)],
            cwd=project_path,
            capture_output=True,
            text=True,
        )

        if result.returncode != 0:
            # Fallback: force delete directory
            if worktree_path.exists():
                shutil.rmtree(worktree_path, ignore_errors=True)

        # Prune worktrees
        subprocess.run(
            ["git", "worktree", "prune"],
            cwd=project_path,
            capture_output=True,
            text=True,
        )

        # Delete the branch
        subprocess.run(
            ["git", "branch", "-D", branch_name],
            cwd=project_path,
            capture_output=True,
            text=True,
        )

        return {
            "success": True,
            "data": {
                "discarded": True,
                "message": f"Successfully discarded worktree for {spec_id}",
            },
        }
    except Exception:
        logger.exception("Failed to discard worktree")
        return {"success": False, "error": "Failed to discard worktree"}


# ============================================
# Worktree Open in IDE/Terminal Routes
# ============================================
# Extracted to routes/worktree_tools.py (issue #360, god-file split).
# Included here so the endpoints keep the same "/api/tasks" prefix and paths.
# Backward-compat re-exports below preserve `from .tasks import ...` callers.
from . import worktree_tools as _worktree_tools  # noqa: E402
from .worktree_tools import (  # noqa: E402,F401
    OpenInIDERequest,
    OpenInTerminalRequest,
    detect_worktree_tools,
    get_ide_command,
    get_terminal_command,
    open_worktree_in_ide,
    open_worktree_in_terminal,
)

router.include_router(_worktree_tools.router)
