import uuid

from fastapi import HTTPException, status
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.domain.audit import record_audit_event
from app.domain.billing import round_half_up_line_subtotal, workspace_today
from app.domain.periods import lock_financial_workspace
from app.models.base import utc_now
from app.models.core import Customer, Invoice, InvoiceLine, Workspace
from app.models.quote_lines import QuoteLine
from app.models.quotes import Quote
from app.schemas.quote import QuoteAccept, QuoteConvertOut, QuoteCreate, QuoteOut, QuoteUpdate
from app.schemas.quote_line import QuoteLineInput, QuoteLineOut

_EDITABLE_STATUSES = frozenset({"draft", "sent"})
_PATCH_TARGET_STATUSES = frozenset({"draft", "sent", "declined"})
_ALL_QUOTE_STATUSES = frozenset({"draft", "sent", "accepted", "declined", "converted"})


def _build_quote_lines(
    workspace_id: uuid.UUID,
    quote_id: uuid.UUID,
    raw_lines: list[QuoteLineInput],
) -> tuple[list[QuoteLine], int]:
    if not raw_lines:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="At least one quote line is required.",
        )

    built: list[QuoteLine] = []
    total_minor = 0
    for idx, item in enumerate(raw_lines, start=1):
        desc = item.description.strip()
        if not desc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Line {idx}: description is required.",
            )
        sac = item.sac_hsn_code.strip() if item.sac_hsn_code is not None else None
        if sac == "":
            sac = None
        if sac is not None and len(sac) > 12:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Line {idx}: sac_hsn_code cannot exceed 12 characters.",
            )
        if item.quantity_milli <= 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Line {idx}: quantity_milli must be > 0.",
            )
        if item.unit_price_minor < 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Line {idx}: unit_price_minor must be >= 0.",
            )

        line_total = round_half_up_line_subtotal(item.quantity_milli, item.unit_price_minor)
        total_minor += line_total
        built.append(
            QuoteLine(
                workspace_id=workspace_id,
                quote_id=quote_id,
                line_order=idx,
                description=desc,
                sac_hsn_code=sac,
                quantity_milli=item.quantity_milli,
                unit_price_minor=item.unit_price_minor,
                tax_rate_bps=0,
                tax_amount_minor=0,
                line_total_minor=line_total,
            )
        )

    if total_minor <= 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Quote total must be greater than zero.",
        )
    return built, total_minor


def serialize_quote(db: Session, quote: Quote) -> QuoteOut:
    """Serialize a Quote along with its workspace-scoped QuoteLine items."""
    lines = db.scalars(
        select(QuoteLine)
        .where(
            QuoteLine.workspace_id == quote.workspace_id,
            QuoteLine.quote_id == quote.id,
        )
        .order_by(QuoteLine.line_order.asc())
    ).all()
    return QuoteOut(
        id=quote.id,
        workspace_id=quote.workspace_id,
        customer_id=quote.customer_id,
        reference_number=quote.reference_number,
        status=quote.status,
        quoted_amount_minor=quote.quoted_amount_minor,
        quoted_date=quote.quoted_date,
        valid_until=quote.valid_until,
        converted_invoice_id=quote.converted_invoice_id,
        version=quote.version,
        created_at=quote.created_at,
        updated_at=quote.updated_at,
        lines=[QuoteLineOut.model_validate(ln) for ln in lines],
    )


def _lock_quote_in_workspace(
    db: Session, workspace_id: uuid.UUID, quote_id: uuid.UUID
) -> Quote:
    quote = db.scalar(
        select(Quote)
        .where(Quote.workspace_id == workspace_id, Quote.id == quote_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if quote is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Quote not found in workspace.",
        )
    return quote


def _active_customer_in_workspace(
    db: Session, workspace_id: uuid.UUID, customer_id: uuid.UUID
) -> Customer:
    customer = db.scalar(
        select(Customer).where(
            Customer.workspace_id == workspace_id,
            Customer.id == customer_id,
            Customer.is_archived.is_(False),
        )
    )
    if customer is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Active customer not found in workspace.",
        )
    return customer


def create_quote(
    db: Session,
    *,
    workspace: Workspace,
    quote_in: QuoteCreate,
    actor_id: uuid.UUID,
    actor_role: str,
) -> QuoteOut:
    """Create a workspace-scoped draft quote and its lines in one transaction."""
    ws = lock_financial_workspace(db, workspace.id)
    customer = _active_customer_in_workspace(db, ws.id, quote_in.customer_id)

    quoted_date = quote_in.quoted_date or workspace_today(ws.timezone)
    if quote_in.valid_until is not None and quote_in.valid_until < quoted_date:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="valid_until cannot precede quoted_date.",
        )

    if quote_in.reference_number is not None:
        ref = quote_in.reference_number.strip()
        if not ref or len(ref) > 32:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="reference_number must be 1..32 characters.",
            )
    else:
        ref = f"Q-{quoted_date.strftime('%Y%m%d')}-{uuid.uuid4().hex[:8].upper()}"

    existing_ref = db.scalar(
        select(Quote.id).where(
            Quote.workspace_id == ws.id,
            Quote.reference_number == ref,
        )
    )
    if existing_ref is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Quote reference_number already exists in workspace.",
        )

    quote_id = uuid.uuid4()
    lines, total_minor = _build_quote_lines(ws.id, quote_id, quote_in.lines)

    now = utc_now()
    db_quote = Quote(
        id=quote_id,
        workspace_id=ws.id,
        customer_id=customer.id,
        reference_number=ref,
        status="draft",
        quoted_amount_minor=total_minor,
        quoted_date=quoted_date,
        valid_until=quote_in.valid_until,
        version=1,
        created_at=now,
        updated_at=now,
    )
    db.add(db_quote)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Quote reference_number already exists in workspace.",
        ) from exc

    for ln in lines:
        db.add(ln)

    record_audit_event(
        db,
        workspace_id=ws.id,
        actor_id=actor_id,
        actor_role=actor_role,
        action="quote.created",
        resource_type="quote",
        resource_id=db_quote.id,
        payload={
            "reference_number": db_quote.reference_number,
            "customer_id": str(customer.id),
            "quoted_amount_minor": total_minor,
            "line_count": len(lines),
        },
    )
    db.commit()
    db.refresh(db_quote)
    return serialize_quote(db, db_quote)


def get_quote(db: Session, workspace_id: uuid.UUID, quote_id: uuid.UUID) -> QuoteOut:
    """Get a single quote scoped to the active workspace."""
    quote = db.scalar(
        select(Quote).where(Quote.workspace_id == workspace_id, Quote.id == quote_id)
    )
    if quote is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Quote not found in workspace.",
        )
    return serialize_quote(db, quote)


def get_quotes(
    db: Session,
    workspace_id: uuid.UUID,
    quote_status: str | None = None,
    customer_id: uuid.UUID | None = None,
) -> list[QuoteOut]:
    """List workspace quotes with optional status and customer filters."""
    stmt = select(Quote).where(Quote.workspace_id == workspace_id)
    if quote_status is not None:
        if quote_status not in _ALL_QUOTE_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Unsupported quote status filter: {quote_status!r}",
            )
        stmt = stmt.where(Quote.status == quote_status)
    if customer_id is not None:
        stmt = stmt.where(Quote.customer_id == customer_id)
    rows = db.scalars(
        stmt.order_by(Quote.quoted_date.desc(), Quote.created_at.desc())
    ).all()
    return [serialize_quote(db, q) for q in rows]


def edit_quote(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    quote_id: uuid.UUID,
    quote_in: QuoteUpdate,
    actor_id: uuid.UUID,
    actor_role: str,
) -> QuoteOut:
    """Update an editable quote (draft/sent) enforcing expected_version optimistic locking."""
    ws = lock_financial_workspace(db, workspace_id)
    db_quote = _lock_quote_in_workspace(db, ws.id, quote_id)

    if db_quote.version != quote_in.expected_version:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Quote version mismatch; reload and retry.",
        )

    if db_quote.status not in _EDITABLE_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Quote cannot be edited in status '{db_quote.status}'.",
        )

    if quote_in.customer_id is not None:
        customer = _active_customer_in_workspace(db, ws.id, quote_in.customer_id)
        db_quote.customer_id = customer.id

    if quote_in.status is not None:
        if quote_in.status not in _ALL_QUOTE_STATUSES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Invalid quote status: {quote_in.status!r}",
            )
        if quote_in.status != db_quote.status:
            allowed_next = (
                {"sent", "declined"} if db_quote.status == "draft" else {"declined"}
            )
            if quote_in.status not in allowed_next or quote_in.status not in _PATCH_TARGET_STATUSES:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Cannot transition quote from '{db_quote.status}' to "
                        f"'{quote_in.status}' via PATCH."
                    ),
                )
            db_quote.status = quote_in.status

    fields_set = quote_in.model_fields_set
    effective_quoted_date = (
        quote_in.quoted_date
        if quote_in.quoted_date is not None
        else db_quote.quoted_date
    )
    if "valid_until" in fields_set:
        effective_valid_until = quote_in.valid_until
    else:
        effective_valid_until = db_quote.valid_until

    if effective_valid_until is not None and effective_valid_until < effective_quoted_date:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="valid_until cannot precede quoted_date.",
        )

    db_quote.quoted_date = effective_quoted_date
    db_quote.valid_until = effective_valid_until

    if quote_in.lines is not None:
        new_lines, total_minor = _build_quote_lines(ws.id, db_quote.id, quote_in.lines)
        db.execute(
            delete(QuoteLine).where(
                QuoteLine.workspace_id == ws.id,
                QuoteLine.quote_id == db_quote.id,
            )
        )
        db.flush()
        for ln in new_lines:
            db.add(ln)
        db_quote.quoted_amount_minor = total_minor

    db_quote.version += 1
    db_quote.updated_at = utc_now()

    record_audit_event(
        db,
        workspace_id=ws.id,
        actor_id=actor_id,
        actor_role=actor_role,
        action="quote.updated",
        resource_type="quote",
        resource_id=db_quote.id,
        payload={
            "status": db_quote.status,
            "quoted_amount_minor": db_quote.quoted_amount_minor,
            "version": db_quote.version,
        },
    )
    db.commit()
    db.refresh(db_quote)
    return serialize_quote(db, db_quote)


def accept_quote(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    quote_id: uuid.UUID,
    acceptance: QuoteAccept | None,
    actor_id: uuid.UUID,
    actor_role: str,
) -> QuoteOut:
    """Record acceptance of a draft or sent quote in one locked transaction."""
    ws = lock_financial_workspace(db, workspace_id)
    db_quote = _lock_quote_in_workspace(db, ws.id, quote_id)

    if (
        acceptance is not None
        and acceptance.expected_version is not None
        and db_quote.version != acceptance.expected_version
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Quote version mismatch; reload and retry.",
        )

    if db_quote.status not in _EDITABLE_STATUSES:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Quote cannot be accepted in status '{db_quote.status}'.",
        )

    if db_quote.customer_id is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Quote has no customer assigned.",
        )

    db_quote.status = "accepted"
    db_quote.version += 1
    db_quote.updated_at = utc_now()

    record_audit_event(
        db,
        workspace_id=ws.id,
        actor_id=actor_id,
        actor_role=actor_role,
        action="quote.accepted",
        resource_type="quote",
        resource_id=db_quote.id,
        payload={
            "reference_number": db_quote.reference_number,
            "quoted_amount_minor": db_quote.quoted_amount_minor,
            "version": db_quote.version,
        },
    )
    db.commit()
    db.refresh(db_quote)
    return serialize_quote(db, db_quote)


def convert_quote_to_draft(
    db: Session,
    quote_id: uuid.UUID,
    *,
    workspace_id: uuid.UUID | None = None,
    actor_id: uuid.UUID | None = None,
    actor_role: str | None = None,
) -> dict:
    """Convert an accepted quote into a draft invoice atomically and idempotently.

    First conversion transitions status to 'converted', links converted_invoice_id,
    records one audit event, and returns replayed=False.
    Repeat conversions under lock return replayed=True with the original
    draft_invoice_id and persisted invoice totals without creating new records.
    """
    target_ws_id = workspace_id
    if target_ws_id is None:
        target_ws_id = db.scalar(
            select(Quote.workspace_id).where(Quote.id == quote_id)
        )
        if target_ws_id is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Quote not found.",
            )

    ws = lock_financial_workspace(db, target_ws_id)
    db_quote = _lock_quote_in_workspace(db, ws.id, quote_id)

    if db_quote.converted_invoice_id is not None:
        existing_draft = db.scalar(
            select(Invoice).where(
                Invoice.workspace_id == ws.id,
                Invoice.id == db_quote.converted_invoice_id,
            )
        )
        if existing_draft is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Converted quote references a missing draft invoice.",
            )
        line_count = (
            db.scalar(
                select(func.count(InvoiceLine.id)).where(
                    InvoiceLine.workspace_id == ws.id,
                    InvoiceLine.invoice_id == existing_draft.id,
                )
            )
            or 0
        )
        return QuoteConvertOut(
            quote_id=db_quote.id,
            draft_invoice_id=existing_draft.id,
            status="converted",
            replayed=True,
            subtotal_minor=existing_draft.subtotal_minor,
            tax_total_minor=existing_draft.tax_total_minor,
            total_minor=existing_draft.total_minor,
            line_count=line_count,
        ).model_dump()

    if db_quote.status == "converted":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Quote is already converted without an invoice reference.",
        )

    if db_quote.status != "accepted":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Quote cannot be converted in status '{db_quote.status}'.",
        )

    if db_quote.customer_id is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Quote has no customer assigned.",
        )

    customer = db.scalar(
        select(Customer).where(
            Customer.workspace_id == ws.id,
            Customer.id == db_quote.customer_id,
        )
    )
    if customer is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Quote customer not found in workspace.",
        )

    quote_lines = db.scalars(
        select(QuoteLine)
        .where(
            QuoteLine.workspace_id == ws.id,
            QuoteLine.quote_id == db_quote.id,
        )
        .order_by(QuoteLine.line_order.asc())
    ).all()

    now = utc_now()
    draft_invoice = Invoice(
        id=uuid.uuid4(),
        workspace_id=ws.id,
        customer_id=customer.id,
        lifecycle_status="draft",
        payment_status="unpaid",
        issue_date=None,
        due_date=None,
        currency_code=ws.base_currency,
        subtotal_minor=0,
        tax_total_minor=0,
        total_minor=0,
        created_at=now,
        updated_at=now,
    )
    db.add(draft_invoice)
    db.flush()

    subtotal_minor = 0
    tax_total_minor = 0
    for idx, ql in enumerate(quote_lines, start=1):
        line_subtotal = round_half_up_line_subtotal(
            ql.quantity_milli, ql.unit_price_minor
        )
        tax_rate_bps = ql.tax_rate_bps or 0
        tax_amount_minor = (line_subtotal * tax_rate_bps) // 10000 if tax_rate_bps else 0
        line_total_minor = line_subtotal + tax_amount_minor

        db.add(
            InvoiceLine(
                id=uuid.uuid4(),
                workspace_id=ws.id,
                invoice_id=draft_invoice.id,
                line_order=idx,
                description=ql.description,
                sac_hsn_code=ql.sac_hsn_code,
                quantity_milli=ql.quantity_milli,
                unit_price_minor=ql.unit_price_minor,
                tax_rate_bps=tax_rate_bps,
                tax_amount_minor=tax_amount_minor,
                line_total_minor=line_total_minor,
            )
        )
        subtotal_minor += line_subtotal
        tax_total_minor += tax_amount_minor

    draft_invoice.subtotal_minor = subtotal_minor
    draft_invoice.tax_total_minor = tax_total_minor
    draft_invoice.total_minor = subtotal_minor + tax_total_minor
    draft_invoice.updated_at = now

    db_quote.status = "converted"
    db_quote.converted_invoice_id = draft_invoice.id
    db_quote.version += 1
    db_quote.updated_at = now

    record_audit_event(
        db,
        workspace_id=ws.id,
        actor_id=actor_id,
        actor_role=actor_role,
        action="quote.converted",
        resource_type="quote",
        resource_id=db_quote.id,
        payload={
            "draft_invoice_id": str(draft_invoice.id),
            "reference_number": db_quote.reference_number,
            "total_minor": draft_invoice.total_minor,
            "line_count": len(quote_lines),
        },
    )
    db.commit()
    db.refresh(draft_invoice)

    return QuoteConvertOut(
        quote_id=db_quote.id,
        draft_invoice_id=draft_invoice.id,
        status="converted",
        replayed=False,
        subtotal_minor=draft_invoice.subtotal_minor,
        tax_total_minor=draft_invoice.tax_total_minor,
        total_minor=draft_invoice.total_minor,
        line_count=len(quote_lines),
    ).model_dump()
