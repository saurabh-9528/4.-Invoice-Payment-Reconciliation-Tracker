"""Workspace payout read API (T4.2).

Endpoint:
    GET /v1/workspaces/{workspace_id}/payouts/{payout_id}

Auth: HttpOnly session cookie + workspace-scoped ``WORKSPACE_READ``.
"""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import WorkspaceContext, require_permission
from app.core.permissions import Permission
from app.domain.settlement import get_payout

router = APIRouter(
    prefix="/v1/workspaces/{workspace_id}/payouts",
    tags=["payouts"],
)


@router.get("/{payout_id}")
def get_payout_endpoint(
    payout_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_READ)),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Return one workspace-scoped payout with actuals, estimate, and items."""
    return get_payout(db, workspace_id=ctx.workspace.id, payout_id=payout_id)
