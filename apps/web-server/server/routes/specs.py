"""Generic spec-ingestion route (WS2 / #40) — the portal "New test from spec" door.

``POST /api/specs/ingest`` accepts a raw acceptance-criteria spec (markdown /
Gherkin ``.feature`` / EARS) and creates a TFactory task **without** an AIFactory
branch, delegating to the backend's
``agents.tools_pkg.tools.task_control.create_spec_ingest_workspace``.

Auth is enforced by the global ``TokenAuthMiddleware`` (this is an ``/api/*``
route); no per-route dependency is needed. Errors map to HTTP codes:
``ValueError`` → 400 (unparseable / no criteria), ``FileExistsError`` → 409
(spec_id collision), unknown project → 404.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from collections.abc import Iterator
from itertools import count
from pathlib import Path
from typing import Any

from agents import task_lock
from factory_common.logsafe import sanitize_log
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from server.database.engine import get_db
from server.database.models import OrgMember
from server.error_ref import InputRejectedError, client_error
from server.services.project_workspace_service import (
    GitOperationError,
    _bound_prompt_host,
    _git_askpass_env,
    pod_github_credential,
)

from ._specpath import safe_component
from ._tenancy import resolve_tenant
from .project_authz import (
    check_project_access,
    creator_org,
    guarded_by,
    is_id_shaped,
    is_service_principal,
    project_matches,
    require_project_role,
    resolve_project_id,
)

logger = logging.getLogger(__name__)

# Pin ``agents.planner`` into ``sys.modules`` at startup (this route module is
# imported when the app boots). A request-time *fresh* import
# (``from agents.planner import schedule_planner`` inside
# ``create_spec_ingest_workspace``) was intermittently raising ImportError in
# the long-lived server process — the import resolves cleanly at startup but
# not always mid-request — which silently left every ingested spec at
# status=pending with ``planner_scheduled: false`` (TFactory #347). Importing
# here once, at boot, turns that lazy import into a fast sys.modules cache hit.
# Guarded so a minimal venv without the agent SDK can still load the route.
try:
    import agents.planner  # noqa: F401
except Exception:  # pragma: no cover — SDK-less env: lazy import will report it
    pass

router = APIRouter(prefix="/api/specs", tags=["Spec Ingestion"])


# Provenance labels land in source.json and the completion event: bound and
# keep them to a plain charset (no control chars, quotes or newlines).
_PROVENANCE_RE = r"^[\w.:@/+\- ]+$"


class SpecIngestRequest(BaseModel):
    project_id: str = Field(..., description="Registered project id")
    no_register: bool = False
    spec_id: str = Field(
        ..., min_length=1, description="New task/spec id (workspace dir name)"
    )
    spec_text: str = Field(
        ..., min_length=1, description="Raw markdown / Gherkin / EARS spec"
    )
    format: str | None = Field(
        default=None,
        description="markdown | gherkin | ears (auto-detected when omitted)",
    )
    target_paths: list[str] | None = Field(
        default=None, description="Repo-relative files/modules under test (target-mode)"
    )
    source_branch: str | None = Field(
        default=None,
        description=(
            "AIFactory build branch to fetch + check out into the project workspace "
            "before testing, so tests run against the ACTUAL built code (#96). When "
            "omitted, `ref` (or the remote's default branch) is verified instead."
        ),
    )
    source_sha: str | None = Field(
        default=None,
        description=(
            "Full commit SHA the sender hands over. When the task id is already "
            "known, its run has ended and this commit differs, the run is "
            "replaced and the earlier result is kept as the previous run "
            "(#1952). Otherwise a known task id answers `409`. The code verified "
            "is still the tip of `source_branch` / `ref`."
        ),
    )
    ref: str | None = Field(
        default=None,
        description=(
            "Branch, tag or commit to verify when there is no source_branch "
            "(#1404). TFactory fetches it, resolves it to a commit and verifies a "
            "detached per-run worktree; the shared checkout is never switched. "
            "Defaults to the remote's default branch. A ref that cannot be fetched "
            "fails the run as not_run / environment."
        ),
    )
    contract: dict | None = Field(
        default=None,
        description=(
            "Full signed RFC-0002 Task Contract (the AIFactory implementation_plan). "
            "When present its `tfactory` block (lanes/frameworks/ac_to_code_map) is "
            "the AUTHORITATIVE test profile; persisted to context/task_contract.json. "
            "Absent → tests are inferred from spec_text."
        ),
    )
    signed_contract: dict[str, Any] | None = Field(
        default=None,
        description=(
            "The PFactory-signed contract exactly as signed, before AIFactory's "
            "overlay (#1432). When present its Ed25519 `approval.pubkey_signature` "
            "is verified (`TFACTORY_CONTRACT_SIGNATURE_MODE`) and, if valid, it "
            "replaces `contract` plus the overlay."
        ),
    )
    tenant: str | None = Field(
        default=None,
        description=(
            "Tenant owning this verification spec (#683). Optional, service-local "
            "metadata — NOT part of the drift-gated task-contract schema. AIFactory "
            "stamps it on handoff; when omitted the tenant is resolved from the "
            "X-Tenant-Id header (multi-tenant mode) or falls back to 'default'."
        ),
    )
    git_url: str | None = Field(
        default=None,
        description=(
            "Clone URL of the repo under test. When the project_id is not already "
            "registered, TFactory clones this (at source_branch) and registers it, so "
            "an AIFactory build for a not-yet-known project can still hand off "
            "(no manual pre-registration). Ignored when the project is already known."
        ),
    )
    repo: str | None = Field(
        default=None,
        description=(
            "The task contract's repo reference, optionally provider-qualified "
            "(RFC-0020 3.5): 'owner/repo' | 'gitlab:group/project' | "
            "'azure_devops:org/project/repo'. Recorded on the spec so the Triager's "
            "verdict goes to the right host: a GitHub PR comment or a GitLab merge "
            "request note. For Azure DevOps the report is only written to disk. "
            "Absent means GitHub, which is what it always meant."
        ),
    )
    pr_number: int | None = Field(
        default=None,
        gt=0,
        description=(
            "The PR the build opened (#1574). Recorded in source.json so the "
            "verdict can be posted back without a later attach call."
        ),
    )
    originator: str | None = Field(
        default=None,
        max_length=128,
        pattern=_PROVENANCE_RE,
        description=(
            "Who asked for the work (Factory#1960), as the sending service "
            "recorded it. Stored on the spec and echoed in the completion event."
        ),
    )
    agent_identity: str | None = Field(
        default=None,
        max_length=128,
        pattern=_PROVENANCE_RE,
        description=(
            "The agent identity that built what is verified (Factory#1960), e.g. "
            "'agent:aifactory/<key id>'. Stored on the spec and echoed in the "
            "completion event."
        ),
    )
    correlation_key: str | None = Field(
        default=None,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/#-]{0,127}$",
    )

    @field_validator("correlation_key", mode="before")
    @classmethod
    def _blank_is_none(cls, value: object) -> object:
        # A caller that always sends the field uses "" for "no key" (#1713 review).
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("correlation_key")
    @classmethod
    def _reject_all_digits(cls, value: str | None) -> str | None:
        if value is not None and value.isdigit():
            raise ValueError("correlation_key must not be all digits")
        return value


_GITHUB_SLUG_RE = re.compile(
    r"^(?:https://github\.com/|git@github\.com:)?"
    r"([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)


def _github_slug(value: str | None) -> str | None:
    """``owner/name`` of a GitHub repo given as ``owner/name`` or its https URL.

    ``None`` for anything else (provider-qualified refs, other hosts, ssh URLs).
    """
    match = _GITHUB_SLUG_RE.match((value or "").strip())
    return match.group(1) if match else None


class PrAttachRequest(BaseModel):
    """Attach the PR the AIFactory build opened to an already-ingested spec.

    The verifying handoff is sent BEFORE AIFactory opens the PR, so source.json
    has no `pr_number` and the triager's PR-comment side-effect skips. AIFactory
    calls this the moment the PR opens; the triager's later pr_comment step then
    posts the verdict — or, if verify already finished, we post it now (#964).
    """

    pr_number: int = Field(..., gt=0, description="The opened PR number")
    repo_slug: str | None = Field(
        default=None,
        description=(
            "owner/name of a GitHub PR's repo, or 'gitlab:group/project' of a merge "
            "request."
        ),
    )


async def _clone_and_register_project(  # noqa: PLR0913
    git_url: str,
    *,
    branch: str | None,
    name: str,
    alias: str | None = None,
    org_id: str | None = None,
    service_access: bool = False,
) -> tuple[dict, str]:
    """Clone ``git_url`` (at ``branch``) into the TFactory workspace and register it.

    Returns ``(project_data, project_id)``. Reuses the same clone service
    ``/api/projects`` uses. Private github.com repos use the pod ``GITHUB_TOKEN`` (#1778).
    Idempotent: an existing registration of the cloned path is reused.
    """
    from datetime import datetime
    from pathlib import Path
    from uuid import uuid4

    from server.services.project_workspace_service import (  # noqa: PLC0415
        clone_or_update,
        slug_from_git_url,
        workspace_root,
    )

    from .projects import (
        NAME_HOLDS_ID,
        alias_slugs,
        holds_id,
        load_projects,
        registry_lock,
        save_projects,
        slug_key,
    )

    candidate = (workspace_root() / slug_from_git_url(git_url)).resolve()
    for pdata in load_projects().values():
        if pdata.get("path"):
            owned = Path(pdata["path"]).resolve()  # noqa: ASYNC240
            if (
                candidate == owned
                or candidate in owned.parents
                or owned in candidate.parents
            ) and (
                candidate != owned
                # An unknown id must not land in the project now at this path.
                or (alias and is_id_shaped(alias))
                or (not service_access and pdata.get("org_id") != org_id)
            ):
                raise HTTPException(404, "Project not found")

    cloned = await clone_or_update(
        git_url=git_url, branch=branch, credential=pod_github_credential(git_url)
    )
    path = str(Path(cloned).resolve())

    with registry_lock:
        projects = load_projects()
        for pid, pdata in projects.items():
            if pdata.get("path") == path:
                if not service_access and pdata.get("org_id") != org_id:
                    raise HTTPException(404, "Project not found")
                return pdata, pid  # already registered (e.g. a re-handoff)
        if holds_id(name):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, detail=NAME_HOLDS_ID)
        old_names = alias_slugs(projects)
        # Every id, current name and old name already in use.
        taken = old_names | {
            slug_key(x)
            for k, v in projects.items()
            for x in (k, v.get("name") or Path(v.get("path") or "").name)
        }
        if slug_key(name) in old_names:
            # A fork of a renamed project: suffix rather than refuse the handover.
            name = next(
                c for n in count(2) if slug_key(c := f"{name}-{n}") not in taken
            )
        if alias and (holds_id(alias) or slug_key(alias) in taken):
            alias = None
        now = datetime.now().isoformat()
        pid = str(uuid4())
        pdata: dict = {
            "path": path,
            "name": name,
            "aliases": [alias] if alias else [],
            "created_at": now,
            "updated_at": now,
            "clonedFrom": git_url,
        }
        if org_id:
            pdata["org_id"] = org_id
        if branch:
            pdata["clonedBranch"] = branch
        projects[pid] = pdata
        save_projects(projects)
        return pdata, pid


def _existing_project_dir(configured: str | None) -> str | None:
    """Return ``configured`` iff it is a safe, existing directory, else ``None``.

    Project paths are always persisted absolute + canonical
    (``projects.register`` stores ``str(Path(...).resolve())``). Re-assert that
    invariant before the filesystem touch: reject empty, non-absolute, or
    parent-traversal (``..``) values so a malformed/hostile project ``path`` —
    reachable from the spec-ingest request chain via self-registration — can
    never flow into ``Path.is_dir`` as an uncontrolled path expression.
    """
    from pathlib import Path

    if not configured:
        return None
    candidate = Path(configured)
    if not candidate.is_absolute() or ".." in candidate.parts:
        return None
    return configured if candidate.is_dir() else None


async def _ensure_project_clone(
    entry: dict, resolved_id: str, *, source_branch: str | None
) -> str:
    """Make sure the project's on-disk clone exists, re-cloning if it was recycled.

    A registered project's working tree can vanish out from under TFactory — a
    pod restart on an ephemeral volume, a PVC reset, a manual cleanup — while the
    project DB record persists. The planner then resolves ``project_dir`` to that
    now-missing path and the agent SDK raises "Working directory does not exist",
    surfacing as ``status=planner_failed`` / ``phase=planner_initial_exception``
    before any test lane runs (#539). Self-heal: if the path is gone but we know
    where it came from (``clonedFrom``), re-clone it — idempotent, since the same
    git URL maps to the same workspace slug → same path — and persist. If we
    don't know the origin, fail with a clear 409 rather than a downstream planner
    crash.

    Returns the resolved (possibly re-created) project path.
    """
    from pathlib import Path

    from ..services.project_workspace_service import clone_or_update
    from .projects import load_projects, save_projects

    configured = entry.get("path") or entry.get("root_path")
    existing = _existing_project_dir(configured)
    if existing is not None:
        return existing

    git_url = entry.get("clonedFrom")
    if not git_url:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=(
                f"project {resolved_id!r} working directory is missing "
                f"({configured!r}) and has no clonedFrom origin to restore it "
                "from; re-register the project with a git_url"
            ),
        )

    branch = entry.get("clonedBranch") or source_branch
    cloned = await clone_or_update(
        git_url=git_url, branch=branch, credential=pod_github_credential(git_url)
    )
    path = str(Path(cloned).resolve())

    # Persist the re-materialized path so subsequent reads see a live clone.
    projects = load_projects()
    if resolved_id in projects:
        projects[resolved_id]["path"] = path
        save_projects(projects)
    entry["path"] = path
    return path


def _repo_binding(req: SpecIngestRequest) -> tuple[str, str | None]:
    """``(repo_slug, git_url)`` for a request that lets ``repo`` select the checkout.

    ``repo_slug`` is ``""`` when it does not (#1574): no GitHub ``repo``, or a signed
    contract, which keeps the older meaning (``repo`` is recorded and bound to the
    signature, the registered clone is what runs: AIFactory handoffs). Otherwise
    ``repo``, ``git_url`` and the project's origin must all name one repository, so
    a matching ref can never verify unrelated code.
    """
    slug = _github_slug(req.repo) or ""
    if not slug or req.contract or req.signed_contract:
        return "", req.git_url
    if req.git_url and (_github_slug(req.git_url) or "").lower() != slug.lower():
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, detail="git_url does not match repo"
        )
    return slug, req.git_url or f"https://github.com/{slug}.git"


def _check_origin(entry: dict[str, Any], repo_slug: str) -> None:
    """409 unless the project's recorded origin is ``repo_slug`` (unreadable = no)."""
    origin = entry.get("clonedFrom")
    if (
        repo_slug
        and origin
        and (_github_slug(origin) or "").lower() != repo_slug.lower()
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT, detail="repo does not match project"
        )


async def _clone_named_repo(git_url: str) -> str:
    """Check out the named repo itself (same URL, same dir, idempotent)."""
    from server.services.project_workspace_service import (  # noqa: PLC0415
        clone_or_update,
    )

    cloned = await clone_or_update(
        git_url=git_url,
        branch=None,
        credential=pod_github_credential(git_url),
    )
    return str(cloned.resolve())


def _pod_git_auth(
    git_url: str | None,
) -> contextlib.AbstractContextManager[dict[str, str]]:
    url = git_url or ""
    cred = pod_github_credential(url)
    if cred is None:
        return contextlib.nullcontext({})
    return _git_askpass_env(*cred, host=_bound_prompt_host(url, cred[0]))


async def _live_work(
    spec_dir: Path, project_root: str, git_env: dict[str, str]
) -> str | None:
    """Why the existing run may still be working, or None. Call under the task lock.

    The check is the delete route's (#1942), so there is one list of live work.
    """
    from agents.tools_pkg.tools.task_control import _recover  # noqa: PLC0415

    from .tasks import _refuse_delete_of_live_task  # noqa: PLC0415

    # An interrupted replacement holds the old worker_ref aside: put it back first.
    _recover(spec_dir, project_root, git_env)
    if not await asyncio.to_thread(spec_dir.exists):
        return None
    try:
        await _refuse_delete_of_live_task(
            spec_dir, f"{spec_dir.parents[1].name}:{spec_dir.name}"
        )
    except HTTPException:
        # The create decides: a repeat of a known commit is still "exists".
        return (
            "the named commit was not tested: the earlier run may still be "
            "working, or cannot be checked; nothing was changed, send the commit "
            "again later"
        )
    return None


@router.post(
    "/ingest", summary="Create a TFactory task from a raw spec (no AIFactory branch)"
)
@guarded_by(require_project_role, creator_org)
async def ingest_spec(  # noqa: PLR0912,PLR0915 - handoff stages share authorization
    req: SpecIngestRequest,
    x_tenant_id: str | None = Header(default=None, alias="X-Tenant-Id"),
    request: Request = None,  # type: ignore[assignment]  # None only on direct calls
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> dict:
    # Imported lazily so the route module loads even in environments where the
    # backend package isn't importable until runtime path setup.
    from agents.tools_pkg.tools.task_control import (
        HandoverNotTestedError,
        create_spec_ingest_workspace,
    )

    # Resolve the project from the web-server's project store (the same source
    # /api/projects uses), by id OR name. The agent-tools file store
    # (~/.tfactory/projects.json) can be empty/diverged from this one, which
    # 404'd every AIFactory→TFactory handoff (#517). AIFactory sends the project
    # *name*; accept either.
    from .projects import load_projects

    principal = getattr(request.state, "user", None) if request is not None else None
    db_session = db if isinstance(db, AsyncSession) else None
    projects = load_projects()  # {id: project_data}
    # Shared by several projects: refuse before any clone or registration.
    if len(project_matches(req.project_id, projects)) > 1:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Project not found")
    resolved_id = resolve_project_id(req.project_id) or req.project_id
    entry = projects.get(resolved_id)
    if entry is not None and request is not None:
        await require_project_role(principal, resolved_id, "member", db_session)
    if entry is None and req.no_register:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Project not found")
    repo_slug, git_url = _repo_binding(req)
    self_registered = False
    try:
        if entry is None and git_url:
            # Self-materializing handoff (RFC-0007 / PARR seam): the project isn't
            # pre-registered, but the payload carries a clone URL — clone it (at
            # the build branch) and register it, reusing the same clone path
            # /api/projects uses. This makes the AIFactory->TFactory handoff work
            # for ANY built project without manual pre-registration.
            org_id = (
                await creator_org(principal, db_session, allow_task_write=True)
                if request is not None and db_session is not None
                else None
            )  # #1036
            if request is not None and not is_service_principal(principal):
                from pathlib import Path  # noqa: PLC0415

                from server.services.project_workspace_service import (  # noqa: PLC0415
                    slug_from_git_url,
                    workspace_root,
                )

                candidate = (workspace_root() / slug_from_git_url(git_url)).resolve()
                for pid, pdata in projects.items():
                    if (
                        pdata.get("path") and Path(pdata["path"]).resolve() == candidate  # noqa: ASYNC240
                    ):
                        access = await require_project_role(
                            principal, pid, "member", db_session
                        )
                        org_id = access.org_id
                        break
            if request is not None and not is_service_principal(principal):
                membership = None
                if (
                    org_id
                    and db_session is not None
                    and isinstance(principal, dict)
                    and principal.get("id")
                ):
                    membership = (
                        await db_session.execute(
                            select(OrgMember).where(
                                OrgMember.org_id == org_id,
                                OrgMember.user_id == principal["id"],
                            )
                        )
                    ).scalar_one_or_none()
                if not (
                    isinstance(principal, dict)
                    and principal.get("api_key_id")
                    and "task:write" in (principal.get("scopes") or ())
                ):
                    check_project_access(
                        principal,
                        {"id": req.project_id, "org_id": org_id},
                        membership,
                        "member",
                    )
            from .projects import repo_basename  # noqa: PLC0415

            entry, resolved_id = await _clone_and_register_project(
                git_url,
                branch=req.source_branch,
                name=repo_basename(git_url),
                alias=req.project_id,
                org_id=org_id,
                service_access=is_service_principal(principal),
            )
            self_registered = True
        if entry is None:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                detail="Project not found",
            )
        _check_origin(entry, repo_slug)
        if repo_slug and git_url and not self_registered:
            # The registered path may be another pod's workspace.
            project_root = await _clone_named_repo(git_url)
        else:
            # The project is registered, but its on-disk clone may have been
            # recycled (pod/PVC restart) — re-materialize it before the planner
            # resolves it as a working dir, or it fails (#539).
            project_root = await _ensure_project_clone(
                entry, resolved_id, source_branch=req.source_branch
            )
    except GitOperationError as exc:
        # Fixed message: git's stderr can carry the remote URL and credentials.
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY,
            detail=client_error(logger, "could not clone repository", exc),
        ) from exc

    # Only a checkout whose origin we just set from the validated URL may get the
    # token: a registered project's own directory has an origin we did not check.
    cluster_clone = bool(repo_slug or self_registered)
    # The per-spec fetch runs after clone_or_update dropped its askpass helper;
    # give it the same credential, via env only (never argv or git config).
    git_auth = _pod_git_auth(git_url) if cluster_clone else contextlib.nullcontext({})

    # Both ids become path segments under workspaces/<project_id>/specs/<spec_id>
    # inside create_spec_ingest_workspace; they originate from the request body,
    # so reject path traversal before they reach the filesystem (py/path-injection).
    safe_project_id = safe_component(resolved_id)
    safe_spec_id = safe_component(req.spec_id)

    # Only a request that names a commit can replace a run (#1952). The lock is
    # held from the live-work check to the end of the create, so no dispatch or
    # rerun starts in between.
    spec_dir = None
    spec_lock: contextlib.AbstractContextManager[None] = contextlib.nullcontext()
    if req.source_sha:
        from agents.handback.rerun import spec_dir_for  # noqa: PLC0415

        spec_dir = spec_dir_for(safe_project_id, safe_spec_id)
        spec_lock = task_lock.task_lock(spec_dir)

    try:
        with git_auth as git_env, spec_lock:
            live_work = None
            if spec_dir:
                live_work = await _live_work(spec_dir, project_root, git_env)
            result = create_spec_ingest_workspace(
                project_id=safe_project_id,
                spec_id=safe_spec_id,
                spec_text=req.spec_text,
                fmt=req.format,
                target_paths=req.target_paths or [],
                project_root=project_root,
                contract=req.contract,
                source_branch=req.source_branch,
                ref=req.ref,
                tenant=resolve_tenant(x_tenant_id, req.tenant),
                repo_ref=repo_slug or req.repo,
                signed_contract=req.signed_contract,
                clone_url=entry.get("clonedFrom") or git_url,
                # Without either, ``git_url`` is only what the caller named.
                clone_url_cloned=cluster_clone or bool(entry.get("clonedFrom")),
                originator=req.originator,
                agent_identity=req.agent_identity,
                pr_number=req.pr_number,
                correlation_key=req.correlation_key,
                git_env=git_env,
                requested_sha=req.source_sha,
                live_work=live_work,
                locked=spec_dir is not None,
            )
        if spec_dir and result["status"] == "failed":
            from agents.workspace_status import notify_terminal  # noqa: PLC0415

            notify_terminal(spec_dir)  # the lock is released
    except HandoverNotTestedError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=exc.detail) from exc
    except task_lock.TaskBusyError as exc:
        # Its message holds the caller's spec id and no server path.
        raise HTTPException(status.HTTP_409_CONFLICT, detail=exc.detail) from exc
    except FileExistsError as exc:
        # The message names spec_dir's server-side path -- redact rather than
        # mark: unlike VisualBaselineError/provider_runtime's KeyError above,
        # this one has not been verified never to reveal server topology.
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            detail=client_error(logger, "spec already exists", exc),
        ) from exc
    except ValueError as exc:
        # create_spec_ingest_workspace's ValueError is developer-written about
        # the caller's own spec_text/fmt -- verified: every raise site it can
        # reach (SpecSourceError's 4 sites in spec_sources.py, stdlib
        # ValueError from an unrecognised SpecFormat) is safe text about the
        # caller's own input, and task_control.py no longer interpolates an
        # inner exception into it (#718 fixed that at the source instead of
        # here). Marked, not redacted, so a caller who sent an unparseable
        # spec still gets the fixable "no acceptance criteria" / "could not
        # parse" detail rather than a bare reference id. The #1427 contract
        # schema gate also raises here (field paths and validator names from
        # the caller's own contract).
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail=client_error(
                logger, "could not ingest spec", InputRejectedError(exc.args[0])
            ),
        ) from exc

    return {
        "task_id": req.spec_id,
        "project_id": req.project_id,
        **result,
        "workspace_project_id": safe_project_id,
        "tree": "cluster_clone" if cluster_clone else "local",
    }


async def _bound_repo(resolved_id: str) -> str | None:
    """The GitHub repository the project is registered with, if it has one."""
    import asyncio  # noqa: PLC0415

    from .github import _get_repo_full_name  # noqa: PLC0415
    from .projects import load_projects  # noqa: PLC0415

    entry = load_projects().get(resolved_id)
    bound_repo = _github_slug(entry.get("clonedFrom")) if entry else None
    if not bound_repo and entry and entry.get("path"):
        bound_repo = await asyncio.to_thread(_get_repo_full_name, entry["path"])
    return bound_repo


# A plain ASCII host name: no "%", no look-alike letters, no trailing dot.
_PLAIN_HOST_RE = re.compile(r"[a-z0-9_-]+(\.[a-z0-9_-]+)*")


def _gitlab_identity(resolved_id: str, slug: str | None) -> tuple[str, str, str] | None:
    """What ingest must have recorded for a ``gitlab:`` slug; None for a GitHub one.

    404 unless the project's clone URL names that path; 422 for any other prefix.
    Only the registration counts: never the request, never the checkout's config.
    """
    from agents.source_identity import normalize_remote  # noqa: PLC0415
    from repo_ref import parse_repo_ref  # noqa: PLC0415

    from .projects import load_projects  # noqa: PLC0415

    ref = parse_repo_ref(slug)
    # A GitHub owner/name never holds a colon: one left over is an unknown prefix.
    if not ref or (ref[0] == "github" and ":" not in ref[1]):
        return None
    provider, path = ref
    if provider != "gitlab":
        raise HTTPException(422, "use owner/name or gitlab:group/project")
    entry = load_projects().get(resolved_id) or {}
    origin = normalize_remote(entry.get("clonedFrom")) or ""
    host, _, bound = origin.partition("/")
    name = host.partition(":")[0]  # without the port
    # A local path has no host. A GitHub clone is not a GitLab project.
    github = f".{name}".endswith(".github.com")
    if not _PLAIN_HOST_RE.fullmatch(name) or github or bound != path:
        raise HTTPException(404, "Project not found")
    return "gitlab", path, origin


def _require_ingested_as(
    gitlab: tuple[str, str, str] | None, source: dict[str, object]
) -> None:
    """409 unless ingest recorded this provider, path and host (None: GitHub).

    A task with no record has none of them, so it is refused too.
    """
    recorded = tuple(source.get(k) for k in ("provider", "repo_slug", "origin"))
    if gitlab and recorded != gitlab:
        raise HTTPException(
            status.HTTP_409_CONFLICT, detail="identity_mismatch: repo_slug"
        )


@contextlib.contextmanager
def _writing(spec_dir: Path) -> Iterator[None]:
    """The task's writer lock, answering 409 when it cannot be taken."""
    try:
        with task_lock.writer_lock(spec_dir):
            yield
    except task_lock.TaskBusyError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, detail=exc.detail) from exc


@router.post(
    "/{project_id}/{spec_id}/pr",
    summary="Attach the opened PR to an ingested spec so the verdict posts back",
)
@guarded_by(require_project_role)
async def attach_pr(  # noqa: PLR0915 - refusals precede the writes they guard
    project_id: str,
    spec_id: str,
    req: PrAttachRequest,
    request: Request = None,  # type: ignore[assignment]
    db: AsyncSession = Depends(get_db),  # noqa: B008
) -> dict:
    """Record `pr_number`/`repo_slug` on an ingested spec's source.json (#964).

    The verifying handoff is sent before the PR exists, so this back-fills the
    PR onto source.json; the triager's later pr_comment step reads it. If verify
    already finished (status triaged), post the stored report immediately.
    """
    import json

    # PLC0415: lazy imports, like the GitHub branch.
    from agents import source_identity  # noqa: PLC0415
    from agents.tools_pkg.tools.task_control import _spec_dir
    from repo_ref import is_github  # noqa: PLC0415

    # Same name-or-id resolution the ingest route uses (AIFactory sends the name).
    resolved_id = resolve_project_id(project_id)
    if request is not None:
        principal = getattr(request.state, "user", None)
        db_session = db if isinstance(db, AsyncSession) else None
        await require_project_role(principal, resolved_id, "member", db_session)
    resolved_id = resolved_id or project_id
    gitlab = _gitlab_identity(resolved_id, req.repo_slug)
    if req.repo_slug and not gitlab:
        from .projects import load_projects  # noqa: PLC0415

        entry = load_projects().get(resolved_id)
        if (
            entry
            and entry.get("clonedFrom")
            and (_github_slug(entry["clonedFrom"]) or "").lower()
            != req.repo_slug.lower()
        ):
            raise HTTPException(404, "Project not found")
    spec_dir = _spec_dir(safe_component(resolved_id), safe_component(spec_id))
    source_path = spec_dir / "context" / "source.json"
    if not source_path.exists():
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            detail=f"no ingested spec {spec_id!r} for project {project_id!r}",
        )

    # May run `gh`, so asked before the lock is taken.
    bound_repo = (
        await _bound_repo(resolved_id) if request is not None and not gitlab else None
    )
    with _writing(spec_dir):
        if not source_path.exists():  # deleted meanwhile
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                detail=f"no ingested spec {spec_id!r} for project {project_id!r}",
            )
        try:
            source_identity.check(spec_dir)
        except source_identity.IdentityMismatchError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, detail=exc.detail) from exc
        source = source_identity.load(spec_dir)
        recorded = str(source.get("repo_slug") or "")
        # The recorded slug, else the repository `origin` names: the project's
        # registration can change after ingest, so it alone cannot fill an empty slug.
        # A record with neither refuses the fill; only a task with no record skips this.
        _require_ingested_as(gitlab, source)
        if (
            req.repo_slug
            and not gitlab
            and not source.get("identity_missing")
            and (source_identity.comment_repo(source) or "").lower()
            != req.repo_slug.lower()
        ):
            raise HTTPException(
                status.HTTP_409_CONFLICT, detail="identity_mismatch: repo_slug"
            )
        repo_slug = req.repo_slug or recorded
        if (
            not gitlab
            and repo_slug
            and request is not None
            and (bound_repo or "").lower() != str(repo_slug).lower()
        ):
            raise HTTPException(404, "Project not found")
        fill = {"repo_slug": req.repo_slug} if req.repo_slug and not recorded else {}
        try:
            source_identity.update(spec_dir, fill, {"pr_number": req.pr_number})
        except source_identity.IdentityMismatchError as exc:
            raise HTTPException(status.HTTP_409_CONFLICT, detail=exc.detail) from exc
    # The request's repo, else the recorded one; never one only the file names.
    target = req.repo_slug or source_identity.comment_repo(source)

    # If verify already reached a terminal triaged state, its pr_comment step has
    # already run (and skipped for lack of a PR number, leaving the body on disk).
    # Post it now rather than waiting for a re-run.
    posted: dict[str, object] | None = None
    try:
        status_path = spec_dir / "status.json"
        st = json.loads(status_path.read_text()) if status_path.exists() else {}
        body_path = spec_dir / "findings" / "pr_comment_body.md"
        ready = st.get("status") in {"triaged", "triaged_empty"} and body_path.exists()
        if ready and source.get("provider") == "gitlab":
            from agents.triager import _pr_comment_dry_run  # noqa: PLC0415
            from tools.mr_comment import post_mr_comment  # noqa: PLC0415

            summary = await post_mr_comment(
                source,
                req.pr_number,
                body_path.read_text(),
                dry_run=_pr_comment_dry_run(),
            )
            posted = {"ok": False, **summary}
        elif ready and target and is_github(source.get("provider")):
            from agents.triager import _pr_comment_dry_run
            from tools.pr_comment import PRCommentRequest, post_pr_comment

            result = post_pr_comment(
                PRCommentRequest(
                    repo_dir=spec_dir,
                    pr_number=req.pr_number,
                    body=body_path.read_text(),
                    repo_slug=target,
                ),
                dry_run=_pr_comment_dry_run(),
            )
            posted = {"ok": result.ok, "dry_run": result.dry_run}
    except Exception:  # noqa: BLE001 — best-effort; source.json is the record
        logger.exception(
            "attach_pr: failed to post pending PR comment for %s/%s",
            sanitize_log(project_id),
            sanitize_log(spec_id),
        )
        posted = {"ok": False, "error": "failed to post PR comment"}

    return {"attached": True, "pr_number": req.pr_number, "posted": posted}
