"""Bank match confirmation and reversal API (T2.5, T2.8, T4.3).

Endpoint:
    POST /v1/workspaces/{workspace_id}/reconciliations

``direct_invoice`` mode confirms a match for one committed bank credit and one
or more explicitly selected issued invoices. Suggestion ranking never confirms
a match; the reviewer must name each invoice and amount. Existing receipts may
be linked with or without new allocations. A new bank receipt covers the credit
remaining at confirmation time.

``payout`` mode (T4.3) matches one settled same-workspace INR sandbox payout to
one same-workspace INR bank credit whose available amount equals the payout's
actual net. Matching changes only bank coverage, payout status, the audit trail,
and the reconciliation match; it never changes invoice balances or allocations.
Receipt-specific provenance is only surfaced for receipt matches.

Auth: HttpOnly session cookie + route-scoped workspace authorization.
Writes: trusted-origin CSRF check + RECONCILIATION_WRITE permission.
Money: integer paise (INR). One ACID transaction per confirmation/reversal.

Lock order (docs/12 §5): workspaces -> invoices (by id) -> receipts ->
bank_transactions -> payment_allocations -> reconciliation_matches. Payout
matches/reversals skip invoices, receipts, and allocations and lock payouts
before bank_transactions.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.api.receipts import (
    _check_idempotency,
    _idempotent_response,
    _reserve_idempotency_key,
)
from app.core.database import get_db
from app.core.deps import WorkspaceContext, require_permission, verify_trusted_origin
from app.core.permissions import Permission
from app.domain.audit import record_audit_event
from app.domain.payments import (
    apply_allocations,
    compute_invoice_outstanding_minor,
    refresh_invoice_payment_status,
    receipt_availability_minor,
)
from app.domain.periods import guard_periods, lock_financial_workspace, workspace_day
from app.domain.reconciliation import active_bank_coverage, bank_coverage_status
from app.models.core import (
    BankAccount,
    BankTransaction,
    IdempotencyKey,
    Invoice,
    PaymentAllocation,
    Payout,
    Receipt,
    ReconciliationMatch,
    Workspace,
)

router = APIRouter(
    prefix="/v1/workspaces/{workspace_id}/reconciliations",
    tags=["reconciliations"],
)

_BLOCKED_BANK_STATUSES = {"ignored", "exception"}


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

class AllocationRequest(BaseModel):
    invoice_id: uuid.UUID
    amount_minor: int = Field(gt=0)
    expected_invoice_version: int | None = Field(default=None, ge=1)


class ConfirmationRequest(BaseModel):
    bank_transaction_id: uuid.UUID
    mode: Literal["direct_invoice", "payout"] = "direct_invoice"
    allocations: list[AllocationRequest] = Field(default_factory=list)
    matched_amount_minor: int | None = Field(default=None, gt=0)
    existing_receipt_id: uuid.UUID | None = None
    payout_id: uuid.UUID | None = None
    expected_bank_txn_version: int = Field(ge=1)
    expected_receipt_version: int | None = Field(default=None, ge=1)
    expected_payout_version: int | None = Field(default=None, ge=1)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _conflict(code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=f"{code}: {message}",
    )


def _lock_invoice(db: Session, workspace_id: uuid.UUID, invoice_id: uuid.UUID) -> Invoice | None:
    return db.scalar(
        select(Invoice)
        .where(Invoice.workspace_id == workspace_id, Invoice.id == invoice_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )


def _update_idempotency_result(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    route: str,
    key: str | None,
    response_body: dict[str, Any],
    response_status: int = status.HTTP_201_CREATED,
) -> None:
    if key is None:
        return
    row = db.scalar(
        select(IdempotencyKey).where(
            IdempotencyKey.workspace_id == workspace_id,
            IdempotencyKey.route == route,
            IdempotencyKey.key == key,
        )
    )
    if row is not None:
        row.response_status = response_status
        row.response_body = response_body


def _confirm_payout_match(
    *,
    db: Session,
    ctx: WorkspaceContext,
    payload: ConfirmationRequest,
    request_payload: dict[str, Any],
    route: str,
    idempotency_key: str | None,
) -> dict[str, Any]:
    """Match one settled same-workspace INR payout to one exact-net bank credit."""
    workspace_id = ctx.workspace.id
    if payload.payout_id is None:
        raise HTTPException(422, "payout_id is required for payout mode.")
    if (
        payload.allocations
        or payload.existing_receipt_id is not None
        or payload.matched_amount_minor is not None
        or payload.expected_receipt_version is not None
    ):
        raise HTTPException(
            422,
            "Payout matches do not accept receipt or allocation fields.",
        )

    # --- Lock workspace first (unified lock order step 1) ------------------
    ws = lock_financial_workspace(db, workspace_id)

    # Replay check runs after the workspace lock and before state checks.
    hit, cached_status, cached_body = _check_idempotency(
        db,
        workspace_id=workspace_id,
        route=route,
        key=idempotency_key,
        request_payload=request_payload,
    )
    cached = _idempotent_response(hit, cached_status, cached_body)
    if cached is not None:
        return cached

    # --- Discover workspace-scoped records --------------------------------
    txn = db.scalar(
        select(BankTransaction).where(
            BankTransaction.id == payload.bank_transaction_id,
            BankTransaction.workspace_id == workspace_id,
        )
    )
    if txn is None:
        raise HTTPException(404, "Bank transaction not found in workspace.")

    payout = db.scalar(
        select(Payout).where(
            Payout.id == payload.payout_id,
            Payout.workspace_id == workspace_id,
        )
    )
    if payout is None:
        raise HTTPException(404, "Payout not found in workspace.")

    # --- Lock payout, then bank transaction (unified lock order) ----------
    payout = db.scalar(
        select(Payout)
        .where(
            Payout.id == payout.id,
            Payout.workspace_id == workspace_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if payout is None:
        raise HTTPException(409, "Payout not found in workspace.")

    txn = db.scalar(
        select(BankTransaction)
        .where(
            BankTransaction.id == txn.id,
            BankTransaction.workspace_id == workspace_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if txn is None:
        raise HTTPException(409, "Bank transaction not found in workspace.")

    now = datetime.now(timezone.utc)
    balance_date = workspace_day(now, ws)

    # --- Recheck versions and eligibility under lock -----------------------
    if txn.version != payload.expected_bank_txn_version:
        raise _conflict(
            "CONFLICT_STALE_BALANCE",
            (
                f"Bank transaction version changed; expected "
                f"{payload.expected_bank_txn_version}, actual {txn.version}."
            ),
        )
    if (
        payload.expected_payout_version is not None
        and payout.version != payload.expected_payout_version
    ):
        raise _conflict(
            "CONFLICT_STALE_BALANCE",
            (
                f"Payout version changed; expected "
                f"{payload.expected_payout_version}, actual {payout.version}."
            ),
        )
    if payout.provider != "sandbox":
        raise _conflict(
            "CONFLICT_INELIGIBLE_PAYOUT",
            f"Payout provider is {payout.provider}; only sandbox payouts can be matched.",
        )
    if payout.status == "reconciled":
        raise _conflict(
            "CONFLICT_DUPLICATE_MATCH",
            "This payout is already reconciled.",
        )
    if payout.status != "settled":
        raise _conflict(
            "CONFLICT_INELIGIBLE_PAYOUT",
            f"Payout status is {payout.status}; only settled payouts can be matched.",
        )
    if txn.direction != "credit":
        raise _conflict(
            "CONFLICT_INELIGIBLE_BANK_TRANSACTION",
            "Only credit transactions can be matched to a payout.",
        )
    if txn.reconciliation_status in _BLOCKED_BANK_STATUSES:
        raise _conflict(
            "CONFLICT_INELIGIBLE_BANK_TRANSACTION",
            f"Bank transaction is not matchable ({txn.reconciliation_status}).",
        )
    if txn.duplicate_review_status in {"confirmed_duplicate", "skipped_duplicate"}:
        raise _conflict(
            "CONFLICT_INELIGIBLE_BANK_TRANSACTION",
            (
                "Bank transaction is a duplicate "
                f"(duplicate_review_status={txn.duplicate_review_status})."
            ),
        )

    existing_payout_match = db.scalar(
        select(ReconciliationMatch.id).where(
            ReconciliationMatch.workspace_id == workspace_id,
            ReconciliationMatch.target_type == "payout",
            ReconciliationMatch.target_id == payout.id,
            ReconciliationMatch.status == "active",
        )
    )
    if existing_payout_match is not None:
        raise _conflict(
            "CONFLICT_DUPLICATE_MATCH",
            "This payout already has an active match.",
        )

    bank_account = db.scalar(
        select(BankAccount).where(
            BankAccount.workspace_id == workspace_id,
            BankAccount.id == txn.bank_account_id,
        )
    )
    if bank_account is None:
        raise _conflict(
            "CONFLICT_INELIGIBLE_BANK_TRANSACTION",
            "Bank transaction account not found in workspace.",
        )
    if (
        ws.base_currency != "INR"
        or payout.currency_code != "INR"
        or bank_account.currency_code != "INR"
    ):
        raise _conflict(
            "CONFLICT_CURRENCY_MISMATCH",
            "Payout matching requires a same-workspace INR payout and bank credit.",
        )

    matched_before = active_bank_coverage(db, workspace_id, bank_transaction_id=txn.id)
    available_credit = txn.amount_minor - matched_before
    payout_net = payout.net_minor
    if payout_net <= 0:
        raise _conflict(
            "CONFLICT_INELIGIBLE_PAYOUT",
            "Payout actual net must be positive to match a bank credit.",
        )
    if available_credit != payout_net:
        raise _conflict(
            "CONFLICT_PAYOUT_AMOUNT_MISMATCH",
            (
                f"Bank credit available {available_credit} paise does not equal "
                f"payout actual net {payout_net} paise."
            ),
        )

    guard_periods(
        db,
        ctx,
        ws,
        "match.confirmed",
        [txn.txn_date, balance_date, payout.settlement_date],
    )

    # --- Reserve the idempotency key just before the financial write -------
    if idempotency_key is not None:
        won_race = _reserve_idempotency_key(
            db,
            workspace_id=workspace_id,
            route=route,
            key=idempotency_key,
            request_payload=request_payload,
        )
        if not won_race:
            raise _conflict(
                "CONFLICT_IDEMPOTENCY_IN_PROGRESS",
                "An identical request with this Idempotency-Key is still in progress.",
            )

    # --- Create the payout match and update both dimensions atomically ----
    match = ReconciliationMatch(
        workspace_id=workspace_id,
        bank_transaction_id=txn.id,
        target_type="payout",
        target_id=payout.id,
        matched_amount_minor=payout_net,
        match_mode="manual",
        # Schema check requires a valid receipt token; payout matches never
        # expose or use receipt provenance.
        receipt_provenance="created",
        status="active",
        confirmed_by=ctx.user.id,
        confirmed_at=now,
        version=1,
    )
    db.add(match)
    db.flush()

    payout.status = "reconciled"
    payout.version += 1
    db.add(payout)

    matched_total = matched_before + payout_net
    bank_status = bank_coverage_status(txn, matched_total)
    txn.reconciliation_status = bank_status
    txn.version += 1
    db.add(txn)

    # --- Audit events (same transaction) -----------------------------------
    record_audit_event(
        db,
        workspace_id=workspace_id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="reconciliation.match_confirmed",
        resource_type="reconciliation_match",
        resource_id=match.id,
        payload={
            "target_type": "payout",
            "bank_transaction_id": str(txn.id),
            "payout_id": str(payout.id),
            "provider": payout.provider,
            "provider_payout_id": payout.provider_payout_id,
            "matched_amount_minor": payout_net,
            "allocated_amount_minor": 0,
            "bank_transaction_status": bank_status,
            "payout_status": payout.status,
        },
    )

    record_audit_event(
        db,
        workspace_id=workspace_id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="bank_transaction.matched",
        resource_type="bank_transaction",
        resource_id=txn.id,
        payload={
            "reconciliation_status": bank_status,
            "reconciliation_match_id": str(match.id),
            "payout_id": str(payout.id),
            "target_type": "payout",
        },
    )

    record_audit_event(
        db,
        workspace_id=workspace_id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="payout.reconciled",
        resource_type="payout",
        resource_id=payout.id,
        payload={
            "status": payout.status,
            "reconciliation_match_id": str(match.id),
            "bank_transaction_id": str(txn.id),
            "matched_amount_minor": payout_net,
            "net_minor": payout.net_minor,
            "fee_minor": payout.fee_minor,
            "tax_on_fee_minor": payout.tax_on_fee_minor,
        },
    )

    remaining_bank_minor = max(0, available_credit - payout_net)
    response_body: dict[str, Any] = {
        "match_id": str(match.id),
        "match_status": match.status,
        "match_mode": match.match_mode,
        "target_type": "payout",
        "receipt_provenance": None,
        "matched_amount_minor": payout_net,
        "allocated_amount_minor": 0,
        "bank_transaction_id": str(txn.id),
        "bank_transaction_status": bank_status,
        "bank_transaction_version": txn.version,
        "bank_transaction_amount_minor": txn.amount_minor,
        "bank_transaction_matched_minor": matched_total,
        "bank_transaction_remaining_minor": remaining_bank_minor,
        "payout_id": str(payout.id),
        "payout_status": payout.status,
        "payout_version": payout.version,
        "payout_provider": payout.provider,
        "payout_provider_payout_id": payout.provider_payout_id,
        "payout_settlement_date": payout.settlement_date.isoformat(),
        "payout_currency_code": payout.currency_code,
        "payout_gross_minor": payout.gross_minor,
        "payout_fee_minor": payout.fee_minor,
        "payout_tax_on_fee_minor": payout.tax_on_fee_minor,
        "payout_net_minor": payout.net_minor,
        "match_version": match.version,
        "receipt_id": None,
        "allocations": [],
        "updated_invoices": [],
    }

    _update_idempotency_result(
        db,
        workspace_id=workspace_id,
        route=route,
        key=idempotency_key,
        response_body=response_body,
    )

    db.commit()
    return response_body


# ---------------------------------------------------------------------------
# POST /reconciliations
# ---------------------------------------------------------------------------

@router.post(
    "",
    response_model=dict[str, Any],
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(verify_trusted_origin)],
)
def confirm_direct_invoice_match(
    request: Request,
    payload: ConfirmationRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: WorkspaceContext = Depends(
        require_permission(Permission.RECONCILIATION_WRITE)
    ),
    db: Session = Depends(get_db),
):
    """Confirm a direct bank credit against explicitly selected invoices."""
    workspace_id = ctx.workspace.id
    route = str(request.url)
    request_payload = payload.model_dump(mode="json")

    if payload.mode == "payout":
        return _confirm_payout_match(
            db=db,
            ctx=ctx,
            payload=payload,
            request_payload=request_payload,
            route=route,
            idempotency_key=idempotency_key,
        )
    if payload.payout_id is not None or payload.expected_payout_version is not None:
        raise HTTPException(
            422,
            "payout_id and expected_payout_version require payout mode.",
        )

    if payload.matched_amount_minor is None:
        request_payload.pop("matched_amount_minor")
    link_only = not payload.allocations
    if link_only and (payload.existing_receipt_id is None or payload.matched_amount_minor is None):
        raise HTTPException(422, "Link-only requires existing_receipt_id and matched_amount_minor.")
    if payload.existing_receipt_id is None and payload.matched_amount_minor is not None:
        raise HTTPException(422, "Explicit matched_amount_minor requires an existing receipt.")

    invoice_ids = [item.invoice_id for item in payload.allocations]
    if len(set(invoice_ids)) != len(invoice_ids):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Each invoice may appear only once in allocations.",
        )

    # --- Lock workspace first (unified lock order step 1) ------------------
    ws = db.scalar(
        select(Workspace)
        .where(Workspace.id == workspace_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if ws is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Workspace not found.",
        )

    # Check after the workspace lock so an in-flight retry sees the committed
    # result before any version checks or balance validation.
    hit, cached_status, cached_body = _check_idempotency(
        db, workspace_id=workspace_id, route=route, key=idempotency_key,
        request_payload=request_payload,
    )
    cached = _idempotent_response(hit, cached_status, cached_body)
    if cached is not None:
        return cached

    # --- Discover the bank transaction (scoped) ----------------------------
    txn = db.scalar(
        select(BankTransaction).where(
            BankTransaction.id == payload.bank_transaction_id,
            BankTransaction.workspace_id == workspace_id,
        )
    )
    if txn is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Bank transaction not found in workspace.",
        )

    invoices = db.scalars(
        select(Invoice).where(
            Invoice.id.in_(invoice_ids),
            Invoice.workspace_id == workspace_id,
        )
    ).all()
    if len(invoices) != len(invoice_ids):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="One or more invoices not found in workspace.",
        )

    receipt: Receipt | None = None
    if payload.existing_receipt_id is not None:
        receipt = db.scalar(
            select(Receipt).where(
                Receipt.id == payload.existing_receipt_id,
                Receipt.workspace_id == workspace_id,
            )
        )
        if receipt is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Receipt not found in workspace.",
            )

    # --- Step 2: lock invoices FOR UPDATE, ordered by id ------------------
    locked_invoices: dict[uuid.UUID, Invoice] = {}
    for inv_id in sorted(invoice_ids):
        inv = _lock_invoice(db, workspace_id, inv_id)
        if inv is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Invoice {inv_id} not found in workspace.",
            )
        locked_invoices[inv_id] = inv
    invoices = [locked_invoices[i] for i in invoice_ids]

    # --- Step 3: lock receipt FOR UPDATE -----------------------------------
    if receipt is not None:
        receipt = db.scalar(
            select(Receipt)
            .where(
                Receipt.id == receipt.id,
                Receipt.workspace_id == workspace_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if receipt is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Receipt not found in workspace.",
            )

    # --- Step 4: lock bank transaction FOR UPDATE --------------------------
    txn = db.scalar(
        select(BankTransaction)
        .where(
            BankTransaction.id == txn.id,
            BankTransaction.workspace_id == workspace_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if txn is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Bank transaction not found in workspace.",
        )

    now = datetime.now(timezone.utc)
    # DEC-06 (T3.10-R): the workspace-local balance date drives opening-balance
    # visibility (outstanding from the effective date, available funds from the
    # effective date).
    balance_date = workspace_day(now, ws)

    # --- Recheck bank transaction under lock -------------------------------
    if txn.version != payload.expected_bank_txn_version:
        raise _conflict(
            "CONFLICT_STALE_BALANCE",
            (
                f"Bank transaction version changed; expected "
                f"{payload.expected_bank_txn_version}, actual {txn.version}."
            ),
        )
    if txn.direction != "credit":
        raise _conflict(
            "CONFLICT_INELIGIBLE_BANK_TRANSACTION",
            "Only credit transactions can confirm a direct invoice match.",
        )
    if txn.reconciliation_status in _BLOCKED_BANK_STATUSES:
        raise _conflict(
            "CONFLICT_INELIGIBLE_BANK_TRANSACTION",
            f"Bank transaction is not matchable ({txn.reconciliation_status}).",
        )
    if txn.duplicate_review_status in {"confirmed_duplicate", "skipped_duplicate"}:
        raise _conflict(
            "CONFLICT_INELIGIBLE_BANK_TRANSACTION",
            (
                "Bank transaction is a duplicate "
                f"(duplicate_review_status={txn.duplicate_review_status})."
            ),
        )

    matched_before = active_bank_coverage(db, workspace_id, bank_transaction_id=txn.id)
    available_credit = txn.amount_minor - matched_before
    total_requested = sum(item.amount_minor for item in payload.allocations)
    bank_covered_minor = (
        available_credit if receipt is None
        else payload.matched_amount_minor or total_requested
    )
    if not 0 < bank_covered_minor <= available_credit or total_requested > available_credit:
        raise _conflict(
            "CONFLICT_STALE_BALANCE",
            f"Confirmation exceeds available bank credit of {available_credit} paise.",
        )
    if total_requested > bank_covered_minor:
        raise HTTPException(422, "Allocations exceed this match's bank coverage.")

    # --- Recheck invoices under lock ---------------------------------------
    customer_ids = {inv.customer_id for inv in invoices}
    if invoices and len(customer_ids) != 1:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="All selected invoices must belong to the same customer.",
        )
    if receipt is not None and invoices and receipt.customer_id not in customer_ids:
        raise _conflict(
            "CONFLICT_CUSTOMER_MISMATCH",
            "Linked receipt belongs to a different customer than the invoice.",
        )

    for item in payload.allocations:
        inv = locked_invoices[item.invoice_id]
        if (
            item.expected_invoice_version is not None
            and inv.version != item.expected_invoice_version
        ):
            raise _conflict(
                "CONFLICT_STALE_BALANCE",
                (
                    f"Invoice {inv.invoice_number or inv.id} version changed; "
                    f"expected {item.expected_invoice_version}, actual {inv.version}."
                ),
            )
        if inv.lifecycle_status != "issued":
            raise _conflict(
                "CONFLICT_INVOICE_NOT_ISSUED",
                (
                    f"Invoice {inv.invoice_number or inv.id} is not issued "
                    f"(lifecycle_status={inv.lifecycle_status})."
                ),
            )
        if inv.currency_code != ws.base_currency:
            raise _conflict(
                "CONFLICT_CURRENCY_MISMATCH",
                f"Invoice {inv.invoice_number or inv.id} currency does not match workspace.",
            )
        outstanding = compute_invoice_outstanding_minor(
            db,
            workspace_id=workspace_id,
            invoice_id=inv.id,
            as_of=None,
            balance_date=balance_date,
        )
        if item.amount_minor > outstanding:
            raise _conflict(
                "CONFLICT_STALE_BALANCE",
                (
                    f"Allocation of {item.amount_minor} paise to invoice "
                    f"{inv.invoice_number or inv.id} exceeds outstanding "
                    f"{outstanding} paise."
                ),
            )

    # --- Recheck receipt eligibility when linking --------------------------
    if receipt is not None:
        if receipt.status != "confirmed":
            raise _conflict(
                "CONFLICT_RECEIPT_INELIGIBLE",
                f"Receipt status is {receipt.status}; only confirmed receipts can link.",
            )
        # DEC-06 (T3.10-R): an opening credit is pre-system funds. Linking it
        # to a bank transaction would turn it into a current cash collection,
        # which the opening-balance contract forbids.
        if receipt.source_type == "opening_balance":
            raise _conflict(
                "CONFLICT_RECEIPT_INELIGIBLE",
                (
                    "Opening-balance credits are pre-system funds and cannot be "
                    "linked to a bank transaction."
                ),
            )
        if receipt.currency_code != ws.base_currency:
            raise _conflict(
                "CONFLICT_CURRENCY_MISMATCH",
                "Receipt currency does not match workspace currency.",
            )
        if (
            payload.expected_receipt_version is not None
            and receipt.version != payload.expected_receipt_version
        ):
            raise _conflict(
                "CONFLICT_STALE_BALANCE",
                (
                    f"Receipt version changed; expected "
                    f"{payload.expected_receipt_version}, actual {receipt.version}."
                ),
            )
        if receipt.bank_transaction_id == txn.id:
            raise _conflict(
                "CONFLICT_DUPLICATE_RECEIPT",
                "This receipt was already created by the same bank transaction.",
            )
        existing_match = db.scalar(
            select(ReconciliationMatch.id).where(
                ReconciliationMatch.workspace_id == workspace_id,
                ReconciliationMatch.bank_transaction_id == txn.id,
                ReconciliationMatch.target_type == "receipt",
                ReconciliationMatch.target_id == receipt.id,
                ReconciliationMatch.status == "active",
            )
        )
        if existing_match is not None:
            raise _conflict(
                "CONFLICT_DUPLICATE_MATCH",
                "This bank transaction already has an active match to this receipt.",
            )
        receipt_covered_before = active_bank_coverage(db, workspace_id, receipt_id=receipt.id)
        if receipt_covered_before + bank_covered_minor > receipt.amount_minor:
            raise _conflict(
                "CONFLICT_STALE_BALANCE",
                f"Requested bank coverage exceeds remaining receipt coverage of "
                f"{receipt.amount_minor - receipt_covered_before} paise.",
            )
        available_receipt = receipt_availability_minor(
            db,
            workspace_id=workspace_id,
            receipt_id=receipt.id,
            as_of=now,
            balance_date=balance_date,
        )
        if total_requested > available_receipt:
            raise _conflict(
                "CONFLICT_STALE_BALANCE",
                (
                    f"Requested {total_requested} paise exceeds receipt "
                    f"availability {available_receipt} paise."
                ),
            )
        for item in payload.allocations:
            existing_alloc = db.scalar(
                select(PaymentAllocation).where(
                    PaymentAllocation.workspace_id == workspace_id,
                    PaymentAllocation.receipt_id == receipt.id,
                    PaymentAllocation.invoice_id == item.invoice_id,
                    PaymentAllocation.status == "active",
                )
            )
            if existing_alloc is not None:
                raise _conflict(
                    "CONFLICT_DUPLICATE_ALLOCATION",
                    (
                        "Receipt already has an active allocation to invoice "
                        f"{locked_invoices[item.invoice_id].invoice_number or item.invoice_id}."
                    ),
                )
    else:
        existing_receipt = db.scalar(
            select(Receipt).where(
                Receipt.workspace_id == workspace_id,
                Receipt.bank_transaction_id == txn.id,
                Receipt.status == "confirmed",
            )
        )
        if existing_receipt is not None:
            raise _conflict(
                "CONFLICT_DUPLICATE_RECEIPT",
                (
                    "A receipt already exists for this bank transaction; "
                    "link it with existing_receipt_id instead."
                ),
            )

    guard_periods(db, ctx, ws, "match.confirmed", [txn.txn_date, workspace_day(now, ws)])

    # --- Reserve the idempotency key just before the financial write -------
    if idempotency_key is not None:
        won_race = _reserve_idempotency_key(
            db,
            workspace_id=workspace_id,
            route=route,
            key=idempotency_key,
            request_payload=request_payload,
        )
        if not won_race:
            raise _conflict(
                "CONFLICT_IDEMPOTENCY_IN_PROGRESS",
                "An identical request with this Idempotency-Key is still in progress.",
            )

    receipt_provenance = "created"

    # --- Create receipt when none was linked -------------------------------
    if receipt is None:
        customer_id = next(iter(customer_ids))
        receipt = Receipt(
            workspace_id=workspace_id,
            customer_id=customer_id,
            source_type="bank_direct",
            receipt_date=txn.txn_date,
            currency_code=ws.base_currency,
            amount_minor=bank_covered_minor,
            reference=txn.external_txn_ref,
            bank_transaction_id=txn.id,
            status="confirmed",
            version=1,
        )
        db.add(receipt)
        db.flush()
    else:
        receipt_provenance = "linked"

    # --- Create the match --------------------------------------------------
    match = ReconciliationMatch(
        workspace_id=workspace_id,
        bank_transaction_id=txn.id,
        target_type="receipt",
        target_id=receipt.id,
        matched_amount_minor=bank_covered_minor,
        match_mode="manual",
        receipt_provenance=receipt_provenance,
        status="active",
        confirmed_by=ctx.user.id,
        confirmed_at=now,
        version=1,
    )
    db.add(match)
    db.flush()

    # --- Apply the requested allocations (single transaction) --------------
    items = [
        {"invoice_id": item.invoice_id, "amount_minor": item.amount_minor}
        for item in payload.allocations
    ]
    created_allocations = []
    if items:
        created_allocations = apply_allocations(
            db,
            receipt=receipt,
            invoices=invoices,
            items=items,
            actor_id=ctx.user.id,
            actor_role=ctx.membership.role,
            now=now,
        )
        for alloc in created_allocations:
            alloc.reconciliation_match_id = match.id
        db.flush()
    else:
        # Coverage changed, so invalidate stale receipt versions.
        receipt.version += 1

    matched_total = matched_before + bank_covered_minor
    bank_status = bank_coverage_status(txn, matched_total)
    txn.reconciliation_status = bank_status
    txn.version += 1
    db.add(txn)

    # --- Audit events (same transaction) -----------------------------------
    if receipt_provenance == "created":
        record_audit_event(
            db,
            workspace_id=workspace_id,
            actor_id=ctx.user.id,
            actor_role=ctx.membership.role,
            action="receipt.created",
            resource_type="receipt",
            resource_id=receipt.id,
            payload={
                "customer_id": str(receipt.customer_id),
                "amount_minor": receipt.amount_minor,
                "receipt_date": receipt.receipt_date.isoformat(),
                "source_type": "bank_direct",
                "bank_transaction_id": str(txn.id),
                "reconciliation_match_id": str(match.id),
            },
        )

    if created_allocations:
        record_audit_event(
            db,
            workspace_id=workspace_id,
            actor_id=ctx.user.id,
            actor_role=ctx.membership.role,
            action="allocation.created",
            resource_type="receipt",
            resource_id=receipt.id,
            payload={
                "receipt_id": str(receipt.id),
                "reconciliation_match_id": str(match.id),
                "receipt_provenance": receipt_provenance,
                "allocations": [
                    {
                        "id": str(a.id),
                        "invoice_id": str(a.invoice_id),
                        "amount_minor": a.amount_minor,
                    }
                    for a in created_allocations
                ],
                "total_minor": total_requested,
            },
        )

    record_audit_event(
        db,
        workspace_id=workspace_id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="reconciliation.match_confirmed",
        resource_type="reconciliation_match",
        resource_id=match.id,
        payload={
            "bank_transaction_id": str(txn.id),
            "receipt_id": str(receipt.id),
            "receipt_provenance": receipt_provenance,
            "matched_amount_minor": bank_covered_minor,
            "allocated_amount_minor": total_requested,
            "bank_transaction_status": bank_status,
        },
    )

    record_audit_event(
        db,
        workspace_id=workspace_id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="bank_transaction.matched",
        resource_type="bank_transaction",
        resource_id=txn.id,
        payload={
            "reconciliation_status": bank_status,
            "reconciliation_match_id": str(match.id),
            "receipt_id": str(receipt.id),
        },
    )

    # --- Build the response ------------------------------------------------
    receipt_available = receipt_availability_minor(
        db,
        workspace_id=workspace_id,
        receipt_id=receipt.id,
        as_of=now,
        balance_date=balance_date,
    )
    remaining_bank_minor = max(0, available_credit - bank_covered_minor)

    response_body: dict[str, Any] = {
        "match_id": str(match.id),
        "match_status": match.status,
        "match_mode": match.match_mode,
        "receipt_provenance": receipt_provenance,
        "matched_amount_minor": bank_covered_minor,
        "allocated_amount_minor": total_requested,
        "bank_transaction_id": str(txn.id),
        "bank_transaction_status": bank_status,
        "bank_transaction_version": txn.version,
        "bank_transaction_amount_minor": txn.amount_minor,
        "bank_transaction_matched_minor": matched_total,
        "bank_transaction_remaining_minor": remaining_bank_minor,
        "receipt_id": str(receipt.id),
        "receipt_source_type": receipt.source_type,
        "receipt_amount_minor": receipt.amount_minor,
        "receipt_available_minor": receipt_available,
        "receipt_version": receipt.version,
        "match_version": match.version,
        "allocations": [
            {
                "id": str(a.id),
                "receipt_id": str(a.receipt_id),
                "invoice_id": str(a.invoice_id),
                "amount_minor": a.amount_minor,
                "status": a.status,
                "reconciliation_match_id": str(a.reconciliation_match_id),
            }
            for a in created_allocations
        ],
        "updated_invoices": [
            {
                "invoice_id": str(inv.id),
                "invoice_number": inv.invoice_number,
                "payment_status": inv.payment_status,
                "outstanding_minor": compute_invoice_outstanding_minor(
                    db,
                    workspace_id=workspace_id,
                    invoice_id=inv.id,
                    as_of=None,
                    balance_date=balance_date,
                ),
                "version": inv.version,
            }
            for inv in invoices
        ],
    }

    _update_idempotency_result(
        db,
        workspace_id=workspace_id,
        route=route,
        key=idempotency_key,
        response_body=response_body,
    )

    db.commit()
    return response_body


@router.get("/{match_id}")
def get_match(
    match_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_READ)),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    workspace_id = ctx.workspace.id
    match = db.scalar(
        select(ReconciliationMatch).where(
            ReconciliationMatch.workspace_id == workspace_id,
            ReconciliationMatch.id == match_id,
        )
    )
    if match is None:
        raise HTTPException(404, "Reconciliation match not found in workspace.")

    allocations = db.execute(
        select(PaymentAllocation, Invoice.version)
        .join(Invoice, Invoice.id == PaymentAllocation.invoice_id)
        .where(
            PaymentAllocation.workspace_id == workspace_id,
            Invoice.workspace_id == workspace_id,
            PaymentAllocation.reconciliation_match_id == match.id,
        )
        .order_by(PaymentAllocation.allocated_at, PaymentAllocation.id)
    ).all()
    return {
        "match_id": match.id,
        "version": match.version,
        "status": match.status,
        "bank_transaction_id": match.bank_transaction_id,
        "target_type": match.target_type,
        "target_id": match.target_id,
        "receipt_provenance": match.receipt_provenance if match.target_type == "receipt" else None,
        "matched_amount_minor": match.matched_amount_minor,
        "match_mode": match.match_mode,
        "confirmed_by": match.confirmed_by,
        "confirmed_at": match.confirmed_at,
        "reversed_by": match.reversed_by,
        "reversed_at": match.reversed_at,
        "reversal_reason": match.reversal_reason,
        "allocations": [
            {
                "id": allocation.id,
                "receipt_id": allocation.receipt_id,
                "invoice_id": allocation.invoice_id,
                "invoice_version": invoice_version,
                "amount_minor": allocation.amount_minor,
                "status": allocation.status,
            }
            for allocation, invoice_version in allocations
        ],
    }


class ReverseMatchRequest(BaseModel):
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
    expected_version: int = Field(ge=1)
    expected_bank_txn_version: int | None = Field(default=None, ge=1)
    expected_receipt_version: int | None = Field(default=None, ge=1)
    expected_payout_version: int | None = Field(default=None, ge=1)
    expected_invoice_versions: dict[uuid.UUID, Annotated[int, Field(ge=1)]] = Field(default_factory=dict)


def _reverse_conflict(code: str, message: str, **details: Any) -> HTTPException:
    return HTTPException(409, detail={"code": code, "message": message, **details})


def _reverse_payout_match(
    *,
    db: Session,
    ctx: WorkspaceContext,
    payload: ReverseMatchRequest,
    match: ReconciliationMatch,
    workspace: Workspace,
    route: str,
    request_body: dict[str, Any],
    idempotency_key: str,
) -> dict[str, Any]:
    """Reverse an active payout match and restore bank and payout state."""
    ws_id = ctx.workspace.id

    payout = db.scalar(
        select(Payout)
        .where(Payout.workspace_id == ws_id, Payout.id == match.target_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    bank = db.scalar(
        select(BankTransaction)
        .where(
            BankTransaction.workspace_id == ws_id,
            BankTransaction.id == match.bank_transaction_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    match = db.scalar(
        select(ReconciliationMatch)
        .where(
            ReconciliationMatch.workspace_id == ws_id,
            ReconciliationMatch.id == match.id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if payout is None or bank is None or match is None:
        raise _reverse_conflict(
            "MATCH_PROVENANCE_CONFLICT",
            "The match has missing workspace records.",
        )
    if match.target_type != "payout":
        raise _reverse_conflict(
            "MATCH_PROVENANCE_CONFLICT",
            "The payout match provenance is inconsistent.",
        )
    if match.status != "active":
        raise _reverse_conflict(
            "MATCH_ALREADY_REVERSED",
            "This match has already been reversed.",
        )
    if match.version != payload.expected_version:
        raise _reverse_conflict(
            "CONFLICT_STALE_BALANCE",
            "The match version changed.",
            version=match.version,
        )
    if payout.status != "reconciled" or match.matched_amount_minor != payout.net_minor:
        raise _reverse_conflict(
            "MATCH_PROVENANCE_CONFLICT",
            "The payout and match status is inconsistent.",
        )
    if (
        (
            payload.expected_bank_txn_version is not None
            and bank.version != payload.expected_bank_txn_version
        )
        or (
            payload.expected_payout_version is not None
            and payout.version != payload.expected_payout_version
        )
    ):
        raise _reverse_conflict(
            "CONFLICT_STALE_BALANCE",
            "Bank or payout balances changed. Refresh the reversal preview.",
        )

    now = datetime.now(timezone.utc)
    guard_periods(
        db,
        ctx,
        workspace,
        "match.reversed",
        [workspace_day(now, workspace), bank.txn_date, payout.settlement_date],
    )

    if not _reserve_idempotency_key(
        db,
        workspace_id=ws_id,
        route=route,
        key=idempotency_key,
        request_payload=request_body,
    ):
        raise _reverse_conflict(
            "CONFLICT_IDEMPOTENCY_IN_PROGRESS",
            "This idempotency key is already reserved.",
        )

    actor_id = ctx.user.id
    reason = payload.reason

    def audit(
        action: str, resource: str, resource_id: uuid.UUID, **details: Any
    ) -> None:
        record_audit_event(
            db,
            workspace_id=ws_id,
            actor_id=actor_id,
            actor_role=ctx.membership.role,
            action=action,
            resource_type=resource,
            resource_id=resource_id,
            payload={
                "reason": reason,
                "reconciliation_match_id": str(match.id),
                **details,
            },
        )

    match.status = "reversed"
    match.reversed_at = now
    match.reversed_by = actor_id
    match.reversal_reason = reason
    match.version += 1
    db.flush()

    covered = active_bank_coverage(db, ws_id, bank_transaction_id=bank.id)
    bank.reconciliation_status = bank_coverage_status(bank, covered)
    bank.version += 1
    payout.status = "settled"
    payout.version += 1
    db.flush()

    matched_amount = match.matched_amount_minor
    audit(
        "match.reversed",
        "reconciliation_match",
        match.id,
        target_type="payout",
        payout_id=str(payout.id),
        bank_transaction_id=str(bank.id),
        matched_amount_minor=matched_amount,
        payout_status=payout.status,
    )
    audit(
        "bank_transaction.match_reversed",
        "bank_transaction",
        bank.id,
        target_type="payout",
        payout_id=str(payout.id),
        reconciliation_status=bank.reconciliation_status,
        matched_minor=covered,
    )
    audit(
        "payout.match_reversed",
        "payout",
        payout.id,
        bank_transaction_id=str(bank.id),
        status=payout.status,
        previous_status="reconciled",
        matched_amount_minor=matched_amount,
    )

    result = {
        "match_id": str(match.id),
        "status": match.status,
        "version": match.version,
        "target_type": "payout",
        "receipt_provenance": None,
        "reversed_at": now.isoformat(),
        "reversed_by": str(actor_id),
        "reversal_reason": reason,
        "bank_transaction_id": str(bank.id),
        "bank_transaction_status": bank.reconciliation_status,
        "bank_transaction_version": bank.version,
        "bank_transaction_matched_minor": covered,
        "bank_transaction_remaining_minor": bank.amount_minor - covered,
        "payout_id": str(payout.id),
        "payout_status": payout.status,
        "payout_version": payout.version,
        "receipt_id": None,
        "receipt_status": None,
        "receipt_version": None,
        "receipt_available_minor": None,
        "reversed_allocation_ids": [],
        "updated_invoices": [],
    }
    _update_idempotency_result(
        db,
        workspace_id=ws_id,
        route=route,
        key=idempotency_key,
        response_body=result,
        response_status=200,
    )
    db.commit()
    return result


@router.post("/{match_id}/reverse", dependencies=[Depends(verify_trusted_origin)])
def reverse_match(
    match_id: uuid.UUID,
    payload: ReverseMatchRequest,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=255),
    ctx: WorkspaceContext = Depends(require_permission(Permission.RECONCILIATION_WRITE)),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    ws = ctx.workspace.id
    route = f"/v1/workspaces/{ws}/reconciliations/{match_id}/reverse"
    request_body = payload.model_dump(mode="json")
    workspace = lock_financial_workspace(db, ws)
    hit, cached_status, cached_body = _check_idempotency(
        db, workspace_id=ws, route=route, key=idempotency_key, request_payload=request_body,
    )
    cached = _idempotent_response(hit, cached_status, cached_body)
    if cached is not None:
        return cached

    match_query = select(ReconciliationMatch).where(ReconciliationMatch.workspace_id == ws)
    match = db.scalar(match_query.where(ReconciliationMatch.id == match_id))
    if match is None:
        raise HTTPException(404, "Reconciliation match not found in workspace.")
    if match.target_type == "payout":
        return _reverse_payout_match(
            db=db,
            ctx=ctx,
            payload=payload,
            match=match,
            workspace=workspace,
            route=route,
            request_body=request_body,
            idempotency_key=idempotency_key,
        )
    if match.target_type != "receipt":
        raise HTTPException(422, "Only receipt or payout matches can be reversed.")
    if match.status != "active":
        raise _reverse_conflict("MATCH_ALREADY_REVERSED", "This match has already been reversed.")

    # The workspace lock protects discovery. Lock affected invoices before the
    # receipt, then the bank transaction, allocations, and match rows.
    allocation_query = select(PaymentAllocation).where(
        PaymentAllocation.workspace_id == ws, PaymentAllocation.status == "active",
    )
    invoice_ids = db.scalars(
        allocation_query.with_only_columns(PaymentAllocation.invoice_id)
        .where(PaymentAllocation.reconciliation_match_id == match_id).distinct()
    ).all()
    invoices = [_lock_invoice(db, ws, invoice_id) for invoice_id in sorted(invoice_ids)]
    receipt = db.scalar(select(Receipt).where(
        Receipt.workspace_id == ws, Receipt.id == match.target_id,
    ).with_for_update().execution_options(populate_existing=True))
    bank = db.scalar(select(BankTransaction).where(
        BankTransaction.workspace_id == ws, BankTransaction.id == match.bank_transaction_id,
    ).with_for_update().execution_options(populate_existing=True))
    if receipt is None or bank is None or any(invoice is None for invoice in invoices):
        raise _reverse_conflict("MATCH_PROVENANCE_CONFLICT", "The match has missing workspace records.")

    allocations = db.scalars(allocation_query.where(or_(
        PaymentAllocation.receipt_id == receipt.id,
        PaymentAllocation.reconciliation_match_id == match_id,
    )).order_by(PaymentAllocation.id).with_for_update().execution_options(populate_existing=True)).all()
    matches = db.scalars(match_query.where(or_(
        ReconciliationMatch.id == match_id,
        (ReconciliationMatch.target_type == "receipt")
        & (ReconciliationMatch.target_id == receipt.id)
        & (ReconciliationMatch.status == "active"),
    )).order_by(ReconciliationMatch.id).with_for_update().execution_options(populate_existing=True)).all()
    match = next(row for row in matches if row.id == match_id)
    if match.status != "active":
        raise _reverse_conflict("MATCH_ALREADY_REVERSED", "This match has already been reversed.")
    if match.version != payload.expected_version:
        raise _reverse_conflict("CONFLICT_STALE_BALANCE", "The match version changed.", version=match.version)

    owned = [row for row in allocations if row.reconciliation_match_id == match_id]
    created_receipt = match.receipt_provenance == "created"
    if receipt.status != "confirmed" or any(row.receipt_id != receipt.id for row in owned) or (
        created_receipt and (receipt.bank_transaction_id != bank.id or receipt.source_type != "bank_direct")
    ):
        raise _reverse_conflict("MATCH_PROVENANCE_CONFLICT", "The receipt and allocation provenance is inconsistent.")
    if created_receipt:
        dependent_allocations = [str(row.id) for row in allocations if row.reconciliation_match_id != match_id]
        dependent_matches = [str(row.id) for row in matches if row.id != match_id]
        if dependent_allocations or dependent_matches:
            raise _reverse_conflict(
                "MATCH_DEPENDENT_ACTIVITY",
                "This bank-created receipt has independent allocations or another active match. Review the dependencies before reversing.",
                receipt_id=str(receipt.id), allocation_ids=dependent_allocations, match_ids=dependent_matches,
            )
    if (
        (payload.expected_bank_txn_version is not None and bank.version != payload.expected_bank_txn_version)
        or (payload.expected_receipt_version is not None and receipt.version != payload.expected_receipt_version)
        or any(payload.expected_invoice_versions.get(invoice.id, invoice.version) != invoice.version for invoice in invoices)
    ):
        raise _reverse_conflict("CONFLICT_STALE_BALANCE", "Bank, receipt or invoice balances changed. Refresh the reversal preview.")

    now = datetime.now(timezone.utc)
    dates = [workspace_day(now, workspace), bank.txn_date, *(invoice.issue_date for invoice in invoices)]
    if created_receipt:
        dates.append(receipt.receipt_date)
    guard_periods(db, ctx, workspace, "match.reversed", dates)

    if not _reserve_idempotency_key(db, workspace_id=ws, route=route, key=idempotency_key,
                                    request_payload=request_body):
        raise _reverse_conflict("CONFLICT_IDEMPOTENCY_IN_PROGRESS", "This idempotency key is already reserved.")

    actor_id = ctx.user.id
    reason = payload.reason

    def audit(action: str, resource: str, resource_id: uuid.UUID, **details: Any) -> None:
        record_audit_event(
            db, workspace_id=ws, actor_id=actor_id, actor_role=ctx.membership.role,
            action=action, resource_type=resource, resource_id=resource_id,
            payload={"reason": reason, "reconciliation_match_id": str(match.id), **details},
        )

    for allocation in owned:
        allocation.status = "reversed"
        allocation.reversed_at = now
        allocation.reversed_by = actor_id
        allocation.reversal_reason = reason
        allocation.version += 1
        audit("allocation.reversed", "payment_allocation", allocation.id,
              invoice_id=str(allocation.invoice_id), amount_minor=allocation.amount_minor)

    if created_receipt:
        receipt.status = "reversed"
        audit("receipt.reversed", "receipt", receipt.id, bank_transaction_id=str(bank.id))
    receipt.version += 1

    match.status = "reversed"
    match.reversed_at = now
    match.reversed_by = actor_id
    match.reversal_reason = reason
    match.version += 1
    db.flush()

    covered = active_bank_coverage(db, ws, bank_transaction_id=bank.id)
    bank.reconciliation_status = bank_coverage_status(bank, covered)
    bank.version += 1
    updated_invoices = []
    for invoice in invoices:
        outstanding = refresh_invoice_payment_status(db, invoice)
        updated_invoices.append({
            "invoice_id": str(invoice.id), "outstanding_minor": outstanding,
            "payment_status": invoice.payment_status, "version": invoice.version,
        })

    audit("match.reversed", "reconciliation_match", match.id, receipt_id=str(receipt.id),
          receipt_provenance=match.receipt_provenance, bank_transaction_id=str(bank.id),
          allocation_ids=[str(row.id) for row in owned], matched_amount_minor=match.matched_amount_minor)
    audit("bank_transaction.match_reversed", "bank_transaction", bank.id,
          reconciliation_status=bank.reconciliation_status, matched_minor=covered)
    result = {
        "match_id": str(match.id), "status": match.status, "version": match.version,
        "reversed_at": now.isoformat(), "reversed_by": str(actor_id), "reversal_reason": reason,
        "bank_transaction_id": str(bank.id), "bank_transaction_status": bank.reconciliation_status,
        "bank_transaction_version": bank.version, "bank_transaction_matched_minor": covered,
        "bank_transaction_remaining_minor": bank.amount_minor - covered,
        "receipt_id": str(receipt.id), "receipt_status": receipt.status, "receipt_version": receipt.version,
        "receipt_available_minor": receipt_availability_minor(db, workspace_id=ws, receipt_id=receipt.id, as_of=now),
        "reversed_allocation_ids": [str(row.id) for row in owned], "updated_invoices": updated_invoices,
    }
    _update_idempotency_result(db, workspace_id=ws, route=route, key=idempotency_key,
                               response_body=result, response_status=200)
    db.commit()
    return result
