"""Public client-portal invoice read and PDF download routes.

Token-authenticated only: the raw 256-bit portal token travels in the URL
path and resolves to exactly one invoice. No staff session cookie is
required or accepted here; portal routes are isolated from
``/v1/workspaces/...`` and never resolve a ``WorkspaceContext``.

Raw tokens are never written to application logs, audit events, or error
responses. All responses carry ``Cache-Control: no-store``.
"""

import uuid
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Path, status
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel
from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.portal_tokens import hash_portal_token
from app.domain.audit import record_audit_event
from app.domain.payments import compute_invoice_outstanding_minor
from app.domain.periods import lock_financial_workspace, workspace_day
from app.domain.sandbox_payments import error_body, sandbox_disabled_error
from app.models.base import utc_now
from app.models.core import (
    CreditNote,
    Customer,
    Invoice,
    InvoiceLine,
    PaymentAllocation,
    Receipt,
    SandboxPayment,
    Workspace,
)
from app.domain.pdf import render_commercial_invoice_pdf, render_payment_receipt_pdf

router = APIRouter(prefix="/v1/portal", tags=["portal"])


class PortalInvoiceOut(BaseModel):
    """Customer-visible allowlist of invoice fields exposed via a portal link."""

    invoice_id: uuid.UUID
    invoice_number: str | None
    financial_year: str | None
    lifecycle_status: str
    payment_status: str
    issue_date: date | None
    due_date: date | None
    currency_code: str
    total_minor: int
    outstanding_minor: int
    credit_notes_applied_minor: int
    pdf_url: str


# Generic, token-free detail used for every unavailable-link outcome so the
# public surface cannot distinguish invalid / expired / revoked / superseded
# / void-invoice links from one another beyond HTTP status.
_UNAVAILABLE_DETAIL = "Link not found or unavailable."


def _unavailable() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=_UNAVAILABLE_DETAIL,
        headers={"Cache-Control": "no-store"},
    )


def _resolve_portal_invoice(
    token: str = Path(...),
    db: Session = Depends(get_db),
) -> Invoice:
    """Validate a portal token and return its single bound invoice.

    The token is hashed and matched against ``invoices.portal_token_hash``,
    so a token can only ever resolve to the invoice it was issued for ---
    never another invoice in the same workspace. Returns a generic
    unavailable error for invalid / expired / revoked / superseded /
    void-invoice links alike. The raw token is never logged or included in
    any error detail.
    """
    token_digest = hash_portal_token(token)
    inv = db.scalar(
        select(Invoice).where(Invoice.portal_token_hash == token_digest)
    )
    if inv is None:
        raise _unavailable()

    # Voided invoices are unreachable via portal; never disclose the void reason.
    if inv.lifecycle_status == "void":
        raise _unavailable()

    # DEC-06: opening-balance invoices are excluded from the customer portal.
    if inv.is_opening_balance:
        raise _unavailable()

    # Expired links: only when an explicit expiry is set and has passed.
    # Expired links return the same generic 404 as every other unavailable
    # link so the public surface cannot distinguish link states.
    if (
        inv.portal_token_expires_at is not None
        and utc_now() > inv.portal_token_expires_at
    ):
        raise _unavailable()

    return inv


@router.get("/invoices/{token}", response_model=PortalInvoiceOut)
def get_portal_invoice(
    token: str = Path(...),
    inv: Invoice = Depends(_resolve_portal_invoice),
    db: Session = Depends(get_db),
) -> JSONResponse:
    """Return the customer-visible summary for the linked issued invoice."""
    # Sum of issued credit notes applied to this invoice.
    credit_notes_applied = db.scalar(
        select(func.coalesce(func.sum(CreditNote.amount_minor), 0)).where(
            CreditNote.invoice_id == inv.id,
            CreditNote.status == "issued",
        )
    )
    credit_notes_applied = int(credit_notes_applied or 0)

    # Shared net-applied calculation (A - D - F) includes lost chargeback debits.
    if inv.lifecycle_status == "issued":
        outstanding_minor = compute_invoice_outstanding_minor(
            db,
            workspace_id=inv.workspace_id,
            invoice_id=inv.id,
        )
    else:
        outstanding_minor = inv.total_minor

    body = PortalInvoiceOut(
        invoice_id=inv.id,
        invoice_number=inv.invoice_number,
        financial_year=inv.financial_year,
        lifecycle_status=inv.lifecycle_status,
        payment_status=inv.payment_status,
        issue_date=inv.issue_date,
        due_date=inv.due_date,
        currency_code=inv.currency_code,
        total_minor=inv.total_minor,
        outstanding_minor=outstanding_minor,
        credit_notes_applied_minor=credit_notes_applied,
        pdf_url=f"/v1/portal/invoices/{token}/pdf",
    )
    return JSONResponse(
        content=body.model_dump(mode="json"),
        headers={"Cache-Control": "no-store"},
    )


def _portal_pay_body(payment: SandboxPayment, *, replayed: bool) -> dict:
    return {
        "payment_id": str(payment.id),
        "invoice_id": str(payment.invoice_id),
        "provider": "sandbox",
        "status": payment.status,
        "amount_minor": payment.amount_minor,
        "currency_code": payment.currency_code,
        "replayed": replayed,
    }


@router.post("/invoices/{token}/pay")
def pay_portal_invoice(
    token: str = Path(...),
    inv: Invoice = Depends(_resolve_portal_invoice),
    db: Session = Depends(get_db),
) -> JSONResponse:
    """Create or replay a pending sandbox payment for the full outstanding.

    Public token-authenticated route: no staff session or CSRF header is
    required. The token digest, invoice state, and payment eligibility are
    rechecked under the unified lock order
    (workspaces -> invoices -> sandbox_payments). A stale pending payment is
    retired as ``superseded`` before a fresh pending payment is created.
    """
    if not settings.sandbox_payments_enabled:
        raise sandbox_disabled_error()

    token_digest = hash_portal_token(token)
    ws = lock_financial_workspace(db, inv.workspace_id)
    locked_inv = db.scalar(
        select(Invoice)
        .where(Invoice.workspace_id == ws.id, Invoice.id == inv.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked_inv is None:
        raise _unavailable()

    now = utc_now()
    if (
        locked_inv.portal_token_hash != token_digest
        or (
            locked_inv.portal_token_expires_at is not None
            and now > locked_inv.portal_token_expires_at
        )
        or locked_inv.lifecycle_status != "issued"
        or locked_inv.is_opening_balance
    ):
        raise _unavailable()

    # Lock any pending payment under the invoice lock before deciding.
    pending = db.scalar(
        select(SandboxPayment)
        .where(
            SandboxPayment.workspace_id == ws.id,
            SandboxPayment.invoice_id == locked_inv.id,
            SandboxPayment.status == "pending",
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )

    receipt_date = workspace_day(now, ws)
    outstanding = compute_invoice_outstanding_minor(
        db,
        workspace_id=ws.id,
        invoice_id=locked_inv.id,
        as_of=None,
        balance_date=receipt_date,
    )

    if outstanding <= 0:
        if pending is not None:
            pending.status = "superseded"
            pending.supersede_reason = "INVOICE_INELIGIBLE"
            db.flush()
            record_audit_event(
                db,
                workspace_id=ws.id,
                actor_id=None,
                actor_role="portal",
                action="sandbox_payment.superseded",
                resource_type="sandbox_payment",
                resource_id=pending.id,
                payload={
                    "invoice_id": str(locked_inv.id),
                    "payment_id": str(pending.id),
                    "reason": "INVOICE_INELIGIBLE",
                    "previous_amount_minor": pending.amount_minor,
                    "outstanding_minor": outstanding,
                },
            )
            db.commit()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=error_body(
                "INVOICE_INELIGIBLE",
                "Invoice has no payable outstanding balance.",
            )["detail"],
            headers={"Cache-Control": "no-store"},
        )

    if (
        pending is not None
        and pending.amount_minor == outstanding
        and pending.currency_code == locked_inv.currency_code
    ):
        return JSONResponse(
            content=_portal_pay_body(pending, replayed=True),
            status_code=status.HTTP_200_OK,
            headers={"Cache-Control": "no-store"},
        )

    if pending is not None:
        pending.status = "superseded"
        pending.supersede_reason = "outstanding_changed"
        db.flush()
        record_audit_event(
            db,
            workspace_id=ws.id,
            actor_id=None,
            actor_role="portal",
            action="sandbox_payment.superseded",
            resource_type="sandbox_payment",
            resource_id=pending.id,
            payload={
                "invoice_id": str(locked_inv.id),
                "payment_id": str(pending.id),
                "reason": "outstanding_changed",
                "previous_amount_minor": pending.amount_minor,
                "outstanding_minor": outstanding,
            },
        )

    payment = SandboxPayment(
        workspace_id=ws.id,
        invoice_id=locked_inv.id,
        amount_minor=outstanding,
        currency_code=locked_inv.currency_code,
        status="pending",
    )
    db.add(payment)
    db.flush()
    record_audit_event(
        db,
        workspace_id=ws.id,
        actor_id=None,
        actor_role="portal",
        action="sandbox_payment.initiated",
        resource_type="sandbox_payment",
        resource_id=payment.id,
        payload={
            "invoice_id": str(locked_inv.id),
            "payment_id": str(payment.id),
            "amount_minor": outstanding,
            "currency_code": locked_inv.currency_code,
        },
    )
    db.commit()
    return JSONResponse(
        content=_portal_pay_body(payment, replayed=False),
        status_code=status.HTTP_201_CREATED,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/invoices/{token}/pdf")
def get_portal_invoice_pdf(
    inv: Invoice = Depends(_resolve_portal_invoice),
    db: Session = Depends(get_db),
) -> Response:
    """Render the issued commercial invoice PDF for the linked invoice.

    Reuses the staff PDF renderer and the immutable billing snapshots frozen
    at issue, so the portal PDF agrees with the staff PDF and is unaffected by
    later customer billing changes. Void/draft invoices never reach here.
    """
    ws = db.scalar(select(Workspace).where(Workspace.id == inv.workspace_id))
    customer = db.scalar(
        select(Customer).where(Customer.id == inv.customer_id)
    )
    lines = db.scalars(
        select(InvoiceLine).where(
            InvoiceLine.workspace_id == inv.workspace_id,
            InvoiceLine.invoice_id == inv.id,
        ).order_by(InvoiceLine.line_order.asc())
    ).all()
    cns = db.scalars(
        select(CreditNote).where(
            CreditNote.workspace_id == inv.workspace_id,
            CreditNote.invoice_id == inv.id,
        ).order_by(CreditNote.issue_date.asc(), CreditNote.created_at.asc())
    ).all()

    pdf_bytes = render_commercial_invoice_pdf(
        invoice=inv,
        lines=list(lines),
        credit_notes=list(cns),
        workspace=ws,
        customer=customer,
    )
    filename = f"{inv.invoice_number or f'INV-{str(inv.id)[:8]}'}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/invoices/{token}/receipt")
def get_portal_invoice_receipt(
    inv: Invoice = Depends(_resolve_portal_invoice),
    db: Session = Depends(get_db),
) -> Response:
    """Render an invoice-scoped payment receipt PDF.

    Receipt download requires an issued invoice that is Paid and has at least
    one active allocation from a confirmed receipt. An invoice cleared
    entirely by credit notes has no cash receipt to download, and a reversed
    allocation drops out of eligibility (recalculated from live state on every
    request). Every ineligible outcome returns the same generic unavailable
    response so the public surface cannot distinguish why a receipt is
    unavailable. The raw token is never logged, audited, or echoed.
    """
    if inv.lifecycle_status != "issued" or inv.payment_status != "paid":
        raise _unavailable()

    rows = db.execute(
        select(PaymentAllocation, Receipt)
        .join(
            Receipt,
            and_(
                Receipt.id == PaymentAllocation.receipt_id,
                Receipt.workspace_id == PaymentAllocation.workspace_id,
            ),
        )
        .where(
            PaymentAllocation.workspace_id == inv.workspace_id,
            PaymentAllocation.invoice_id == inv.id,
            PaymentAllocation.status == "active",
            Receipt.status == "confirmed",
        )
        .order_by(Receipt.receipt_date.asc(), Receipt.created_at.asc())
    ).all()

    if not rows:
        # Paid purely by credit notes (or no confirmed cash allocation): no
        # receipt to download. Generic unavailable, no reason disclosed.
        raise _unavailable()

    # One row per contributing receipt, amount applied to this invoice only ---
    # never a full split-receipt total.
    per_receipt: dict[uuid.UUID, dict] = {}
    for alloc, receipt in rows:
        entry = per_receipt.setdefault(
            receipt.id,
            {"receipt_date": receipt.receipt_date, "amount_minor": 0},
        )
        entry["amount_minor"] += alloc.amount_minor

    payments = [
        {"receipt_date": entry["receipt_date"], "amount_minor": entry["amount_minor"]}
        for entry in per_receipt.values()
    ]

    ws = db.scalar(select(Workspace).where(Workspace.id == inv.workspace_id))
    customer = db.scalar(select(Customer).where(Customer.id == inv.customer_id))

    pdf_bytes = render_payment_receipt_pdf(
        invoice=inv,
        payments=payments,
        workspace=ws,
        customer=customer,
    )
    filename = f"RECEIPT-{inv.invoice_number or f'INV-{str(inv.id)[:8]}'}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )
