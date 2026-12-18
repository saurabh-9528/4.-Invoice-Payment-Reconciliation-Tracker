import uuid
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import WorkspaceContext, require_permission
from app.core.permissions import Permission
from app.domain.audit import record_audit_event
from app.domain.billing import workspace_today
from app.domain.reports import (
    build_aging_export_csv,
    build_aging_report,
    build_customer_statement,
    build_customer_statement_export_csv,
    build_reconciliation_export_csv,
    build_reconciliation_report,
)
from app.models.core import Customer, Workspace

router = APIRouter(prefix="/v1/workspaces/{workspace_id}/reports", tags=["reports"])


class AgingInvoiceItem(BaseModel):
    invoice_id: uuid.UUID
    invoice_number: str | None
    customer_id: uuid.UUID
    issue_date: date
    due_date: date
    days_past_due: int
    bucket: str
    total_minor: int
    credit_notes_applied_minor: int
    outstanding_minor: int


class AgingBuckets(BaseModel):
    current: int = 0
    days_1_30: int = 0
    days_31_60: int = 0
    days_61_90: int = 0
    days_90_plus: int = 0


class AgingReportOut(BaseModel):
    workspace_id: uuid.UUID
    as_of: date
    currency_code: str
    total_outstanding_minor: int
    buckets: AgingBuckets
    items: list[AgingInvoiceItem]


@router.get("/aging", response_model=AgingReportOut)
def get_aging_report(
    as_of: date | None = Query(default=None),
    customer_id: uuid.UUID | None = Query(default=None),
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_READ)),
    db: Session = Depends(get_db),
) -> AgingReportOut:
    """Compute Phase 1 baseline AR aging from issued invoices and credit notes.

    DEC-06 (T3.10-R): an opening-balance receivable joins this report only
    from its effective date onward (`as_of >= effective_date`) and is bucketed
    on its preserved original due date. It is absent for any earlier as-of
    date even though its original invoice dates are earlier.
    """
    as_of_date = as_of or workspace_today(ctx.workspace.timezone)
    report = build_aging_report(
        db,
        workspace=ctx.workspace,
        as_of_date=as_of_date,
        customer_id=customer_id,
    )
    return AgingReportOut.model_validate(report)


def _resolve_date_range(
    workspace: Workspace,
    from_date: date | None,
    to_date: date | None,
) -> tuple[date, date]:
    resolved_to = to_date or workspace_today(workspace.timezone)
    resolved_from = from_date or resolved_to.replace(day=1)
    if resolved_from > resolved_to:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_DATE_RANGE",
                "message": "from_date must not be after to_date.",
            },
            headers={"Cache-Control": "no-store"},
        )
    return resolved_from, resolved_to


def _get_workspace_customer(
    db: Session, *, workspace_id: uuid.UUID, customer_id: uuid.UUID
) -> Customer:
    customer = db.scalar(
        select(Customer).where(
            Customer.workspace_id == workspace_id,
            Customer.id == customer_id,
        )
    )
    if customer is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "CUSTOMER_NOT_FOUND", "message": "Customer not found in workspace."},
            headers={"Cache-Control": "no-store"},
        )
    return customer


def _csv_response(filename: str, csv_bytes: bytes) -> StreamingResponse:
    return StreamingResponse(
        iter([csv_bytes]),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/aging/export.csv")
def export_aging_csv(
    as_of: date | None = Query(default=None),
    customer_id: uuid.UUID | None = Query(default=None),
    ctx: WorkspaceContext = Depends(require_permission(Permission.REPORTS_EXPORT)),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """Export formula-safe UTF-8 CSV for live or historical as-of AR aging."""
    as_of_date = as_of or workspace_today(ctx.workspace.timezone)
    report, csv_bytes = build_aging_export_csv(
        db,
        workspace=ctx.workspace,
        as_of_date=as_of_date,
        customer_id=customer_id,
    )
    record_audit_event(
        db,
        workspace_id=ctx.workspace.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="report.exported",
        resource_type="report",
        resource_id=ctx.workspace.id,
        payload={
            "report_type": "aging",
            "format": "csv",
            "as_of": report["as_of"],
            "customer_id": str(customer_id) if customer_id else None,
            "row_count": len(report["items"]),
        },
    )
    db.commit()
    return _csv_response(f"aging-{report['as_of']}.csv", csv_bytes)


@router.get("/reconciliation")
def get_reconciliation_report(
    from_date: date | None = Query(default=None),
    to_date: date | None = Query(default=None),
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_READ)),
    db: Session = Depends(get_db),
) -> JSONResponse:
    """Return period collection, reconciliation metrics, and unmatched drill-downs."""
    resolved_from, resolved_to = _resolve_date_range(ctx.workspace, from_date, to_date)
    report = build_reconciliation_report(
        db,
        workspace=ctx.workspace,
        from_date=resolved_from,
        to_date=resolved_to,
    )
    return JSONResponse(content=report, headers={"Cache-Control": "no-store"})


@router.get("/reconciliation/export.csv")
def export_reconciliation_csv(
    from_date: date | None = Query(default=None),
    to_date: date | None = Query(default=None),
    ctx: WorkspaceContext = Depends(require_permission(Permission.REPORTS_EXPORT)),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """Export formula-safe UTF-8 CSV for the workspace reconciliation report."""
    resolved_from, resolved_to = _resolve_date_range(ctx.workspace, from_date, to_date)
    report, csv_bytes = build_reconciliation_export_csv(
        db,
        workspace=ctx.workspace,
        from_date=resolved_from,
        to_date=resolved_to,
    )
    record_audit_event(
        db,
        workspace_id=ctx.workspace.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="report.exported",
        resource_type="report",
        resource_id=ctx.workspace.id,
        payload={
            "report_type": "reconciliation",
            "format": "csv",
            "from_date": report["from_date"],
            "to_date": report["to_date"],
        },
    )
    db.commit()
    return _csv_response(
        f"reconciliation-{report['from_date']}-to-{report['to_date']}.csv",
        csv_bytes,
    )


@router.get("/customer-statements/{customer_id}")
def get_customer_statement(
    customer_id: uuid.UUID,
    from_date: date | None = Query(default=None),
    to_date: date | None = Query(default=None),
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_READ)),
    db: Session = Depends(get_db),
) -> JSONResponse:
    """Return customer statement with separated receipts/unapplied funds and receivable ledger."""
    customer = _get_workspace_customer(
        db, workspace_id=ctx.workspace.id, customer_id=customer_id
    )
    resolved_from, resolved_to = _resolve_date_range(ctx.workspace, from_date, to_date)
    statement = build_customer_statement(
        db,
        workspace=ctx.workspace,
        customer=customer,
        from_date=resolved_from,
        to_date=resolved_to,
    )
    return JSONResponse(content=statement, headers={"Cache-Control": "no-store"})


@router.get("/customer-statements/{customer_id}/export.csv")
def export_customer_statement_csv(
    customer_id: uuid.UUID,
    from_date: date | None = Query(default=None),
    to_date: date | None = Query(default=None),
    ctx: WorkspaceContext = Depends(require_permission(Permission.REPORTS_EXPORT)),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """Export formula-safe UTF-8 CSV for a workspace customer's statement."""
    customer = _get_workspace_customer(
        db, workspace_id=ctx.workspace.id, customer_id=customer_id
    )
    resolved_from, resolved_to = _resolve_date_range(ctx.workspace, from_date, to_date)
    statement, csv_bytes = build_customer_statement_export_csv(
        db,
        workspace=ctx.workspace,
        customer=customer,
        from_date=resolved_from,
        to_date=resolved_to,
    )
    record_audit_event(
        db,
        workspace_id=ctx.workspace.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="report.exported",
        resource_type="customer",
        resource_id=customer.id,
        payload={
            "report_type": "customer_statement",
            "format": "csv",
            "customer_id": str(customer.id),
            "from_date": statement["from_date"],
            "to_date": statement["to_date"],
            "movement_count": len(statement["receivable_movements"]),
        },
    )
    db.commit()
    return _csv_response(
        f"customer-statement-{customer.id}-{statement['from_date']}-to-{statement['to_date']}.csv",
        csv_bytes,
    )
