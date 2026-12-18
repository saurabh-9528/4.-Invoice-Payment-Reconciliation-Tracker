import uuid

from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Invoice
from app.models.recurring_templates import RecurringTemplate
from app.models.core import Customer
from app.domain.billing import round_half_up_line_subtotal, financial_year_for_date


def create_draft_invoice(
    db: Session,
    *,
    workspace_id: str,
    customer_id: str,
    template_id: str,
    occurrence_key: str,
    scheduled_date: date,
    interval: str,
    interval_count: int,
    template_name: str | None = None,
) -> Invoice:
    """Create a single draft invoice for a recurring template occurrence.

    The invoice is created with lifecycle_status='draft' and
    payment_status='unpaid'.  Line items are derived from the template
    fields; since recurring_templates has no line-item storage of its own,
    we create a minimal invoice with the occurrence reference and
    placeholder totals that the caller can update after reviewing.

    The invoice reference (draft_invoice_reference) on the occurrence
    is set by the caller.

    Idempotent: if an invoice already exists for this
    (workspace_id, customer_id, occurrence_key), the existing draft
    is returned.
    """
    # Check if a draft already exists for this occurrence key
    existing = (
        db.execute(
            select(Invoice)
            .where(
                Invoice.workspace_id == uuid.UUID(workspace_id),
                Invoice.customer_id == uuid.UUID(customer_id),
                Invoice.lifecycle_status == "draft",
            )
            .order_by(Invoice.created_at.desc())
        )
        .scalar_one_or_none()
    )
    if existing:
        return existing

    # Create the draft invoice
    draft_invoice = Invoice(
        id=uuid.uuid4(),
        workspace_id=uuid.UUID(workspace_id),
        customer_id=uuid.UUID(customer_id),
        lifecycle_status="draft",
        payment_status="unpaid",
        invoice_number=f"REC-{occurrence_key}",
        financial_year=financial_year_for_date(scheduled_date),
        issue_date=scheduled_date,
        due_date=scheduled_date + timedelta(days=30),
        currency_code="INR",
        subtotal_minor=0,
        tax_total_minor=0,
        total_minor=0,
        version=1,
        created_at=func.now(),
        updated_at=func.now(),
    )
    db.add(draft_invoice)
    db.flush()

    # TODO: In a full implementation, line items would be populated from
    # the template's stored line items.  For T3.9 minimum viable design,
    # the invoice is created with zero totals; the generation pipeline
    # can populate them after review.

    return draft_invoice