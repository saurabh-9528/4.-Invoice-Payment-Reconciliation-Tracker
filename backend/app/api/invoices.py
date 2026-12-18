import uuid
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import WorkspaceContext, require_permission, verify_trusted_origin
from app.core.permissions import Permission
from app.core.portal_tokens import generate_portal_token, hash_portal_token
from app.domain.audit import record_audit_event
from app.domain.billing import (
    compute_overdue_status,
    financial_year_for_date,
    round_half_up_line_subtotal,
    workspace_today,
)
from app.domain.opening_balance import invoice_visible_on
from app.domain.periods import guard_periods, lock_financial_workspace, workspace_day
from app.domain.payments import (
    compute_invoice_outstanding_minor,
    invoice_allocated_minor,
    refresh_invoice_payment_status,
)
from app.domain.pdf import render_commercial_invoice_pdf
from app.models.base import utc_now
from app.models.core import (
    CreditNote,
    Customer,
    Invoice,
    InvoiceLine,
    PaymentAllocation,
    Workspace,
)

router = APIRouter(prefix="/v1/workspaces/{workspace_id}/invoices", tags=["invoices"])


class InvoiceLineInput(BaseModel):
    description: str
    quantity_milli: int
    unit_price_minor: int


class InvoiceDraftCreate(BaseModel):
    customer_id: uuid.UUID
    issue_date: date | None = None
    due_date: date | None = None
    lines: list[InvoiceLineInput] = []


class InvoiceDraftUpdate(BaseModel):
    customer_id: uuid.UUID | None = None
    issue_date: date | None = None
    due_date: date | None = None
    lines: list[InvoiceLineInput] | None = None


class VoidInvoiceRequest(BaseModel):
    reason: str


class CreditNoteCreate(BaseModel):
    issue_date: date
    amount_minor: int
    reason: str


class InvoiceLineOut(BaseModel):
    id: uuid.UUID
    line_order: int
    description: str
    quantity_milli: int
    unit_price_minor: int
    tax_rate_bps: int
    tax_amount_minor: int
    line_total_minor: int


class CreditNoteOut(BaseModel):
    id: uuid.UUID
    credit_note_number: str
    issue_date: date
    amount_minor: int
    reason: str
    status: str


class PortalLinkIssueResponse(BaseModel):
    invoice_id: uuid.UUID
    portal_token: str
    portal_token_expires_at: datetime


class PortalLinkRevokeResponse(BaseModel):
    invoice_id: uuid.UUID
    revoked: bool
    had_active_link: bool


class InvoiceOut(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    customer_id: uuid.UUID
    invoice_number: str | None
    financial_year: str | None
    lifecycle_status: str
    payment_status: str
    overdue_status: str
    issue_date: date | None
    due_date: date | None
    currency_code: str
    subtotal_minor: int
    tax_total_minor: int
    total_minor: int
    credit_notes_applied_minor: int
    outstanding_minor: int
    active_allocated_minor: int
    supplier_snapshot: dict | None
    customer_snapshot: dict | None
    void_reason: str | None
    voided_at: datetime | None
    version: int
    lines: list[InvoiceLineOut]
    credit_notes: list[CreditNoteOut]
    # DEC-06 (T3.10-R): opening receivables are issued synthetic invoices that
    # count toward outstanding/aging but not toward new invoiced revenue, so
    # reporting surfaces need to be able to tell them apart.
    is_opening_balance: bool
    opening_balance_effective_date: date | None


def _validate_and_build_lines(
    workspace_id: uuid.UUID,
    invoice_id: uuid.UUID,
    raw_lines: list[InvoiceLineInput],
) -> tuple[list[InvoiceLine], int]:
    built: list[InvoiceLine] = []
    subtotal_minor = 0
    for idx, item in enumerate(raw_lines, start=1):
        desc = item.description.strip()
        if not desc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Line {idx}: description is required.",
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
        subtotal_minor += line_total
        built.append(
            InvoiceLine(
                workspace_id=workspace_id,
                invoice_id=invoice_id,
                line_order=idx,
                description=desc,
                sac_hsn_code=None,
                quantity_milli=item.quantity_milli,
                unit_price_minor=item.unit_price_minor,
                tax_rate_bps=0,
                tax_amount_minor=0,
                line_total_minor=line_total,
            )
        )
    return built, subtotal_minor


def _serialize_invoice(db: Session, ws: Workspace, inv: Invoice) -> InvoiceOut:
    lines = db.scalars(
        select(InvoiceLine)
        .where(
            InvoiceLine.workspace_id == ws.id,
            InvoiceLine.invoice_id == inv.id,
        )
        .order_by(InvoiceLine.line_order.asc())
    ).all()
    cns = db.scalars(
        select(CreditNote)
        .where(
            CreditNote.workspace_id == ws.id,
            CreditNote.invoice_id == inv.id,
        )
        .order_by(CreditNote.issue_date.asc(), CreditNote.created_at.asc())
    ).all()
    cn_applied = sum(cn.amount_minor for cn in cns if cn.status == "issued")
    as_of = workspace_today(ws.timezone)
    # DEC-06 (T3.10-R): an opening receivable contributes no outstanding and is
    # not overdue until its effective date. Ordinary invoices are unaffected.
    visible = invoice_visible_on(inv, as_of)
    allocated = invoice_allocated_minor(db, inv) if inv.lifecycle_status == "issued" else 0
    outstanding = (
        compute_invoice_outstanding_minor(
            db,
            workspace_id=ws.id,
            invoice_id=inv.id,
            balance_date=as_of,
        )
        if (inv.lifecycle_status == "issued" and visible)
        else 0
    )
    return InvoiceOut(
        id=inv.id,
        workspace_id=inv.workspace_id,
        customer_id=inv.customer_id,
        invoice_number=inv.invoice_number,
        financial_year=inv.financial_year,
        lifecycle_status=inv.lifecycle_status,
        payment_status=inv.payment_status,
        overdue_status=(
            compute_overdue_status(
                lifecycle_status=inv.lifecycle_status,
                payment_status=inv.payment_status,
                due_date=inv.due_date,
                as_of_date=as_of,
            )
            if visible
            else "not_applicable"
        ),
        issue_date=inv.issue_date,
        due_date=inv.due_date,
        currency_code=inv.currency_code,
        subtotal_minor=inv.subtotal_minor,
        tax_total_minor=inv.tax_total_minor,
        total_minor=inv.total_minor,
        credit_notes_applied_minor=cn_applied,
        outstanding_minor=outstanding,
        active_allocated_minor=allocated,
        supplier_snapshot=inv.supplier_snapshot,
        customer_snapshot=inv.customer_snapshot,
        void_reason=inv.void_reason,
        voided_at=inv.voided_at,
        version=inv.version,
        lines=[
            InvoiceLineOut(
                id=ln.id,
                line_order=ln.line_order,
                description=ln.description,
                quantity_milli=ln.quantity_milli,
                unit_price_minor=ln.unit_price_minor,
                tax_rate_bps=ln.tax_rate_bps,
                tax_amount_minor=ln.tax_amount_minor,
                line_total_minor=ln.line_total_minor,
            )
            for ln in lines
        ],
        credit_notes=[
            CreditNoteOut(
                id=cn.id,
                credit_note_number=cn.credit_note_number,
                issue_date=cn.issue_date,
                amount_minor=cn.amount_minor,
                reason=cn.reason,
                status=cn.status,
            )
            for cn in cns
        ],
        is_opening_balance=bool(inv.is_opening_balance),
        opening_balance_effective_date=inv.opening_balance_effective_date,
    )


@router.get("", response_model=list[InvoiceOut])
def list_invoices(
    lifecycle_status: str | None = Query(default=None),
    customer_id: uuid.UUID | None = Query(default=None),
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_READ)),
    db: Session = Depends(get_db),
) -> list[InvoiceOut]:
    stmt = select(Invoice).where(Invoice.workspace_id == ctx.workspace.id)
    if lifecycle_status is not None:
        stmt = stmt.where(Invoice.lifecycle_status == lifecycle_status)
    if customer_id is not None:
        stmt = stmt.where(Invoice.customer_id == customer_id)
    rows = db.scalars(stmt.order_by(Invoice.created_at.desc())).all()
    return [_serialize_invoice(db, ctx.workspace, inv) for inv in rows]


@router.post(
    "",
    response_model=InvoiceOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(verify_trusted_origin)],
)
def create_invoice_draft(
    payload: InvoiceDraftCreate,
    ctx: WorkspaceContext = Depends(require_permission(Permission.BILLING_WRITE_DRAFT)),
    db: Session = Depends(get_db),
) -> InvoiceOut:
    ws = lock_financial_workspace(db, ctx.workspace.id)
    customer = db.scalar(
        select(Customer).where(
            Customer.workspace_id == ctx.workspace.id,
            Customer.id == payload.customer_id,
            Customer.is_archived.is_(False),
        )
    )
    if not customer:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Active customer not found in workspace.",
        )
    if payload.issue_date and payload.due_date and payload.due_date < payload.issue_date:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="due_date cannot precede issue_date.",
        )

    guard_periods(db, ctx, ws, "invoice.draft_created", [payload.issue_date or workspace_today(ws.timezone)])
    inv = Invoice(
        workspace_id=ctx.workspace.id,
        customer_id=customer.id,
        lifecycle_status="draft",
        payment_status="unpaid",
        issue_date=payload.issue_date,
        due_date=payload.due_date,
        currency_code=ctx.workspace.base_currency,
    )
    db.add(inv)
    db.flush()

    lines, subtotal_minor = _validate_and_build_lines(ctx.workspace.id, inv.id, payload.lines)
    for ln in lines:
        db.add(ln)
    inv.subtotal_minor = subtotal_minor
    inv.tax_total_minor = 0
    inv.total_minor = subtotal_minor

    record_audit_event(
        db,
        workspace_id=ctx.workspace.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="invoice.draft_created",
        resource_type="invoice",
        resource_id=inv.id,
        payload={"customer_id": str(customer.id), "total_minor": inv.total_minor},
    )
    db.commit()
    db.refresh(inv)
    return _serialize_invoice(db, ctx.workspace, inv)


@router.get("/{invoice_id}", response_model=InvoiceOut)
def get_invoice(
    invoice_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_READ)),
    db: Session = Depends(get_db),
) -> InvoiceOut:
    inv = db.scalar(
        select(Invoice).where(
            Invoice.workspace_id == ctx.workspace.id,
            Invoice.id == invoice_id,
        )
    )
    if not inv:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invoice not found in workspace.",
        )
    return _serialize_invoice(db, ctx.workspace, inv)


@router.patch(
    "/{invoice_id}",
    response_model=InvoiceOut,
    dependencies=[Depends(verify_trusted_origin)],
)
def update_invoice_draft(
    invoice_id: uuid.UUID,
    payload: InvoiceDraftUpdate,
    ctx: WorkspaceContext = Depends(require_permission(Permission.BILLING_WRITE_DRAFT)),
    db: Session = Depends(get_db),
) -> InvoiceOut:
    ws = lock_financial_workspace(db, ctx.workspace.id)
    inv = db.scalar(
        select(Invoice)
        .where(
            Invoice.workspace_id == ctx.workspace.id,
            Invoice.id == invoice_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not inv:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invoice not found in workspace.",
        )
    if inv.lifecycle_status != "draft":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Issued or voided invoices are immutable and cannot be edited.",
        )

    new_issue = payload.issue_date if payload.issue_date is not None else inv.issue_date
    new_due = payload.due_date if payload.due_date is not None else inv.due_date
    if new_issue and new_due and new_due < new_issue:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="due_date cannot precede issue_date.",
        )
    today = workspace_today(ws.timezone)
    guard_periods(db, ctx, ws, "invoice.draft_updated", [inv.issue_date or today, new_issue or today])

    if payload.customer_id is not None:
        customer = db.scalar(
            select(Customer).where(
                Customer.workspace_id == ctx.workspace.id,
                Customer.id == payload.customer_id,
                Customer.is_archived.is_(False),
            )
        )
        if not customer:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Active customer not found in workspace.",
            )
        inv.customer_id = customer.id

    inv.issue_date = new_issue
    inv.due_date = new_due

    if payload.lines is not None:
        existing_lines = db.scalars(
            select(InvoiceLine).where(
                InvoiceLine.workspace_id == ctx.workspace.id,
                InvoiceLine.invoice_id == inv.id,
            )
        ).all()
        for existing in existing_lines:
            db.delete(existing)
        db.flush()

        new_lines, subtotal_minor = _validate_and_build_lines(
            ctx.workspace.id, inv.id, payload.lines
        )
        for ln in new_lines:
            db.add(ln)
        inv.subtotal_minor = subtotal_minor
        inv.tax_total_minor = 0
        inv.total_minor = subtotal_minor

    inv.version += 1
    record_audit_event(
        db,
        workspace_id=ctx.workspace.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="invoice.draft_updated",
        resource_type="invoice",
        resource_id=inv.id,
        payload={"total_minor": inv.total_minor, "version": inv.version},
    )
    db.commit()
    db.refresh(inv)
    return _serialize_invoice(db, ctx.workspace, inv)


@router.post(
    "/{invoice_id}/issue",
    response_model=InvoiceOut,
    dependencies=[Depends(verify_trusted_origin)],
)
def issue_invoice(
    invoice_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(require_permission(Permission.BILLING_ISSUE_VOID)),
    db: Session = Depends(get_db),
) -> InvoiceOut:
    ws = lock_financial_workspace(db, ctx.workspace.id)
    inv = db.scalar(
        select(Invoice)
        .where(
            Invoice.workspace_id == ctx.workspace.id,
            Invoice.id == invoice_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not inv:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invoice not found in workspace.",
        )
    if inv.lifecycle_status != "draft":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Invoice is already issued or voided.",
        )

    if not inv.issue_date or not inv.due_date:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="issue_date and due_date are required to issue an invoice.",
        )
    if inv.due_date < inv.issue_date:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="due_date cannot precede issue_date.",
        )

    lines = db.scalars(
        select(InvoiceLine)
        .where(
            InvoiceLine.workspace_id == ctx.workspace.id,
            InvoiceLine.invoice_id == inv.id,
        )
        .order_by(InvoiceLine.line_order.asc())
    ).all()
    if not lines or inv.total_minor <= 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="At least one line item and positive total are required to issue.",
        )

    customer = db.scalar(
        select(Customer).where(
            Customer.workspace_id == ctx.workspace.id,
            Customer.id == inv.customer_id,
        )
    )
    if not customer:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Customer not found in workspace.",
        )

    guard_periods(db, ctx, ws, "invoice.issued", [inv.issue_date])
    fy = financial_year_for_date(inv.issue_date)
    seq = ws.next_invoice_seq
    ws.next_invoice_seq = seq + 1

    inv.financial_year = fy
    inv.invoice_number = f"{ws.invoice_prefix}-{fy}-{seq:04d}"
    inv.lifecycle_status = "issued"
    inv.supplier_snapshot = {
        "name": ws.name,
        "base_currency": ws.base_currency,
        "timezone": ws.timezone,
        "billing_address": ws.billing_address,
    }
    inv.customer_snapshot = {
        "id": str(customer.id),
        "name": customer.name,
        "email": customer.email,
        "phone": customer.phone,
        "billing_address": customer.billing_address,
    }
    inv.version += 1

    record_audit_event(
        db,
        workspace_id=ws.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="invoice.issued",
        resource_type="invoice",
        resource_id=inv.id,
        payload={
            "invoice_number": inv.invoice_number,
            "financial_year": inv.financial_year,
            "total_minor": inv.total_minor,
        },
    )
    db.commit()
    db.refresh(inv)
    return _serialize_invoice(db, ws, inv)


@router.post(
    "/{invoice_id}/void",
    response_model=InvoiceOut,
    dependencies=[Depends(verify_trusted_origin)],
)
def void_invoice(
    invoice_id: uuid.UUID,
    payload: VoidInvoiceRequest,
    ctx: WorkspaceContext = Depends(require_permission(Permission.BILLING_ISSUE_VOID)),
    db: Session = Depends(get_db),
) -> InvoiceOut:
    reason = payload.reason.strip()
    if not reason:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Void reason is required.",
        )

    # Lock workspace first (unified lock order step 1), then invoice (step 2).
    # This matches the lock order used by allocation (workspaces -> invoices ->
    # receipts) so void and allocate cannot deadlock.
    ws = db.scalar(
        select(Workspace)
        .where(Workspace.id == ctx.workspace.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if ws is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Workspace not found.",
        )

    inv = db.scalar(
        select(Invoice)
        .where(
            Invoice.workspace_id == ctx.workspace.id,
            Invoice.id == invoice_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not inv:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invoice not found in workspace.",
        )
    if inv.lifecycle_status != "issued":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Only issued invoices can be voided.",
        )

    applied_credits = db.scalar(
        select(func.coalesce(func.sum(CreditNote.amount_minor), 0)).where(
            CreditNote.workspace_id == ctx.workspace.id,
            CreditNote.invoice_id == inv.id,
            CreditNote.status == "issued",
        )
    )
    active_allocations = db.scalar(
        select(func.coalesce(func.sum(PaymentAllocation.amount_minor), 0)).where(
            PaymentAllocation.workspace_id == ctx.workspace.id,
            PaymentAllocation.invoice_id == inv.id,
            PaymentAllocation.status == "active",
        )
    )
    # Active-allocation guard: an invoice cannot be voided while it has
    # active payment allocations. The invoice row is already locked FOR
    # UPDATE above, so allocation and void serialize on the same row.
    if applied_credits > 0 or active_allocations > 0 or inv.payment_status != "unpaid":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot void an invoice with applied credit notes or active payments.",
        )

    now = utc_now()
    guard_periods(db, ctx, ws, "invoice.voided", [inv.issue_date, workspace_day(now, ws)])
    inv.lifecycle_status = "void"
    inv.void_reason = reason
    inv.voided_at = now
    inv.version += 1

    # Automatic revocation on void: clear any active portal link so a voided
    # invoice can never be reached through its portal token. Serialize on the
    # same invoice row already locked FOR UPDATE above.
    if inv.portal_token_hash is not None:
        inv.portal_token_hash = None
        inv.portal_token_expires_at = None
        record_audit_event(
            db,
            workspace_id=ctx.workspace.id,
            actor_id=ctx.user.id,
            actor_role=ctx.membership.role,
            action="portal.token_revoked",
            resource_type="invoice",
            resource_id=inv.id,
            payload={
                "invoice_id": str(inv.id),
                "had_active_link": True,
                "trigger": "invoice.void",
            },
        )

    record_audit_event(
        db,
        workspace_id=ctx.workspace.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="invoice.voided",
        resource_type="invoice",
        resource_id=inv.id,
        payload={"invoice_number": inv.invoice_number, "reason": reason},
    )
    db.commit()
    db.refresh(inv)
    return _serialize_invoice(db, ctx.workspace, inv)


@router.post(
    "/{invoice_id}/credit-notes",
    response_model=CreditNoteOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(verify_trusted_origin)],
)
def create_credit_note(
    invoice_id: uuid.UUID,
    payload: CreditNoteCreate,
    ctx: WorkspaceContext = Depends(require_permission(Permission.BILLING_ISSUE_VOID)),
    db: Session = Depends(get_db),
) -> CreditNoteOut:
    reason = payload.reason.strip()
    if not reason:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Credit note reason is required.",
        )
    if payload.amount_minor <= 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="amount_minor must be > 0.",
        )

    # Follow the financial lock order and serialize credit-note numbering.
    ws = db.scalar(
        select(Workspace)
        .where(Workspace.id == ctx.workspace.id)
        .with_for_update()
    )
    assert ws is not None

    inv = db.scalar(
        select(Invoice)
        .where(
            Invoice.workspace_id == ctx.workspace.id,
            Invoice.id == invoice_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not inv:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invoice not found in workspace.",
        )
    if inv.lifecycle_status != "issued":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Credit notes can only be issued against issued invoices.",
        )

    prior_credits = db.scalar(
        select(func.coalesce(func.sum(CreditNote.amount_minor), 0)).where(
            CreditNote.workspace_id == ws.id,
            CreditNote.invoice_id == inv.id,
            CreditNote.status == "issued",
        )
    )
    remaining_cap = inv.total_minor - int(prior_credits or 0)
    if payload.amount_minor > remaining_cap:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Credit note amount exceeds remaining collectible invoice total.",
        )

    guard_periods(db, ctx, ws, "credit_note.issued", [payload.issue_date])
    existing_cn_count = db.scalar(
        select(func.count(CreditNote.id)).where(CreditNote.workspace_id == ws.id)
    )
    fy = financial_year_for_date(payload.issue_date)
    cn_number = f"CN-{fy}-{int(existing_cn_count or 0) + 1:04d}"

    cn = CreditNote(
        workspace_id=ws.id,
        invoice_id=inv.id,
        credit_note_number=cn_number,
        issue_date=payload.issue_date,
        amount_minor=payload.amount_minor,
        reason=reason,
        status="issued",
    )
    db.add(cn)
    db.flush()

    refresh_invoice_payment_status(db, inv)

    record_audit_event(
        db,
        workspace_id=ws.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="credit_note.issued",
        resource_type="credit_note",
        resource_id=cn.id,
        payload={
            "credit_note_number": cn.credit_note_number,
            "invoice_id": str(inv.id),
            "amount_minor": cn.amount_minor,
            "reason": cn.reason,
        },
    )
    db.commit()
    db.refresh(cn)
    return CreditNoteOut(
        id=cn.id,
        credit_note_number=cn.credit_note_number,
        issue_date=cn.issue_date,
        amount_minor=cn.amount_minor,
        reason=cn.reason,
        status=cn.status,
    )


@router.get("/{invoice_id}/pdf")
def download_invoice_pdf(
    invoice_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_READ)),
    db: Session = Depends(get_db),
) -> Response:
    """Render commercial invoice PDF (frozen snapshots for issued/void; draft preview for drafts)."""
    inv = db.scalar(
        select(Invoice).where(
            Invoice.workspace_id == ctx.workspace.id,
            Invoice.id == invoice_id,
        )
    )
    if not inv:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invoice not found in workspace.",
        )
    if inv.is_opening_balance:
        # DEC-06: opening-balance invoices are excluded from client-facing
        # surfaces; they are internal opening-state records only.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Opening-balance invoices are not available as client-facing PDFs.",
        )
    customer = db.scalar(
        select(Customer).where(
            Customer.workspace_id == ctx.workspace.id,
            Customer.id == inv.customer_id,
        )
    )
    if not customer:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Customer not found in workspace.",
        )
    lines = db.scalars(
        select(InvoiceLine)
        .where(
            InvoiceLine.workspace_id == ctx.workspace.id,
            InvoiceLine.invoice_id == inv.id,
        )
        .order_by(InvoiceLine.line_order.asc())
    ).all()
    cns = db.scalars(
        select(CreditNote)
        .where(
            CreditNote.workspace_id == ctx.workspace.id,
            CreditNote.invoice_id == inv.id,
        )
        .order_by(CreditNote.issue_date.asc())
    ).all()

    pdf_bytes = render_commercial_invoice_pdf(
        invoice=inv,
        lines=list(lines),
        credit_notes=list(cns),
        workspace=ctx.workspace,
        customer=customer,
    )
    filename = f"{inv.invoice_number or f'DRAFT-{str(inv.id)[:8]}'}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post(
    "/{invoice_id}/portal-link",
    response_model=PortalLinkIssueResponse,
    dependencies=[Depends(verify_trusted_origin)],
)
def issue_portal_link(
    invoice_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(require_permission(Permission.PORTAL_MANAGE)),
    db: Session = Depends(get_db),
) -> PortalLinkIssueResponse:
    """Generate (or reissue) a client portal link for an issued invoice.

    Returns the raw token exactly once. Only the SHA-256 digest and expiry
    are persisted; the raw token is never logged, audited, or stored.
    Replaces any existing link on the invoice (immediate invalidation).
    """
    # Lock workspace first, then invoice row: same financial lock order as
    # void/credit-note so portal-link mutations serialize against void.
    ws = lock_financial_workspace(db, ctx.workspace.id)

    inv = db.scalar(
        select(Invoice)
        .where(
            Invoice.workspace_id == ctx.workspace.id,
            Invoice.id == invoice_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not inv:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invoice not found in workspace.",
        )
    if inv.is_opening_balance:
        # DEC-06: opening-balance invoices are excluded from the customer
        # portal, so no portal link may be issued for them.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Opening-balance invoices cannot have client portal links.",
        )
    if inv.lifecycle_status != "issued":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Portal links can only be generated for issued invoices.",
        )

    raw_token = generate_portal_token()
    token_digest = hash_portal_token(raw_token)
    expires_at = utc_now() + timedelta(days=7)

    inv.portal_token_hash = token_digest
    inv.portal_token_expires_at = expires_at
    inv.version += 1

    record_audit_event(
        db,
        workspace_id=ctx.workspace.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="portal.token_generated",
        resource_type="invoice",
        resource_id=inv.id,
        payload={
            "invoice_id": str(inv.id),
            "expires_at": expires_at.isoformat(),
            "reissued": inv.version > 1,
        },
    )
    db.commit()
    return PortalLinkIssueResponse(
        invoice_id=inv.id,
        portal_token=raw_token,
        portal_token_expires_at=expires_at,
    )


@router.delete(
    "/{invoice_id}/portal-link",
    response_model=PortalLinkRevokeResponse,
    dependencies=[Depends(verify_trusted_origin)],
)
def revoke_portal_link(
    invoice_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(require_permission(Permission.PORTAL_MANAGE)),
    db: Session = Depends(get_db),
) -> PortalLinkRevokeResponse:
    """Revoke the client portal link for an invoice (idempotent).

    Clears the stored digest and expiry. Safe to call on a void invoice
    (its link was already revoked automatically on void).
    """
    ws = lock_financial_workspace(db, ctx.workspace.id)

    inv = db.scalar(
        select(Invoice)
        .where(
            Invoice.workspace_id == ctx.workspace.id,
            Invoice.id == invoice_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not inv:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invoice not found in workspace.",
        )

    had_active_link = inv.portal_token_hash is not None
    inv.portal_token_hash = None
    inv.portal_token_expires_at = None
    inv.version += 1

    record_audit_event(
        db,
        workspace_id=ctx.workspace.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="portal.token_revoked",
        resource_type="invoice",
        resource_id=inv.id,
        payload={
            "invoice_id": str(inv.id),
            "had_active_link": had_active_link,
        },
    )
    db.commit()
    return PortalLinkRevokeResponse(
        invoice_id=inv.id,
        revoked=True,
        had_active_link=had_active_link,
    )
