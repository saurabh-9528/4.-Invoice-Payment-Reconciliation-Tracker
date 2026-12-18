"""Workspace calendar and transaction-scoped close guard."""

import uuid
from collections.abc import Iterable
from datetime import date, datetime
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.deps import WorkspaceContext
from app.domain.audit import record_audit_event
from app.domain.billing import workspace_today
from app.models.core import ClosedPeriod, Workspace


def lock_financial_workspace(db: Session, workspace_id: uuid.UUID) -> Workspace:
    workspace = db.scalar(
        select(Workspace).where(Workspace.id == workspace_id)
        .with_for_update().execution_options(populate_existing=True)
    )
    if workspace is None:
        raise HTTPException(403, "Workspace not found.")
    return workspace


def period_month(day: date) -> str:
    return f"{day.year:04d}-{day.month:02d}"


def workspace_day(instant: datetime, workspace: Workspace) -> date:
    return instant.astimezone(ZoneInfo(workspace.timezone)).date()


def guard_periods(
    db: Session, ctx: WorkspaceContext, workspace: Workspace, operation: str,
    dates: Iterable[date | None],
) -> None:
    """Check effective dates after locking the same workspace row as close."""
    days = sorted({day for day in dates if day is not None})
    if not days:
        return
    months = {period_month(day) for day in days}
    periods = db.scalars(select(ClosedPeriod).where(
        ClosedPeriod.workspace_id == workspace.id, ClosedPeriod.period_ym.in_(months),
    )).all()
    closed = {period.period_ym for period in periods if period.status == "closed"}
    if closed:
        names = ", ".join(sorted(closed))
        raise HTTPException(422, detail={
            "code": "PERIOD_CLOSED",
            "message": f"Financial period {names} is closed. Ask a workspace owner to reopen it before retrying.",
            "periods": sorted(closed),
            "effective_dates": [day.isoformat() for day in days if period_month(day) in closed],
        })

    today = workspace_today(workspace.timezone)
    for period in periods:
        past_dates = [day.isoformat() for day in days if day < today and period_month(day) == period.period_ym]
        if past_dates and period.status == "reopened":
            record_audit_event(
                db, workspace_id=workspace.id, actor_id=ctx.user.id, actor_role=ctx.membership.role,
                action="period.backdated_adjustment", resource_type="closed_period", resource_id=period.id,
                payload={"severity": "high", "period_ym": period.period_ym, "operation": operation,
                         "effective_dates": past_dates},
            )
