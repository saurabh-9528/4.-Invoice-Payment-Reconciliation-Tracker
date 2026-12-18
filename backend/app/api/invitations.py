"""Workspace team invitations API (T3.13-A, existing-account slice).

Endpoints:
    POST   /v1/workspaces/{workspace_id}/invitations
    GET    /v1/workspaces/{workspace_id}/invitations
    DELETE /v1/workspaces/{workspace_id}/invitations/{invitation_id}
    POST   /v1/invitations/accept

Auth:
    - Workspace endpoints require Owner permission
      (Permission.WORKSPACE_MANAGE_MEMBERSHIPS) + trusted Origin on writes.
    - Acceptance requires a signed-in active account matching the normalized
      invitation email + trusted Origin.

Security:
    - Raw invitation tokens are returned once only in the 201 create response
      with Cache-Control: no-store.
    - Only SHA-256 hex digests (token_hash) are persisted; raw tokens and
      digests are excluded from list responses, audit payloads, and errors.
"""

import uuid
from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import (
    WorkspaceContext,
    get_current_user,
    require_permission,
    verify_trusted_origin,
)
from app.core.permissions import Permission
from app.core.portal_tokens import generate_portal_token, hash_portal_token
from app.domain.audit import record_audit_event
from app.models.base import utc_now
from app.models.core import Membership, User, Workspace
from app.models.workspace_invitations import WorkspaceInvitation

INVITE_TTL_DAYS = 7

workspace_invitations_router = APIRouter(
    prefix="/v1/workspaces/{workspace_id}/invitations",
    tags=["invitations"],
)

invitations_accept_router = APIRouter(
    prefix="/v1/invitations",
    tags=["invitations"],
)


def _normalize_email(email: str) -> str:
    return email.strip().lower()


def _derive_status(inv: WorkspaceInvitation, now: datetime) -> Literal[
    "pending", "accepted", "revoked", "expired"
]:
    if inv.accepted_at is not None:
        return "accepted"
    if inv.revoked_at is not None:
        return "revoked"
    if inv.expires_at <= now:
        return "expired"
    return "pending"


class InvitationCreateRequest(BaseModel):
    email: EmailStr
    role: Literal["accountant", "staff", "auditor"]


class InvitationOut(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    email: str
    role: str
    status: Literal["pending", "accepted", "revoked", "expired"]
    expires_at: datetime
    accepted_at: datetime | None = None
    revoked_at: datetime | None = None
    created_at: datetime


class InvitationCreateOut(InvitationOut):
    invite_token: str


class InvitationAcceptRequest(BaseModel):
    token: str = Field(min_length=1, max_length=256)


class InvitationAcceptOut(BaseModel):
    workspace_id: uuid.UUID
    membership_id: uuid.UUID
    role: str
    status: str
    can_issue_invoice: bool
    can_refund: bool
    can_export: bool


def _to_out(inv: WorkspaceInvitation, now: datetime) -> InvitationOut:
    return InvitationOut(
        id=inv.id,
        workspace_id=inv.workspace_id,
        email=inv.email,
        role=inv.role,
        status=_derive_status(inv, now),
        expires_at=inv.expires_at,
        accepted_at=inv.accepted_at,
        revoked_at=inv.revoked_at,
        created_at=inv.created_at,
    )


@workspace_invitations_router.post(
    "",
    response_model=InvitationCreateOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(verify_trusted_origin)],
)
def create_invitation(
    body: InvitationCreateRequest,
    ctx: WorkspaceContext = Depends(
        require_permission(Permission.WORKSPACE_MANAGE_MEMBERSHIPS)
    ),
    db: Session = Depends(get_db),
) -> JSONResponse:
    """Create a workspace invitation for an active existing account (Owner only)."""
    normalized_email = _normalize_email(str(body.email))
    now = utc_now()

    # Serialize concurrent invitation writes within the workspace.
    db.scalar(
        select(Workspace)
        .where(Workspace.id == ctx.workspace.id)
        .with_for_update()
    )

    target_user = db.scalar(
        select(User).where(func.lower(User.email) == normalized_email)
    )
    if target_user is None or not target_user.is_active:
        raise HTTPException(
            status_code=422,
            detail="Invitations require an active existing user account.",
        )

    existing_membership = db.scalar(
        select(Membership).where(
            Membership.workspace_id == ctx.workspace.id,
            Membership.user_id == target_user.id,
        )
    )
    if existing_membership is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="User already has a membership in this workspace.",
        )

    pending = db.scalar(
        select(WorkspaceInvitation)
        .where(
            WorkspaceInvitation.workspace_id == ctx.workspace.id,
            WorkspaceInvitation.email == normalized_email,
            WorkspaceInvitation.accepted_at.is_(None),
            WorkspaceInvitation.revoked_at.is_(None),
        )
        .with_for_update()
    )
    if pending is not None:
        if pending.expires_at > now:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An active invitation already exists for this email.",
            )
        # Expired unaccepted invite: revoke transactionally before creating replacement.
        pending.revoked_at = now
        pending.revoked_by = ctx.user.id
        db.flush()
        record_audit_event(
            db,
            workspace_id=ctx.workspace.id,
            actor_id=ctx.user.id,
            actor_role=ctx.membership.role,
            action="invitation.revoked",
            resource_type="workspace_invitation",
            resource_id=pending.id,
            payload={
                "email": normalized_email,
                "role": pending.role,
                "reason": "expired_replaced",
            },
        )

    raw_token = generate_portal_token()
    token_digest = hash_portal_token(raw_token)
    expires_at = now + timedelta(days=INVITE_TTL_DAYS)

    inv = WorkspaceInvitation(
        workspace_id=ctx.workspace.id,
        email=normalized_email,
        role=body.role,
        token_hash=token_digest,
        invited_by=ctx.user.id,
        expires_at=expires_at,
    )
    db.add(inv)
    db.flush()

    record_audit_event(
        db,
        workspace_id=ctx.workspace.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="invitation.created",
        resource_type="workspace_invitation",
        resource_id=inv.id,
        payload={
            "email": inv.email,
            "role": inv.role,
            "expires_at": inv.expires_at.isoformat(),
        },
    )

    db.commit()
    db.refresh(inv)

    response_model = InvitationCreateOut(
        id=inv.id,
        workspace_id=inv.workspace_id,
        email=inv.email,
        role=inv.role,
        status=_derive_status(inv, now),
        expires_at=inv.expires_at,
        accepted_at=inv.accepted_at,
        revoked_at=inv.revoked_at,
        created_at=inv.created_at,
        invite_token=raw_token,
    )
    return JSONResponse(
        content=response_model.model_dump(mode="json"),
        status_code=status.HTTP_201_CREATED,
        headers={"Cache-Control": "no-store"},
    )


@workspace_invitations_router.get("", response_model=list[InvitationOut])
def list_invitations(
    ctx: WorkspaceContext = Depends(
        require_permission(Permission.WORKSPACE_MANAGE_MEMBERSHIPS)
    ),
    db: Session = Depends(get_db),
) -> list[InvitationOut]:
    """List invitations for the active workspace without exposing tokens or digests."""
    now = utc_now()
    rows = db.scalars(
        select(WorkspaceInvitation)
        .where(WorkspaceInvitation.workspace_id == ctx.workspace.id)
        .order_by(WorkspaceInvitation.created_at.desc())
    ).all()
    return [_to_out(inv, now) for inv in rows]


@workspace_invitations_router.delete(
    "/{invitation_id}",
    response_model=InvitationOut,
    dependencies=[Depends(verify_trusted_origin)],
)
def revoke_invitation(
    invitation_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(
        require_permission(Permission.WORKSPACE_MANAGE_MEMBERSHIPS)
    ),
    db: Session = Depends(get_db),
) -> InvitationOut:
    """Revoke a workspace invitation (Owner only)."""
    now = utc_now()
    inv = db.scalar(
        select(WorkspaceInvitation)
        .where(
            WorkspaceInvitation.id == invitation_id,
            WorkspaceInvitation.workspace_id == ctx.workspace.id,
        )
        .with_for_update()
    )
    if inv is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invitation not found.",
        )
    if inv.accepted_at is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Invitation has already been accepted.",
        )
    if inv.revoked_at is None:
        inv.revoked_at = now
        inv.revoked_by = ctx.user.id
        record_audit_event(
            db,
            workspace_id=ctx.workspace.id,
            actor_id=ctx.user.id,
            actor_role=ctx.membership.role,
            action="invitation.revoked",
            resource_type="workspace_invitation",
            resource_id=inv.id,
            payload={"email": inv.email, "role": inv.role},
        )
        db.commit()
        db.refresh(inv)
    return _to_out(inv, now)


@invitations_accept_router.post(
    "/accept",
    response_model=InvitationAcceptOut,
    dependencies=[Depends(verify_trusted_origin)],
)
def accept_invitation(
    body: InvitationAcceptRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> InvitationAcceptOut:
    """Accept a single-use workspace invitation for the matching signed-in user."""
    now = utc_now()
    token_digest = hash_portal_token(body.token)

    inv = db.scalar(
        select(WorkspaceInvitation)
        .where(WorkspaceInvitation.token_hash == token_digest)
        .with_for_update()
    )
    if inv is None or inv.revoked_at is not None or inv.expires_at <= now:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invitation not found or unavailable.",
        )

    if _normalize_email(current_user.email) != inv.email:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Signed-in account does not match this invitation.",
        )

    if inv.accepted_at is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Invitation has already been accepted.",
        )

    existing_membership = db.scalar(
        select(Membership)
        .where(
            Membership.workspace_id == inv.workspace_id,
            Membership.user_id == current_user.id,
        )
        .with_for_update()
    )
    if existing_membership is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Account already has a membership in this workspace.",
        )

    inv.accepted_at = now
    inv.accepted_by = current_user.id

    membership = Membership(
        workspace_id=inv.workspace_id,
        user_id=current_user.id,
        role=inv.role,
        can_issue_invoice=False,
        can_refund=False,
        can_export=False,
        status="active",
    )
    db.add(membership)
    db.flush()

    record_audit_event(
        db,
        workspace_id=inv.workspace_id,
        actor_id=current_user.id,
        actor_role=membership.role,
        action="invitation.accepted",
        resource_type="workspace_invitation",
        resource_id=inv.id,
        payload={
            "membership_id": str(membership.id),
            "user_id": str(current_user.id),
            "email": inv.email,
            "role": membership.role,
        },
    )

    db.commit()
    db.refresh(membership)
    return InvitationAcceptOut(
        workspace_id=inv.workspace_id,
        membership_id=membership.id,
        role=membership.role,
        status=membership.status,
        can_issue_invoice=membership.can_issue_invoice,
        can_refund=membership.can_refund,
        can_export=membership.can_export,
    )
