import uuid
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import WorkspaceContext, require_permission, verify_trusted_origin
from app.core.permissions import Permission
from app.domain.audit import record_audit_event
from app.models.core import AuditEvent, Membership, User

router = APIRouter(prefix="/v1/workspaces/{workspace_id}", tags=["workspaces"])


class WorkspaceOut(BaseModel):
    id: uuid.UUID
    name: str
    base_currency: str
    timezone: str
    invoice_prefix: str
    is_gst_registered: bool


class WorkspaceSettingsUpdate(BaseModel):
    name: str | None = None
    timezone: str | None = None
    invoice_prefix: str | None = None


class MembershipOut(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    user_id: uuid.UUID
    role: str
    can_issue_invoice: bool
    can_refund: bool
    can_export: bool
    status: str


class MembershipCreate(BaseModel):
    user_id: uuid.UUID
    role: Literal["owner", "accountant", "staff", "auditor"]
    can_issue_invoice: bool = False
    can_refund: bool = False
    can_export: bool = False
    status: Literal["active", "invited", "suspended"] = "active"


class MembershipUpdate(BaseModel):
    role: Literal["owner", "accountant", "staff", "auditor"] | None = None
    can_issue_invoice: bool | None = None
    can_refund: bool | None = None
    can_export: bool | None = None
    status: Literal["active", "invited", "suspended"] | None = None


class AuditEventOut(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    actor_id: uuid.UUID | None
    actor_role: str | None
    action: str
    resource_type: str
    resource_id: uuid.UUID
    payload: dict
    created_at: datetime


@router.get("", response_model=WorkspaceOut)
def get_workspace(
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_READ)),
) -> WorkspaceOut:
    ws = ctx.workspace
    return WorkspaceOut(
        id=ws.id,
        name=ws.name,
        base_currency=ws.base_currency,
        timezone=ws.timezone,
        invoice_prefix=ws.invoice_prefix,
        is_gst_registered=ws.is_gst_registered,
    )


@router.patch(
    "/settings",
    response_model=WorkspaceOut,
    dependencies=[Depends(verify_trusted_origin)],
)
def update_workspace_settings(
    payload: WorkspaceSettingsUpdate,
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_MANAGE_SETTINGS)),
    db: Session = Depends(get_db),
) -> WorkspaceOut:
    ws = db.merge(ctx.workspace)
    changes: dict[str, str] = {}
    if payload.name is not None:
        ws.name = payload.name
        changes["name"] = payload.name
    if payload.timezone is not None:
        ws.timezone = payload.timezone
        changes["timezone"] = payload.timezone
    if payload.invoice_prefix is not None:
        ws.invoice_prefix = payload.invoice_prefix
        changes["invoice_prefix"] = payload.invoice_prefix

    record_audit_event(
        db,
        workspace_id=ws.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="workspace.settings_updated",
        resource_type="workspace",
        resource_id=ws.id,
        payload={"changes": changes},
    )
    db.commit()
    db.refresh(ws)
    return WorkspaceOut(
        id=ws.id,
        name=ws.name,
        base_currency=ws.base_currency,
        timezone=ws.timezone,
        invoice_prefix=ws.invoice_prefix,
        is_gst_registered=ws.is_gst_registered,
    )


@router.get("/memberships", response_model=list[MembershipOut])
def list_memberships(
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_READ)),
    db: Session = Depends(get_db),
) -> list[MembershipOut]:
    rows = db.scalars(
        select(Membership).where(Membership.workspace_id == ctx.workspace.id)
    ).all()
    return [
        MembershipOut(
            id=m.id,
            workspace_id=m.workspace_id,
            user_id=m.user_id,
            role=m.role,
            can_issue_invoice=m.can_issue_invoice,
            can_refund=m.can_refund,
            can_export=m.can_export,
            status=m.status,
        )
        for m in rows
    ]


@router.get("/memberships/{membership_id}", response_model=MembershipOut)
def get_membership(
    membership_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_READ)),
    db: Session = Depends(get_db),
) -> MembershipOut:
    m = db.scalar(
        select(Membership).where(
            Membership.workspace_id == ctx.workspace.id,
            Membership.id == membership_id,
        )
    )
    if not m:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Membership not found in workspace.",
        )
    return MembershipOut(
        id=m.id,
        workspace_id=m.workspace_id,
        user_id=m.user_id,
        role=m.role,
        can_issue_invoice=m.can_issue_invoice,
        can_refund=m.can_refund,
        can_export=m.can_export,
        status=m.status,
    )


@router.post(
    "/memberships",
    response_model=MembershipOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(verify_trusted_origin)],
)
def create_membership(
    payload: MembershipCreate,
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_MANAGE_MEMBERSHIPS)),
    db: Session = Depends(get_db),
) -> MembershipOut:
    target_user = db.scalar(select(User).where(User.id == payload.user_id))
    if not target_user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")

    m = Membership(
        workspace_id=ctx.workspace.id,
        user_id=payload.user_id,
        role=payload.role,
        can_issue_invoice=payload.can_issue_invoice,
        can_refund=payload.can_refund,
        can_export=payload.can_export,
        status=payload.status,
    )
    db.add(m)
    db.flush()
    record_audit_event(
        db,
        workspace_id=ctx.workspace.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="membership.created",
        resource_type="membership",
        resource_id=m.id,
        payload={"user_id": str(m.user_id), "role": m.role, "status": m.status},
    )
    db.commit()
    db.refresh(m)
    return MembershipOut(
        id=m.id,
        workspace_id=m.workspace_id,
        user_id=m.user_id,
        role=m.role,
        can_issue_invoice=m.can_issue_invoice,
        can_refund=m.can_refund,
        can_export=m.can_export,
        status=m.status,
    )


@router.patch(
    "/memberships/{membership_id}",
    response_model=MembershipOut,
    dependencies=[Depends(verify_trusted_origin)],
)
def update_membership(
    membership_id: uuid.UUID,
    payload: MembershipUpdate,
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_MANAGE_MEMBERSHIPS)),
    db: Session = Depends(get_db),
) -> MembershipOut:
    m = db.scalar(
        select(Membership).where(
            Membership.workspace_id == ctx.workspace.id,
            Membership.id == membership_id,
        )
    )
    if not m:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Membership not found in workspace.",
        )
    changes: dict[str, object] = {}
    for field in ("role", "can_issue_invoice", "can_refund", "can_export", "status"):
        val = getattr(payload, field)
        if val is not None:
            setattr(m, field, val)
            changes[field] = val

    record_audit_event(
        db,
        workspace_id=ctx.workspace.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="membership.updated",
        resource_type="membership",
        resource_id=m.id,
        payload={"changes": changes},
    )
    db.commit()
    db.refresh(m)
    return MembershipOut(
        id=m.id,
        workspace_id=m.workspace_id,
        user_id=m.user_id,
        role=m.role,
        can_issue_invoice=m.can_issue_invoice,
        can_refund=m.can_refund,
        can_export=m.can_export,
        status=m.status,
    )


@router.get("/audit-events", response_model=list[AuditEventOut])
def list_audit_events(
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_READ)),
    db: Session = Depends(get_db),
) -> list[AuditEventOut]:
    rows = db.scalars(
        select(AuditEvent)
        .where(AuditEvent.workspace_id == ctx.workspace.id)
        .order_by(AuditEvent.created_at.desc())
    ).all()
    return [
        AuditEventOut(
            id=e.id,
            workspace_id=e.workspace_id,
            actor_id=e.actor_id,
            actor_role=e.actor_role,
            action=e.action,
            resource_type=e.resource_type,
            resource_id=e.resource_id,
            payload=e.payload,
            created_at=e.created_at,
        )
        for e in rows
    ]


@router.get("/reports/export-check")
def check_export_permission(
    ctx: WorkspaceContext = Depends(require_permission(Permission.REPORTS_EXPORT)),
) -> dict[str, str]:
    """Read-only export permission check; report.exported is emitted on real export."""
    return {"status": "export_allowed", "role": ctx.membership.role}
