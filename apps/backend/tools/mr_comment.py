"""Post the triage report on a GitLab merge request (#1953).

One note per merge request: the token user's own note that starts with
``MARKER`` is rewritten, otherwise one is created. Only merge request endpoints
are used, so an issue with the same number is never written to.
"""

from __future__ import annotations

import os
import re
from typing import Any, cast
from urllib.parse import urlsplit

MARKER = "<!-- tfactory-triage-report -->"
# GitLab runs a line that starts with "/" as a quick action (/merge, /approve),
# and the report quotes test output.
_QUICK_ACTION = re.compile(r"(?m)^(\s*)/")


async def post_mr_comment(
    source: dict[str, Any], mr_iid: int, report_md: str, *, dry_run: bool
) -> dict[str, Any]:
    """Create or update the report note. Returns a summary; never raises."""
    token = os.environ.get("GITLAB_TOKEN")
    instance = (os.environ.get("GITLAB_INSTANCE_URL") or "https://gitlab.com").rstrip(
        "/"
    )
    path = str(source.get("repo_slug") or "")
    # The recorded clone must be this project on the instance the token is for.
    # Ports are ignored: an SSH clone URL carries its own.
    host, _, bound = str(source.get("origin") or "").partition("/")
    try:
        url = urlsplit(instance)
        extra = url.path or url.query or url.fragment or "@" in url.netloc
        usable = url.scheme in ("http", "https") and not extra
        want = url.hostname if usable else None
    except ValueError:
        want = None
    if not want:
        return {
            "skipped": True,
            "reason": "GITLAB_INSTANCE_URL must be like https://host, "
            "with no path, user or query",
        }
    if (
        source.get("identity_missing")
        or not path
        or bound != path
        or host.partition(":")[0] != want
    ):
        return {
            "skipped": True,
            "reason": "the recorded repository is not on the configured GitLab instance",
        }
    if dry_run:
        return {"skipped": False, "dry_run": True, "ok": True}
    if not token:
        return {"skipped": True, "reason": "GITLAB_TOKEN is not set"}

    # GitLab reads a bare "\r" as a line end; the pattern only knows "\n".
    lines = report_md.replace("\r\n", "\n").replace("\r", "\n")
    body = f"{MARKER}\n" + _QUICK_ACTION.sub(r"\1\\/", lines)
    try:
        # PLC0415: the provider layer loads only when posting.
        from runners.github.providers.factory import get_provider  # noqa: PLC0415
        from runners.github.providers.gitlab_provider import (  # noqa: PLC0415
            GitLabProvider,
        )
        from runners.github.providers.protocol import ReviewData  # noqa: PLC0415

        gitlab = cast(
            GitLabProvider,
            get_provider("gitlab", path, _token=token, _base_url=instance),
        )
        me = (await gitlab.api_get("/api/v4/user")).get("username")
        if not me:  # a note with no author parses as "" and would match
            raise ValueError("GitLab did not name the token's user")
        note_id: int | str | None = next(
            (
                note.id
                for note in await gitlab.fetch_pr_comments(mr_iid)
                if note.author == me and note.body.startswith(MARKER)
            ),
            None,
        )
        if note_id is None:
            note_id = await gitlab.post_review(
                mr_iid, ReviewData(pr_number=mr_iid, event="comment", body=body)
            )
        else:
            await gitlab.update_pr_comment(mr_iid, note_id, body)
    except Exception as exc:  # noqa: BLE001 - a failed post never changes the result
        return {"skipped": False, "dry_run": False, "ok": False, "error": str(exc)}
    return {
        "skipped": False,
        "dry_run": False,
        "ok": True,
        "comment_url": f"{instance}/{path}/-/merge_requests/{mr_iid}#note_{note_id}",
    }
