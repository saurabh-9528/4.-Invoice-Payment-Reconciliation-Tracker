"""Sandbox refund simulation and replay domain logic (T4.6 / FR-11 / QA-09).

Implements:
- Refund lifecycle on captured sandbox payments (`pending`, `processed`, `failed`)
- Combined capture exposure cap shared with chargebacks:
  ``F + P_ref + L_cb + P_cb <= R``
  where ``pending -> processed`` replaces its own pending reservation
- Verbatim event replay and conflict detection via ``refund_events``
- Invoice outstanding and ``payment_status`` recomputation via shared
  ``net_applied = A - D - F`` without altering original receipts, allocations,
  settled payouts, or bank matches
- Closed-period guard (``422 PERIOD_CLOSED``) on ``processed`` transitions
- Audit trail logging inside the same database transaction
"""

from __future__ import annotations

import copy
import uuid
from typing import Any, Literal

from fastapi import HTTPException, status
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.deps import WorkspaceContext
from app.domain.audit import record_audit_event
from app.domain.payments import (
    compute_chargeback_capacity_minor,
    compute_chargeback_exceeds_capture,
    compute_invoice_outstanding_minor,
    receipt_availability_minor,
    refresh_invoice_payment_status,
)
from app.domain.periods import (
    guard_periods,
    lock_financial_workspace,
    workspace_day,
)
from app.models.base import utc_now
from app.models.core import (
    Chargeback,
    Invoice,
    PaymentAllocation,
    Receipt,
    Refund,
    RefundEvent,
    SandboxPayment,
)

REFUND_PROVIDER = "sandbox"
REFUND_OUTCOMES = ("pending", "processed", "failed")

PAYMENT_NOT_FOUND = "PAYMENT_NOT_FOUND"
INVALID_REFUND_OUTCOME = "INVALID_REFUND_OUTCOME"
INVALID_REFUND_AMOUNT = "INVALID_REFUND_AMOUNT"
REFUND_EVENT_ID_CONFLICT = "REFUND_EVENT_ID_CONFLICT"
REFUND_INELIGIBLE = "REFUND_INELIGIBLE"
REFUND_STATE_CONFLICT = "REFUND_STATE_CONFLICT"
REFUND_EXCEEDS_CAPTURE = "REFUND_EXCEEDS_CAPTURE"


def _error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": message},
        headers={"Cache-Control": "no-store"},
    )


def _request_fingerprint(
    *,
    workspace_id: uuid.UUID,
    payment_id: uuid.UUID,
    provider_refund_id: str,
    outcome: str,
    amount_minor: int,
    reason: str | None,
) -> dict[str, Any]:
    return {
        "workspace_id": str(workspace_id),
        "payment_id": str(payment_id),
        "provider_refund_id": provider_refund_id,
        "outcome": outcome,
        "amount_minor": amount_minor,
        "reason": reason,
    }


def _get_event(db: Session, event_id: str) -> RefundEvent | None:
    return db.scalar(
        select(RefundEvent).where(
            RefundEvent.provider == REFUND_PROVIDER,
            RefundEvent.provider_event_id == event_id,
        )
    )


def _resolve_existing_event(
    event: RefundEvent,
    *,
    workspace_id: uuid.UUID,
    payment_id: uuid.UUID,
    fingerprint: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    if (
        event.workspace_id != workspace_id
        or event.sandbox_payment_id != payment_id
        or event.request_payload != fingerprint
    ):
        raise _error(
            status.HTTP_409_CONFLICT,
            REFUND_EVENT_ID_CONFLICT,
            "Refund event ID conflicts with an existing event.",
        )
    return event.response_status, copy.deepcopy(event.response_body)


def _body(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    refund: Refund,
    payment: SandboxPayment,
    receipt: Receipt,
    invoice: Invoice,
    event_id: str,
    outcome: Literal["pending", "processed", "failed"],
    remaining_capture_capacity_minor: int,
) -> dict[str, Any]:
    outstanding = compute_invoice_outstanding_minor(
        db, workspace_id=workspace_id, invoice_id=invoice.id
    )
    receipt_available = receipt_availability_minor(
        db, workspace_id=workspace_id, receipt_id=receipt.id
    )
    return {
        "id": str(refund.id),
        "workspace_id": str(workspace_id),
        "provider": refund.provider,
        "provider_refund_id": refund.provider_refund_id,
        "provider_event_id": event_id,
        "outcome": outcome,
        "sandbox_payment_id": str(payment.id),
        "receipt_id": str(receipt.id),
        "payment_allocation_id": str(refund.payment_allocation_id),
        "invoice_id": str(invoice.id),
        "amount_minor": refund.amount_minor,
        "currency_code": refund.currency_code,
        "refund_date": refund.refund_date.isoformat(),
        "reason": refund.reason,
        "status": refund.status,
        "opened_at": refund.opened_at.isoformat(),
        "processed_at": (
            refund.processed_at.isoformat() if refund.processed_at is not None else None
        ),
        "version": refund.version,
        "invoice_payment_status": invoice.payment_status,
        "invoice_outstanding_minor": outstanding,
        "invoice_version": invoice.version,
        "receipt_available_minor": receipt_available,
        "remaining_capture_capacity_minor": remaining_capture_capacity_minor,
    }


def _insert_event(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    payment_id: uuid.UUID,
    event_id: str,
    refund_id: uuid.UUID,
    outcome: Literal["pending", "processed", "failed"],
    fingerprint: dict[str, Any],
    response_status: int,
    body: dict[str, Any],
    now,
) -> None:
    db.add(
        RefundEvent(
            workspace_id=workspace_id,
            provider=REFUND_PROVIDER,
            provider_event_id=event_id,
            sandbox_payment_id=payment_id,
            refund_id=refund_id,
            outcome=outcome,
            request_payload=fingerprint,
            response_status=response_status,
            response_body=body,
            created_at=now,
        )
    )


def simulate_sandbox_refund(
    db: Session,
    *,
    ctx: WorkspaceContext,
    payment_id: uuid.UUID,
    event_id: str,
    provider_refund_id: str,
    outcome: Literal["pending", "processed", "failed"],
    amount_minor: int,
    reason: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Simulate a sandbox refund event inside one ACID transaction."""
    workspace_id = ctx.workspace.id
    normalized_event_id = event_id.strip()
    normalized_refund_id = provider_refund_id.strip()
    normalized_reason = (
        reason.strip() if reason is not None and reason.strip() else None
    )

    if not normalized_event_id:
        raise _error(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            REFUND_EVENT_ID_CONFLICT,
            "event_id must not be empty.",
        )
    if not normalized_refund_id:
        raise _error(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            REFUND_STATE_CONFLICT,
            "provider_refund_id must not be empty.",
        )
    if outcome not in REFUND_OUTCOMES:
        raise _error(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            INVALID_REFUND_OUTCOME,
            "outcome must be one of pending, processed, or failed.",
        )
    if amount_minor <= 0:
        raise _error(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            INVALID_REFUND_AMOUNT,
            "amount_minor must be positive.",
        )

    payment = db.scalar(
        select(SandboxPayment).where(
            SandboxPayment.workspace_id == workspace_id,
            SandboxPayment.id == payment_id,
        )
    )
    if payment is None:
        raise _error(
            status.HTTP_404_NOT_FOUND,
            PAYMENT_NOT_FOUND,
            "Sandbox payment not found.",
        )

    fingerprint = _request_fingerprint(
        workspace_id=workspace_id,
        payment_id=payment_id,
        provider_refund_id=normalized_refund_id,
        outcome=outcome,
        amount_minor=amount_minor,
        reason=normalized_reason,
    )

    existing_event = _get_event(db, normalized_event_id)
    if existing_event is not None:
        return _resolve_existing_event(
            existing_event,
            workspace_id=workspace_id,
            payment_id=payment_id,
            fingerprint=fingerprint,
        )

    # Lock order: workspaces -> invoices -> sandbox_payments -> receipts
    # -> payment_allocations -> chargebacks -> refunds
    ws = lock_financial_workspace(db, workspace_id)

    # Replay check again after workspace lock for concurrent duplicates.
    existing_event = _get_event(db, normalized_event_id)
    if existing_event is not None:
        return _resolve_existing_event(
            existing_event,
            workspace_id=workspace_id,
            payment_id=payment_id,
            fingerprint=fingerprint,
        )

    invoice = db.scalar(
        select(Invoice)
        .where(
            Invoice.workspace_id == workspace_id,
            Invoice.id == payment.invoice_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    locked_payment = db.scalar(
        select(SandboxPayment)
        .where(
            SandboxPayment.workspace_id == workspace_id,
            SandboxPayment.id == payment_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if locked_payment is None or invoice is None:
        raise _error(
            status.HTTP_404_NOT_FOUND,
            PAYMENT_NOT_FOUND,
            "Sandbox payment not found.",
        )

    receipts = list(
        db.scalars(
            select(Receipt)
            .where(
                Receipt.workspace_id == workspace_id,
                Receipt.gateway_payment_id == str(locked_payment.id),
            )
            .order_by(Receipt.id.asc())
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    )

    def ineligible(message: str = "Sandbox payment is not an eligible captured receipt.") -> HTTPException:
        return _error(status.HTTP_409_CONFLICT, REFUND_INELIGIBLE, message)

    if (
        locked_payment.status != "succeeded"
        or len(receipts) != 1
    ):
        raise ineligible()

    receipt = receipts[0]
    if (
        receipt.source_type != "gateway"
        or receipt.status != "confirmed"
        or receipt.currency_code != invoice.currency_code
        or receipt.customer_id != invoice.customer_id
        or receipt.amount_minor != locked_payment.amount_minor
    ):
        raise ineligible()

    allocations = list(
        db.scalars(
            select(PaymentAllocation)
            .where(
                PaymentAllocation.workspace_id == workspace_id,
                PaymentAllocation.receipt_id == receipt.id,
            )
            .order_by(PaymentAllocation.id.asc())
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    )
    active_allocations = [a for a in allocations if a.status == "active"]
    if len(active_allocations) != 1 or active_allocations[0].invoice_id != invoice.id:
        raise ineligible()
    allocation = active_allocations[0]

    # Maintain global lock order: chargebacks before refunds.
    receipt_chargebacks = list(
        db.scalars(
            select(Chargeback)
            .where(
                Chargeback.workspace_id == workspace_id,
                Chargeback.receipt_id == receipt.id,
            )
            .order_by(Chargeback.id.asc())
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    )
    refunds = list(
        db.scalars(
            select(Refund)
            .where(
                Refund.workspace_id == workspace_id,
                or_(
                    Refund.receipt_id == receipt.id,
                    Refund.provider_refund_id == normalized_refund_id,
                ),
            )
            .order_by(Refund.id.asc())
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    )
    receipt_refunds = [r for r in refunds if r.receipt_id == receipt.id]
    existing_refund = next(
        (r for r in refunds if r.provider_refund_id == normalized_refund_id),
        None,
    )

    if existing_refund is not None and (
        existing_refund.sandbox_payment_id != locked_payment.id
        or existing_refund.receipt_id != receipt.id
        or existing_refund.invoice_id != invoice.id
        or existing_refund.payment_allocation_id != allocation.id
    ):
        raise _error(
            status.HTTP_409_CONFLICT,
            REFUND_STATE_CONFLICT,
            "Provider refund ID conflicts with an existing refund.",
        )
    if existing_refund is not None and existing_refund.amount_minor != amount_minor:
        raise _error(
            status.HTTP_409_CONFLICT,
            REFUND_STATE_CONFLICT,
            "Refund amount conflicts with existing refund record.",
        )

    provisional_cb = sum(
        cb.amount_minor for cb in receipt_chargebacks if cb.status == "provisional"
    )
    lost_cb = sum(
        cb.amount_minor for cb in receipt_chargebacks if cb.status == "lost"
    )
    processed_refunds = sum(
        r.amount_minor for r in receipt_refunds if r.status == "processed"
    )
    pending_refunds = sum(
        r.amount_minor for r in receipt_refunds if r.status == "pending"
    )

    now = utc_now()
    refund_date = workspace_day(now, ws)

    try:
        if outcome == "pending":
            if existing_refund is not None:
                if existing_refund.status != "pending":
                    raise _error(
                        status.HTTP_409_CONFLICT,
                        REFUND_STATE_CONFLICT,
                        f"Cannot transition refund from '{existing_refund.status}' to 'pending'.",
                    )
                if normalized_reason is not None:
                    existing_refund.reason = normalized_reason
                existing_refund.version += 1
                refund = existing_refund
                response_status = status.HTTP_200_OK
            else:
                if compute_chargeback_exceeds_capture(
                    capture_amount_minor=receipt.amount_minor,
                    amount_minor=amount_minor,
                    provisional_minor=provisional_cb,
                    lost_minor=lost_cb,
                    refunded_minor=processed_refunds + pending_refunds,
                ):
                    raise _error(
                        status.HTTP_409_CONFLICT,
                        REFUND_EXCEEDS_CAPTURE,
                        "Refund amount exceeds remaining captured amount.",
                    )
                refund = Refund(
                    workspace_id=workspace_id,
                    provider=REFUND_PROVIDER,
                    provider_refund_id=normalized_refund_id,
                    sandbox_payment_id=locked_payment.id,
                    receipt_id=receipt.id,
                    payment_allocation_id=allocation.id,
                    invoice_id=invoice.id,
                    amount_minor=amount_minor,
                    currency_code=receipt.currency_code,
                    refund_date=refund_date,
                    reason=normalized_reason,
                    status="pending",
                    opened_at=now,
                    processed_at=None,
                    created_by=ctx.user.id,
                    version=1,
                )
                db.add(refund)
                db.flush()
                pending_refunds += amount_minor
                response_status = status.HTTP_201_CREATED

            remaining_cap = compute_chargeback_capacity_minor(
                capture_amount_minor=receipt.amount_minor,
                provisional_minor=provisional_cb,
                lost_minor=lost_cb,
                refunded_minor=processed_refunds + pending_refunds,
            )
            body = _body(
                db,
                workspace_id=workspace_id,
                refund=refund,
                payment=locked_payment,
                receipt=receipt,
                invoice=invoice,
                event_id=normalized_event_id,
                outcome=outcome,
                remaining_capture_capacity_minor=remaining_cap,
            )
            record_audit_event(
                db,
                workspace_id=workspace_id,
                actor_id=ctx.user.id,
                actor_role=ctx.membership.role,
                action="refund.pending_opened",
                resource_type="refund",
                resource_id=refund.id,
                payload={
                    "provider_refund_id": normalized_refund_id,
                    "provider_event_id": normalized_event_id,
                    "sandbox_payment_id": str(locked_payment.id),
                    "receipt_id": str(receipt.id),
                    "invoice_id": str(invoice.id),
                    "amount_minor": amount_minor,
                    "status": refund.status,
                },
            )
            _insert_event(
                db,
                workspace_id=workspace_id,
                payment_id=locked_payment.id,
                event_id=normalized_event_id,
                refund_id=refund.id,
                outcome=outcome,
                fingerprint=fingerprint,
                response_status=response_status,
                body=body,
                now=now,
            )
            db.commit()
            return response_status, body

        if outcome == "failed":
            if existing_refund is not None:
                if existing_refund.status == "processed":
                    raise _error(
                        status.HTTP_409_CONFLICT,
                        REFUND_STATE_CONFLICT,
                        "Processed refund cannot transition to failed.",
                    )
                if existing_refund.status == "pending":
                    pending_refunds -= existing_refund.amount_minor
                    existing_refund.status = "failed"
                if normalized_reason is not None:
                    existing_refund.reason = normalized_reason
                existing_refund.version += 1
                refund = existing_refund
                response_status = status.HTTP_200_OK
            else:
                refund = Refund(
                    workspace_id=workspace_id,
                    provider=REFUND_PROVIDER,
                    provider_refund_id=normalized_refund_id,
                    sandbox_payment_id=locked_payment.id,
                    receipt_id=receipt.id,
                    payment_allocation_id=allocation.id,
                    invoice_id=invoice.id,
                    amount_minor=amount_minor,
                    currency_code=receipt.currency_code,
                    refund_date=refund_date,
                    reason=normalized_reason,
                    status="failed",
                    opened_at=now,
                    processed_at=None,
                    created_by=ctx.user.id,
                    version=1,
                )
                db.add(refund)
                db.flush()
                response_status = status.HTTP_201_CREATED

            remaining_cap = compute_chargeback_capacity_minor(
                capture_amount_minor=receipt.amount_minor,
                provisional_minor=provisional_cb,
                lost_minor=lost_cb,
                refunded_minor=processed_refunds + pending_refunds,
            )
            body = _body(
                db,
                workspace_id=workspace_id,
                refund=refund,
                payment=locked_payment,
                receipt=receipt,
                invoice=invoice,
                event_id=normalized_event_id,
                outcome=outcome,
                remaining_capture_capacity_minor=remaining_cap,
            )
            record_audit_event(
                db,
                workspace_id=workspace_id,
                actor_id=ctx.user.id,
                actor_role=ctx.membership.role,
                action="refund.failed",
                resource_type="refund",
                resource_id=refund.id,
                payload={
                    "provider_refund_id": normalized_refund_id,
                    "provider_event_id": normalized_event_id,
                    "sandbox_payment_id": str(locked_payment.id),
                    "receipt_id": str(receipt.id),
                    "invoice_id": str(invoice.id),
                    "amount_minor": amount_minor,
                    "status": refund.status,
                },
            )
            _insert_event(
                db,
                workspace_id=workspace_id,
                payment_id=locked_payment.id,
                event_id=normalized_event_id,
                refund_id=refund.id,
                outcome=outcome,
                fingerprint=fingerprint,
                response_status=response_status,
                body=body,
                now=now,
            )
            db.commit()
            return response_status, body

        # outcome == "processed": balance-changing transition, period-guarded.
        if existing_refund is not None and existing_refund.status != "pending":
            raise _error(
                status.HTTP_409_CONFLICT,
                REFUND_STATE_CONFLICT,
                f"Cannot transition refund from '{existing_refund.status}' to 'processed'.",
            )

        guard_periods(db, ctx, ws, "refund.processed", [refund_date])

        pending_other = sum(
            r.amount_minor
            for r in receipt_refunds
            if r.status == "pending"
            and (existing_refund is None or r.id != existing_refund.id)
        )
        if compute_chargeback_exceeds_capture(
            capture_amount_minor=receipt.amount_minor,
            amount_minor=amount_minor,
            provisional_minor=provisional_cb,
            lost_minor=lost_cb,
            refunded_minor=processed_refunds + pending_other,
        ):
            raise _error(
                status.HTTP_409_CONFLICT,
                REFUND_EXCEEDS_CAPTURE,
                "Refund amount exceeds remaining captured amount.",
            )

        if existing_refund is not None:
            existing_refund.status = "processed"
            existing_refund.refund_date = refund_date
            existing_refund.processed_at = now
            if normalized_reason is not None:
                existing_refund.reason = normalized_reason
            existing_refund.version += 1
            refund = existing_refund
            response_status = status.HTTP_200_OK
        else:
            refund = Refund(
                workspace_id=workspace_id,
                provider=REFUND_PROVIDER,
                provider_refund_id=normalized_refund_id,
                sandbox_payment_id=locked_payment.id,
                receipt_id=receipt.id,
                payment_allocation_id=allocation.id,
                invoice_id=invoice.id,
                amount_minor=amount_minor,
                currency_code=receipt.currency_code,
                refund_date=refund_date,
                reason=normalized_reason,
                status="processed",
                opened_at=now,
                processed_at=now,
                created_by=ctx.user.id,
                version=1,
            )
            db.add(refund)
            response_status = status.HTTP_201_CREATED

        db.flush()
        refresh_invoice_payment_status(db, invoice)
        db.flush()

        remaining_cap = compute_chargeback_capacity_minor(
            capture_amount_minor=receipt.amount_minor,
            provisional_minor=provisional_cb,
            lost_minor=lost_cb,
            refunded_minor=processed_refunds + pending_other + amount_minor,
        )
        body = _body(
            db,
            workspace_id=workspace_id,
            refund=refund,
            payment=locked_payment,
            receipt=receipt,
            invoice=invoice,
            event_id=normalized_event_id,
            outcome=outcome,
            remaining_capture_capacity_minor=remaining_cap,
        )
        record_audit_event(
            db,
            workspace_id=workspace_id,
            actor_id=ctx.user.id,
            actor_role=ctx.membership.role,
            action="refund.processed",
            resource_type="refund",
            resource_id=refund.id,
            payload={
                "provider_refund_id": normalized_refund_id,
                "provider_event_id": normalized_event_id,
                "sandbox_payment_id": str(locked_payment.id),
                "receipt_id": str(receipt.id),
                "payment_allocation_id": str(allocation.id),
                "invoice_id": str(invoice.id),
                "amount_minor": amount_minor,
                "refund_date": refund_date.isoformat(),
                "invoice_payment_status": invoice.payment_status,
                "invoice_outstanding_minor": body["invoice_outstanding_minor"],
            },
        )
        _insert_event(
            db,
            workspace_id=workspace_id,
            payment_id=locked_payment.id,
            event_id=normalized_event_id,
            refund_id=refund.id,
            outcome=outcome,
            fingerprint=fingerprint,
            response_status=response_status,
            body=body,
            now=now,
        )
        db.commit()
        return response_status, body
    except IntegrityError:
        db.rollback()
        existing_event = _get_event(db, normalized_event_id)
        if existing_event is not None:
            return _resolve_existing_event(
                existing_event,
                workspace_id=workspace_id,
                payment_id=payment_id,
                fingerprint=fingerprint,
            )
        raise _error(
            status.HTTP_409_CONFLICT,
            REFUND_STATE_CONFLICT,
            "Refund state conflicts with an existing record.",
        )
