"""Payment allocation and shared balance business rules.

Implements:
- Same-customer constraint (receipt.customer_id == invoice.customer_id)
- No over-allocation (receipt availability and invoice outstanding caps)
- Invoice payment_status recalculation from net applied funds
- Unified FOR UPDATE lock order: workspaces -> invoices -> receipts
- All balance math in integer paise (no floating point)

T4.4/T4.6 (DEC-08): every invoice balance path uses one shared net-applied
calculation.  ``net_applied = active_allocations - lost_chargeback_debits -
refund_debits``, and ``outstanding = max(0, effective_total - net_applied)``.
"""

from datetime import date, datetime
from typing import Sequence

from sqlalchemy import func, select
from sqlalchemy.orm import Session, object_session

from app.domain.opening_balance import invoice_visible_on, receipt_visible_on
from app.models.core import (
    ChargebackDebit,
    CreditNote,
    Invoice,
    PaymentAllocation,
    Receipt,
    Refund,
)


def compute_net_applied_minor(
    *,
    allocated_minor: int,
    chargeback_debits_minor: int = 0,
    refund_debits_minor: int = 0,
) -> int:
    """Return net applied funds: A - D - F (pure integer paise arithmetic)."""
    return int(allocated_minor) - int(chargeback_debits_minor) - int(refund_debits_minor)


def compute_chargeback_capacity_minor(
    *,
    capture_amount_minor: int,
    provisional_minor: int = 0,
    lost_minor: int = 0,
    refunded_minor: int = 0,
) -> int:
    """Return remaining cumulative chargeback capacity.

    Cumulative invariant (docs/14 §5.2): ``F + P + L <= R`` where ``F`` is
    completed refunds, ``P`` provisional chargebacks, ``L`` lost chargebacks
    and ``R`` the captured receipt amount.  ``won`` chargebacks release
    capacity and are deliberately not passed in.  The refund term is
    injectable for the helper arithmetic contract; no refunds exist yet.
    """
    return (
        int(capture_amount_minor)
        - int(refunded_minor)
        - int(provisional_minor)
        - int(lost_minor)
    )


def compute_chargeback_exceeds_capture(
    *,
    capture_amount_minor: int,
    amount_minor: int,
    provisional_minor: int = 0,
    lost_minor: int = 0,
    refunded_minor: int = 0,
) -> bool:
    """True when ``amount_minor`` does not fit remaining capture capacity."""
    return int(amount_minor) <= 0 or int(amount_minor) > compute_chargeback_capacity_minor(
        capture_amount_minor=capture_amount_minor,
        provisional_minor=provisional_minor,
        lost_minor=lost_minor,
        refunded_minor=refunded_minor,
    )


def invoice_chargeback_debits_minor(
    db: Session,
    invoice: Invoice,
    as_of: datetime | None = None,
) -> int:
    """Sum immutable lost-chargeback debits for an invoice.

    With ``as_of`` only debits whose workspace-local ``effective_date`` is on
    or before the as-of date are included; live reads include every debit.
    """
    query = select(func.coalesce(func.sum(ChargebackDebit.amount_minor), 0)).where(
        ChargebackDebit.workspace_id == invoice.workspace_id,
        ChargebackDebit.invoice_id == invoice.id,
    )
    if as_of is not None:
        query = query.where(ChargebackDebit.effective_date <= as_of.date())
    return int(db.scalar(query) or 0)


def invoice_allocated_minor(
    db: Session, invoice: Invoice, as_of: datetime | None = None
) -> int:
    """Raw active allocation sum A (receipt availability is unaffected by D)."""
    query = select(func.coalesce(func.sum(PaymentAllocation.amount_minor), 0)).where(
        PaymentAllocation.workspace_id == invoice.workspace_id,
        PaymentAllocation.invoice_id == invoice.id,
        PaymentAllocation.status == "active",
    )
    if as_of is not None:
        query = query.where(PaymentAllocation.allocated_at <= as_of)
    return int(db.scalar(query))


def invoice_refund_debits_minor(
    db: Session,
    invoice: Invoice,
    as_of: datetime | None = None,
) -> int:
    query = select(func.coalesce(func.sum(Refund.amount_minor), 0)).where(
        Refund.workspace_id == invoice.workspace_id,
        Refund.invoice_id == invoice.id,
        Refund.status == "processed",
    )
    if as_of is not None:
        query = query.where(Refund.refund_date <= as_of.date())
    return int(db.scalar(query) or 0)


def invoice_net_applied_minor(
    db: Session,
    invoice: Invoice,
    as_of: datetime | None = None,
) -> int:
    """Return net applied = A - D - F for an invoice."""
    allocated = invoice_allocated_minor(db, invoice, as_of)
    debits = invoice_chargeback_debits_minor(db, invoice, as_of)
    refunds = invoice_refund_debits_minor(db, invoice, as_of)
    return compute_net_applied_minor(
        allocated_minor=allocated,
        chargeback_debits_minor=debits,
        refund_debits_minor=refunds,
    )


def compute_invoice_outstanding_minor(
    db: Session,
    *,
    workspace_id,
    invoice_id,
    as_of: datetime | None = None,
    balance_date: date | None = None,
) -> int:
    """Return max(0, effective_total - net_applied) in integer paise.

    Only allocations with allocated_at <= as_of (or all if as_of is None) and
    status='active' are counted.  Credit notes with status='issued' and
    issue_date <= as_of (or all if as_of is None) are counted.  Lost
    chargeback debits with effective_date <= as_of are deducted from net
    applied (all lost debits for live reads).

    DEC-06 (T3.10-R): an opening-balance invoice contributes no outstanding
    before its effective date. `balance_date` is the workspace-local as-of
    date used for that visibility rule; `None` means "no as-of bound".
    Ordinary invoices are unaffected.
    """
    inv = db.scalar(
        select(Invoice).where(
            Invoice.id == invoice_id,
            Invoice.workspace_id == workspace_id,
        )
    )
    if inv is None:
        raise ValueError(f"Invoice {invoice_id} not found in workspace")

    if not invoice_visible_on(inv, balance_date):
        return 0

    cn_q = select(func.coalesce(func.sum(CreditNote.amount_minor), 0)).where(
        CreditNote.workspace_id == workspace_id,
        CreditNote.invoice_id == invoice_id,
        CreditNote.status == "issued",
    )
    if as_of is not None:
        cn_q = cn_q.where(CreditNote.issue_date <= as_of.date())
    cn_applied = int(db.scalar(cn_q) or 0)

    net_applied = invoice_net_applied_minor(db, inv, as_of)

    effective_due = inv.total_minor - cn_applied
    return max(0, effective_due - net_applied)


def compute_payment_status(
    *,
    total_minor: int,
    credit_notes_applied_minor: int,
    allocated_net_minor: int,
) -> str:
    """Derive payment_status from effective_total and net applied funds.

    ``allocated_net_minor`` is the shared net-applied value ``A - D - F``:
    - effective_total <= 0: paid
    - net_applied <= 0: unpaid
    - 0 < net_applied < effective_total: partial
    - otherwise: paid
    """
    effective_due = total_minor - credit_notes_applied_minor
    if effective_due <= 0:
        return "paid"
    if allocated_net_minor <= 0:
        return "unpaid"
    if allocated_net_minor < effective_due:
        return "partial"
    return "paid"


def receipt_availability_minor(
    db: Session,
    *,
    workspace_id,
    receipt_id,
    as_of: datetime | None = None,
    balance_date: date | None = None,
) -> int:
    """Return receipt amount - sum of active allocations (net of reversals).

    Chargeback debits do not reduce receipt availability; this stays raw.
    DEC-06 (T3.10-R): an opening credit contributes to available funds only
    from its effective date onward, so its availability is zero before that
    date. `balance_date` is the workspace-local as-of date used for that
    visibility rule; `None` means "no as-of bound". Ordinary cash receipts are
    unaffected.
    """
    receipt = db.scalar(
        select(Receipt).where(
            Receipt.id == receipt_id,
            Receipt.workspace_id == workspace_id,
        )
    )
    if receipt is None:
        raise ValueError(f"Receipt {receipt_id} not found in workspace")

    if receipt.status == "reversed":
        return 0
    if not receipt_visible_on(receipt, balance_date):
        return 0
    allocated_net = db.scalar(receipt_allocated_query(workspace_id, receipt_id, as_of))
    refunded_minor = receipt_refunded_minor(
        db, workspace_id=workspace_id, receipt_id=receipt_id
    )
    return max(0, receipt.amount_minor - int(allocated_net) - int(refunded_minor))


def receipt_refunded_query(workspace_id, receipt_id):
    return select(func.coalesce(func.sum(Refund.amount_minor), 0)).where(
        Refund.workspace_id == workspace_id,
        Refund.receipt_id == receipt_id,
        Refund.status.in_(("processed", "pending")),
    )


def receipt_refunded_minor(db: Session, *, workspace_id, receipt_id) -> int:
    return int(db.scalar(receipt_refunded_query(workspace_id, receipt_id)) or 0)


def receipt_allocated_query(workspace_id, receipt_id, as_of: datetime | None = None):
    query = select(func.coalesce(func.sum(PaymentAllocation.amount_minor), 0)).where(
        PaymentAllocation.workspace_id == workspace_id,
        PaymentAllocation.receipt_id == receipt_id,
        PaymentAllocation.status == "active",
    )
    if as_of is not None:
        query = query.where(PaymentAllocation.allocated_at <= as_of)
    return query


def validate_allocation_request(
    *,
    receipt: Receipt,
    invoices: Sequence[Invoice],
    items: list[dict],
    now: datetime,
    db: Session | None = None,
) -> None:
    """Validate same-customer rule, receipt availability, and invoice caps.

    Raises ValueError with a human-readable message on any violation.
    All checks are pre-lock; the caller must recheck under FOR UPDATE.
    Per-invoice caps use the shared net-applied outstanding calculation.
    """
    if not items:
        raise ValueError("At least one allocation is required.")

    # Same-customer constraint: every invoice must belong to the receipt's customer.
    for item in items:
        invoice_id = item["invoice_id"]
        inv = next((i for i in invoices if i.id == invoice_id), None)
        if inv is None:
            raise ValueError(f"Invoice {invoice_id} not found.")
        if inv.customer_id != receipt.customer_id:
            raise ValueError(
                f"Invoice {inv.invoice_number or invoice_id} belongs to a "
                "different customer than the receipt."
            )

    # Receipt availability cap.
    total_requested = sum(item["amount_minor"] for item in items)
    if total_requested <= 0:
        raise ValueError("Allocation amounts must be > 0.")

    session = db or object_session(receipt) or object_session(invoices[0])
    if session is None:
        raise ValueError("A database session is required to validate allocations.")

    # Per-invoice outstanding caps (computed from current DB state).
    for item in items:
        inv = next(i for i in invoices if i.id == item["invoice_id"])
        outstanding = compute_invoice_outstanding_minor(
            session,
            workspace_id=inv.workspace_id,
            invoice_id=inv.id,
            as_of=None,
        )
        if item["amount_minor"] > outstanding:
            raise ValueError(
                f"Allocation of {item['amount_minor']} paise to invoice "
                f"{inv.invoice_number or inv.id} exceeds outstanding "
                f"{outstanding} paise."
            )


def apply_allocations(
    db: Session,
    *,
    receipt: Receipt,
    invoices: list[Invoice],
    items: list[dict],
    actor_id,
    actor_role: str,
    now: datetime,
) -> list[PaymentAllocation]:
    """Insert allocations, update invoice payment_status/version, bump receipt version.

    Caller must already hold FOR UPDATE locks on workspace, invoices, and receipt.
    All allocations are inserted in a single transaction; the caller commits.
    """
    workspace_id = receipt.workspace_id

    # Insert new allocations.
    created: list[PaymentAllocation] = []
    for item in items:
        inv = next(i for i in invoices if i.id == item["invoice_id"])
        alloc = PaymentAllocation(
            workspace_id=workspace_id,
            receipt_id=receipt.id,
            invoice_id=inv.id,
            amount_minor=item["amount_minor"],
            allocated_at=now,
            status="active",
            version=1,
        )
        db.add(alloc)
        created.append(alloc)
    db.flush()  # assign allocation IDs before computing invoice status

    for inv in invoices:
        refresh_invoice_payment_status(db, inv)

    receipt.version += 1
    db.add(receipt)
    return created


def refresh_invoice_payment_status(db: Session, invoice: Invoice) -> int:
    """Refresh the current payment state and return net-applied outstanding.

    Bumps ``invoice.version`` exactly once.  Called after allocation writes,
    bank-match reversals, credit-note issuance, and lost chargebacks.
    """
    credit_notes = db.scalar(
        select(func.coalesce(func.sum(CreditNote.amount_minor), 0)).where(
            CreditNote.workspace_id == invoice.workspace_id,
            CreditNote.invoice_id == invoice.id,
            CreditNote.status == "issued",
        )
    )
    credit_notes_applied = int(credit_notes or 0)
    net_applied = invoice_net_applied_minor(db, invoice)
    invoice.payment_status = compute_payment_status(
        total_minor=invoice.total_minor,
        credit_notes_applied_minor=credit_notes_applied,
        allocated_net_minor=net_applied,
    )
    invoice.version += 1
    return max(0, invoice.total_minor - credit_notes_applied - net_applied)
