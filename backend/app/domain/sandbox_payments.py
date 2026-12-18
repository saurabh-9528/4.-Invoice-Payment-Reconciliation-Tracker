"""In-house sandbox payment domain logic (T4.1).

Phase 4 approved scope uses only the local ``sandbox`` provider: no external
calls, no provider credentials, and no outbound network I/O.

Lock order (docs/12 §5.2, extended for T4.1):
    workspaces -> invoices (ordered by id) -> sandbox_payments ->
    gateway_events claim -> receipts -> payment_allocations.

Simulation contract:
* Authorization (session + workspace permission + trusted origin) and the
  payment workspace check happen before any gateway-event lookup.
* A matching stored event replays its stored HTTP status/body before any
  invoice or period state is rechecked.
* A conflicting event identity returns a generic ``409 EVENT_ID_CONFLICT``
  with zero side effects.
* A new success event rechecks the workspace-local period guard, invoice
  eligibility, and live outstanding. Rejections atomically supersede the
  pending payment and store the error result with zero receipt/allocation
  writes.
* A passing success event creates exactly one confirmed ``gateway`` receipt
  and one active allocation, even under concurrent delivery.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any, Literal

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.deps import WorkspaceContext
from app.domain.audit import record_audit_event
from app.domain.payments import (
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
    GatewayEvent,
    Invoice,
    PaymentAllocation,
    Receipt,
    SandboxPayment,
)

SANDBOX_PROVIDER = "sandbox"
# T4.2 sandbox capture estimate: 2% fee with half-up rounding, 0% tax on fee.
SANDBOX_ESTIMATE_FEE_BPS = 200
SANDBOX_ESTIMATE_TAX_BPS = 0
EVENT_ID_CONFLICT = "EVENT_ID_CONFLICT"
INVOICE_INELIGIBLE = "INVOICE_INELIGIBLE"
STALE_BALANCE = "CONFLICT_STALE_BALANCE"
PAYMENT_STATE_CONFLICT = "PAYMENT_STATE_CONFLICT"
SANDBOX_DISABLED = "SANDBOX_DISABLED"


def error_body(code: str, message: str, **extra: Any) -> dict[str, Any]:
    """Build the standard error envelope used by stored event results."""
    return {"detail": {"code": code, "message": message, **extra}}


def _round_half_up_bps(amount_minor: int, bps: int) -> int:
    """Apply a basis-point rate to integer minor units with half-up rounding."""
    return (amount_minor * bps + 5000) // 10000


def compute_sandbox_capture_estimate(amount_minor: int) -> tuple[int, int, int]:
    """Return the immutable sandbox capture estimate (fee, tax, net) in minor units."""
    estimated_fee = _round_half_up_bps(amount_minor, SANDBOX_ESTIMATE_FEE_BPS)
    estimated_tax = _round_half_up_bps(estimated_fee, SANDBOX_ESTIMATE_TAX_BPS)
    estimated_net = amount_minor - estimated_fee - estimated_tax
    return estimated_fee, estimated_tax, estimated_net


def sandbox_disabled_error() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail={
            "code": SANDBOX_DISABLED,
            "message": "Sandbox payments are disabled.",
        },
        headers={"Cache-Control": "no-store"},
    )


def _result_body(
    payment: SandboxPayment,
    *,
    invoice_id: uuid.UUID,
    event_id: str,
    outcome: Literal["success", "failure"],
    receipt_id: uuid.UUID | None = None,
    receipt_date: date | None = None,
    invoice_payment_status: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "payment_id": str(payment.id),
        "invoice_id": str(invoice_id),
        "status": payment.status,
        "outcome": outcome,
        "event_id": event_id,
        "amount_minor": payment.amount_minor,
        "currency_code": payment.currency_code,
    }
    if outcome == "success":
        body["receipt_id"] = str(receipt_id) if receipt_id is not None else None
        body["receipt_date"] = receipt_date.isoformat() if receipt_date is not None else None
        body["invoice_payment_status"] = invoice_payment_status
    else:
        body["failure_reason"] = payment.failure_reason
        body["receipt_id"] = None
    return body


def _get_event(db: Session, event_id: str) -> GatewayEvent | None:
    return db.scalar(
        select(GatewayEvent).where(
            GatewayEvent.provider == SANDBOX_PROVIDER,
            GatewayEvent.provider_event_id == event_id,
        )
    )


def _resolve_existing_event(
    event: GatewayEvent,
    *,
    workspace_id: uuid.UUID,
    payment_id: uuid.UUID,
    outcome: str,
) -> tuple[int, dict[str, Any]]:
    """Replay a matching stored event or return a generic conflict."""
    if (
        event.workspace_id != workspace_id
        or event.sandbox_payment_id != payment_id
        or event.outcome != outcome
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": EVENT_ID_CONFLICT,
                "message": "Event ID conflicts with an existing event.",
            },
        )
    if event.result_status is None or event.result_body is None:
        # Claimed rows are only visible after commit, which always stores the
        # final status/body; treat an incomplete legacy row as a conflict.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": EVENT_ID_CONFLICT,
                "message": "Event ID conflicts with an existing event.",
            },
        )
    return int(event.result_status), dict(event.result_body)


def _reject_pending_success(
    db: Session,
    *,
    ctx: WorkspaceContext,
    ws,
    invoice: Invoice,
    payment: SandboxPayment,
    event: GatewayEvent,
    event_id: str,
    status_code: int,
    body: dict[str, Any],
    reason_code: str,
    now,
) -> tuple[int, dict[str, Any]]:
    """Atomically supersede the pending payment and store the error result."""
    payment.status = "superseded"
    payment.supersede_reason = reason_code
    record_audit_event(
        db,
        workspace_id=ws.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="sandbox_payment.superseded",
        resource_type="sandbox_payment",
        resource_id=payment.id,
        payload={
            "invoice_id": str(invoice.id),
            "payment_id": str(payment.id),
            "event_id": event_id,
            "reason": reason_code,
            "amount_minor": payment.amount_minor,
        },
    )
    event.result_status = status_code
    event.result_body = body
    event.processed_at = now
    db.commit()
    return status_code, body


def simulate_sandbox_payment(
    db: Session,
    *,
    ctx: WorkspaceContext,
    payment_id: uuid.UUID,
    event_id: str,
    outcome: Literal["success", "failure"],
    failure_reason: str | None,
) -> tuple[int, dict[str, Any]]:
    """Process a simulated sandbox gateway event and return (status, body).

    The caller has already enforced session authentication, workspace
    permission, trusted origin, and sandbox-mode availability.
    """
    workspace_id = ctx.workspace.id
    normalized_event_id = event_id.strip()
    if not normalized_event_id:
        raise HTTPException(422, "event_id must not be empty.")
    if len(normalized_event_id) > 255:
        raise HTTPException(422, "event_id must be at most 255 characters.")
    if outcome not in ("success", "failure"):
        raise HTTPException(422, "outcome must be success or failure.")
    reason = (failure_reason or "").strip() or None
    if reason is not None and len(reason) > 500:
        raise HTTPException(422, "failure_reason must be at most 500 characters.")

    # Authorization + payment workspace verification before any event lookup.
    payment = db.scalar(
        select(SandboxPayment).where(
            SandboxPayment.workspace_id == workspace_id,
            SandboxPayment.id == payment_id,
        )
    )
    if payment is None:
        raise HTTPException(404, "Sandbox payment not found in workspace.")

    # Replay/conflict check before rechecking current invoice/period state.
    existing = _get_event(db, normalized_event_id)
    if existing is not None:
        return _resolve_existing_event(
            existing,
            workspace_id=workspace_id,
            payment_id=payment_id,
            outcome=outcome,
        )

    # Unified lock order: workspace first.
    ws = lock_financial_workspace(db, workspace_id)

    # Recheck the event under the workspace lock before state validation so a
    # concurrent delivery that committed while we waited replays exactly.
    existing = _get_event(db, normalized_event_id)
    if existing is not None:
        return _resolve_existing_event(
            existing,
            workspace_id=workspace_id,
            payment_id=payment_id,
            outcome=outcome,
        )

    # Unified lock order: invoice(s) before sandbox_payments.
    invoice = db.scalar(
        select(Invoice)
        .where(
            Invoice.workspace_id == workspace_id,
            Invoice.id == payment.invoice_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if invoice is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": INVOICE_INELIGIBLE,
                "message": "Invoice not found for payment.",
            },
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

    # Claim the event ID before any receipt/allocation writes.
    event = GatewayEvent(
        workspace_id=workspace_id,
        provider=SANDBOX_PROVIDER,
        provider_event_id=normalized_event_id,
        sandbox_payment_id=payment.id,
        outcome=outcome,
        result_status=None,
        result_body=None,
        processed_at=None,
    )
    try:
        with db.begin_nested():
            db.add(event)
            db.flush()
    except IntegrityError:
        # Another transaction claimed this event ID (possibly another
        # workspace that is not serialized by this workspace lock).
        existing = _get_event(db, normalized_event_id)
        if existing is not None:
            return _resolve_existing_event(
                existing,
                workspace_id=workspace_id,
                payment_id=payment_id,
                outcome=outcome,
            )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": EVENT_ID_CONFLICT,
                "message": "Event ID conflicts with an existing event.",
            },
        )

    now = utc_now()

    if outcome == "failure":
        if payment.status == "pending":
            payment.status = "failed"
            payment.failure_reason = reason
            body = _result_body(
                payment,
                invoice_id=invoice.id,
                event_id=normalized_event_id,
                outcome="failure",
            )
            record_audit_event(
                db,
                workspace_id=workspace_id,
                actor_id=ctx.user.id,
                actor_role=ctx.membership.role,
                action="sandbox_payment.failed",
                resource_type="sandbox_payment",
                resource_id=payment.id,
                payload={
                    "invoice_id": str(invoice.id),
                    "payment_id": str(payment.id),
                    "event_id": normalized_event_id,
                    "amount_minor": payment.amount_minor,
                    "failure_reason": reason,
                },
            )
            result_status, result_body = 200, body
        elif payment.status == "failed":
            # Consistent terminal state: return the existing failed result.
            result_status, result_body = 200, _result_body(
                payment,
                invoice_id=invoice.id,
                event_id=normalized_event_id,
                outcome="failure",
            )
        else:
            result_status, result_body = 409, error_body(
                PAYMENT_STATE_CONFLICT,
                f"Payment is already {payment.status}.",
            )
        event.result_status = result_status
        event.result_body = result_body
        event.processed_at = now
        db.commit()
        return result_status, result_body

    # outcome == "success"
    if payment.status == "pending":
        receipt_date = workspace_day(now, ws)
        try:
            guard_periods(
                db,
                ctx,
                ws,
                "sandbox_payment.succeeded",
                [receipt_date],
            )
        except HTTPException as exc:
            if exc.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY and isinstance(
                exc.detail, dict
            ):
                period_body = {"detail": exc.detail}
                reason_code = str(exc.detail.get("code") or "PERIOD_CLOSED")
                return _reject_pending_success(
                    db,
                    ctx=ctx,
                    ws=ws,
                    invoice=invoice,
                    payment=payment,
                    event=event,
                    event_id=normalized_event_id,
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    body=period_body,
                    reason_code=reason_code,
                    now=now,
                )
            raise

        if invoice.lifecycle_status != "issued" or invoice.is_opening_balance:
            return _reject_pending_success(
                db,
                ctx=ctx,
                ws=ws,
                invoice=invoice,
                payment=payment,
                event=event,
                event_id=normalized_event_id,
                status_code=status.HTTP_409_CONFLICT,
                body=error_body(
                    INVOICE_INELIGIBLE,
                    "Invoice is no longer eligible for payment.",
                ),
                reason_code=INVOICE_INELIGIBLE,
                now=now,
            )

        live_outstanding = compute_invoice_outstanding_minor(
            db,
            workspace_id=workspace_id,
            invoice_id=invoice.id,
            as_of=None,
            balance_date=receipt_date,
        )
        if live_outstanding != payment.amount_minor:
            return _reject_pending_success(
                db,
                ctx=ctx,
                ws=ws,
                invoice=invoice,
                payment=payment,
                event=event,
                event_id=normalized_event_id,
                status_code=status.HTTP_409_CONFLICT,
                body=error_body(
                    STALE_BALANCE,
                    "Invoice outstanding changed; the pending payment was superseded.",
                    outstanding_minor=live_outstanding,
                ),
                reason_code=STALE_BALANCE,
                now=now,
            )

        # Passing success: exactly one confirmed gateway receipt + one active
        # allocation in this transaction (lock order receipts -> allocations).
        receipt = Receipt(
            workspace_id=workspace_id,
            customer_id=invoice.customer_id,
            source_type="gateway",
            receipt_date=receipt_date,
            currency_code=payment.currency_code,
            amount_minor=payment.amount_minor,
            reference=f"sandbox:{payment.id}",
            gateway_payment_id=str(payment.id),
            status="confirmed",
            version=1,
        )
        db.add(receipt)
        db.flush()

        allocation = PaymentAllocation(
            workspace_id=workspace_id,
            receipt_id=receipt.id,
            invoice_id=invoice.id,
            amount_minor=payment.amount_minor,
            allocated_at=now,
            status="active",
            version=1,
        )
        db.add(allocation)
        db.flush()

        payment.status = "succeeded"
        estimated_fee, estimated_tax, estimated_net = compute_sandbox_capture_estimate(
            payment.amount_minor
        )
        payment.estimated_fee_minor = estimated_fee
        payment.estimated_tax_minor = estimated_tax
        payment.estimated_net_minor = estimated_net
        refresh_invoice_payment_status(db, invoice)

        record_audit_event(
            db,
            workspace_id=workspace_id,
            actor_id=ctx.user.id,
            actor_role=ctx.membership.role,
            action="sandbox_payment.succeeded",
            resource_type="sandbox_payment",
            resource_id=payment.id,
            payload={
                "invoice_id": str(invoice.id),
                "payment_id": str(payment.id),
                "event_id": normalized_event_id,
                "receipt_id": str(receipt.id),
                "allocation_id": str(allocation.id),
                "amount_minor": payment.amount_minor,
                "receipt_date": receipt_date.isoformat(),
                "invoice_payment_status": invoice.payment_status,
                "provider": SANDBOX_PROVIDER,
                "estimated_fee_minor": estimated_fee,
                "estimated_tax_minor": estimated_tax,
                "estimated_net_minor": estimated_net,
            },
        )

        result_status = 200
        result_body = _result_body(
            payment,
            invoice_id=invoice.id,
            event_id=normalized_event_id,
            outcome="success",
            receipt_id=receipt.id,
            receipt_date=receipt_date,
            invoice_payment_status=invoice.payment_status,
        )
        event.result_status = result_status
        event.result_body = result_body
        event.processed_at = now
        db.commit()
        return result_status, result_body

    if payment.status == "succeeded":
        # New event ID delivering success for an already-succeeded payment:
        # return the existing receipt with zero extra receipt/allocation rows.
        receipt = db.scalar(
            select(Receipt).where(
                Receipt.workspace_id == workspace_id,
                Receipt.gateway_payment_id == str(payment.id),
            )
        )
        if receipt is None:
            result_status, result_body = 409, error_body(
                PAYMENT_STATE_CONFLICT,
                "Payment is already succeeded.",
            )
        else:
            result_status, result_body = 200, _result_body(
                payment,
                invoice_id=invoice.id,
                event_id=normalized_event_id,
                outcome="success",
                receipt_id=receipt.id,
                receipt_date=receipt.receipt_date,
                invoice_payment_status=invoice.payment_status,
            )
        event.result_status = result_status
        event.result_body = result_body
        event.processed_at = now
        db.commit()
        return result_status, result_body

    # failed / superseded cannot transition to success.
    result_status, result_body = 409, error_body(
        PAYMENT_STATE_CONFLICT,
        f"Payment is already {payment.status}.",
    )
    event.result_status = result_status
    event.result_body = result_body
    event.processed_at = now
    db.commit()
    return result_status, result_body
