"""Bank transaction match suggestions API (T2.4).

Endpoints:
    GET /v1/workspaces/{workspace_id}/bank-transactions/{id}/suggestions

Auth: HttpOnly session cookie + route-scoped workspace authorization.
Reads only: WORKSPACE_READ permission (Auditor+ can read per docs/05).
All money in integer paise (INR). This endpoint is read-only: it computes
suggestions against current balances and writes no receipts, allocations,
match rows, invoice updates, or audit events.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Query, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import WorkspaceContext, require_permission
from app.core.permissions import Permission
from app.domain.reconciliation import (
    bank_coverage_select,
    bank_transaction_out,
    build_candidate_out,
    compute_review_needed,
    rank_invoice_candidates,
)
from app.models.core import BankTransaction, ReconciliationMatch

router = APIRouter(
    prefix="/v1/workspaces/{workspace_id}/bank-transactions",
    tags=["bank-transactions"],
)


def _load_bank_transaction(db: Session, workspace_id: uuid.UUID, bank_transaction_id: uuid.UUID):
    row = db.execute(
        bank_coverage_select(workspace_id).where(BankTransaction.id == bank_transaction_id)
    ).one_or_none()
    if row is None:
        raise HTTPException(404, "Bank transaction not found in workspace.")
    return row


@router.get("")
def list_bank_transactions(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    direction: Literal["credit", "debit"] | None = None,
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_READ)),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    query = bank_coverage_select(ctx.workspace.id)
    if direction is not None:
        query = query.where(BankTransaction.direction == direction)
    rows = db.execute(
        query.order_by(BankTransaction.txn_date.desc(), BankTransaction.id.desc())
        .offset(offset)
        .limit(limit + 1)
    ).all()
    return {
        "items": [bank_transaction_out(txn, covered) for txn, covered in rows[:limit]],
        "next_offset": offset + limit if len(rows) > limit else None,
    }


@router.get("/{bank_transaction_id}")
def get_bank_transaction(
    bank_transaction_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_READ)),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    txn, covered = _load_bank_transaction(db, ctx.workspace.id, bank_transaction_id)
    matches = db.execute(
        select(ReconciliationMatch.id, ReconciliationMatch.version, ReconciliationMatch.status)
        .where(
            ReconciliationMatch.workspace_id == ctx.workspace.id,
            ReconciliationMatch.bank_transaction_id == txn.id,
        )
        .order_by(ReconciliationMatch.confirmed_at, ReconciliationMatch.id)
    ).all()
    return {
        **bank_transaction_out(txn, covered),
        "active_matches": [
            {"id": str(match.id), "version": match.version} for match in matches if match.status == "active"
        ],
        "reversed_matches": [
            {"id": str(match.id), "version": match.version} for match in matches if match.status == "reversed"
        ],
    }


@router.get(
    "/{bank_transaction_id}/suggestions",
    response_model=dict[str, Any],
)
def list_match_suggestions(
    bank_transaction_id: uuid.UUID = Path(...),
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_READ)),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Return ranked invoice match candidates for a committed bank credit.

    Read-only. Computes suggestions against current balances on each
    request; does not persist any match, allocation, receipt, or invoice
    state change. The response (including bank_transaction version and
    candidate outstanding amounts) supports a confirmation-time recheck in
    T2.5.

    Eligible candidates are issued invoices in the same workspace with a
    positive current outstanding balance (total - credit notes - active
    allocations). Draft, void, and fully paid invoices are excluded.

    Ranking evidence: reference/UTR match, customer name in narration,
    amount fit, date proximity, open balance. Amount alone never resolves
    ambiguity; an explicit review_needed flag is set when multiple
    candidates exist without a decisive reference match.
    """
    txn, covered = _load_bank_transaction(db, ctx.workspace.id, bank_transaction_id)
    bank = bank_transaction_out(txn, covered)
    available_amount_minor = bank["remaining_minor"]

    if (
        txn.direction != "credit"
        or available_amount_minor <= 0
        or bank["reconciliation_status"] in {"ignored", "exception"}
        or txn.duplicate_review_status in {"confirmed_duplicate", "skipped_duplicate"}
    ):
        return {
            "bank_transaction_id": str(txn.id),
            "bank_transaction_version": txn.version,
            "direction": txn.direction,
            "amount_minor": txn.amount_minor,
            "available_amount_minor": available_amount_minor,
            "reconciliation_status": bank["reconciliation_status"],
            "review_needed": False,
            "candidates": [],
            "message": (
                "No match suggestions available for this transaction."
                if txn.direction != "credit"
                else "No remaining amount available for matching."
            ),
        }

    # Rank eligible invoices against current balances.
    candidates = rank_invoice_candidates(
        db,
        workspace_id=ctx.workspace.id,
        bank_transaction=txn,
        available_amount_minor=available_amount_minor,
    )

    review_needed = compute_review_needed(candidates)

    return {
        "bank_transaction_id": str(txn.id),
        "bank_transaction_version": txn.version,
        "direction": txn.direction,
        "amount_minor": txn.amount_minor,
        "available_amount_minor": available_amount_minor,
        "reconciliation_status": bank["reconciliation_status"],
        "review_needed": review_needed,
        "candidates": [build_candidate_out(c) for c in candidates],
    }
