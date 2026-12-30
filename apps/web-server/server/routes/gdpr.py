"""GDPR right-to-erasure routes (Epic #26 P5.5).

  POST /api/users/{user_id}/gdpr-erasure
    Triggers irreversible erasure of the user's PII. Audit log rows
    are preserved but their user_id is replaced with SHA-256(user_id)
    and details_json is redacted. The audit chain is re-hashed so
    `verify-chain` continues to pass.

Permission gate: the caller is the user being erased, or a deployment
administrator (``project_authz.require_deployment_admin``).
"""

from __future__ import annotations

import logging

from factory_common.logsafe import sanitize_log
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from server.error_ref import InputRejectedError, client_error
from server.routes.project_authz import guarded_by

from ..database.engine import get_db
from ..services.gdpr import erase_user
from .auth_routes import get_current_user
from .key_guard import KEY_GUARD
from .project_authz import require_deployment_admin

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/users", tags=["GDPR"], dependencies=KEY_GUARD)


@router.post(
    "/{user_id}/gdpr-erasure",
    summary="Irreversibly erase a user's PII (GDPR Art. 17)",
)
@guarded_by(require_deployment_admin)
async def trigger_gdpr_erasure(
    user_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Permanently delete the user's PII. Audit chain re-hashes to
    preserve verifiability.

    Idempotent — re-running on an already-erased user returns the
    existing erasure record with `idempotent: true`.
    """
    # The shared token has no user row, so only a self-erasure loads one.
    principal = getattr(request.state, "user", None) or {}
    if principal.get("is_legacy_token") or principal.get("id") != user_id:
        await require_deployment_admin(request, db)
    else:
        await get_current_user(request, db)

    try:
        summary = await erase_user(db, user_id)
    except InputRejectedError as exc:
        # erase_user raises InputRejectedError directly (#718) rather than a
        # bare ValueError -- marked at the one place that actually knows the
        # message is developer-written about the caller's own user_id, not
        # re-derived here from a ValueError this handler cannot itself vouch
        # for. InputRejectedError still subclasses ValueError, so any other
        # existing `except ValueError` around this call keeps working.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=client_error(logger, "user not found", exc),
        ) from exc

    logger.warning(
        "GDPR erasure executed: user_id=%s by actor=%s audit_rows=%s",
        sanitize_log(user_id),
        sanitize_log(principal.get("id", "unknown")),
        sanitize_log(summary["audit_rows_anonymized"]),
    )
    return summary
