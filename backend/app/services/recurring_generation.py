"""Recurring invoice generation and scheduling service.

Phase 3 — T3.9

The batch worker and the per-occurrence retry entry point share one
locked processing path. The caller owns the surrounding transaction:
draft creation, the occurrence update, the audit event, and the
schedule advance are flushed in that single transaction and are only
made durable by the caller's commit. Unexpected failures propagate to
the caller with their traceback instead of being swallowed.
"""

import calendar
import uuid
from datetime import date, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.domain.audit import record_audit_event
from app.domain.billing import (
    financial_year_for_date,
    round_half_up_line_subtotal,
    workspace_today,
)
from app.models import Invoice, InvoiceLine
from app.models.core import Customer
from app.models.recurring_occurrences import RecurringOccurrence
from app.models.recurring_template_lines import RecurringTemplateLine
from app.models.recurring_templates import RecurringTemplate


def _add_months(d: date, months: int, anchor_day: int | None = None) -> date:
    total = (d.year * 12 + (d.month - 1)) + months
    year, month_zero = divmod(total, 12)
    month = month_zero + 1
    if anchor_day is not None:
        day = min(anchor_day, calendar.monthrange(year, month)[1])
    else:
        day = min(d.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _clamp_anchor_day(d: date) -> date:
    return _add_months(d, 1)


def _advance_schedule_date(
    base: date, interval: str, interval_count: int | None, anchor_day: int | None = None
) -> date:
    count = interval_count if interval_count is not None else 1
    if count < 1:
        count = 1
    normalized = (interval or "").strip().lower()
    if normalized in ("monthly", "month", "months"):
        return _add_months(base, count, anchor_day)
    if normalized in ("quarterly", "quarter", "quarters"):
        return _add_months(base, 3 * count, anchor_day)
    if normalized in ("yearly", "annual", "year", "years"):
        return _add_months(base, 12 * count, anchor_day)
    if normalized in ("weekly", "week", "weeks"):
        return base + timedelta(days=7 * count)
    if normalized in ("daily", "day", "days"):
        return base + timedelta(days=count)
    return _add_months(base, count, anchor_day)


def _coerce_uuid(value: uuid.UUID | str) -> uuid.UUID:
    if isinstance(value, uuid.UUID):
        return value
    return uuid.UUID(str(value))


def _lock_template(db: Session, template_id: uuid.UUID) -> RecurringTemplate | None:
    return db.scalar(
        select(RecurringTemplate)
        .where(RecurringTemplate.id == template_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _lock_occurrence(db: Session, occurrence_id: uuid.UUID) -> RecurringOccurrence | None:
    return db.scalar(
        select(RecurringOccurrence)
        .where(RecurringOccurrence.id == occurrence_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _draft_for_occurrence(db: Session, occ: RecurringOccurrence) -> Invoice | None:
    reference = occ.draft_invoice_reference
    if not reference:
        return None
    try:
        draft_id = uuid.UUID(str(reference))
    except (ValueError, TypeError):
        return None
    draft = db.get(Invoice, draft_id)
    if draft is None or draft.workspace_id != occ.workspace_id:
        return None
    return draft


def _load_active_template_lines(
    db: Session, *, workspace_id: uuid.UUID, template_id: uuid.UUID
) -> list[RecurringTemplateLine]:
    return list(
        db.scalars(
            select(RecurringTemplateLine)
            .where(
                RecurringTemplateLine.workspace_id == workspace_id,
                RecurringTemplateLine.template_id == template_id,
                RecurringTemplateLine.is_active.is_(True),
            )
            .order_by(RecurringTemplateLine.line_order.asc())
        ).all()
    )


def _create_draft_invoice_with_lines(
    db: Session,
    *,
    workspace_id: uuid.UUID | str,
    customer_id: uuid.UUID | str,
    template_id: uuid.UUID | str,
    scheduled_date: date,
    issue_date: date,
    template_lines: list[RecurringTemplateLine] | None = None,
) -> Invoice | None:
    ws_id = _coerce_uuid(workspace_id)
    cust_id = _coerce_uuid(customer_id)
    tpl_id = _coerce_uuid(template_id)

    lines = (
        template_lines
        if template_lines is not None
        else _load_active_template_lines(db, workspace_id=ws_id, template_id=tpl_id)
    )
    if not lines:
        return None

    computed: list[tuple[RecurringTemplateLine, int, int, int]] = []
    subtotal_minor = 0
    tax_total_minor = 0
    for line in lines:
        line_subtotal = round_half_up_line_subtotal(
            line.quantity_milli, line.unit_price_minor
        )
        tax_rate_bps = line.tax_rate_bps if line.tax_rate_bps is not None else 0
        tax_amount_minor = (line_subtotal * tax_rate_bps) // 10000
        line_total_minor = line_subtotal + tax_amount_minor
        computed.append((line, tax_rate_bps, tax_amount_minor, line_total_minor))
        subtotal_minor += line_subtotal
        tax_total_minor += tax_amount_minor

    draft_invoice = Invoice(
        id=uuid.uuid4(),
        workspace_id=ws_id,
        customer_id=cust_id,
        lifecycle_status="draft",
        payment_status="unpaid",
        invoice_number=None,
        financial_year=financial_year_for_date(issue_date),
        issue_date=issue_date,
        due_date=issue_date + timedelta(days=30),
        currency_code="INR",
        subtotal_minor=subtotal_minor,
        tax_total_minor=tax_total_minor,
        total_minor=subtotal_minor + tax_total_minor,
        version=1,
    )
    db.add(draft_invoice)
    db.flush()

    for line, tax_rate_bps, tax_amount_minor, line_total_minor in computed:
        db.add(
            InvoiceLine(
                id=uuid.uuid4(),
                workspace_id=ws_id,
                invoice_id=draft_invoice.id,
                line_order=line.line_order,
                description=line.description,
                sac_hsn_code=getattr(line, "sac_hsn_code", None),
                quantity_milli=line.quantity_milli,
                unit_price_minor=line.unit_price_minor,
                tax_rate_bps=tax_rate_bps,
                tax_amount_minor=tax_amount_minor,
                line_total_minor=line_total_minor,
            )
        )
    db.flush()
    return draft_invoice


def _ensure_next_occurrence(
    db: Session, template: RecurringTemplate, next_run_date: date
) -> None:
    """Ensure a pending occurrence exists for the template's next_run_date."""
    next_key = next_run_date.isoformat()
    existing_id = db.scalar(
        select(RecurringOccurrence.id).where(
            RecurringOccurrence.workspace_id == template.workspace_id,
            RecurringOccurrence.template_id == template.id,
            or_(
                RecurringOccurrence.occurrence_key == next_key,
                RecurringOccurrence.scheduled_date == next_run_date,
            ),
        )
    )
    if existing_id is None:
        db.add(
            RecurringOccurrence(
                id=uuid.uuid4(),
                workspace_id=template.workspace_id,
                template_id=template.id,
                scheduled_date=next_run_date,
                occurrence_key=next_key,
                status="pending",
            )
        )


def _process_locked_occurrence(
    db: Session, template: RecurringTemplate, occ: RecurringOccurrence, issue_date: date
) -> Invoice | None:
    if occ.status != "pending":
        return None
    if template.workspace_id != occ.workspace_id:
        return None
    if template.customer_id is None:
        return None

    customer = db.scalar(
        select(Customer).where(
            Customer.workspace_id == template.workspace_id,
            Customer.id == template.customer_id,
        )
    )
    if customer is None:
        return None

    lines = _load_active_template_lines(
        db, workspace_id=template.workspace_id, template_id=template.id
    )
    if not lines:
        return None

    draft_invoice = _create_draft_invoice_with_lines(
        db,
        workspace_id=template.workspace_id,
        customer_id=template.customer_id,
        template_id=template.id,
        scheduled_date=occ.scheduled_date,
        issue_date=issue_date,
        template_lines=lines,
    )
    if draft_invoice is None:
        return None

    base_date = template.next_run_date or occ.scheduled_date
    next_run_date = _advance_schedule_date(
        base_date, template.interval, template.interval_count, template.anchor_day
    )

    occ.draft_invoice_reference = str(draft_invoice.id)
    occ.status = "generated"
    template.next_run_date = next_run_date

    _ensure_next_occurrence(db, template, next_run_date)

    record_audit_event(
        db,
        workspace_id=template.workspace_id,
        actor_id=None,
        actor_role="system",
        action="recurring_invoice.generated",
        resource_type="invoice",
        resource_id=draft_invoice.id,
        payload={
            "template_id": str(template.id),
            "occurrence_id": str(occ.id),
            "occurrence_key": occ.occurrence_key,
            "scheduled_date": occ.scheduled_date.isoformat(),
            "total_minor": draft_invoice.total_minor,
            "next_run_date": next_run_date.isoformat(),
        },
    )
    db.flush()
    return draft_invoice


def _workspace_today() -> date:
    tz_name = settings.timezone or "Asia/Kolkata"
    return workspace_today(tz_name)


def _generate_for_occurrence(
    db: Session,
    occurrence_ref: uuid.UUID | str | RecurringOccurrence,
    issue_date: date | None = None,
) -> tuple[Invoice | None, bool]:
    if isinstance(occurrence_ref, RecurringOccurrence):
        occurrence_id = occurrence_ref.id
    else:
        occurrence_id = _coerce_uuid(occurrence_ref)

    occ = _lock_occurrence(db, occurrence_id)
    if occ is None:
        return None, False

    if occ.status == "generated":
        return _draft_for_occurrence(db, occ), False
    if occ.status != "pending":
        return None, False

    template = _lock_template(db, occ.template_id)
    if template is None:
        return None, False

    draft_invoice = _process_locked_occurrence(
        db, template, occ, issue_date or _workspace_today()
    )
    return draft_invoice, draft_invoice is not None


def generate_recurring_invoice_for_occurrence(
    db: Session,
    occurrence_ref: uuid.UUID | str | RecurringOccurrence,
) -> Invoice | None:
    draft_invoice, _newly_created = _generate_for_occurrence(db, occurrence_ref)
    return draft_invoice


def retry_recurring_occurrence(
    db: Session,
    occurrence_ref: uuid.UUID | str | RecurringOccurrence,
) -> Invoice | None:
    return generate_recurring_invoice_for_occurrence(db, occurrence_ref)


def generate_recurring_invoices(
    db: Session,
    limit: int | None = None,
    *,
    workspace_id: uuid.UUID | None = None,
) -> int:
    today = _workspace_today()

    query = select(RecurringOccurrence.id).where(
        RecurringOccurrence.scheduled_date <= today,
        RecurringOccurrence.status == "pending",
    )
    if workspace_id is not None:
        query = query.where(RecurringOccurrence.workspace_id == workspace_id)
    query = query.order_by(
        RecurringOccurrence.scheduled_date.asc(), RecurringOccurrence.id.asc()
    )
    if limit is not None:
        query = query.limit(limit)

    due_occurrence_ids = list(db.scalars(query).all())
    if not due_occurrence_ids:
        return 0

    created = 0
    for occurrence_id in due_occurrence_ids:
        draft_invoice, newly_created = _generate_for_occurrence(db, occurrence_id, today)
        if newly_created and draft_invoice is not None:
            created += 1
    return created
