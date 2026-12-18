import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import WorkspaceContext, require_permission, verify_trusted_origin
from app.core.permissions import Permission
from app.domain.audit import record_audit_event
from app.domain.billing import round_half_up_line_subtotal, workspace_today
from app.domain.periods import lock_financial_workspace
from app.models.core import Customer
from app.models.recurring_occurrences import RecurringOccurrence
from app.models.recurring_template_lines import RecurringTemplateLine
from app.models.recurring_templates import RecurringTemplate
from app.schemas.recurring_template import (
    RecurringTemplateCreate,
    RecurringTemplateLineOut,
    RecurringTemplateOut,
)

router = APIRouter(
    prefix="/v1/workspaces/{workspace_id}/recurring-templates",
    tags=["recurring-templates"],
)

_ALLOWED_INTERVALS = frozenset({"daily", "weekly", "monthly", "quarterly", "yearly"})
_MAX_INT32 = 2_147_483_647


def _serialize_template(db: Session, template: RecurringTemplate) -> RecurringTemplateOut:
    lines = db.scalars(
        select(RecurringTemplateLine)
        .where(
            RecurringTemplateLine.workspace_id == template.workspace_id,
            RecurringTemplateLine.template_id == template.id,
        )
        .order_by(RecurringTemplateLine.line_order.asc())
    ).all()
    return RecurringTemplateOut(
        id=template.id,
        workspace_id=template.workspace_id,
        customer_id=template.customer_id,
        template_name=template.template_name,
        description=template.description,
        interval=template.interval,
        interval_count=template.interval_count,
        next_run_date=template.next_run_date,
        anchor_day=template.anchor_day,
        lines=[RecurringTemplateLineOut.model_validate(ln) for ln in lines],
        created_at=template.created_at,
        updated_at=template.updated_at,
    )


@router.post(
    "",
    response_model=RecurringTemplateOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(verify_trusted_origin)],
    summary="Create a recurring invoice template and initial schedule",
)
def create_recurring_template(
    payload: RecurringTemplateCreate,
    ctx: WorkspaceContext = Depends(require_permission(Permission.BILLING_WRITE_DRAFT)),
    db: Session = Depends(get_db),
) -> RecurringTemplateOut:
    """Create a recurring template, its lines, initial pending occurrence, and audit event atomically."""
    ws = lock_financial_workspace(db, ctx.workspace.id)

    customer = db.scalar(
        select(Customer).where(
            Customer.workspace_id == ws.id,
            Customer.id == payload.customer_id,
            Customer.is_archived.is_(False),
        )
    )
    if customer is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Active customer not found in workspace.",
        )

    today = workspace_today(ws.timezone)
    if payload.initial_scheduled_date < today:
        raise HTTPException(
            status_code=422,
            detail="initial_scheduled_date cannot be in the past; use workspace today or a future date.",
        )

    template_name = payload.template_name.strip()
    if not template_name or len(template_name) > 128:
        raise HTTPException(
            status_code=422,
            detail="template_name must be 1..128 characters.",
        )

    interval = payload.interval.strip().lower()
    if interval not in _ALLOWED_INTERVALS:
        raise HTTPException(
            status_code=422,
            detail=f"interval must be one of {sorted(_ALLOWED_INTERVALS)}.",
        )

    if payload.interval_count < 1 or payload.interval_count > _MAX_INT32:
        raise HTTPException(
            status_code=422,
            detail="interval_count must be between 1 and 2147483647.",
        )

    if not payload.lines:
        raise HTTPException(
            status_code=422,
            detail="At least one recurring template line is required.",
        )

    template_id = uuid.uuid4()
    line_rows: list[RecurringTemplateLine] = []
    total_minor = 0
    for idx, item in enumerate(payload.lines, start=1):
        desc = item.description.strip()
        if not desc or len(desc) > 128:
            raise HTTPException(
                status_code=422,
                detail=f"Line {idx}: description must be 1..128 characters.",
            )
        if item.quantity_milli < 1 or item.quantity_milli > _MAX_INT32:
            raise HTTPException(
                status_code=422,
                detail=f"Line {idx}: quantity_milli must be between 1 and 2147483647.",
            )
        if item.unit_price_minor < 0 or item.unit_price_minor > _MAX_INT32:
            raise HTTPException(
                status_code=422,
                detail=f"Line {idx}: unit_price_minor must be between 0 and 2147483647.",
            )
        if item.tax_rate_bps != 0:
            raise HTTPException(
                status_code=422,
                detail=f"Line {idx}: tax_rate_bps must be 0 under DEC-05.",
            )
        total_minor += round_half_up_line_subtotal(
            item.quantity_milli, item.unit_price_minor
        )
        line_rows.append(
            RecurringTemplateLine(
                id=uuid.uuid4(),
                workspace_id=ws.id,
                template_id=template_id,
                line_order=idx,
                description=desc,
                quantity_milli=item.quantity_milli,
                unit_price_minor=item.unit_price_minor,
                tax_rate_bps=0,
                is_active=True,
            )
        )

    if total_minor <= 0:
        raise HTTPException(
            status_code=422,
            detail="Recurring template total must be greater than zero.",
        )

    description = (
        payload.description.strip() if payload.description is not None else None
    )
    if description == "":
        description = None

    anchor_day = payload.initial_scheduled_date.day
    template = RecurringTemplate(
        id=template_id,
        workspace_id=ws.id,
        customer_id=customer.id,
        interval=interval,
        interval_count=payload.interval_count,
        next_run_date=payload.initial_scheduled_date,
        anchor_day=anchor_day,
        template_name=template_name,
        description=description,
    )
    db.add(template)
    db.flush()

    for ln in line_rows:
        db.add(ln)

    initial_occ = RecurringOccurrence(
        id=uuid.uuid4(),
        workspace_id=ws.id,
        template_id=template.id,
        scheduled_date=payload.initial_scheduled_date,
        occurrence_key=payload.initial_scheduled_date.isoformat(),
        status="pending",
    )
    db.add(initial_occ)

    record_audit_event(
        db,
        workspace_id=ws.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="recurring_template.created",
        resource_type="recurring_template",
        resource_id=template.id,
        payload={
            "customer_id": str(customer.id),
            "interval": interval,
            "interval_count": payload.interval_count,
            "initial_scheduled_date": payload.initial_scheduled_date.isoformat(),
            "anchor_day": anchor_day,
            "line_count": len(line_rows),
        },
    )
    db.commit()
    db.refresh(template)
    return _serialize_template(db, template)


@router.get(
    "",
    response_model=list[RecurringTemplateOut],
    summary="List recurring invoice templates in the workspace",
)
def list_recurring_templates(
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_READ)),
    db: Session = Depends(get_db),
) -> list[RecurringTemplateOut]:
    """List recurring invoice templates scoped to the active workspace."""
    rows = db.scalars(
        select(RecurringTemplate)
        .where(RecurringTemplate.workspace_id == ctx.workspace.id)
        .order_by(RecurringTemplate.created_at.desc())
    ).all()
    return [_serialize_template(db, tpl) for tpl in rows]
