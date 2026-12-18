"""Workspace review workflow, independent of reconciliation balances."""

import uuid
from datetime import datetime, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import WorkspaceContext, require_permission, verify_trusted_origin
from app.core.permissions import Permission
from app.domain.audit import record_audit_event
from app.models.core import AuditEvent, BankTransaction, Membership, ReviewCase, User, Workspace

router = APIRouter(prefix="/v1/workspaces/{workspace_id}", tags=["review-cases"])
CaseType = Literal["duplicate", "ambiguous", "missing_reference", "amount_difference"]
CaseStatus = Literal["open", "reopened", "resolved"]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
ACTIVE = ("open", "reopened")
Reader = Annotated[WorkspaceContext, Depends(require_permission(Permission.WORKSPACE_READ))]
Writer = Annotated[WorkspaceContext, Depends(require_permission(Permission.RECONCILIATION_WRITE))]
Database = Annotated[Session, Depends(get_db)]
CSRF = [Depends(verify_trusted_origin)]


class CreateCase(BaseModel):
    case_type: CaseType
    reason: Reason
    assigned_to: uuid.UUID | None = None


class ChangeCase(BaseModel):
    reason: Reason
    expected_version: int = Field(ge=1)


class AssignCase(ChangeCase):
    assigned_to: uuid.UUID | None


class CaseOut(BaseModel):
    id: uuid.UUID
    bank_transaction_id: uuid.UUID
    bank_description: str
    case_type: CaseType
    status: CaseStatus
    reason: str
    assigned_to: uuid.UUID | None
    assignee_name: str | None
    resolution_note: str | None
    created_at: datetime
    updated_at: datetime
    resolved_at: datetime | None
    version: int


class CasePage(BaseModel):
    items: list[CaseOut]
    next_offset: int | None


def _lock_workspace(db: Session, ws: uuid.UUID) -> None:
    db.execute(select(Workspace.id).where(Workspace.id == ws).with_for_update()).scalar_one()


def _active_case(db: Session, ws: uuid.UUID, bank: uuid.UUID) -> uuid.UUID | None:
    return db.scalar(select(ReviewCase.id).where(
        ReviewCase.workspace_id == ws,
        ReviewCase.bank_transaction_id == bank,
        ReviewCase.status.in_(ACTIVE),
    ))


def _validate_assignee(db: Session, ws: uuid.UUID, assignee: uuid.UUID | None) -> None:
    if assignee is None:
        return
    membership = db.scalar(
        select(Membership.id).join(User, User.id == Membership.user_id).where(
            Membership.workspace_id == ws, Membership.user_id == assignee,
            Membership.status == "active", User.is_active.is_(True),
        ).with_for_update(of=Membership)
    )
    if membership is None:
        raise HTTPException(404, "Active assignee not found in workspace.")


def _case_query(ws: uuid.UUID):
    return (
        select(ReviewCase, BankTransaction.raw_description, User.full_name)
        .join(BankTransaction, BankTransaction.id == ReviewCase.bank_transaction_id)
        .outerjoin(User, User.id == ReviewCase.assigned_to)
        .where(ReviewCase.workspace_id == ws, BankTransaction.workspace_id == ws)
    )


def _case_out(row) -> CaseOut:
    case, description, name = row
    return CaseOut(
        id=case.id, bank_transaction_id=case.bank_transaction_id, bank_description=description,
        case_type=case.case_type, status=case.status, reason=case.reason,
        assigned_to=case.assigned_to, assignee_name=name, resolution_note=case.resolution_note,
        created_at=case.created_at, updated_at=case.updated_at, resolved_at=case.resolved_at,
        version=case.version,
    )


def _log(db: Session, ctx: WorkspaceContext, case: ReviewCase, action: str, reason: str, **changes):
    record_audit_event(
        db, workspace_id=ctx.workspace.id, actor_id=ctx.user.id, actor_role=ctx.membership.role,
        action=f"review_case.{action}", resource_type="review_case", resource_id=case.id,
        payload={"reason": reason, "case_type": case.case_type,
                 "bank_transaction_id": str(case.bank_transaction_id), **changes},
    )


def _commit_case(db: Session, case: ReviewCase) -> CaseOut:
    db.flush()
    row = db.execute(_case_query(case.workspace_id).where(ReviewCase.id == case.id)).one()
    output = _case_out(row)
    db.commit()
    return output


@router.post("/bank-transactions/{bank_id}/exception", status_code=201, dependencies=CSRF)
def create_case(bank_id: uuid.UUID, payload: CreateCase, ctx: Writer, db: Database) -> CaseOut:
    ws = ctx.workspace.id
    _lock_workspace(db, ws)
    bank = db.scalar(select(BankTransaction.id).where(
        BankTransaction.workspace_id == ws, BankTransaction.id == bank_id,
    ))
    if bank is None:
        raise HTTPException(404, "Bank transaction not found in workspace.")
    existing = _active_case(db, ws, bank_id)
    if existing:
        raise HTTPException(409, detail={"code": "ACTIVE_REVIEW_CASE", "case_id": str(existing)})
    _validate_assignee(db, ws, payload.assigned_to)
    case = ReviewCase(
        workspace_id=ws, bank_transaction_id=bank_id, case_type=payload.case_type,
        reason=payload.reason, assigned_to=payload.assigned_to, status="open",
    )
    db.add(case)
    db.flush()
    _log(db, ctx, case, "opened", payload.reason, status="open",
         assigned_to=str(case.assigned_to) if case.assigned_to else None)
    return _commit_case(db, case)


@router.get("/review-cases")
def list_cases(
    ctx: Reader, db: Database,
    status: Literal["active", "all", "open", "reopened", "resolved"] = "active",
    case_type: CaseType | None = None,
    bank_transaction_id: uuid.UUID | None = None,
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
) -> CasePage:
    query = _case_query(ctx.workspace.id)
    if status != "all":
        query = query.where(ReviewCase.status.in_(ACTIVE if status == "active" else (status,)))
    if case_type:
        query = query.where(ReviewCase.case_type == case_type)
    if bank_transaction_id:
        query = query.where(ReviewCase.bank_transaction_id == bank_transaction_id)
    rows = db.execute(query.order_by(ReviewCase.created_at.desc(), ReviewCase.id.desc())
                      .offset(offset).limit(limit + 1)).all()
    return CasePage(items=[_case_out(row) for row in rows[:limit]],
                    next_offset=offset + limit if len(rows) > limit else None)


@router.get("/review-cases/assignees")
def list_assignees(ctx: Writer, db: Database):
    rows = db.execute(select(User.id, User.full_name, Membership.role)
                      .join(Membership, Membership.user_id == User.id)
                      .where(Membership.workspace_id == ctx.workspace.id,
                             Membership.status == "active", User.is_active.is_(True))
                      .order_by(User.full_name, User.id)).all()
    return [dict(id=row.id, name=row.full_name, role=row.role) for row in rows]


@router.get("/review-cases/{case_id}")
def get_case(case_id: uuid.UUID, ctx: Reader, db: Database):
    ws = ctx.workspace.id
    row = db.execute(_case_query(ws).where(ReviewCase.id == case_id)).one_or_none()
    if row is None:
        raise HTTPException(404, "Review case not found in workspace.")
    history = db.execute(
        select(AuditEvent, User.full_name).outerjoin(User, User.id == AuditEvent.actor_id).where(
            AuditEvent.workspace_id == ws, AuditEvent.resource_type == "review_case",
            AuditEvent.resource_id == case_id,
        ).order_by(AuditEvent.created_at, AuditEvent.payload["version"].as_integer().nullsfirst(), AuditEvent.id)
    ).all()
    return {
        **_case_out(row).model_dump(),
        "history": [
            {"id": event.id, "action": event.action, "actor_id": event.actor_id,
             "actor_name": name, "actor_role": event.actor_role,
             "created_at": event.created_at, "changes": event.payload}
            for event, name in history
        ],
    }


def _locked_case(db: Session, ws: uuid.UUID, case_id: uuid.UUID, expected_version: int) -> ReviewCase:
    _lock_workspace(db, ws)
    case = db.scalar(select(ReviewCase).where(
        ReviewCase.workspace_id == ws, ReviewCase.id == case_id,
    ).with_for_update().execution_options(populate_existing=True))
    if case is None:
        raise HTTPException(404, "Review case not found in workspace.")
    if case.version != expected_version:
        raise HTTPException(409, "Review case changed. Refresh it and review the latest decisions.")
    return case


@router.post("/review-cases/{case_id}/assign", dependencies=CSRF)
def assign_case(case_id: uuid.UUID, payload: AssignCase, ctx: Writer, db: Database) -> CaseOut:
    case = _locked_case(db, ctx.workspace.id, case_id, payload.expected_version)
    if case.status not in ACTIVE:
        raise HTTPException(409, "Only active cases can be assigned.")
    _validate_assignee(db, ctx.workspace.id, payload.assigned_to)
    if case.assigned_to == payload.assigned_to:
        raise HTTPException(409, "The assignee is already set to that value.")
    previous = case.assigned_to
    case.assigned_to = payload.assigned_to
    case.version += 1
    _log(db, ctx, case, "assigned", payload.reason, version=case.version,
         previous_assignee=str(previous) if previous else None,
         assigned_to=str(case.assigned_to) if case.assigned_to else None)
    return _commit_case(db, case)


@router.post("/review-cases/{case_id}/resolve", dependencies=CSRF)
def resolve_case(case_id: uuid.UUID, payload: ChangeCase, ctx: Writer, db: Database) -> CaseOut:
    case = _locked_case(db, ctx.workspace.id, case_id, payload.expected_version)
    if case.status not in ACTIVE:
        raise HTTPException(409, "Only active cases can be resolved.")
    previous = case.status
    case.status = "resolved"
    case.resolved_at = datetime.now(timezone.utc)
    case.resolution_note = payload.reason
    case.version += 1
    _log(db, ctx, case, "resolved", payload.reason, version=case.version,
         previous_status=previous, status=case.status)
    return _commit_case(db, case)


@router.post("/review-cases/{case_id}/reopen", dependencies=CSRF)
def reopen_case(case_id: uuid.UUID, payload: ChangeCase, ctx: Writer, db: Database) -> CaseOut:
    case = _locked_case(db, ctx.workspace.id, case_id, payload.expected_version)
    if case.status != "resolved":
        raise HTTPException(409, "Only resolved cases can be reopened.")
    if _active_case(db, case.workspace_id, case.bank_transaction_id):
        raise HTTPException(409, "This bank transaction already has an active review case.")
    case.status = "reopened"
    case.resolved_at = None
    case.version += 1
    _log(db, ctx, case, "reopened", payload.reason, version=case.version,
         previous_status="resolved", status=case.status)
    return _commit_case(db, case)
