"""Reconciliation suggestion ranking for T2.4.

Ranks eligible issued invoices as match candidates for a committed bank
credit. Ranking is deterministic and based on observable evidence only;
amount alone never resolves ambiguity. This module is read-only: it
computes suggestions against current balances and writes nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.domain.billing import workspace_today
from app.domain.opening_balance import invoice_visible_on
from app.domain.payments import compute_invoice_outstanding_minor
from app.models.core import (
    BankTransaction,
    Customer,
    Invoice,
    ReconciliationMatch,
    Workspace,
)


def active_bank_coverage_query(workspace_id: UUID):
    return select(func.coalesce(func.sum(ReconciliationMatch.matched_amount_minor), 0)).where(
        ReconciliationMatch.workspace_id == workspace_id,
        ReconciliationMatch.status == "active",
    )


def active_bank_coverage(
    db: Session,
    workspace_id: UUID,
    *,
    bank_transaction_id: UUID | None = None,
    receipt_id: UUID | None = None,
) -> int:
    query = active_bank_coverage_query(workspace_id)
    if bank_transaction_id is not None:
        query = query.where(ReconciliationMatch.bank_transaction_id == bank_transaction_id)
    if receipt_id is not None:
        query = query.where(
            ReconciliationMatch.target_type == "receipt",
            ReconciliationMatch.target_id == receipt_id,
        )
    return int(db.scalar(query))


def bank_coverage_status(txn: BankTransaction, covered_minor: int) -> str:
    if txn.reconciliation_status in {"ignored", "exception"}:
        return txn.reconciliation_status
    if covered_minor >= txn.amount_minor:
        return "matched"
    if covered_minor:
        return "partially_matched"
    return "suggested" if txn.reconciliation_status == "suggested" else "unmatched"


def bank_coverage_select(workspace_id: UUID):
    coverage = active_bank_coverage_query(workspace_id).where(
        ReconciliationMatch.bank_transaction_id == BankTransaction.id,
    ).scalar_subquery()
    return select(BankTransaction, coverage).where(BankTransaction.workspace_id == workspace_id)


def bank_transaction_out(txn: BankTransaction, covered_minor: int) -> dict[str, Any]:
    return {
        "bank_transaction_id": str(txn.id),
        "bank_account_id": str(txn.bank_account_id),
        "import_batch_id": str(txn.import_batch_id),
        "txn_date": txn.txn_date.isoformat(),
        "direction": txn.direction,
        "amount_minor": txn.amount_minor,
        "matched_minor": int(covered_minor),
        "remaining_minor": max(0, txn.amount_minor - int(covered_minor)),
        "reconciliation_status": bank_coverage_status(txn, covered_minor),
        "duplicate_review_status": txn.duplicate_review_status,
        "external_txn_ref": txn.external_txn_ref,
        "raw_description": txn.raw_description,
        "assigned_to": str(txn.assigned_to) if txn.assigned_to else None,
        "version": txn.version,
    }


def _normalize(s: str | None) -> str:
    """Lowercase and collapse whitespace for comparison."""
    return " ".join(str(s or "").lower().split())


def _reference_match(bank_ref: str | None, invoice_number: str | None) -> bool:
    """True when the bank reference matches the invoice number."""
    if not bank_ref or not invoice_number:
        return False
    b = _normalize(bank_ref)
    i = _normalize(invoice_number)
    return b == i or b in i or i in b


def _customer_name_match(bank_desc: str, customer_name: str | None) -> bool:
    """True when the customer name appears in the bank narration."""
    if not customer_name or not bank_desc:
        return False
    b = _normalize(bank_desc)
    c = _normalize(customer_name)
    return c in b or b in c


def _workspace_balance_date(db: Session, workspace_id: UUID) -> date:
    """Return the workspace-local balance date used for opening-balance rules."""
    workspace = db.get(Workspace, workspace_id)
    timezone_name = workspace.timezone if workspace is not None else "UTC"
    return workspace_today(timezone_name)


def _invoice_outstanding_minor(
    db: Session,
    *,
    workspace_id: UUID,
    invoice_id: UUID,
    balance_date: date | None = None,
) -> int:
    """Return max(0, total - issued credit notes - active allocations).

    DEC-06 (T3.10-R): an opening-balance invoice has no outstanding before
    its effective date, so it is not a bank-match candidate until then.
    """
    inv = db.get(Invoice, invoice_id)
    if inv is None or inv.workspace_id != workspace_id:
        raise ValueError(f"Invoice {invoice_id} not found in workspace")
    return compute_invoice_outstanding_minor(
        db,
        workspace_id=workspace_id,
        invoice_id=invoice_id,
        balance_date=balance_date,
    )


@dataclass
class InvoiceCandidate:
    """A single ranked invoice match candidate with its evidence."""

    invoice_id: UUID
    invoice_number: str | None
    customer_id: UUID
    customer_name: str | None
    issue_date: date | None
    due_date: date | None
    outstanding_minor: int
    invoice_version: int
    amount_delta_minor: int
    reference_match: bool
    customer_name_match: bool
    date_proximity_days: int | None
    evidence: list[str]
    match_reason: str
    sort_key: tuple


def rank_invoice_candidates(
    db: Session,
    *,
    workspace_id: UUID,
    bank_transaction: BankTransaction,
    available_amount_minor: int | None = None,
) -> list[InvoiceCandidate]:
    """Rank eligible issued invoices as match candidates for a bank credit.

    Eligibility:
      - lifecycle_status == 'issued'
      - payment_status != 'paid' (fully paid excluded)
      - outstanding > 0 (positive current outstanding)
      - same workspace

    Ranking (deterministic, strongest signal first):
      1. reference_match (desc)
      2. amount_delta_minor (asc)
      3. customer_name_match (desc)
      4. date_proximity_days (asc, None last)
      5. invoice_number (asc, deterministic tiebreaker)
    """
    bank_amount = bank_transaction.amount_minor if available_amount_minor is None else available_amount_minor
    bank_date = bank_transaction.txn_date
    bank_desc = bank_transaction.normalized_description
    bank_ref = bank_transaction.external_txn_ref

    invoices = db.scalars(
        select(Invoice)
        .where(
            Invoice.workspace_id == workspace_id,
            Invoice.lifecycle_status == "issued",
            Invoice.payment_status != "paid",
        )
        .order_by(Invoice.created_at.asc())
    ).all()

    customer_ids = {inv.customer_id for inv in invoices}
    customers = {
        c.id: c
        for c in db.scalars(select(Customer).where(Customer.id.in_(customer_ids))).all()
    }

    candidates: list[InvoiceCandidate] = []
    balance_date = _workspace_balance_date(db, workspace_id)
    for inv in invoices:
        outstanding = _invoice_outstanding_minor(
            db,
            workspace_id=workspace_id,
            invoice_id=inv.id,
            balance_date=balance_date,
        )
        if outstanding <= 0:
            continue  # fully paid via allocations / credit notes

        customer = customers.get(inv.customer_id)
        customer_name = customer.name if customer else None

        amount_delta = abs(outstanding - bank_amount)
        ref_match = _reference_match(bank_ref, inv.invoice_number)
        name_match = _customer_name_match(bank_desc, customer_name)

        date_proximity: int | None = None
        if bank_date and inv.due_date:
            date_proximity = abs((bank_date - inv.due_date).days)
        elif bank_date and inv.issue_date:
            date_proximity = abs((bank_date - inv.issue_date).days)

        evidence: list[str] = []
        if ref_match:
            evidence.append(
                f"Reference '{bank_ref}' matches invoice {inv.invoice_number}"
            )
        if name_match:
            evidence.append(f"Customer '{customer_name}' found in narration")
        if amount_delta == 0:
            evidence.append("Exact amount match")
        else:
            evidence.append(f"Amount delta: ₹{amount_delta / 100:.2f}")
        if date_proximity is not None:
            evidence.append(f"Date proximity: {date_proximity} day(s) from due date")
        evidence.append(f"Open balance: ₹{outstanding / 100:.2f}")

        if ref_match:
            match_reason = "Reference match"
        elif amount_delta == 0 and name_match:
            match_reason = "Exact amount + customer match"
        elif amount_delta == 0:
            match_reason = "Exact amount match"
        elif name_match:
            match_reason = "Customer name match"
        else:
            match_reason = "Amount proximity"

        sort_key = (
            0 if ref_match else 1,
            amount_delta,
            0 if name_match else 1,
            date_proximity if date_proximity is not None else 10**9,
            inv.invoice_number or "",
        )

        candidates.append(
            InvoiceCandidate(
                invoice_id=inv.id,
                invoice_number=inv.invoice_number,
                customer_id=inv.customer_id,
                customer_name=customer_name,
                issue_date=inv.issue_date,
                due_date=inv.due_date,
                outstanding_minor=outstanding,
                invoice_version=inv.version,
                amount_delta_minor=amount_delta,
                reference_match=ref_match,
                customer_name_match=name_match,
                date_proximity_days=date_proximity,
                evidence=evidence,
                match_reason=match_reason,
                sort_key=sort_key,
            )
        )

    candidates.sort(key=lambda c: c.sort_key)
    return candidates


def compute_review_needed(candidates: list[InvoiceCandidate]) -> bool:
    """Return True when results are ambiguous and require reviewer selection.

    Per docs/02 §6.2: amount equality alone is never sufficient to mark an
    invoice paid; when multiple invoices share an identical outstanding
    amount without a strong reference match, the reviewer must select the
    target. Review is needed whenever there are multiple candidates and the
    top candidate lacks a decisive reference match.
    """
    if len(candidates) <= 1:
        return False
    if candidates[0].reference_match:
        return False
    return True


def build_candidate_out(c: InvoiceCandidate) -> dict[str, Any]:
    """Serialize a candidate to a plain dict for the API response."""
    return {
        "invoice_id": str(c.invoice_id),
        "invoice_number": c.invoice_number,
        "customer_id": str(c.customer_id),
        "customer_name": c.customer_name,
        "issue_date": c.issue_date.isoformat() if c.issue_date else None,
        "due_date": c.due_date.isoformat() if c.due_date else None,
        "outstanding_minor": c.outstanding_minor,
        "invoice_version": c.invoice_version,
        "amount_delta_minor": c.amount_delta_minor,
        "match_reason": c.match_reason,
        "evidence": c.evidence,
        "reference_match": c.reference_match,
        "customer_name_match": c.customer_name_match,
        "date_proximity_days": c.date_proximity_days,
    }
