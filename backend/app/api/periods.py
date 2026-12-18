"""Period status, audited workspace transitions, and DEC-14 month-end snapshots."""

import uuid
from datetime import date, datetime, timezone
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Path
from fastapi.responses import JSONResponse
from pydantic import BaseModel, StringConstraints
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import WorkspaceContext, require_permission, verify_trusted_origin
from app.core.permissions import Permission
from app.domain.audit import record_audit_event
from app.domain.periods import lock_financial_workspace
from app.domain.reports import (
    SNAPSHOT_REPORT_TYPE,
    build_month_end_snapshot_payload,
    compute_content_hash,
)
from app.models.core import (
    AuditEvent,
    ClosedPeriod,
    PeriodCloseEvent,
    PeriodReportingSnapshot,
    User,
)

router = APIRouter(prefix="/v1/workspaces/{workspace_id}/periods", tags=["periods"])
Month = Annotated[str, Path(pattern=r"^[0-9]{4}-(0[1-9]|1[0-2])$")]
Database = Annotated[Session, Depends(get_db)]
CSRF = [Depends(verify_trusted_origin)]


class ReopenRequest(BaseModel):
    reason: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)
    ]


class PeriodEvent(BaseModel):
    id: uuid.UUID
    action: str
    actor_id: uuid.UUID | None
    actor_name: str | None
    actor_role: str | None
    created_at: datetime
    reason: str | None
    severity: str | None


class PeriodOut(BaseModel):
    period_ym: str
    status: Literal["open", "closed", "reopened"]
    closed_at: datetime | None = None
    reopened_at: datetime | None = None
    reopen_reason: str | None = None
    history: list[PeriodEvent]
    snapshot_id: uuid.UUID | None = None
    snapshot_version: int | None = None
    snapshot_as_of_date: date | None = None
    snapshot_content_hash: str | None = None


class PeriodSnapshotSummaryOut(BaseModel):
    snapshot_id: uuid.UUID
    workspace_id: uuid.UUID
    closed_period_id: uuid.UUID
    period_ym: str
    report_type: str
    snapshot_version: int
    as_of_date: date
    currency_code: str
    total_outstanding_minor: int
    content_hash: str
    created_by: uuid.UUID | None
    created_at: datetime


class PeriodSnapshotOut(PeriodSnapshotSummaryOut):
    payload_json: dict[str, Any]


def _validate_month(month: str) -> None:
    if month.startswith("0000"):
        raise HTTPException(422, "Period year must be at least 0001.")


def _find(db: Session, ws: uuid.UUID, month: str) -> ClosedPeriod | None:
    _validate_month(month)
    return db.scalar(
        select(ClosedPeriod).where(
            ClosedPeriod.workspace_id == ws, ClosedPeriod.period_ym == month
        )
    )


def _out(
    db: Session,
    month: str,
    row: ClosedPeriod | None,
    *,
    snapshot: PeriodReportingSnapshot | None = None,
) -> PeriodOut:
    if row is None:
        return PeriodOut(period_ym=month, status="open", history=[])
    history = db.execute(
        select(AuditEvent, User.full_name)
        .outerjoin(User, User.id == AuditEvent.actor_id)
        .where(
            AuditEvent.workspace_id == row.workspace_id,
            AuditEvent.resource_type == "closed_period",
            AuditEvent.resource_id == row.id,
            AuditEvent.action.in_(("period.closed", "period.reopened")),
        )
        .order_by(AuditEvent.created_at.desc(), AuditEvent.id.desc())
    ).all()
    return PeriodOut(
        period_ym=month,
        status=row.status,
        closed_at=row.closed_at,
        reopened_at=row.reopened_at,
        reopen_reason=row.reopen_reason,
        history=[
            PeriodEvent(
                id=event.id,
                action=event.action,
                actor_id=event.actor_id,
                actor_name=name,
                actor_role=event.actor_role,
                created_at=event.created_at,
                reason=event.payload.get("reason"),
                severity=event.payload.get("severity"),
            )
            for event, name in history
        ],
        snapshot_id=snapshot.id if snapshot is not None else None,
        snapshot_version=snapshot.snapshot_version if snapshot is not None else None,
        snapshot_as_of_date=snapshot.as_of_date if snapshot is not None else None,
        snapshot_content_hash=snapshot.content_hash if snapshot is not None else None,
    )


def _snapshot_summary_out(row: PeriodReportingSnapshot) -> PeriodSnapshotSummaryOut:
    return PeriodSnapshotSummaryOut(
        snapshot_id=row.id,
        workspace_id=row.workspace_id,
        closed_period_id=row.closed_period_id,
        period_ym=row.period_ym,
        report_type=row.report_type,
        snapshot_version=row.snapshot_version,
        as_of_date=row.as_of_date,
        currency_code=row.currency_code,
        total_outstanding_minor=row.total_outstanding_minor,
        content_hash=row.content_hash,
        created_by=row.created_by,
        created_at=row.created_at,
    )


def _snapshot_out(row: PeriodReportingSnapshot) -> PeriodSnapshotOut:
    return PeriodSnapshotOut(
        snapshot_id=row.id,
        workspace_id=row.workspace_id,
        closed_period_id=row.closed_period_id,
        period_ym=row.period_ym,
        report_type=row.report_type,
        snapshot_version=row.snapshot_version,
        as_of_date=row.as_of_date,
        currency_code=row.currency_code,
        total_outstanding_minor=row.total_outstanding_minor,
        content_hash=row.content_hash,
        created_by=row.created_by,
        created_at=row.created_at,
        payload_json=row.payload_json,
    )


def _close_request_hash(period_ym: str) -> str:
    return compute_content_hash({"op": "period.close", "period_ym": period_ym})


@router.get("/{ym}")
def get_period(
    ym: Month,
    db: Database,
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_READ)),
) -> PeriodOut:
    return _out(db, ym, _find(db, ctx.workspace.id, ym))


@router.get("/{ym}/snapshots")
def list_period_snapshots(
    ym: Month,
    db: Database,
    ctx: WorkspaceContext = Depends(require_permission(Permission.SNAPSHOT_READ)),
) -> JSONResponse:
    _validate_month(ym)
    rows = db.scalars(
        select(PeriodReportingSnapshot)
        .where(
            PeriodReportingSnapshot.workspace_id == ctx.workspace.id,
            PeriodReportingSnapshot.period_ym == ym,
            PeriodReportingSnapshot.report_type == SNAPSHOT_REPORT_TYPE,
        )
        .order_by(PeriodReportingSnapshot.snapshot_version.asc())
    ).all()
    payload = [_snapshot_summary_out(row).model_dump(mode="json") for row in rows]
    return JSONResponse(
        content=payload,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/{ym}/snapshots/latest")
def get_latest_period_snapshot(
    ym: Month,
    db: Database,
    ctx: WorkspaceContext = Depends(require_permission(Permission.SNAPSHOT_READ)),
) -> JSONResponse:
    _validate_month(ym)
    row = db.scalar(
        select(PeriodReportingSnapshot)
        .where(
            PeriodReportingSnapshot.workspace_id == ctx.workspace.id,
            PeriodReportingSnapshot.period_ym == ym,
            PeriodReportingSnapshot.report_type == SNAPSHOT_REPORT_TYPE,
        )
        .order_by(PeriodReportingSnapshot.snapshot_version.desc())
        .limit(1)
    )
    if row is None:
        raise HTTPException(
            status_code=404,
            detail="No reporting snapshot found for period.",
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(
        content=_snapshot_out(row).model_dump(mode="json"),
        headers={"Cache-Control": "no-store"},
    )


@router.get("/{ym}/snapshots/{snapshot_version}")
def get_period_snapshot_version(
    ym: Month,
    snapshot_version: int = Path(..., ge=1),
    db: Session = Depends(get_db),
    ctx: WorkspaceContext = Depends(require_permission(Permission.SNAPSHOT_READ)),
) -> JSONResponse:
    _validate_month(ym)
    row = db.scalar(
        select(PeriodReportingSnapshot).where(
            PeriodReportingSnapshot.workspace_id == ctx.workspace.id,
            PeriodReportingSnapshot.period_ym == ym,
            PeriodReportingSnapshot.report_type == SNAPSHOT_REPORT_TYPE,
            PeriodReportingSnapshot.snapshot_version == snapshot_version,
        )
    )
    if row is None:
        raise HTTPException(
            status_code=404,
            detail="Reporting snapshot version not found for period.",
            headers={"Cache-Control": "no-store"},
        )
    return JSONResponse(
        content=_snapshot_out(row).model_dump(mode="json"),
        headers={"Cache-Control": "no-store"},
    )


@router.post("/{ym}/close", dependencies=CSRF)
def close_period(
    ym: Month,
    db: Database,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: WorkspaceContext = Depends(require_permission(Permission.PERIOD_CLOSE)),
) -> JSONResponse:
    _validate_month(ym)
    normalized_key: str | None = None
    if idempotency_key is not None:
        normalized_key = idempotency_key.strip()
        if not normalized_key or len(normalized_key) > 255:
            raise HTTPException(
                422, "Idempotency-Key must be between 1 and 255 characters."
            )

    request_hash = _close_request_hash(ym)
    workspace = lock_financial_workspace(db, ctx.workspace.id)

    if normalized_key is not None:
        existing_event = db.scalar(
            select(PeriodCloseEvent).where(
                PeriodCloseEvent.workspace_id == workspace.id,
                PeriodCloseEvent.idempotency_key == normalized_key,
            )
        )
        if existing_event is not None:
            if existing_event.request_body_hash != request_hash:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "IDEMPOTENCY_KEY_CONFLICT",
                        "message": (
                            "Idempotency-Key reused for a different period close request."
                        ),
                    },
                    headers={"Cache-Control": "no-store"},
                )
            return JSONResponse(
                status_code=existing_event.result_status,
                content=existing_event.result_body,
                headers={"Cache-Control": "no-store"},
            )

    row = db.scalar(
        select(ClosedPeriod)
        .where(
            ClosedPeriod.workspace_id == workspace.id,
            ClosedPeriod.period_ym == ym,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    previous = row.status if row else "open"
    if previous == "closed":
        raise HTTPException(409, "This period is already closed.")

    now = datetime.now(timezone.utc)
    if row is None:
        row = ClosedPeriod(workspace_id=workspace.id, period_ym=ym)
        db.add(row)
    row.status = "closed"
    row.closed_by = ctx.user.id
    row.closed_at = now
    row.reopened_by = row.reopened_at = row.reopen_reason = None
    db.flush()

    as_of_date, total_outstanding_minor, payload_json, content_hash = (
        build_month_end_snapshot_payload(db, workspace=workspace, period_ym=ym)
    )
    max_version = int(
        db.scalar(
            select(
                func.coalesce(
                    func.max(PeriodReportingSnapshot.snapshot_version), 0
                )
            ).where(
                PeriodReportingSnapshot.workspace_id == workspace.id,
                PeriodReportingSnapshot.period_ym == ym,
                PeriodReportingSnapshot.report_type == SNAPSHOT_REPORT_TYPE,
            )
        )
        or 0
    )
    snapshot = PeriodReportingSnapshot(
        workspace_id=workspace.id,
        closed_period_id=row.id,
        period_ym=ym,
        report_type=SNAPSHOT_REPORT_TYPE,
        snapshot_version=max_version + 1,
        as_of_date=as_of_date,
        currency_code=workspace.base_currency,
        total_outstanding_minor=total_outstanding_minor,
        payload_json=payload_json,
        content_hash=content_hash,
        created_by=ctx.user.id,
        created_at=now,
    )
    db.add(snapshot)
    db.flush()

    close_event = record_audit_event(
        db,
        workspace_id=workspace.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="period.closed",
        resource_type="closed_period",
        resource_id=row.id,
        payload={
            "period_ym": ym,
            "previous_status": previous,
            "status": row.status,
            "snapshot_id": str(snapshot.id),
            "snapshot_version": snapshot.snapshot_version,
            "as_of_date": as_of_date.isoformat(),
            "content_hash": content_hash,
        },
    )
    close_event.created_at = now

    snap_event = record_audit_event(
        db,
        workspace_id=workspace.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="period.snapshot_created",
        resource_type="period_reporting_snapshot",
        resource_id=snapshot.id,
        payload={
            "period_ym": ym,
            "closed_period_id": str(row.id),
            "snapshot_id": str(snapshot.id),
            "snapshot_version": snapshot.snapshot_version,
            "report_type": SNAPSHOT_REPORT_TYPE,
            "as_of_date": as_of_date.isoformat(),
            "total_outstanding_minor": total_outstanding_minor,
            "content_hash": content_hash,
        },
    )
    snap_event.created_at = now
    db.flush()

    result_body = _out(db, ym, row, snapshot=snapshot).model_dump(mode="json")
    if normalized_key is not None:
        db.add(
            PeriodCloseEvent(
                workspace_id=workspace.id,
                idempotency_key=normalized_key,
                period_ym=ym,
                request_body_hash=request_hash,
                closed_period_id=row.id,
                snapshot_id=snapshot.id,
                result_status=200,
                result_body=result_body,
                created_at=now,
            )
        )
        db.flush()

    db.commit()
    return JSONResponse(
        status_code=200,
        content=result_body,
        headers={"Cache-Control": "no-store"},
    )


@router.post("/{ym}/reopen", dependencies=CSRF)
def reopen_period(
    ym: Month,
    payload: ReopenRequest,
    db: Database,
    ctx: WorkspaceContext = Depends(require_permission(Permission.PERIOD_REOPEN)),
) -> PeriodOut:
    workspace = lock_financial_workspace(db, ctx.workspace.id)
    row = _find(db, workspace.id, ym)
    previous = row.status if row else "open"
    if row is None or previous != "closed":
        raise HTTPException(409, "Only a closed period can be reopened.")

    now = datetime.now(timezone.utc)
    row.status = "reopened"
    row.reopened_by = ctx.user.id
    row.reopened_at = now
    row.reopen_reason = payload.reason
    db.flush()

    event = record_audit_event(
        db,
        workspace_id=workspace.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="period.reopened",
        resource_type="closed_period",
        resource_id=row.id,
        payload={
            "period_ym": ym,
            "previous_status": previous,
            "status": row.status,
            "reason": payload.reason,
            "severity": "high",
        },
    )
    event.created_at = now
    db.flush()
    result = _out(db, ym, row)
    db.commit()
    return result
