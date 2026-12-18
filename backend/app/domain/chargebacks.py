"""In-house sandbox chargeback lifecycle (T4.4 / DEC-08).

Endpoint backing domain logic for sandbox chargeback simulation:

* ``provisional`` opens a dispute header with no financial effect.
* ``lost`` inserts exactly one immutable compensating ``chargeback_debits``
  row, reopens the invoice via the shared net-applied calculation, and leaves
  the debit pending for the next later settlement's payout item.
* ``won`` resolves the dispute with no financial effect.

Event identity ``(provider='sandbox', provider_event_id)`` is deduplicated;
matching deliveries replay the stored result before any mutable state or
period check, and identity conflicts return a generic 409 with zero writes.
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from fastapi import HTTPException, status
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.deps import WorkspaceContext
from app.domain.audit import record_audit_event
from app.domain.payments import (
    compute_chargeback_exceeds_capture,
    compute_invoice_outstanding_minor,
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
    ChargebackDebit,
    ChargebackEvent,
    Invoice,
    PaymentAllocation,
    Receipt,
    Refund,
    SandboxPayment,
)

SANDBOX_PROVIDER = "sandbox"
CHARGEBACK_EVENT_ID_CONFLICT = "CHARGEBACK_EVENT_ID_CONFLICT"
CHARGEBACK_EXCEEDS_CAPTURE = "CHARGEBACK_EXCEEDS_CAPTURE"
CHARGEBACK_INELIGIBLE = "CHARGEBACK_INELIGIBLE"
CHARGEBACK_STATE_CONFLICT = "CHARGEBACK_STATE_CONFLICT"


def _error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": message},
        headers={"Cache-Control": "no-store"},
    )


def _get_event(db: Session, event_id: str) -> ChargebackEvent | None:
    return db.scalar(
        select(ChargebackEvent).where(
            ChargebackEvent.provider == SANDBOX_PROVIDER,
            ChargebackEvent.provider_event_id == event_id,
        )
    )


def _resolve_existing_event(
    event: ChargebackEvent,
    *,
    workspace_id: uuid.UUID,
    payment_id: uuid.UUID,
    provider_chargeback_id: str,
    outcome: str,
    amount_minor: int,
) -> tuple[int, dict[str, Any]]:
    if (
        event.workspace_id != workspace_id
        or event.sandbox_payment_id != payment_id
        or event.provider_chargeback_id != provider_chargeback_id
        or event.outcome != outcome
        or event.amount_minor != amount_minor
        or event.result_status is None
        or event.result_body is None
    ):
        raise _error(
            status.HTTP_409_CONFLICT,
            CHARGEBACK_EVENT_ID_CONFLICT,
            "Chargeback event ID conflicts with an existing event.",
        )
    return int(event.result_status), dict(event.result_body)


def _body(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    chargeback: Chargeback,
    payment: SandboxPayment,
    receipt: Receipt,
    invoice: Invoice,
    event_id: str,
    outcome: Literal["provisional", "lost", "won"],
    debit_id: uuid.UUID | None,
) -> dict[str, Any]:
    outstanding = compute_invoice_outstanding_minor(
        db,
        workspace_id=workspace_id,
        invoice_id=invoice.id,
    )
    return {
        "chargeback_id": str(chargeback.id),
        "provider_chargeback_id": chargeback.provider_chargeback_id,
        "payment_id": str(payment.id),
        "receipt_id": str(receipt.id),
        "invoice_id": str(invoice.id),
        "event_id": event_id,
        "outcome": outcome,
        "status": chargeback.status,
        "amount_minor": chargeback.amount_minor,
        "currency_code": chargeback.currency_code,
        "debit_id": str(debit_id) if debit_id is not None else None,
        "payout_item_status": "pending" if debit_id is not None else None,
        "invoice_payment_status": invoice.payment_status,
        "invoice_outstanding_minor": outstanding,
        "invoice_version": invoice.version,
    }


def _insert_event(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    payment_id: uuid.UUID,
    event_id: str,
    provider_chargeback_id: str,
    chargeback_id: uuid.UUID | None,
    outcome: Literal["provisional", "lost", "won"],
    amount_minor: int,
    body: dict[str, Any],
    now,
) -> None:
    event = ChargebackEvent(
        workspace_id=workspace_id,
        provider=SANDBOX_PROVIDER,
        provider_event_id=event_id,
        sandbox_payment_id=payment_id,
        provider_chargeback_id=provider_chargeback_id,
        chargeback_id=chargeback_id,
        outcome=outcome,
        amount_minor=amount_minor,
        result_status=status.HTTP_200_OK,
        result_body=body,
        processed_at=now,
    )
    db.add(event)
    db.flush()


def simulate_sandbox_chargeback(
    db: Session,
    *,
    ctx: WorkspaceContext,
    payment_id: uuid.UUID,
    event_id: str,
    provider_chargeback_id: str,
    outcome: Literal["provisional", "lost", "won"],
    amount_minor: int,
    reason: str | None,
) -> tuple[int, dict[str, Any]]:
    """Process one simulated sandbox chargeback event.

    The caller has already enforced session authentication, workspace
    permission, trusted origin, and sandbox-mode availability.
    """
    workspace_id = ctx.workspace.id
    normalized_event_id = event_id.strip()
    normalized_cb_id = provider_chargeback_id.strip()
    reason_norm = (reason or "").strip() or None

    if not normalized_event_id:
        raise HTTPException(422, "event_id must not be empty.")
    if len(normalized_event_id) > 255:
        raise HTTPException(422, "event_id must be at most 255 characters.")
    if not normalized_cb_id:
        raise HTTPException(422, "provider_chargeback_id must not be empty.")
    if len(normalized_cb_id) > 255:
        raise HTTPException(
            422, "provider_chargeback_id must be at most 255 characters."
        )
    if outcome not in ("provisional", "lost", "won"):
        raise HTTPException(422, "outcome must be provisional, lost, or won.")
    if amount_minor <= 0:
        raise HTTPException(422, "amount_minor must be > 0.")
    if reason_norm is not None and len(reason_norm) > 500:
        raise HTTPException(422, "reason must be at most 500 characters.")

    # Authorization + payment workspace verification before any event lookup.
    payment = db.scalar(
        select(SandboxPayment).where(
            SandboxPayment.workspace_id == workspace_id,
            SandboxPayment.id == payment_id,
        )
    )
    if payment is None:
        raise HTTPException(404, "Sandbox payment not found in workspace.")

    # Stored-event replay/conflict precedes mutable state and period checks.
    existing_event = _get_event(db, normalized_event_id)
    if existing_event is not None:
        return _resolve_existing_event(
            existing_event,
            workspace_id=workspace_id,
            payment_id=payment_id,
            provider_chargeback_id=normalized_cb_id,
            outcome=outcome,
            amount_minor=amount_minor,
        )

    # Unified lock order: workspace first, then recheck the event under lock.
    ws = lock_financial_workspace(db, workspace_id)
    existing_event = _get_event(db, normalized_event_id)
    if existing_event is not None:
        return _resolve_existing_event(
            existing_event,
            workspace_id=workspace_id,
            payment_id=payment_id,
            provider_chargeback_id=normalized_cb_id,
            outcome=outcome,
            amount_minor=amount_minor,
        )

    # Re-read the workspace-scoped payment after the workspace lock so the
    # invoice to lock reflects current committed state.
    payment = db.scalar(
        select(SandboxPayment)
        .where(
            SandboxPayment.workspace_id == workspace_id,
            SandboxPayment.id == payment_id,
        )
        .execution_options(populate_existing=True)
    )
    if payment is None:
        raise HTTPException(404, "Sandbox payment not found in workspace.")

    # Lock invoice, then sandbox_payments row.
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
    if locked_payment is None:
        raise HTTPException(404, "Sandbox payment not found in workspace.")
    payment = locked_payment

    # Lock gateway receipt(s) and validate capture eligibility.
    receipts = list(
        db.scalars(
            select(Receipt)
            .where(
                Receipt.workspace_id == workspace_id,
                Receipt.gateway_payment_id == str(payment.id),
            )
            .order_by(Receipt.id.asc())
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    )

    def ineligible() -> HTTPException:
        return _error(
            status.HTTP_409_CONFLICT,
            CHARGEBACK_INELIGIBLE,
            "Sandbox payment is not an eligible chargeback capture.",
        )

    if invoice is None or payment.status != "succeeded":
        raise ineligible()
    if len(receipts) != 1:
        raise ineligible()
    receipt = receipts[0]
    if (
        receipt.source_type != "gateway"
        or receipt.status != "confirmed"
        or receipt.amount_minor != payment.amount_minor
        or receipt.customer_id != invoice.customer_id
        or receipt.currency_code != payment.currency_code
    ):
        raise ineligible()
    if (
        invoice.lifecycle_status != "issued"
        or bool(invoice.is_opening_balance)
        or invoice.currency_code != payment.currency_code
        or invoice.customer_id != receipt.customer_id
    ):
        raise ineligible()

    # Lock allocations and require exactly one active allocation for the capture.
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
    if (
        len(active_allocations) != 1
        or active_allocations[0].invoice_id != invoice.id
        or active_allocations[0].amount_minor != receipt.amount_minor
    ):
        raise ineligible()
    allocation = active_allocations[0]

    # Lock chargebacks on this receipt plus any existing row using this
    # provider_chargeback_id (ordered by id).
    chargebacks = list(
        db.scalars(
            select(Chargeback)
            .where(
                Chargeback.workspace_id == workspace_id,
                Chargeback.provider == SANDBOX_PROVIDER,
                or_(
                    Chargeback.receipt_id == receipt.id,
                    Chargeback.provider_chargeback_id == normalized_cb_id,
                ),
            )
            .order_by(Chargeback.id.asc())
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    )
    receipt_chargebacks = [cb for cb in chargebacks if cb.receipt_id == receipt.id]
    receipt_refunds = list(
        db.scalars(
            select(Refund)
            .where(
                Refund.workspace_id == workspace_id,
                Refund.receipt_id == receipt.id,
            )
            .order_by(Refund.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    )
    refunded_total = sum(
        r.amount_minor for r in receipt_refunds if r.status in ("pending", "processed")
    )
    existing_cb = next(
        (cb for cb in chargebacks if cb.provider_chargeback_id == normalized_cb_id),
        None,
    )
    if existing_cb is not None and (
        existing_cb.sandbox_payment_id != payment.id
        or existing_cb.receipt_id != receipt.id
        or existing_cb.invoice_id != invoice.id
        or existing_cb.payment_allocation_id != allocation.id
    ):
        raise _error(
            status.HTTP_409_CONFLICT,
            CHARGEBACK_STATE_CONFLICT,
            "Provider chargeback ID conflicts with an existing chargeback.",
        )

    now = utc_now()
    try:
        if outcome == "provisional":
            if existing_cb is not None:
                if (
                    existing_cb.status != "provisional"
                    or existing_cb.amount_minor != amount_minor
                ):
                    raise _error(
                        status.HTTP_409_CONFLICT,
                        CHARGEBACK_STATE_CONFLICT,
                        "Chargeback conflicts with existing chargeback state.",
                    )
                chargeback = existing_cb
            else:
                provisional_total = sum(
                    cb.amount_minor
                    for cb in receipt_chargebacks
                    if cb.status == "provisional"
                )
                lost_total = sum(
                    cb.amount_minor for cb in receipt_chargebacks if cb.status == "lost"
                )
                if compute_chargeback_exceeds_capture(
                    capture_amount_minor=receipt.amount_minor,
                    amount_minor=amount_minor,
                    provisional_minor=provisional_total,
                    lost_minor=lost_total,
                    refunded_minor=refunded_total,
                ):
                    raise _error(
                        status.HTTP_409_CONFLICT,
                        CHARGEBACK_EXCEEDS_CAPTURE,
                        "Chargeback amount exceeds remaining captured amount.",
                    )
                chargeback = Chargeback(
                    workspace_id=workspace_id,
                    provider=SANDBOX_PROVIDER,
                    provider_chargeback_id=normalized_cb_id,
                    sandbox_payment_id=payment.id,
                    receipt_id=receipt.id,
                    payment_allocation_id=allocation.id,
                    invoice_id=invoice.id,
                    amount_minor=amount_minor,
                    currency_code=payment.currency_code,
                    status="provisional",
                    reason=reason_norm,
                    opened_at=now,
                    resolved_at=None,
                    version=1,
                )
                db.add(chargeback)
                db.flush()
                record_audit_event(
                    db,
                    workspace_id=workspace_id,
                    actor_id=ctx.user.id,
                    actor_role=ctx.membership.role,
                    action="chargeback.provisional_opened",
                    resource_type="chargeback",
                    resource_id=chargeback.id,
                    payload={
                        "chargeback_id": str(chargeback.id),
                        "provider": SANDBOX_PROVIDER,
                        "provider_chargeback_id": normalized_cb_id,
                        "payment_id": str(payment.id),
                        "receipt_id": str(receipt.id),
                        "allocation_id": str(allocation.id),
                        "invoice_id": str(invoice.id),
                        "event_id": normalized_event_id,
                        "amount_minor": amount_minor,
                        "currency_code": payment.currency_code,
                        "status": "provisional",
                    },
                )
            body = _body(
                db,
                workspace_id=workspace_id,
                chargeback=chargeback,
                payment=payment,
                receipt=receipt,
                invoice=invoice,
                event_id=normalized_event_id,
                outcome=outcome,
                debit_id=None,
            )
            _insert_event(
                db,
                workspace_id=workspace_id,
                payment_id=payment.id,
                event_id=normalized_event_id,
                provider_chargeback_id=normalized_cb_id,
                chargeback_id=chargeback.id,
                outcome=outcome,
                amount_minor=amount_minor,
                body=body,
                now=now,
            )
            db.commit()
            return status.HTTP_200_OK, body

        if existing_cb is None or (
            existing_cb.status != "provisional"
            or existing_cb.amount_minor != amount_minor
        ):
            raise _error(
                status.HTTP_409_CONFLICT,
                CHARGEBACK_STATE_CONFLICT,
                "Chargeback must be provisional with a matching amount.",
            )
        chargeback = existing_cb

        if outcome == "won":
            chargeback.status = "won"
            chargeback.resolved_at = now
            chargeback.version += 1
            record_audit_event(
                db,
                workspace_id=workspace_id,
                actor_id=ctx.user.id,
                actor_role=ctx.membership.role,
                action="chargeback.won",
                resource_type="chargeback",
                resource_id=chargeback.id,
                payload={
                    "chargeback_id": str(chargeback.id),
                    "provider": SANDBOX_PROVIDER,
                    "provider_chargeback_id": normalized_cb_id,
                    "payment_id": str(payment.id),
                    "receipt_id": str(receipt.id),
                    "invoice_id": str(invoice.id),
                    "event_id": normalized_event_id,
                    "amount_minor": amount_minor,
                    "currency_code": payment.currency_code,
                    "status": "won",
                },
            )
            body = _body(
                db,
                workspace_id=workspace_id,
                chargeback=chargeback,
                payment=payment,
                receipt=receipt,
                invoice=invoice,
                event_id=normalized_event_id,
                outcome=outcome,
                debit_id=None,
            )
            _insert_event(
                db,
                workspace_id=workspace_id,
                payment_id=payment.id,
                event_id=normalized_event_id,
                provider_chargeback_id=normalized_cb_id,
                chargeback_id=chargeback.id,
                outcome=outcome,
                amount_minor=amount_minor,
                body=body,
                now=now,
            )
            db.commit()
            return status.HTTP_200_OK, body

        # outcome == "lost": balance-changing transition, period-guarded.
        effective_date = workspace_day(now, ws)
        guard_periods(db, ctx, ws, "chargeback.lost", [effective_date])

        provisional_other = sum(
            cb.amount_minor
            for cb in receipt_chargebacks
            if cb.status == "provisional" and cb.id != chargeback.id
        )
        lost_total = sum(
            cb.amount_minor for cb in receipt_chargebacks if cb.status == "lost"
        )
        if compute_chargeback_exceeds_capture(
            capture_amount_minor=receipt.amount_minor,
            amount_minor=chargeback.amount_minor,
            provisional_minor=provisional_other,
            lost_minor=lost_total,
            refunded_minor=refunded_total,
        ):
            raise _error(
                status.HTTP_409_CONFLICT,
                CHARGEBACK_EXCEEDS_CAPTURE,
                "Chargeback amount exceeds remaining captured amount.",
            )

        debit = ChargebackDebit(
            workspace_id=workspace_id,
            chargeback_id=chargeback.id,
            sandbox_payment_id=payment.id,
            receipt_id=receipt.id,
            payment_allocation_id=allocation.id,
            invoice_id=invoice.id,
            amount_minor=chargeback.amount_minor,
            currency_code=payment.currency_code,
            effective_date=effective_date,
            created_by=ctx.user.id,
        )
        db.add(debit)
        db.flush()

        chargeback.status = "lost"
        chargeback.resolved_at = now
        chargeback.version += 1
        outstanding = refresh_invoice_payment_status(db, invoice)

        record_audit_event(
            db,
            workspace_id=workspace_id,
            actor_id=ctx.user.id,
            actor_role=ctx.membership.role,
            action="chargeback.lost",
            resource_type="chargeback",
            resource_id=chargeback.id,
            payload={
                "chargeback_id": str(chargeback.id),
                "provider": SANDBOX_PROVIDER,
                "provider_chargeback_id": normalized_cb_id,
                "payment_id": str(payment.id),
                "receipt_id": str(receipt.id),
                "allocation_id": str(allocation.id),
                "invoice_id": str(invoice.id),
                "event_id": normalized_event_id,
                "amount_minor": chargeback.amount_minor,
                "currency_code": payment.currency_code,
                "status": "lost",
                "effective_date": effective_date.isoformat(),
                "debit_id": str(debit.id),
                "invoice_payment_status": invoice.payment_status,
                "invoice_outstanding_minor": outstanding,
                "invoice_version": invoice.version,
            },
        )
        record_audit_event(
            db,
            workspace_id=workspace_id,
            actor_id=ctx.user.id,
            actor_role=ctx.membership.role,
            action="chargeback_debit.created",
            resource_type="chargeback_debit",
            resource_id=debit.id,
            payload={
                "chargeback_debit_id": str(debit.id),
                "chargeback_id": str(chargeback.id),
                "provider_chargeback_id": normalized_cb_id,
                "payment_id": str(payment.id),
                "receipt_id": str(receipt.id),
                "allocation_id": str(allocation.id),
                "invoice_id": str(invoice.id),
                "amount_minor": debit.amount_minor,
                "currency_code": debit.currency_code,
                "effective_date": effective_date.isoformat(),
                "invoice_payment_status": invoice.payment_status,
                "invoice_outstanding_minor": outstanding,
            },
        )
        body = _body(
            db,
            workspace_id=workspace_id,
            chargeback=chargeback,
            payment=payment,
            receipt=receipt,
            invoice=invoice,
            event_id=normalized_event_id,
            outcome=outcome,
            debit_id=debit.id,
        )
        _insert_event(
            db,
            workspace_id=workspace_id,
            payment_id=payment.id,
            event_id=normalized_event_id,
            provider_chargeback_id=normalized_cb_id,
            chargeback_id=chargeback.id,
            outcome=outcome,
            amount_minor=amount_minor,
            body=body,
            now=now,
        )
        db.commit()
        return status.HTTP_200_OK, body
    except HTTPException:
        raise
    except IntegrityError as exc:
        db.rollback()
        existing_event = _get_event(db, normalized_event_id)
        if existing_event is not None:
            return _resolve_existing_event(
                existing_event,
                workspace_id=workspace_id,
                payment_id=payment_id,
                provider_chargeback_id=normalized_cb_id,
                outcome=outcome,
                amount_minor=amount_minor,
            )
        raise exc
    except Exception:
        db.rollback()
        raise
