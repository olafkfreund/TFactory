"""What a personal API key may do to organisations and accounts.

Attached to the routers that hold organisations, members, API keys, stored
credentials, the audit log and account erasure. Session logins and the shared
token are not API keys and are not touched.
"""

from __future__ import annotations

import os
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from server.database import ApiKey, GitCredential, Organization, TestTargetCredential
from server.database.engine import get_db

# The API-key scope that lets an administrator's key do administrator things.
ADMIN_SCOPE = "admin"
_REFUSED = "This API key does not allow this action"
# Under these, a change (and the audit log, also read) needs the ``admin`` scope.
_ACCOUNT = ("/api/orgs", "/api/keys", "/api/users", "/api/audit")
# (router prefix, id parameter) -> the table that says whose the row is.
_OWNED = {
    ("/api/keys", "key_id"): ApiKey,
    ("/api/git-credentials", "cred_id"): GitCredential,
    ("/api/test-credentials", "cred_id"): TestTargetCredential,
}
# The only creations that name their organisation in the body.
_ORG_IN_BODY = ("/api/git-credentials", "/api/test-credentials")


def key_org(request: Request | None) -> str | None:
    """The organisation the caller's API key is bound to; None without a key."""
    user = getattr(getattr(request, "state", None), "user", None) or {}
    return str(user.get("org_id")) if user.get("api_key_id") else None


async def _named_org(request: Request, db: AsyncSession) -> Any:
    """The organisation the request acts on, or None when it names none."""
    path, params = request.url.path, request.path_params
    if "org_id" in params:
        return params["org_id"]
    for (prefix, name), model in _OWNED.items():
        if path.startswith(prefix) and name in params:
            row: Any = await db.get(model, params[name])
            return row.org_id if row else None
    if request.method == "GET":
        return request.query_params.get("org_id")
    if path.rstrip("/") in _ORG_IN_BODY:
        try:
            body = await request.json()
        except ValueError:
            return None
        return body.get("org_id") if isinstance(body, dict) else None
    return None


async def guard_api_key(
    request: Request, db: Annotated[AsyncSession, Depends(get_db)]
) -> None:
    """403 for a narrow key that changes accounts, or a key outside its org."""
    bound = key_org(request)
    if bound is None:
        return
    path = request.url.path
    read = request.method in ("GET", "HEAD")
    if (
        path.startswith(_ACCOUNT)
        and (not read or "audit" in path)
        and ADMIN_SCOPE not in (request.state.user.get("scopes") or ())
    ):
        raise HTTPException(403, _REFUSED)
    org = await _named_org(request, db)
    if org is None:
        if read:
            return  # a list of the caller's own rows, which the handler narrows
        # Nothing names an organisation (create one, erase the account): only a
        # key of the default organisation speaks for the whole account.
        slug = os.environ.get("APP_OIDC_DEFAULT_ORG_SLUG", "default")
        org = (
            await db.execute(select(Organization.id).where(Organization.slug == slug))
        ).scalar_one_or_none()
    if str(org) != bound:
        raise HTTPException(403, _REFUSED)


KEY_GUARD = [Depends(guard_api_key)]
