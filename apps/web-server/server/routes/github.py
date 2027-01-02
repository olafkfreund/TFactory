"""
GitHub integration routes.

Handles GitHub OAuth, repository management, issues, PRs, and releases.
"""

import asyncio
import contextlib
import json
import logging
import re
import subprocess
import sys
from pathlib import Path as FilePath
from typing import Any

from factory_common.logsafe import sanitize_log
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from server.database.engine import get_db
from server.pty.access import project_id_for_path
from server.routes.project_authz import (
    ADMIN_ONLY,
    ProjectAccessChecker,
    canonical_project_path,
    creator_org,
    guarded_by,
    is_service_principal,
    require_admin_principal,
    require_project_role,
    visible_project_ids,
)
from server.services.git_base_url import safe_git_base_url

from ._specpath import (
    browse_roots,
    contained_path,
    safe_component,
)

router = APIRouter()
logger = logging.getLogger(__name__)


# Allow-list for request-supplied values (repo names, owners, versions) that
# flow into a gh subprocess argv as a positional. Rejecting option-like
# (leading ``-``) and out-of-charset values stops a request-controlled value
# from being interpreted as a CLI option or otherwise injected
# (py/command-line-injection).
_GH_REF_RE = re.compile(r"[\w./@+-]+")


def _require_safe_gh_ref(value: str, label: str = "value") -> str:
    """Validate a request-supplied repo/owner/version value against an
    allow-list before it becomes a positional subprocess argv element. Raises
    HTTP 400 on a leading-dash (option-like) or out-of-charset value.
    """
    if (
        not isinstance(value, str)
        or value.startswith("-")
        or not _GH_REF_RE.fullmatch(value)
    ):
        raise HTTPException(status_code=400, detail=f"Invalid {label}")
    return value


# ============================================
# Request/Response Models
# ============================================


class CreateRepoRequest(BaseModel):
    repoName: str
    description: str | None = None
    private: bool = False
    orgName: str | None = None


class AddRemoteRequest(BaseModel):
    projectPath: str
    repoFullName: str


class InvestigateRequest(BaseModel):
    # Comment IDs round-trip as opaque values — they're only used for `in`
    # filtering at the backend. Accept either int (GitLab numeric IDs, GitHub
    # REST API legacy) or str (GitHub GraphQL node IDs like 'IC_kwDOLB...').
    selectedCommentIds: list[int | str] | None = None


class ImportIssuesRequest(BaseModel):
    issueNumbers: list[int]


class PRReviewRequest(BaseModel):
    followup: bool = False


class PostPRReviewRequest(BaseModel):
    selectedFindingIds: list[str] | None = None


class PersistTokenRequest(BaseModel):
    projectId: str


class PostPRCommentRequest(BaseModel):
    body: str


class MergePRRequest(BaseModel):
    mergeMethod: str = "squash"  # merge, squash, rebase


class AssignPRRequest(BaseModel):
    username: str


class CreateReleaseRequest(BaseModel):
    version: str
    releaseNotes: str
    draft: bool = False
    prerelease: bool = False


# ============================================
# GitHub CLI Helpers
# ============================================


def run_gh_command(args: list[str], cwd: str | None = None) -> dict:
    """Run a gh CLI command and return the result."""
    try:
        result = subprocess.run(
            ["gh"] + args, capture_output=True, text=True, cwd=cwd, timeout=30
        )
        if result.returncode != 0:
            return {"success": False, "error": result.stderr.strip()}
        return {"success": True, "output": result.stdout.strip()}
    except FileNotFoundError:
        return {"success": False, "error": "GitHub CLI (gh) not installed"}
    except subprocess.TimeoutExpired:
        return {"success": False, "error": "Command timed out"}
    except Exception:
        logger.exception("gh CLI command failed")
        return {"success": False, "error": "Failed to run GitHub CLI command"}


def _exclude_tfactory_from_git(project_path: "FilePath") -> None:
    """Ensure ``.tfactory/`` is excluded from this repo's git tracking.

    Appends ``.tfactory/`` to ``<project>/.git/info/exclude`` (the repo-local,
    untracked exclude file) so the secret directory is never committed even if
    the repo's ``.gitignore`` does not list it. Idempotent: the line is only
    added once. A no-op (best effort) when the path is not a git repo.
    """
    try:
        git_dir = project_path / ".git"
        if not git_dir.exists():
            # Not a git working tree (or a bare/clone we don't manage) -> nothing to do.
            return

        exclude_path = git_dir / "info" / "exclude"
        exclude_path.parent.mkdir(parents=True, exist_ok=True)

        line = ".tfactory/"
        existing_lines: set[str] = set()
        if exclude_path.exists():
            existing_lines = {
                ln.strip() for ln in exclude_path.read_text().splitlines()
            }

        if line in existing_lines:
            return

        with exclude_path.open("a", encoding="utf-8") as fh:
            # Ensure we start on a fresh line if the file lacks a trailing newline.
            if exclude_path.stat().st_size > 0:
                fh.write("\n")
            fh.write(f"{line}\n")
    except Exception:
        # Best-effort hardening; never block token persistence on this.
        logger.warning("Failed to update .git/info/exclude for %s", project_path)


def _persist_cli_token_to_project(project_id: str) -> bool:
    """Persist the gh CLI token to a project's .tfactory/.env file.

    Reads the current token from `gh auth token`, then inserts/updates
    GITHUB_TOKEN in the project env file with secure 0o600 permissions.
    Returns True on success.
    """
    from .projects import load_projects

    token_result = run_gh_command(["auth", "token"])
    if not token_result["success"] or not token_result["output"]:
        return False

    token = token_result["output"]

    projects = load_projects()
    if project_id not in projects:
        return False

    project_path = FilePath(projects[project_id]["path"])
    env_path = project_path / ".tfactory" / ".env"

    # Defense-in-depth: ensure the secret directory can never be committed
    # to this repo, even if its .gitignore does not list it. We use the
    # repo-local, untracked .git/info/exclude so a later `git add -A` /
    # commit / push by the agent cannot leak the live PAT to the remote.
    _exclude_tfactory_from_git(project_path)

    try:
        existing = {}
        if env_path.exists():
            for line in env_path.read_text().split("\n"):
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    key, value = line.split("=", 1)
                    existing[key.strip()] = value.strip()

        existing["GITHUB_TOKEN"] = token

        env_path.parent.mkdir(parents=True, exist_ok=True)
        content = "\n".join(f"{k}={v}" for k, v in existing.items())
        env_path.write_text(content)
        env_path.chmod(0o600)
        return True
    except Exception:
        return False


# ============================================
# AI Analysis Helper
# ============================================


async def analyze_issue_with_ai(
    issue_data: dict[str, Any],
    comments: list[dict[str, Any]],
    project_path: str,
) -> dict[str, Any]:
    """
    Analyze a GitHub issue using AI.

    Args:
        issue_data: Issue data from GitHub API
        comments: List of comments on the issue
        project_path: Path to the project directory

    Returns:
        Dictionary containing AI analysis results with keys:
        - summary: Brief summary of the issue
        - issue_type: Type of issue (bug, feature, documentation, etc.)
        - complexity: Complexity estimate (simple, standard, complex)
        - suggestions: List of suggested solutions or next steps
        - affected_areas: List of files/components that might need attention
        - risks: List of potential risks or concerns
    """
    # Add backend to Python path
    backend_path = FilePath(__file__).parent.parent.parent.parent / "backend"
    if str(backend_path) not in sys.path:
        sys.path.insert(0, str(backend_path))

    try:
        from core.simple_client import create_simple_client
    except ImportError as e:
        raise RuntimeError(f"Failed to import simple_client: {e}")

    # Build analysis prompt
    prompt = _build_issue_analysis_prompt(issue_data, comments)

    # Run AI analysis using Claude Agent SDK async context manager
    try:
        client = create_simple_client(
            agent_type="batch_analysis",
            model="claude-sonnet-4-20250514",
            cwd=FilePath(project_path),
            max_turns=1,
        )

        response_text = ""
        async with client:
            await client.query(prompt)
            async for msg in client.receive_response():
                msg_type = type(msg).__name__
                if msg_type == "AssistantMessage" and hasattr(msg, "content"):
                    for block in msg.content:
                        if hasattr(block, "text"):
                            response_text += block.text

        if not response_text:
            raise RuntimeError("Empty response from AI")

        return _parse_ai_analysis_response(response_text)

    except Exception as e:
        raise RuntimeError(f"AI analysis failed: {e}")


def _build_issue_analysis_prompt(issue_data: dict, comments: list) -> str:
    """Build the analysis prompt for the AI."""

    # Format comments for inclusion in prompt
    comments_text = ""
    if comments:
        comments_text = "\n\n## Comments\n\n"
        for comment in comments[:10]:  # Limit to first 10 comments
            author = comment.get("user", {}).get("login", "Unknown")
            body = comment.get("body", "")
            created_at = comment.get("created_at", "")
            comments_text += f"**{author}** ({created_at}):\n{body}\n\n"

    labels_text = (
        ", ".join([label.get("name", "") for label in issue_data.get("labels", [])])
        if issue_data.get("labels")
        else "None"
    )

    prompt = f"""You are analyzing a GitHub issue to help understand what needs to be done and provide actionable insights.

## Issue Information

**Title:** {issue_data.get("title", "Unknown")}
**State:** {issue_data.get("state", "unknown")}
**Labels:** {labels_text}
**Author:** {issue_data.get("user", {}).get("login", "Unknown")}
**Created:** {issue_data.get("created_at", "Unknown")}
**Updated:** {issue_data.get("updated_at", "Unknown")}

## Description

{issue_data.get("body", "No description provided.")}
{comments_text}

## Your Task

Analyze this issue and provide structured insights in the following JSON format:

```json
{{
  "summary": "One paragraph summary of what this issue is about",
  "issue_type": "bug|feature|documentation|refactor|performance|security|other",
  "complexity": "simple|standard|complex",
  "suggestions": [
    "Specific, actionable suggestion for addressing this issue",
    "Another suggestion or next step"
  ],
  "affected_areas": [
    "File paths, components, or modules that might need changes",
    "API endpoints or functions that are relevant"
  ],
  "risks": [
    "Potential risk or concern to be aware of",
    "Another consideration"
  ]
}}
```

**Analysis Guidelines:**

1. **Issue Type Classification:**
   - bug: Something is broken or not working as expected
   - feature: New functionality request
   - documentation: Docs need to be added or updated
   - refactor: Code restructuring without behavior change
   - performance: Speed or efficiency improvements
   - security: Security vulnerability or concern
   - other: Doesn't fit other categories

2. **Complexity Levels:**
   - simple: Single file change, clear fix, < 1 hour
   - standard: Multiple files, moderate changes, 1-4 hours
   - complex: Architectural changes, many files, > 4 hours

3. **Suggestions:** Be specific and actionable. Focus on practical next steps.

4. **Affected Areas:** Identify specific files, components, or modules based on the issue description.

5. **Risks:** Consider backwards compatibility, breaking changes, edge cases, security implications.

Respond with ONLY the JSON object, no other text."""

    return prompt


def _parse_ai_analysis_response(response_content: str) -> dict:
    """Parse the AI's analysis response and extract structured data."""

    # Try to extract JSON from the response
    try:
        # Look for JSON code block
        if "```json" in response_content:
            start = response_content.find("```json") + 7
            end = response_content.find("```", start)
            json_text = response_content[start:end].strip()
        elif "```" in response_content:
            start = response_content.find("```") + 3
            end = response_content.find("```", start)
            json_text = response_content[start:end].strip()
        else:
            # Try to parse the whole response as JSON
            json_text = response_content.strip()

        analysis = json.loads(json_text)

        # Validate required fields
        required_fields = [
            "summary",
            "issue_type",
            "complexity",
            "suggestions",
            "affected_areas",
            "risks",
        ]
        for field in required_fields:
            if field not in analysis:
                analysis[field] = (
                    [] if field in ["suggestions", "affected_areas", "risks"] else None
                )

        return analysis

    except json.JSONDecodeError:
        # If JSON parsing fails, return a basic structure
        return {
            "summary": "AI analysis completed but response format was invalid.",
            "issue_type": "unknown",
            "complexity": "unknown",
            "suggestions": [],
            "affected_areas": [],
            "risks": [],
        }


# ============================================
# GitHub CLI Check & Auth
# ============================================


@router.get("/user", dependencies=ADMIN_ONLY)
async def get_github_user():
    """Get authenticated GitHub username."""
    result = run_gh_command(["api", "user", "-q", ".login"])
    if result["success"]:
        return {"success": True, "data": {"username": result["output"]}}
    return {"success": True, "data": {"username": ""}}


@router.get("/repos", dependencies=ADMIN_ONLY)
@guarded_by(visible_project_ids, creator_org)
async def list_github_user_repos(
    request: Request,
    db: AsyncSession = Depends(get_db),  # noqa: B008
):
    """List repositories for authenticated user."""
    try:
        await creator_org(getattr(request.state, "user", None), db)
        can_register = True
    except HTTPException as exc:
        if exc.status_code != status.HTTP_403_FORBIDDEN:
            raise
        can_register = False
    result = await asyncio.to_thread(
        run_gh_command,
        [
            "repo",
            "list",
            "--json",
            "name,nameWithOwner,description,isPrivate,url",
            "--limit",
            "100",
        ],
    )
    if result["success"]:
        try:
            raw_repos = json.loads(result["output"])
            from .projects import load_projects  # noqa: PLC0415
            from .specs import _github_slug  # noqa: PLC0415

            allowed = await visible_project_ids(
                getattr(request.state, "user", None), db
            )
            registered_slugs = {
                (
                    _github_slug(p.get("clonedFrom"))
                    or (
                        await asyncio.to_thread(_get_repo_full_name, p["path"])
                        if p.get("path")
                        else ""
                    )
                    or ""
                ).lower()
                for pid, p in load_projects().items()
                if (pid not in allowed) == can_register
            }
            repos = [
                {
                    "fullName": r.get("nameWithOwner", r.get("name", "")),
                    "description": r.get("description"),
                    "isPrivate": r.get("isPrivate", False),
                }
                for r in raw_repos
                if (r.get("nameWithOwner", "").lower() not in registered_slugs)
                == can_register
            ]
            return {"success": True, "data": {"repos": repos}}
        except json.JSONDecodeError:
            return {"success": True, "data": {"repos": []}}
    return {"success": True, "data": {"repos": []}}


@router.get("/orgs", dependencies=ADMIN_ONLY)
async def list_github_orgs():
    """List organizations for authenticated user."""
    result = run_gh_command(["api", "user/orgs", "-q", ".[].login"])
    if result["success"]:
        orgs = [{"login": org} for org in result["output"].split("\n") if org]
        return {"success": True, "data": {"orgs": orgs}}
    return {"success": True, "data": {"orgs": []}}


@router.get("/detect-repo")
@guarded_by(require_project_role, require_admin_principal)
async def detect_github_repo(
    path: str = Query(...),
    request: Request = None,  # type: ignore[assignment]
    db: AsyncSession = Depends(get_db),  # noqa: B008
):
    """Detect GitHub remote for a local repository."""
    principal = getattr(request.state, "user", None) if request is not None else None
    db_session = db if isinstance(db, AsyncSession) else None
    from .projects import load_projects  # noqa: PLC0415

    roots = [p["path"] for p in load_projects().values() if p.get("path")]
    roots.extend([FilePath("/")] if is_service_principal(principal) else browse_roots())
    try:
        path = str(contained_path(path, roots, "accessible projects", expand_user=True))
    except ValueError:
        raise HTTPException(404, "Project not found") from None
    project_id = project_id_for_path(path)
    if project_id is None:
        await require_admin_principal(principal, db)
    else:
        await require_project_role(principal, project_id, "viewer", db_session)
    result = await asyncio.to_thread(
        run_gh_command,
        ["repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"],
        cwd=path,
    )
    if result["success"]:
        return {"success": True, "data": result["output"]}
    return {"success": True, "data": ""}


@router.get("/branches")
@guarded_by(visible_project_ids, require_admin_principal)
async def get_github_branches(
    repo: str = Query(...),
    request: Request = None,  # type: ignore[assignment]
    db: AsyncSession = Depends(get_db),  # noqa: B008
):
    """Get branches for a GitHub repository."""
    # `repo` is request-controlled and is interpolated into the gh api path
    # argv element; validate it (owner/repo charset, no leading dash) so it
    # cannot inject a CLI option or path (py/command-line-injection).
    repo = _require_safe_gh_ref(repo, "repository")
    from .projects import load_projects  # noqa: PLC0415
    from .specs import _github_slug  # noqa: PLC0415

    allowed = await visible_project_ids(getattr(request.state, "user", None), db)
    matching = [
        pid
        for pid, p in load_projects().items()
        if (
            _github_slug(p.get("clonedFrom"))
            or (
                await asyncio.to_thread(_get_repo_full_name, p["path"])
                if p.get("path")
                else ""
            )
            or ""
        ).lower()
        == repo.lower()
    ]
    if matching and not any(pid in allowed for pid in matching):
        raise HTTPException(404, "Project not found")
    if not matching:
        await require_admin_principal(getattr(request.state, "user", None), db)
    result = await asyncio.to_thread(
        run_gh_command, ["api", f"repos/{repo}/branches", "--jq", ".[].name"]
    )
    if result["success"]:
        branches = result["output"].split("\n") if result["output"] else []
        return {"success": True, "data": branches}
    return {"success": True, "data": []}


@router.post("/repos", dependencies=ADMIN_ONLY)
@guarded_by(creator_org)
async def create_github_repo(
    request: CreateRepoRequest,
    http_request: Request,
    db: AsyncSession = Depends(get_db),  # noqa: B008
):
    """Create a new GitHub repository."""
    # repoName/orgName flow into the gh argv as the positional repo target;
    # validate against the ref allow-list so they cannot be interpreted as CLI
    # options (py/command-line-injection). `description` stays an option-value
    # of --description (free text) and is consumed as a single argv element.
    repo_name = _require_safe_gh_ref(request.repoName, "repository name")
    await creator_org(getattr(http_request.state, "user", None), db)
    args = ["repo", "create", repo_name, "--confirm"]
    if request.description:
        args.extend(["--description", request.description])
    if request.private:
        args.append("--private")
    else:
        args.append("--public")
    if request.orgName:
        org_name = _require_safe_gh_ref(request.orgName, "organization name")
        args[2] = f"{org_name}/{repo_name}"

    result = await asyncio.to_thread(run_gh_command, args)
    if result["success"]:
        return {
            "success": True,
            "data": {
                "fullName": request.repoName,
                "url": f"https://github.com/{request.repoName}",
            },
        }
    return {"success": False, "error": result.get("error", "Failed to create repo")}


@router.post("/remote")
@guarded_by(require_project_role, require_admin_principal)
async def add_git_remote(
    request: AddRemoteRequest,
    http_request: Request = None,  # type: ignore[assignment]
    db: AsyncSession = Depends(get_db),  # noqa: B008
):
    """Add GitHub remote to local repository."""
    principal = (
        getattr(http_request.state, "user", None) if http_request is not None else None
    )
    db_session = db if isinstance(db, AsyncSession) else None
    # Resolve registered paths without probing whether a new path exists.
    project_path = ""
    with contextlib.suppress(HTTPException):  # canonical_project_path only raises 404
        project_path = str(canonical_project_path(request.projectPath))
    project_id = project_id_for_path(project_path)
    if project_id is None:
        # A host folder outside every project.
        await require_admin_principal(principal, db)
        await creator_org(principal, db)
        project_path = str(
            canonical_project_path(request.projectPath, allow_unregistered=True)
        )
        from .projects import load_projects  # noqa: PLC0415

        target = FilePath(project_path)
        for project in load_projects().values():
            if project.get("path"):
                owned = FilePath(project["path"]).resolve()  # noqa: ASYNC240
                if (
                    target == owned
                    or target in owned.parents
                    or owned in target.parents
                ):
                    raise HTTPException(404, "Project not found")
        if not is_service_principal(principal) and not any(
            root in target.parents for root in browse_roots()
        ):
            raise HTTPException(404, "Project not found")
    else:
        await require_project_role(principal, project_id, "member", db_session)
    repo_name = _require_safe_gh_ref(request.repoFullName, "repository")
    remote_url = f"https://github.com/{repo_name}.git"
    try:
        await asyncio.to_thread(
            subprocess.run,
            ["git", "remote", "add", "origin", remote_url],
            cwd=project_path,
            check=True,
            capture_output=True,
        )
        return {"success": True, "data": {"remoteUrl": remote_url}}
    except subprocess.CalledProcessError as e:
        return {
            "success": False,
            "error": e.stderr.decode() if e.stderr else "Failed to add remote",
        }


# ============================================
# Project-specific GitHub Routes
# These are mounted under /api/projects/{projectId}/github
# ============================================

project_router = APIRouter(dependencies=[Depends(ProjectAccessChecker("viewer"))])


def _resolve_project_path(projectId: str) -> FilePath | None:
    """Resolve a project ID to its filesystem path."""
    from .projects import load_projects

    projects = load_projects()
    if projectId not in projects:
        return None
    return FilePath(projects[projectId]["path"])


def _map_gh_issue(issue: dict, repo_full_name: str = "") -> dict:
    """Map gh CLI issue JSON to the frontend GitHubIssue shape."""
    comments = issue.get("comments", [])
    author = issue.get("author", {}) or {}
    assignees = issue.get("assignees", []) or []
    labels = issue.get("labels", []) or []
    milestone = issue.get("milestone", None)

    return {
        "id": issue.get("number", 0),
        "number": issue.get("number", 0),
        "title": issue.get("title", ""),
        "body": issue.get("body", ""),
        "state": (issue.get("state", "OPEN") or "OPEN").lower(),
        "labels": [
            {
                "id": i,
                "name": lbl.get("name", "") if isinstance(lbl, dict) else str(lbl),
                "color": lbl.get("color", "") if isinstance(lbl, dict) else "",
            }
            for i, lbl in enumerate(labels)
        ],
        "assignees": [
            {
                "login": a.get("login", "") if isinstance(a, dict) else str(a),
                "avatar_url": a.get("avatarUrl", "") if isinstance(a, dict) else "",
            }
            for a in assignees
        ],
        "author": {
            "login": author.get("login", "")
            if isinstance(author, dict)
            else str(author),
            "avatar_url": author.get("avatarUrl", "")
            if isinstance(author, dict)
            else "",
        },
        "milestone": {
            "title": milestone.get("title", ""),
            "number": milestone.get("number", 0),
        }
        if milestone
        else None,
        "commentsCount": len(comments) if isinstance(comments, list) else 0,
        "htmlUrl": issue.get("url", ""),
        "repoFullName": repo_full_name,
        "createdAt": issue.get("createdAt", ""),
        "updatedAt": issue.get("updatedAt", ""),
        "closedAt": issue.get("closedAt", None),
    }


def _get_repo_full_name(project_path: str) -> str:
    """Get the repo full name (owner/repo) from the project path."""
    result = run_gh_command(
        ["repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner"],
        cwd=project_path,
    )
    return result.get("output", "") if result["success"] else ""


def _use_provider_api(projectId: str) -> bool:
    """Check if the project is configured to use a custom GitProvider REST API."""
    from .projects import load_projects

    projects = load_projects()
    if projectId not in projects:
        return False
    project = projects[projectId]
    settings = project.get("settings", {})
    provider = settings.get("gitProvider", "github").lower()
    token = settings.get("gitToken")
    # If using gitlab or azure_devops, or github with a custom token configured, use the provider API
    return provider in ("gitlab", "azure_devops") or (
        provider == "github" and bool(token)
    )


def _get_project_provider(projectId: str):
    """Get the appropriate GitProvider instance for the project based on settings."""
    # Ensure backend is in Python path
    backend_path = FilePath(__file__).parent.parent.parent.parent / "backend"
    if str(backend_path) not in sys.path:
        sys.path.insert(0, str(backend_path))

    from .projects import load_projects

    projects = load_projects()
    if projectId not in projects:
        raise ValueError(f"Project {projectId} not found")

    project = projects[projectId]
    settings = project.get("settings", {})
    provider_type = settings.get("gitProvider", "github").lower()
    project_path = project.get("path", "")

    # Import factory and protocol
    from runners.github.providers.factory import get_provider
    from runners.github.providers.protocol import ProviderType

    # Map settings fields
    token = settings.get("gitToken")
    base_url = safe_git_base_url(settings.get("gitBaseUrl"))
    org = settings.get("gitOrg")
    proj_name = settings.get("gitProject")
    repo_name = settings.get("gitRepo")

    # If repo name is not configured, try to auto-detect from the folder or settings
    if not repo_name:
        # Detect repo from path
        repo_name = _get_repo_full_name(project_path) or ""

    if provider_type == "gitlab":
        kwargs = {}
        if token:
            kwargs["_token"] = token
        if base_url:
            kwargs["_base_url"] = base_url
        if project_path:
            kwargs["_project_dir"] = project_path
        return get_provider(ProviderType.GITLAB, repo=repo_name, **kwargs)

    elif provider_type == "azure_devops":
        kwargs = {}
        if token:
            kwargs["_pat"] = token
        if org:
            kwargs["_organization"] = org
        if proj_name:
            kwargs["_project"] = proj_name
        if base_url:
            kwargs["_base_url"] = base_url
        if project_path:
            kwargs["_project_dir"] = project_path
        return get_provider(ProviderType.AZURE_DEVOPS, repo=repo_name, **kwargs)

    else:
        # Default to github
        kwargs = {}
        if project_path:
            kwargs["_project_dir"] = project_path
        # Pass token if present. The key is `token`, not `_token`: the factory
        # selects the REST provider on the PRESENCE of `token`, and the gh-CLI
        # GitHubProvider has no `_token` field — so `_token` both failed to
        # select the REST provider and raised TypeError (#829).
        if token:
            kwargs["token"] = token
        return get_provider(ProviderType.GITHUB, repo=repo_name, **kwargs)


def _frontend_issue_number(number: str) -> int | str:
    """The UI keys issues by number: keep a decimal id numeric (Factory#3774)."""
    return int(number) if number.isascii() and number.isdigit() else number


def _map_provider_issue(issue, repo_full_name: str = "") -> dict:
    """Map IssueData from GitProvider to frontend shape."""
    from datetime import datetime

    return {
        "id": _frontend_issue_number(issue.number),
        "number": _frontend_issue_number(issue.number),
        "title": issue.title,
        "body": issue.body,
        "state": issue.state.lower(),
        "labels": [
            {"id": i, "name": name, "color": ""} for i, name in enumerate(issue.labels)
        ],
        "assignees": [{"login": a, "avatar_url": ""} for a in issue.assignees],
        "author": {
            "login": issue.author,
            "avatar_url": "",
        },
        "milestone": {"title": issue.milestone, "number": 0}
        if issue.milestone
        else None,
        "commentsCount": 0,
        "htmlUrl": issue.url,
        "repoFullName": repo_full_name,
        "createdAt": issue.created_at.isoformat()
        if isinstance(issue.created_at, datetime)
        else str(issue.created_at),
        "updatedAt": issue.updated_at.isoformat()
        if isinstance(issue.updated_at, datetime)
        else str(issue.updated_at),
        "closedAt": None,
    }


def _map_provider_pr(pr) -> dict:
    """Map PRData from GitProvider to frontend shape."""
    from datetime import datetime

    files = pr.files or []
    return {
        "number": pr.number,
        "title": pr.title,
        "body": pr.body,
        "state": pr.state.lower(),
        "author": {
            "login": pr.author,
        },
        "headRefName": pr.source_branch,
        "baseRefName": pr.target_branch,
        "additions": pr.additions,
        "deletions": pr.deletions,
        "changedFiles": pr.changed_files,
        "assignees": [],
        "files": [
            {
                "path": f.get("path", ""),
                "additions": f.get("additions", 0),
                "deletions": f.get("deletions", 0),
                "status": f.get("status", ""),
            }
            for f in files
        ],
        "createdAt": pr.created_at.isoformat()
        if isinstance(pr.created_at, datetime)
        else str(pr.created_at),
        "updatedAt": pr.updated_at.isoformat()
        if isinstance(pr.updated_at, datetime)
        else str(pr.updated_at),
        "htmlUrl": pr.url,
    }


def _map_provider_comment(comment: Any) -> dict[str, Any]:
    """Map a protocol IssueComment to the comment shape the frontend renders."""
    from runners.github.providers.protocol import to_iso_utc

    return {
        "id": int(comment.id) if comment.id.isdigit() else comment.id,
        "body": comment.body,
        "user": {"login": comment.author, "avatar_url": comment.avatar_url},
        "created_at": to_iso_utc(comment.created_at),
        "updated_at": to_iso_utc(comment.updated_at),
    }


async def _get_provider_issue_comments(provider, issueNumber: int) -> list[dict]:
    """Fetch and map issue/PR comments through the provider protocol (Factory#3771).

    The number may name an issue/work item or a pull request. The issue thread is
    read first; if that read fails the PR thread is tried (GitLab merge-request
    notes, Azure DevOps PR threads). A second failure is logged and yields no
    comments, as before.
    """
    try:
        found = await provider.fetch_comments(str(issueNumber))
    except Exception:
        try:
            found = await provider.fetch_pr_comments(issueNumber)
        except Exception as exc:
            logger.warning(
                "get_issue_comments: failed to fetch comments for issue %s: %s",
                sanitize_log(issueNumber),
                sanitize_log(exc),
            )
            return []
    return [_map_provider_comment(comment) for comment in found]


@project_router.get("/repositories")
async def get_project_github_repositories(projectId: str):
    """Get GitHub repositories for a project."""
    project_path = _resolve_project_path(projectId)
    if not project_path:
        return {"success": False, "error": f"Project {projectId} not found"}

    if _use_provider_api(projectId):
        try:
            provider = _get_project_provider(projectId)
            repo_info = await provider.get_repository_info()
            mapped_repo = {
                "nameWithOwner": repo_info.get("nameWithOwner")
                or repo_info.get("name")
                or provider.repo,
                "description": repo_info.get("description", ""),
                "url": repo_info.get("url", ""),
                "isPrivate": repo_info.get("isPrivate", False),
            }
            return {"success": True, "data": [mapped_repo]}
        except Exception as e:
            return {"success": True, "data": []}

    result = run_gh_command(
        ["repo", "view", "--json", "nameWithOwner,description,url,isPrivate"],
        cwd=str(project_path),
    )
    if not result["success"]:
        return {"success": True, "data": []}

    try:
        repo = json.loads(result["output"])
        return {"success": True, "data": [repo]}
    except json.JSONDecodeError:
        return {"success": True, "data": []}


@project_router.get("/status")
async def check_project_github_connection(projectId: str):
    """Check GitHub connection status for a project."""
    project_path = _resolve_project_path(projectId)
    if not project_path:
        return {
            "success": True,
            "data": {
                "connected": False,
                "repoFullName": None,
                "error": f"Project {projectId} not found",
            },
        }

    if _use_provider_api(projectId):
        try:
            provider = _get_project_provider(projectId)
            repo_info = await provider.get_repository_info()

            # Fetch issues count
            try:
                issues = await provider.fetch_issues()
                issue_count = len(issues)
            except Exception:
                issue_count = 0

            return {
                "success": True,
                "data": {
                    "connected": True,
                    "repoFullName": repo_info.get("nameWithOwner")
                    or repo_info.get("name")
                    or provider.repo,
                    "repoDescription": repo_info.get("description", ""),
                    "issueCount": issue_count,
                    "error": None,
                },
            }
        except Exception:
            logger.exception("GitHub connection check failed")
            return {
                "success": True,
                "data": {
                    "connected": False,
                    "repoFullName": None,
                    "repoDescription": None,
                    "issueCount": 0,
                    "error": "Connection failed",
                },
            }

    # Check gh auth
    auth_result = run_gh_command(["auth", "status"])
    if not auth_result["success"]:
        return {
            "success": True,
            "data": {
                "connected": False,
                "repoFullName": None,
                "error": "GitHub CLI not authenticated. Run 'gh auth login' in terminal.",
            },
        }

    # Check repo detection
    repo_result = run_gh_command(
        ["repo", "view", "--json", "nameWithOwner,description"],
        cwd=str(project_path),
    )
    if not repo_result["success"]:
        return {
            "success": True,
            "data": {
                "connected": False,
                "repoFullName": None,
                "error": "No GitHub remote detected for this project.",
            },
        }

    try:
        repo_data = json.loads(repo_result["output"])
    except json.JSONDecodeError:
        return {
            "success": True,
            "data": {
                "connected": False,
                "repoFullName": None,
                "error": "Failed to parse repo info.",
            },
        }

    repo_full_name = repo_data.get("nameWithOwner", "")
    repo_description = repo_data.get("description", "")

    # Get issue count
    issue_count = 0
    count_result = run_gh_command(
        ["issue", "list", "--state", "all", "--json", "number", "--jq", "length"],
        cwd=str(project_path),
    )
    if count_result["success"]:
        try:
            issue_count = int(count_result["output"])
        except (ValueError, TypeError):
            pass

    return {
        "success": True,
        "data": {
            "connected": True,
            "repoFullName": repo_full_name,
            "repoDescription": repo_description,
            "issueCount": issue_count,
            "error": None,
        },
    }


@project_router.get("/issues")
async def get_project_github_issues(projectId: str, state: str | None = Query(None)):
    """Get GitHub issues for a project."""
    project_path = _resolve_project_path(projectId)
    if not project_path:
        return {"success": False, "error": f"Project {projectId} not found"}

    if _use_provider_api(projectId):
        try:
            provider = _get_project_provider(projectId)
            from runners.github.providers.protocol import IssueFilters

            # Map state
            query_state = "open"
            if state and state in ("open", "closed", "all"):
                query_state = state

            filters = IssueFilters(state=query_state)
            issues_raw = await provider.fetch_issues(filters)
            issues = [_map_provider_issue(issue, provider.repo) for issue in issues_raw]
            return {"success": True, "data": issues}
        except Exception:
            logger.exception("GitHub issue operation failed")
            return {"success": False, "error": "GitHub request failed"}

    args = [
        "issue",
        "list",
        "--json",
        "number,title,body,state,labels,assignees,author,milestone,createdAt,updatedAt,closedAt,comments,url",
        "--limit",
        "100",
    ]
    if state and state in ("open", "closed", "all"):
        args.extend(["--state", state])

    result = run_gh_command(args, cwd=str(project_path))
    if not result["success"]:
        return {
            "success": False,
            "error": result.get("error", "Failed to fetch issues"),
        }

    try:
        issues_raw = json.loads(result["output"])
    except json.JSONDecodeError:
        return {"success": True, "data": []}

    repo_full_name = _get_repo_full_name(str(project_path))
    issues = [_map_gh_issue(issue, repo_full_name) for issue in issues_raw]
    return {"success": True, "data": issues}


@project_router.get("/issues/{issueNumber}")
async def get_project_github_issue(projectId: str, issueNumber: int):
    """Get a specific GitHub issue."""
    project_path = _resolve_project_path(projectId)
    if not project_path:
        return {"success": False, "error": f"Project {projectId} not found"}

    if _use_provider_api(projectId):
        try:
            provider = _get_project_provider(projectId)
            issue = await provider.fetch_issue(str(issueNumber))
            return {"success": True, "data": _map_provider_issue(issue, provider.repo)}
        except Exception:
            logger.exception("GitHub issue operation failed")
            return {"success": False, "error": "GitHub request failed"}

    result = run_gh_command(
        [
            "issue",
            "view",
            str(issueNumber),
            "--json",
            "number,title,body,state,labels,assignees,author,milestone,createdAt,updatedAt,closedAt,comments,url",
        ],
        cwd=str(project_path),
    )
    if not result["success"]:
        return {
            "success": False,
            "error": result.get("error", f"Failed to fetch issue #{issueNumber}"),
        }

    try:
        issue_raw = json.loads(result["output"])
    except json.JSONDecodeError:
        return {"success": False, "error": "Failed to parse issue data"}

    repo_full_name = _get_repo_full_name(str(project_path))
    return {"success": True, "data": _map_gh_issue(issue_raw, repo_full_name)}


@project_router.get("/issues/{issueNumber}/comments")
async def get_project_github_issue_comments(projectId: str, issueNumber: int):
    """Get comments for a GitHub issue."""
    project_path = _resolve_project_path(projectId)
    if not project_path:
        return {"success": False, "error": f"Project {projectId} not found"}

    if _use_provider_api(projectId):
        try:
            provider = _get_project_provider(projectId)
            comments = await _get_provider_issue_comments(provider, issueNumber)
            return {"success": True, "data": comments}
        except Exception:
            logger.exception("GitHub issue operation failed")
            return {"success": False, "error": "GitHub request failed"}

    result = run_gh_command(
        ["issue", "view", str(issueNumber), "--json", "comments"],
        cwd=str(project_path),
    )
    if not result["success"]:
        return {
            "success": False,
            "error": result.get(
                "error", f"Failed to fetch comments for issue #{issueNumber}"
            ),
        }

    try:
        data = json.loads(result["output"])
    except json.JSONDecodeError:
        return {"success": True, "data": []}

    raw_comments = data.get("comments", [])
    comments = []
    for c in raw_comments:
        author = c.get("author", {}) or {}
        comments.append(
            {
                "id": c.get("id", 0),
                "body": c.get("body", ""),
                "user": {
                    "login": author.get("login", "")
                    if isinstance(author, dict)
                    else str(author),
                    "avatar_url": author.get("avatarUrl", "")
                    if isinstance(author, dict)
                    else "",
                },
                "created_at": c.get("createdAt", ""),
                "updated_at": c.get("updatedAt", ""),
            }
        )

    return {"success": True, "data": comments}


@project_router.post(
    "/issues/{issueNumber}/investigate",
    dependencies=[Depends(ProjectAccessChecker("member"))],
)
async def investigate_github_issue(
    projectId: str, issueNumber: int, request: InvestigateRequest
):
    """Investigate an issue using AI (supports GitHub, GitLab, Azure DevOps)."""
    try:
        # Load projects and validate project exists
        from .projects import load_projects

        projects = load_projects()
        if projectId not in projects:
            return {"success": False, "error": f"Project {projectId} not found"}

        project_path = FilePath(projects[projectId]["path"])

        # Provider-aware fetch: GitLab / Azure DevOps / GitHub-with-PAT
        # use the GitProvider abstraction; only gh-CLI-authed GitHub falls
        # through to the legacy `run_gh_command` path below.
        if _use_provider_api(projectId):
            try:
                provider = _get_project_provider(projectId)
                issue_obj = await provider.fetch_issue(str(issueNumber))
                issue_data = {
                    "number": _frontend_issue_number(issue_obj.number),
                    "title": issue_obj.title,
                    "body": issue_obj.body,
                    "state": issue_obj.state,
                    "labels": [{"name": lbl} for lbl in issue_obj.labels],
                    "author": {"login": issue_obj.author},
                    "createdAt": issue_obj.created_at.isoformat()
                    if issue_obj.created_at
                    else None,
                    "updatedAt": issue_obj.updated_at.isoformat()
                    if issue_obj.updated_at
                    else None,
                    "url": issue_obj.url,
                }
                try:
                    all_comments = await _get_provider_issue_comments(
                        provider, issueNumber
                    )
                except Exception:
                    all_comments = []
            except Exception:
                logger.exception("Failed to fetch issue %s", sanitize_log(issueNumber))
                return {
                    "success": False,
                    "error": "Failed to fetch issue",
                }
        else:
            # Fetch issue details using gh CLI
            issue_result = run_gh_command(
                [
                    "issue",
                    "view",
                    str(issueNumber),
                    "--json",
                    "number,title,body,state,labels,author,createdAt,updatedAt,url",
                ],
                cwd=str(project_path),
            )

            if not issue_result["success"]:
                return {
                    "success": False,
                    "error": f"Failed to fetch issue: {issue_result.get('error', 'Unknown error')}",
                }

            try:
                issue_data = json.loads(issue_result["output"])
            except json.JSONDecodeError:
                return {"success": False, "error": "Failed to parse issue data"}

            # Fetch all comments for the issue
            comments_result = run_gh_command(
                ["issue", "view", str(issueNumber), "--json", "comments"],
                cwd=str(project_path),
            )

            all_comments = []
            if comments_result["success"]:
                try:
                    comments_data = json.loads(comments_result["output"])
                    all_comments = comments_data.get("comments", [])
                except json.JSONDecodeError:
                    pass

        # Filter comments if specific IDs were selected
        selected_comments = []
        if request.selectedCommentIds:
            selected_comments = [
                comment
                for comment in all_comments
                if comment.get("id") in request.selectedCommentIds
            ]
        else:
            # If no specific comments selected, include all comments
            selected_comments = all_comments

        # Prepare issue data for analysis
        issue_info = {
            "number": issue_data.get("number"),
            "title": issue_data.get("title"),
            "body": issue_data.get("body"),
            "state": issue_data.get("state"),
            "labels": issue_data.get("labels", []),
            "user": issue_data.get("author", {}),
            "created_at": issue_data.get("createdAt"),
            "updated_at": issue_data.get("updatedAt"),
            "url": issue_data.get("url"),
        }

        # Perform AI analysis
        try:
            analysis_result = await analyze_issue_with_ai(
                issue_info, selected_comments, str(project_path)
            )
            analysis_status = "completed"
            analysis_data = analysis_result
        except Exception as ai_error:
            # If AI analysis fails, still return the issue data
            analysis_status = "failed"
            analysis_data = {
                "error": f"AI analysis failed: {str(ai_error)}",
                "summary": None,
                "issue_type": None,
                "complexity": None,
                "suggestions": [],
                "affected_areas": [],
                "risks": [],
            }

        # Prepare investigation data
        investigation_data = {
            "issue": issue_info,
            "comments": selected_comments,
            "analysis": {"status": analysis_status, **analysis_data},
        }

        return {"success": True, "data": investigation_data}

    except Exception:
        logger.exception("Failed to investigate issue")
        return {"success": False, "error": "Failed to investigate issue"}


@project_router.post(
    "/import",
    dependencies=[Depends(ProjectAccessChecker("member"))],
)
async def import_github_issues(projectId: str, request: ImportIssuesRequest):
    """Import GitHub issues as tasks."""
    project_path = _resolve_project_path(projectId)
    if not project_path:
        return {"success": False, "error": f"Project {projectId} not found"}

    imported = 0
    failed = 0
    issues = []

    for issue_number in request.issueNumbers:
        result = run_gh_command(
            [
                "issue",
                "view",
                str(issue_number),
                "--json",
                "number,title,body,state,labels,author,createdAt,url",
            ],
            cwd=str(project_path),
        )
        if not result["success"]:
            failed += 1
            continue

        try:
            issue_data = json.loads(result["output"])
        except json.JSONDecodeError:
            failed += 1
            continue

        # Create a spec directory for the imported issue
        specs_dir = project_path / ".tfactory" / "specs"
        specs_dir.mkdir(parents=True, exist_ok=True)

        # Determine next spec number
        existing = sorted(specs_dir.iterdir()) if specs_dir.exists() else []
        next_num = 1
        for d in existing:
            if d.is_dir() and d.name[:3].isdigit():
                try:
                    next_num = max(next_num, int(d.name[:3]) + 1)
                except ValueError:
                    pass

        title_slug = (issue_data.get("title", "untitled") or "untitled").lower()
        title_slug = title_slug.replace(" ", "-")[:40]
        # Remove non-alphanumeric chars except hyphens
        title_slug = "".join(c for c in title_slug if c.isalnum() or c == "-")
        spec_name = f"{next_num:03d}-gh{issue_number}-{title_slug}"
        # spec_name is built from request-derived values (issue number / title);
        # confirm it is a single literal path component before it is used to
        # create and write into a directory (py/path-injection).
        spec_dir = specs_dir / safe_component(spec_name)
        spec_dir.mkdir(parents=True, exist_ok=True)

        # Write requirements.json
        labels = issue_data.get("labels", []) or []
        label_names = [
            lbl.get("name", "") if isinstance(lbl, dict) else str(lbl) for lbl in labels
        ]
        requirements = {
            "title": issue_data.get("title", f"GitHub Issue #{issue_number}"),
            "description": issue_data.get("body", ""),
            "source": "github",
            "githubIssue": {
                "number": issue_number,
                "url": issue_data.get("url", ""),
                "state": (issue_data.get("state", "") or "").lower(),
                "labels": label_names,
            },
        }
        (spec_dir / "requirements.json").write_text(json.dumps(requirements, indent=2))

        # Write spec.md
        body = issue_data.get("body", "") or ""
        spec_md = f"# {issue_data.get('title', f'Issue #{issue_number}')}\n\n"
        spec_md += (
            f"**Source:** GitHub Issue [#{issue_number}]({issue_data.get('url', '')})\n"
        )
        if label_names:
            spec_md += f"**Labels:** {', '.join(label_names)}\n"
        spec_md += f"\n## Description\n\n{body}\n"
        (spec_dir / "spec.md").write_text(spec_md)

        imported += 1
        issues.append(
            {
                "number": issue_number,
                "title": issue_data.get("title", ""),
                "specId": spec_name,
            }
        )

    return {
        "success": True,
        "data": {
            "success": True,
            "imported": imported,
            "failed": failed,
            "issues": issues,
        },
    }


@project_router.post(
    "/issues/{issueNumber}/close",
    dependencies=[Depends(ProjectAccessChecker("member"))],
)
async def close_github_issue(projectId: str, issueNumber: int):
    """Close a GitHub issue."""
    project_path = _resolve_project_path(projectId)
    if not project_path:
        return {"success": False, "error": f"Project {projectId} not found"}

    if _use_provider_api(projectId):
        try:
            provider = _get_project_provider(projectId)
            success = await provider.close_issue(str(issueNumber))
            return {"success": success}
        except Exception:
            logger.exception("GitHub issue operation failed")
            return {"success": False, "error": "GitHub request failed"}

    result = run_gh_command(
        ["issue", "close", str(issueNumber)],
        cwd=str(project_path),
    )
    if not result["success"]:
        return {
            "success": False,
            "error": result.get("error", f"Failed to close issue #{issueNumber}"),
        }

    return {"success": True}


@project_router.post(
    "/releases",
    dependencies=[Depends(ProjectAccessChecker("member"))],
)
async def create_github_release(projectId: str, request: CreateReleaseRequest):
    """Create a GitHub release."""
    project_path = _resolve_project_path(projectId)
    if not project_path:
        return {"success": False, "error": f"Project {projectId} not found"}

    # version flows into the gh argv as a positional tag (and --title value);
    # validate it (no leading dash / charset) to prevent option injection
    # (py/command-line-injection). releaseNotes stays a --notes option-value.
    version = _require_safe_gh_ref(request.version, "version")
    args = [
        "release",
        "create",
        version,
        "--title",
        version,
        "--notes",
        request.releaseNotes,
    ]
    if request.draft:
        args.append("--draft")
    if request.prerelease:
        args.append("--prerelease")

    result = run_gh_command(args, cwd=str(project_path))
    if not result["success"]:
        return {
            "success": False,
            "error": result.get("error", "Failed to create release"),
        }

    # gh release create outputs the release URL
    release_url = result.get("output", "")
    return {"success": True, "data": {"url": release_url}}


@router.get("/fork-info")
@guarded_by(require_project_role)
async def get_fork_info(
    project_path: str = Query(..., description="Absolute path to the project"),
    request: Request = None,  # type: ignore[assignment]
    db: AsyncSession = Depends(get_db),  # noqa: B008
):
    """Detect if repo is a fork and return origin + upstream info."""
    # The resolved path is mapped to a registered project and authorized before the gh call.
    project_path = str(canonical_project_path(project_path))
    principal = getattr(request.state, "user", None) if request is not None else None
    db_session = db if isinstance(db, AsyncSession) else None
    await require_project_role(
        principal, project_id_for_path(project_path), "viewer", db_session
    )
    result = run_gh_command(
        ["repo", "view", "--json", "nameWithOwner,parent,isFork,defaultBranchRef"],
        cwd=project_path,
    )
    if not result["success"]:
        return {"success": False, "error": result.get("error")}

    try:
        data = json.loads(result["output"])
    except (json.JSONDecodeError, TypeError):
        return {"success": False, "error": "Failed to parse repository info"}

    info = {
        "isFork": data.get("isFork", False),
        "origin": data.get("nameWithOwner"),
        "defaultBranch": data.get("defaultBranchRef", {}).get("name", "main"),
    }
    if info["isFork"] and data.get("parent"):
        parent = data["parent"]
        info["upstream"] = parent.get("nameWithOwner")
        info["upstreamDefaultBranch"] = parent.get("defaultBranchRef", {}).get(
            "name", "main"
        )

    return {"success": True, "data": info}
