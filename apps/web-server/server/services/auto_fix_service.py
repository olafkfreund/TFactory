"""Auto-Fix service — polls a project's issue provider, imports new
issues as specs, and starts the agent on each one.

Multi-provider: works against any of GitHub, GitLab, or Azure DevOps
via the existing ``GitProvider`` abstraction at
``apps/backend/runners/github/providers/``.  The provider is selected
by the project's ``settings.gitProvider`` field (same selection logic
the existing routes use — see ``routes/github.py::_get_project_provider``).

This service backs:
  - ``GET  /api/projects/{id}/auto-fix/config``       — load config
  - ``PUT  /api/projects/{id}/auto-fix/config``       — save config
  - ``GET  /api/projects/{id}/auto-fix/queue``        — list queue items
  - ``POST /api/projects/{id}/auto-fix/check-new``    — manual poll
  - ``POST /api/projects/{id}/auto-fix/{N}/start``    — single-issue start

The corresponding frontend hook ``useAutoFix.ts`` polls
``check-new`` every 5 minutes when the toggle is enabled.  Each new
issue found becomes a spec + an active agent run.

Queue state is persisted alongside the project in ``projects.json``
under ``settings.autoFix.queue`` (simple JSON list; a real db would be
overkill for the demo workflow this powers).
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import re
import sys
from collections.abc import Iterator
from datetime import UTC, datetime, timezone
from pathlib import Path
from typing import Any

from factory_common.logsafe import sanitize_log

from server.config import get_settings
from server.services.delegation_runner import HANDOVER_MARKER, _hand_over_claim
from server.services.git_base_url import safe_git_base_url

logger = logging.getLogger(__name__)


# Ensure ``apps/backend`` is on sys.path so ``from runners.github.providers ...``
# imports resolve.  This must happen at module load time — before any function
# that uses ``IssueFilters`` etc. is called.  Mirrors the same trick that
# ``routes/github.py::_get_project_provider`` uses.
_BACKEND_PATH = Path(__file__).resolve().parents[3] / "backend"
if str(_BACKEND_PATH) not in sys.path:
    sys.path.insert(0, str(_BACKEND_PATH))


# Default AutoFixConfig — matches the AutoFixConfig type at
# apps/frontend-web/src/shared/types/github-api.ts:21
DEFAULT_AUTO_FIX_CONFIG: dict[str, Any] = {
    "enabled": False,
    "labels": [],
    "requireHumanApproval": False,
    "botToken": "",
    "model": "sonnet",
    "thinkingLevel": "none",
}


# This fork has no coder agent (#1114): without delegation a start cannot work.
NO_DELEGATION = (
    "TFactory does not implement issues itself, so Auto-Fix needs delegation. "
    "GitHub: turn on 'Delegate coding to Copilot' in the project settings. "
    "Nothing was started."
)
# For an entry an earlier start left behind: that one did write a spec.
OLD_BUILDING = (
    "An earlier start failed because nothing could do the work. "
    "On GitHub, turn on delegation if it is off, then retry."
)


IMPORT_FAILED = "The issue could not be imported; the server log has the cause."
DELEGATION_FAILED = "Delegation failed; the server log has the cause."


class NoDelegationError(Exception):
    """Auto-Fix refused a start that has nothing to do the work (#1960)."""


RUNNING = "Auto-Fix is already running for this issue."
TASK_BUSY = "The task of this issue is already starting or running."
HANDED_OVER = (
    "Already delegated, or that could not be confirmed: check the issue. "
    "Nothing was started."
)
# Queue states after a delegation went through: starting again would pay twice.
# "declined" is not one: that agent delivered nothing, so it may be asked again.
HANDED_OVER_STATUSES = ("delegated", "in_review", "completed")


class AlreadyStartedError(Exception):
    """Auto-Fix refused a second start for one issue (#1960)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def get_config(project_id: str) -> dict[str, Any] | None:
    """Return the project's AutoFixConfig, or None if the project doesn't exist."""
    from ..routes.projects import load_projects

    projects = load_projects()
    if project_id not in projects:
        return None
    project = projects[project_id]
    settings = project.get("settings") or {}
    cfg = settings.get("autoFix") or {}
    # Layer defaults so old projects with partial state still answer the contract
    return {
        **DEFAULT_AUTO_FIX_CONFIG,
        **cfg,
        "queue": settings.get("autoFix", {}).get("queue", []),
    }


def save_config(project_id: str, config: dict[str, Any]) -> bool:
    """Persist the config into projects.json under settings.autoFix."""
    from ..routes.projects import load_projects, save_projects

    projects = load_projects()
    if project_id not in projects:
        return False

    project = projects[project_id]
    settings = project.setdefault("settings", {})
    existing_queue = (settings.get("autoFix") or {}).get("queue", [])
    settings["autoFix"] = {
        **DEFAULT_AUTO_FIX_CONFIG,
        **config,
        # Preserve queue across config updates
        "queue": existing_queue,
    }
    save_projects(projects)
    return True


def get_queue(project_id: str) -> list[dict[str, Any]]:
    """Return the auto-fix queue (list of ``AutoFixQueueItem``)."""
    from ..routes.projects import load_projects

    projects = load_projects()
    if project_id not in projects:
        return []
    settings = projects[project_id].get("settings") or {}
    queue = (settings.get("autoFix") or {}).get("queue", [])
    # Old polls stored the number as text; the page and the upsert compare ints.
    queue = [
        {**item, "issueNumber": int(item["issueNumber"])}
        if str(item.get("issueNumber")).isdigit()
        else item
        for item in queue
    ]
    # Only a start that could not work wrote "building" (#1960): show it as
    # failed, so the page offers a retry instead of waiting for nobody.
    return [
        {**item, "status": "failed", "error": OLD_BUILDING}
        if item.get("status") == "building"
        else item
        for item in queue
    ]


def _set_queue(project_id: str, queue: list[dict[str, Any]]) -> None:
    """Replace the queue in projects.json."""
    from ..routes.projects import load_projects, save_projects

    projects = load_projects()
    if project_id not in projects:
        return
    settings = projects[project_id].setdefault("settings", {})
    auto_fix = settings.setdefault("autoFix", dict(DEFAULT_AUTO_FIX_CONFIG))
    auto_fix["queue"] = queue
    save_projects(projects)


def _same_issue(entry: dict[str, Any], number: int, repo: str) -> bool:
    """A blank repo means auto-detected, so it matches any: never pay twice."""
    other = entry.get("repo", "")
    return entry["issueNumber"] == number and (other == repo or not (other and repo))


def _upsert_queue_item(project_id: str, item: dict[str, Any]) -> None:
    """Add or update the queue item of one issue."""
    queue = get_queue(project_id)
    found = False
    for i, existing in enumerate(queue):
        if _same_issue(existing, item["issueNumber"], item.get("repo", "")):
            queue[i] = item
            found = True
            break
    if not found:
        queue.append(item)
    _set_queue(project_id, queue)


def _spec_statuses(project_id: str, spec_id: str) -> set[Any]:
    return {
        item.get("status")
        for item in get_queue(project_id)
        if item.get("specId") == spec_id
    }


def is_handed_over(project_id: str, spec_dir: Path) -> bool:
    """Whether a coding agent has, or may have, this task (#1973)."""
    statuses = _spec_statuses(project_id, spec_dir.name)
    # The queue covers what Auto-Fix delegated before there was a marker.
    return (spec_dir / HANDOVER_MARKER).exists() or not statuses.isdisjoint(
        HANDED_OVER_STATUSES
    )


def release_unconfirmed_hand_over(project_id: str, spec_dir: Path) -> None:
    """Recover's way back; refuses a hand-over the provider accepted (#1973)."""
    marker = spec_dir / HANDOVER_MARKER
    try:
        # Only a marker that says it is unconfirmed is released, not an unreadable one.
        released = json.loads(marker.read_text()).get("state") == "claimed"
    except FileNotFoundError:
        released = True
    except (OSError, ValueError, AttributeError):
        released = False
    statuses = _spec_statuses(project_id, spec_dir.name)
    if not released or not statuses.isdisjoint(HANDED_OVER_STATUSES):
        raise AlreadyStartedError(HANDED_OVER)
    marker.unlink(missing_ok=True)


def update_queue_item(project_id: str, spec_id: str, **fields: Any) -> None:
    """Change the queue item of an Auto-Fix task; other tasks have none."""
    for item in get_queue(project_id):
        if item.get("specId") == spec_id:
            now = datetime.now(UTC).isoformat()
            changed = {**item, "updatedAt": now, **fields}
            if changed["status"] != "failed":
                changed.pop("error", None)
            _upsert_queue_item(project_id, changed)
            return


def issue_handed_over_elsewhere(project_id: str, spec_id: str, number: int) -> bool:
    """Whether a coding agent has this issue through another task (#1981)."""
    from server.routes.projects import load_projects  # noqa: PLC0415 - cycle

    project = load_projects().get(project_id, {})
    repo = (project.get("settings") or {}).get("gitRepo", "")
    others = [i for i in get_queue(project_id) if i.get("specId") != spec_id]
    if any(
        _same_issue(item, number, repo) and item.get("status") in HANDED_OVER_STATUSES
        for item in others
    ):
        return True
    # An unconfirmed hand-over, or one cut short, is only in the task's marker.
    other_repo = {i.get("specId") for i in others if not _same_issue(i, number, repo)}
    specs = Path(project.get("path", "")) / ".tfactory" / "specs"
    return any(
        marker.parent.name not in {spec_id, *other_repo}
        and _marker_issue(marker) == number
        for marker in specs.glob(f"*/{HANDOVER_MARKER}")
    )


def _marker_issue(marker: Path) -> Any:
    try:
        return json.loads(marker.read_text()).get("issueNumber")
    except (OSError, ValueError, AttributeError):
        return None  # unreadable: it still blocks its own task


def record_delegated(
    project_id: str, spec_id: str, issue_number: int, delegated_at: str
) -> None:
    """The one queue record the follower reads; Start's task has none yet (#1981)."""
    from server.routes.projects import load_projects  # noqa: PLC0415 - cycle

    if _spec_statuses(project_id, spec_id):
        update_queue_item(
            project_id, spec_id, status="delegated", delegatedAt=delegated_at
        )
        return
    settings = load_projects().get(project_id, {}).get("settings") or {}
    _upsert_queue_item(
        project_id,
        {
            "issueNumber": issue_number,
            "repo": settings.get("gitRepo", ""),
            "status": "delegated",
            "specId": spec_id,
            "createdAt": delegated_at,
            "updatedAt": delegated_at,
            "delegatedAt": delegated_at,
        },
    )


def _existing_issue_numbers(project_path: Path) -> set[str]:
    """Scan ``.tfactory/specs/`` for already-imported issue numbers.

    Spec dirs follow the pattern ``NNN-gh{ISSUE}-{slug}`` where ISSUE
    is the integer issue/MR/work-item number from the source provider.
    Other specs have no such marker; their number is in ``requirements.json``
    (``metadata`` or ``githubIssue``).
    """
    specs_dir = project_path / ".tfactory" / "specs"
    if not specs_dir.exists():
        return set()
    out: set[str] = set()
    for d in specs_dir.iterdir():
        if not d.is_dir():
            continue
        # Missed here, an issue already started is paid for twice (#1948).
        req: Any = {}
        with contextlib.suppress(OSError, ValueError):
            req = json.loads((d / "requirements.json").read_text())
        for block, key in (
            ("metadata", "githubIssueNumber"),  # POST /tasks
            ("githubIssue", "number"),  # import
        ):
            with contextlib.suppress(KeyError, TypeError, ValueError):
                out.add(str(int(str(req[block][key]))))
        # Anchored: a slug may hold "-gh2-" too. gh=github, mr=gitlab, wi=ado.
        if marker := re.match(r"\d+-(?:gh|mr|wi)(\d+)(?:-|$)", d.name):
            out.add(str(int(marker[1])))  # decimal form, matches IssueData.number
    return out


def _next_spec_id(project_path: Path) -> int:
    """Return the next NNN to use for a new spec dir."""
    specs_dir = project_path / ".tfactory" / "specs"
    if not specs_dir.exists():
        return 1
    nxt = 1
    for d in specs_dir.iterdir():
        if d.is_dir() and d.name[:3].isdigit():
            try:
                nxt = max(nxt, int(d.name[:3]) + 1)
            except ValueError:
                pass
    return nxt


def _slug(title: str) -> str:
    """Lowercase, hyphenated, alnum-only, 40 chars max."""
    s = (title or "untitled").lower().replace(" ", "-")[:40]
    return "".join(c for c in s if c.isalnum() or c == "-") or "untitled"


def _provider_for(project_id: str):
    """Return the project's configured ``GitProvider`` instance.

    Reuses the same selection logic the existing routes use.  Raises
    ``ValueError`` if the project doesn't exist.
    """
    from ..routes.projects import load_projects

    projects = load_projects()
    if project_id not in projects:
        raise ValueError(f"Project {project_id} not found")
    project = projects[project_id]
    settings = project.get("settings") or {}
    provider_type_str = (settings.get("gitProvider") or "github").lower()
    project_path = project.get("path", "")

    from runners.github.providers.factory import get_provider
    from runners.github.providers.protocol import ProviderType

    token = settings.get("gitToken")
    # Same guard as routes/github.py -- imported rather than re-implemented so
    # the two readers of gitBaseUrl cannot drift apart (#1110).
    base_url = safe_git_base_url(settings.get("gitBaseUrl"))
    org = settings.get("gitOrg")
    proj_name = settings.get("gitProject")
    repo_name = settings.get("gitRepo")

    # Best-effort repo auto-detection — match the existing routes/github.py logic
    if not repo_name:
        try:
            from ..routes.github import _get_repo_full_name

            repo_name = _get_repo_full_name(project_path) or ""
        except Exception:
            repo_name = ""

    if provider_type_str == "gitlab":
        kwargs: dict[str, Any] = {}
        if token:
            kwargs["_token"] = token
        if base_url:
            kwargs["_base_url"] = base_url
        if project_path:
            kwargs["_project_dir"] = project_path
        return get_provider(ProviderType.GITLAB, repo=repo_name, **kwargs)

    if provider_type_str == "azure_devops":
        kwargs = {}
        if token:
            kwargs["_pat"] = token
        if org:
            kwargs["_organization"] = org
        if proj_name:
            kwargs["_project"] = proj_name
        return get_provider(ProviderType.AZURE_DEVOPS, repo=repo_name, **kwargs)

    # Default: GitHub. The key is `token`, not `_token`: the factory selects the
    # REST provider on the PRESENCE of `token`, and the gh-CLI GitHubProvider has
    # no `_token` field — so `_token` both failed to select the REST provider and
    # raised TypeError (#829).
    kwargs = {}
    if token:
        kwargs["token"] = token
    if project_path:
        kwargs["_project_dir"] = project_path
    return get_provider(ProviderType.GITHUB, repo=repo_name, **kwargs)


def _issue_prefix_for(provider_type: str) -> str:
    """Choose the spec-name prefix that signals which provider an issue came from."""
    pt = (provider_type or "github").lower()
    if pt == "gitlab":
        return "mr"
    if pt == "azure_devops":
        return "wi"
    return "gh"


def _write_spec_dir(
    project_path: Path,
    issue: dict[str, Any],
    provider_type: str,
    *,
    delegate_by_default: bool = False,
) -> str:
    """Create ``.tfactory/specs/NNN-{prefix}{N}-{slug}/`` with
    requirements.json + spec.md.  Returns the spec id (dir name).

    Provider-agnostic — works for any ``IssueData``-shaped dict.

    Args:
        delegate_by_default: When True (project setting ``delegateByDefault``
            is on AND ``gitProvider == "github"``), the freshly-written
            ``requirements.json`` carries ``metadata.enableDelegation = true``
            so the subsequent ``start_auto_fix`` call takes the delegation
            branch. Closes gap #2 from issue #144.
    """
    specs_dir = project_path / ".tfactory" / "specs"
    specs_dir.mkdir(parents=True, exist_ok=True)

    # Spec dir names are integer-keyed until a column migration (Factory#3774):
    # a non-numeric key raises ValueError here.
    issue_number = int(issue["number"])
    title = issue.get("title", f"Issue #{issue_number}")
    body = issue.get("body", "") or ""
    labels = issue.get("labels", []) or []
    url = issue.get("url", "")

    prefix = _issue_prefix_for(provider_type)
    spec_name = (
        f"{_next_spec_id(project_path):03d}-{prefix}{issue_number}-{_slug(title)}"
    )
    spec_dir = specs_dir / spec_name
    spec_dir.mkdir(parents=True, exist_ok=True)

    requirements: dict[str, Any] = {
        "title": title,
        "description": body,
        "source": provider_type,
        "issue": {
            "number": issue_number,
            "url": url,
            "state": (issue.get("state") or "").lower(),
            "labels": labels,
        },
    }
    if delegate_by_default:
        # Note also the issue number under metadata so the wizard task-start
        # path (which doesn't have an explicit issue_number param) can find
        # it via task_metadata.githubIssueNumber.
        requirements["metadata"] = {
            "enableDelegation": True,
            "githubIssueNumber": issue_number,
        }
    (spec_dir / "requirements.json").write_text(json.dumps(requirements, indent=2))

    spec_md = f"# {title}\n\n"
    spec_md += f"**Source:** {provider_type} issue [#{issue_number}]({url})\n"
    if labels:
        spec_md += f"**Labels:** {', '.join(labels)}\n"
    spec_md += f"\n## Description\n\n{body}\n"
    (spec_dir / "spec.md").write_text(spec_md)

    return spec_name


async def check_new_issues(project_id: str) -> list[dict[str, Any]]:
    """Return issues that aren't yet imported into the project's specs.

    Returns ``IssueData``-shaped dicts.  Side-effect-free (does NOT
    create specs or start agents — the caller decides).
    """
    from ..routes.projects import load_projects

    projects = load_projects()
    if project_id not in projects:
        raise ValueError(f"Project {project_id} not found")
    project_path = Path(projects[project_id]["path"])
    settings = projects[project_id].get("settings") or {}
    provider_type = (settings.get("gitProvider") or "github").lower()

    # Existing issue numbers already on disk
    existing = _existing_issue_numbers(project_path)

    # Fetch open issues from the provider
    from runners.github.providers.protocol import IssueFilters

    provider = _provider_for(project_id)
    cfg = get_config(project_id) or {}
    label_filter = cfg.get("labels") or []
    filters = IssueFilters(state="open", labels=label_filter)
    issues = await provider.fetch_issues(filters)

    new: list[dict[str, Any]] = []
    for iss in issues:
        if iss.number in existing:
            continue
        new.append(
            {
                "number": iss.number,
                "title": iss.title,
                "body": iss.body,
                "state": iss.state,
                "labels": list(iss.labels or []),
                "url": iss.url,
                "provider": provider_type,
            }
        )

    # A list paged by offset repeats an issue when one is opened mid-read (#1948).
    new = list({i["number"]: i for i in new}.values())

    logger.info(
        "[auto_fix] check_new_issues project=%s provider=%s existing=%s new=%s",
        sanitize_log(project_id),
        sanitize_log(provider_type),
        sanitize_log(len(existing)),
        sanitize_log(len(new)),
    )
    return new


def _read_task_metadata(spec_dir: Path) -> dict[str, Any]:
    """Best-effort read of requirements.json/task_metadata.json for delegation flags.

    The frontend writes delegation flags to ``requirements.json[metadata]``;
    the backend reads them from there or from ``task_metadata.json``. Either
    source is acceptable. Missing files return an empty dict.
    """
    out: dict[str, Any] = {}
    req_file = spec_dir / "requirements.json"
    if req_file.exists():
        try:
            req = json.loads(req_file.read_text())
            md = req.get("metadata")
            if isinstance(md, dict):
                out.update(md)
        except (json.JSONDecodeError, OSError):
            pass
    tm_file = spec_dir / "task_metadata.json"
    if tm_file.exists():
        try:
            tm = json.loads(tm_file.read_text())
            if isinstance(tm, dict):
                out.update(tm)
        except (json.JSONDecodeError, OSError):
            pass
    return out


async def _import_issue(
    project_id: str,
    project_path: Path,
    issue_number: int,
    provider_type: str,
    delegate_default: bool,
) -> str:
    """Fetch one issue and write its spec; return the spec id."""
    iss = await _provider_for(project_id).fetch_issue(str(issue_number))
    issue_dict = {
        "number": iss.number,
        "title": iss.title,
        "body": iss.body,
        "state": iss.state,
        "labels": list(iss.labels or []),
        "url": iss.url,
    }
    # A new spec gets this far only with delegateByDefault on (#144).
    return _write_spec_dir(
        project_path,
        issue_dict,
        provider_type,
        delegate_by_default=delegate_default,
    )


async def start_auto_fix(project_id: str, issue_number: int | str) -> dict[str, Any]:
    """Start one issue at most once: claim it, refuse one already handed over.

    The claim is a file lock, so it also holds between replicas on one data
    volume, and the OS frees it if the process dies. A ``planning`` entry that
    nobody holds is therefore a dead run and may be started again.
    """
    from ..routes.projects import load_projects
    from ..websockets.events import broadcast_event

    projects = load_projects()
    if project_id not in projects:
        raise ValueError(f"Project {project_id} not found")
    repo = (projects[project_id].get("settings") or {}).get("gitRepo", "")
    number = int(issue_number)  # IssueData.number is a str; non-numeric raises

    lock = Path(projects[project_id]["path"]) / ".tfactory" / f"auto_fix.{number}.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # No event: the running start sends its own when it ends.
            raise AlreadyStartedError(RUNNING) from None
        if any(
            _same_issue(i, number, repo) and i.get("status") in HANDED_OVER_STATUSES
            for i in get_queue(project_id)
        ):
            # A page that still offers the button reloads the queue on this.
            await broadcast_event(
                "auto_fix:complete",
                {"projectId": project_id, "issueNumber": number},
            )
            raise AlreadyStartedError(HANDED_OVER)
        return await _start_claimed(project_id, number)


async def _delegate_queued(
    project_id: str, project_path: Path, queue_item: dict[str, Any]
) -> dict[str, Any]:
    """Run the delegation of a queued issue; a failure is said on its item."""
    # Delegation flow (#94, #144): hand off to the shared runner so
    # the wizard's task-start path (routes/execution.py) and Auto-Fix
    # take the exact same code path. The runner awaits the planner
    # subprocess (fix for gap #3 from #144) before reading the plan
    # and posting the enrichment comment.
    from server.services.agent_service import TaskBusyError  # noqa: PLC0415
    from server.websockets.events import broadcast_event  # noqa: PLC0415

    from .delegation_runner import PlannerFailedError, run_delegation  # noqa: PLC0415

    issue_number, spec_id = queue_item["issueNumber"], queue_item["specId"]
    try:
        return await run_delegation(
            project_id=project_id,
            project_path=project_path,
            spec_id=spec_id,
            issue_number=issue_number,
            provider=_provider_for(project_id),
        )
    except (TaskBusyError, AlreadyStartedError) as e:
        # A lost race is no failure: the queue item belongs to the winner.
        reason = e.reason if isinstance(e, AlreadyStartedError) else TASK_BUSY
        await broadcast_event(
            "auto_fix:error",
            {"projectId": project_id, "issueNumber": issue_number, "error": reason},
        )
        raise AlreadyStartedError(reason) from e
    except Exception as e:
        # Any failure, not only the planner's: "planning" offers no retry.
        reason = e.reason if isinstance(e, PlannerFailedError) else DELEGATION_FAILED
        _queue_claimed(
            project_id,
            project_path,
            {**queue_item, "status": "failed", "error": reason},
        )
        # The button stops spinning only on an event.
        await broadcast_event(
            "auto_fix:error",
            {"projectId": project_id, "issueNumber": issue_number, "error": reason},
        )
        raise


def _queue_claimed(
    project_id: str, project_path: Path, queue_item: dict[str, Any]
) -> str | None:
    """Write the item inside the hand-over claim, else say why nothing changed."""
    from agents import task_lock  # noqa: PLC0415 - backend path

    spec_id, number = queue_item["specId"], queue_item["issueNumber"]
    try:
        # The issue's claim too: Start may be handing it over from another task.
        with (
            _hand_over_claim(project_path, spec_id),
            _hand_over_claim(project_path, f"issue-{number}"),
        ):
            if is_handed_over(
                project_id, project_path / ".tfactory/specs" / spec_id
            ) or issue_handed_over_elsewhere(project_id, spec_id, number):
                return HANDED_OVER
            _upsert_queue_item(project_id, queue_item)
    except task_lock.TaskBusyError:
        return TASK_BUSY
    return None


async def _start_claimed(project_id: str, issue_number: int) -> dict[str, Any]:
    """Import a single issue → write spec → delegate the implementation.

    Idempotent on the spec side: if the issue is already imported, the
    existing spec is reused.

    Delegation branch (#94): when the task's ``enableDelegation`` flag is
    set AND the project's git provider is GitHub, we run only the planner
    phase, post the enriched plan as an issue comment, assign Copilot,
    and stop.

    Without delegation there is nothing to do the work (#1114), so the start
    raises :class:`NoDelegationError` before it writes anything (#1960).
    """
    from server.routes.projects import load_projects  # noqa: PLC0415 - cycle
    from server.services.agent_service import get_agent_service  # noqa: PLC0415

    from ..websockets.events import broadcast_event

    projects = load_projects()
    if project_id not in projects:
        raise ValueError(f"Project {project_id} not found")
    project_path = Path(projects[project_id]["path"])
    settings = projects[project_id].get("settings") or {}
    provider_type = (settings.get("gitProvider") or "github").lower()

    # Find or create the spec dir
    spec_id: str | None = None
    specs_dir = project_path / ".tfactory" / "specs"
    if specs_dir.exists():
        prefix = _issue_prefix_for(provider_type)
        for d in specs_dir.iterdir():
            marker = re.match(r"\d+-(gh|mr|wi)(\d+)-", d.name)
            if (
                marker
                and (marker[1], int(marker[2])) == (prefix, issue_number)
                and d.is_dir()
            ):
                spec_id = d.name
                break

    # Delegation works on GitHub (Copilot, V1) and GitLab (Duo Workflow,
    # V1.5 #98). ADO has no autonomous-agent equivalent. The project toggle
    # (#144) applies to a spec that does not say, so a retry can use it.
    delegate_default = (
        bool(settings.get("delegateByDefault")) and provider_type == "github"
    )
    task_metadata = _read_task_metadata(specs_dir / spec_id) if spec_id else {}
    if provider_type not in ("github", "gitlab") or not task_metadata.get(
        "enableDelegation", delegate_default
    ):
        # The button does not read the HTTP answer; this event shows the reason.
        await broadcast_event(
            "auto_fix:error",
            {
                "projectId": project_id,
                "issueNumber": issue_number,
                "error": NO_DELEGATION,
            },
        )
        raise NoDelegationError(NO_DELEGATION)

    if spec_id and is_handed_over(project_id, specs_dir / spec_id):
        await broadcast_event(
            "auto_fix:error",
            {
                "projectId": project_id,
                "issueNumber": issue_number,
                "error": HANDED_OVER,
            },
        )
        raise AlreadyStartedError(HANDED_OVER)

    now_iso = datetime.now(timezone.utc).isoformat()

    if spec_id is None:
        try:
            spec_id = await _import_issue(
                project_id, project_path, issue_number, provider_type, delegate_default
            )
        except Exception:
            # Nothing is queued yet; the event is all that stops the button's spinner.
            await broadcast_event(
                "auto_fix:error",
                {
                    "projectId": project_id,
                    "issueNumber": issue_number,
                    "error": IMPORT_FAILED,
                },
            )
            raise

    task_id = f"{project_id}:{spec_id}"
    agents = get_agent_service()
    queue_item = {
        "issueNumber": issue_number,
        "repo": settings.get("gitRepo", ""),
        "status": "planning",
        "specId": spec_id,
        "createdAt": now_iso,
        "updatedAt": now_iso,
    }
    # Started elsewhere, e.g. on the task page (#1958). That run is no failure
    # of this issue, so the queue stays as it is.
    reason = (
        TASK_BUSY
        if agents.is_running(task_id) or agents.is_starting(task_id)
        else _queue_claimed(project_id, project_path, queue_item)
    )
    if reason:
        await broadcast_event(
            "auto_fix:error",
            {"projectId": project_id, "issueNumber": issue_number, "error": reason},
        )
        raise AlreadyStartedError(reason)

    # run_delegation marks the item delegated, inside its claim.
    await _delegate_queued(project_id, project_path, queue_item)

    # The page reloads the queue on this; without it a retry keeps the old error.
    await broadcast_event(
        "auto_fix:complete",
        {"projectId": project_id, "issueNumber": issue_number},
    )
    return {
        "specId": spec_id,
        "taskId": task_id,
        "status": "delegated",
    }


async def _pull_clone_if_any(project_id: str) -> None:
    """If the project was registered via gitUrl (#82 PR-A), fast-forward
    the local clone before reading the issue list (#82 PR-B's
    pull-on-poll hook).

    No-op for local-path projects (the common laptop case) and on git
    errors — a stale clone is better than a poll cycle that aborts.
    """
    from ..routes.projects import load_projects

    projects = load_projects()
    proj = projects.get(project_id) or {}
    git_url = proj.get("clonedFrom")
    if not git_url:
        return
    project_path = Path(proj.get("path", ""))
    if not project_path.is_dir():
        return
    try:
        from .project_workspace_service import (
            GitOperationError,
            clone_or_update,
            pod_github_credential,
        )

        await clone_or_update(
            git_url=git_url,
            branch=proj.get("clonedBranch"),
            slug=project_path.name,
            root=project_path.parent,
            credential=pod_github_credential(git_url),
        )
        logger.debug("[auto_fix] pulled %s before poll", project_path)
    except GitOperationError as e:
        logger.warning(
            "[auto_fix] pull-on-poll failed for project=%s: %s — continuing with stale clone",
            sanitize_log(project_id),
            sanitize_log(e),
        )


def _switched_on(project_id: str) -> bool:
    """Read the saved switch now; a page that is still open may not know it changed."""
    return bool((get_config(project_id) or {}).get("enabled"))


@contextlib.contextmanager
def round_lock(project_path: Path) -> Iterator[bool]:
    """One round per project at a time; False while another one holds it.

    A ``flock``: it holds between replicas on one data volume (#1948), and the
    page's round and the delegation follower (#1979) both take it.
    """
    lock = project_path / ".tfactory" / "auto_fix.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True


async def check_new_and_start_all(project_id: str) -> dict[str, Any]:
    """Manual-poll convenience: find new issues + start the oldest few.

    Also advances delegated tasks (#94): for items already in
    ``status="delegated"``, scan the provider for Copilot's resulting PR
    and transition to ``in_review`` (or ``declined`` after 24h).

    For portal-managed clones (#82 PR-B): runs ``git pull`` before
    reading the issue list so the agent always sees the latest commits.

    This is what the frontend's "Poll now" button and the 5-min
    auto-poll loop ultimately invoke.
    """
    cfg = get_config(project_id)
    if not cfg:
        raise ValueError(f"Project {project_id} not found")

    from server.routes.projects import load_projects  # noqa: PLC0415 - cycle

    # Two tabs, or replicas, would list the same issues and start each twice.
    with round_lock(Path(load_projects()[project_id]["path"])) as held:
        if not held:
            return {
                "checked": 0,
                "started": [],
                "waiting": 0,
                "errors": [],
                "delegation": {},
                "busy": True,  # nothing was listed: waiting=0 says nothing
            }
        return await _run_round(project_id)


async def _run_round(project_id: str) -> dict[str, Any]:
    """One poll; the caller holds the project's round lock."""
    # Fast-forward portal-managed clones before we look for new issues.
    await _pull_clone_if_any(project_id)

    # Off means no new runs (#1955); delegated tasks below still advance.
    new_issues: list[dict[str, Any]] = []
    if _switched_on(project_id):
        new_issues = await check_new_issues(project_id)
    else:
        logger.info(
            "[auto_fix] project=%s: Auto-Fix is off, nothing listed",
            sanitize_log(project_id),
        )
    started: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    # Every start is a paid run: take the oldest few, the rest wait (#1948).
    limit = get_settings().AUTO_FIX_MAX_STARTS_PER_ROUND
    batch = sorted(new_issues, key=lambda i: int(i["number"]))[:limit]
    waiting = len(new_issues) - len(batch)
    if waiting:
        logger.info(
            "[auto_fix] project=%s: %s new issue(s) wait for a later round (limit %s)",
            sanitize_log(project_id),
            waiting,
            limit,
        )

    for iss in batch:
        # A start can take minutes: switching off stops the rest of the round.
        if not _switched_on(project_id):
            logger.info(
                "[auto_fix] project=%s: Auto-Fix switched off, round stopped",
                sanitize_log(project_id),
            )
            break
        try:
            result = await start_auto_fix(project_id, iss["number"])
            started.append({**iss, **result})
        except NoDelegationError as e:
            logger.info(
                "[auto_fix] start refused project=%s issue=%s: no delegation",
                sanitize_log(project_id),
                sanitize_log(iss["number"]),
            )
            errors.append({"issueNumber": iss["number"], "error": str(e)})
        except AlreadyStartedError as e:  # a click got there first
            errors.append({"issueNumber": iss["number"], "error": e.reason})
        except Exception:  # pragma: no cover — bubble for visibility
            logger.exception(
                "[auto_fix] start failed project=%s issue=%s",
                sanitize_log(project_id),
                sanitize_log(iss["number"]),
            )
            errors.append(
                {"issueNumber": iss["number"], "error": "Failed to start auto-fix"}
            )

    # Advance any delegated tasks alongside polling for new issues.
    delegation_summary: dict[str, Any] = {}
    try:
        from .delegation_tracker import scan_delegated_tasks

        delegation_summary = await scan_delegated_tasks(project_id)
    except Exception as e:  # pragma: no cover
        logger.warning(
            "[auto_fix] delegation tracker failed project=%s err=%s",
            sanitize_log(project_id),
            sanitize_log(e),
        )

    return {
        "checked": len(new_issues),
        "started": started,
        "waiting": len(new_issues) - len(started) - len(errors),
        "errors": errors,
        "delegation": delegation_summary,
    }
