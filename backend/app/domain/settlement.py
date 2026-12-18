"""In-house sandbox settlement ledger domain logic (T4.2).

Approved slice: settle one succeeded sandbox capture into one settled payout.
No external provider calls, no bank matching, and no invoice balance changes.

Accounting rules (``DEC-07``):
* The capture-time estimate stored on ``sandbox_payments`` is immutable and is
  never rewritten by settlement.
* The payout header stores only actual ``fee_minor``, ``tax_on_fee_minor`` and
  ``net_minor``.
* For known estimates, ``payout_items`` uses estimate-based fee/tax lines plus
  explicit signed adjustment lines for each actual-vs-estimate variance.
* For legacy captures with unknown (NULL) estimates, ``payout_items`` uses the
  actual fee/tax lines directly with no estimate-variance adjustment.
* In every case the signed payout items sum exactly to the payout header's
  actual ``net_minor``.

Lock order extension:
    workspaces -> sandbox_payments -> receipts -> payouts -> payout_items.

Replay/conflict checks run after session/workspace/payment validation and
before mutable eligibility or period checks.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timezone
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from app.core.deps import WorkspaceContext
from app.domain.audit import record_audit_event
from app.domain.periods import guard_periods, lock_financial_workspace
from app.models.core import (
    Chargeback,
    ChargebackDebit,
    Payout,
    PayoutItem,
    Receipt,
    Refund,
    SandboxPayment,
)

SETTLEMENT_PROVIDER = "sandbox"
PAYOUT_ID_CONFLICT = "PAYOUT_ID_CONFLICT"
PAYMENT_INELIGIBLE = "PAYMENT_INELIGIBLE"
PAYMENT_ALREADY_SETTLED = "PAYMENT_ALREADY_SETTLED"
INVALID_SETTLEMENT_AMOUNTS = "INVALID_SETTLEMENT_AMOUNTS"
PAYOUT_CHARGEBACK_EXCEEDS_NET = "PAYOUT_CHARGEBACK_EXCEEDS_NET"
PAYOUT_REFUND_EXCEEDS_NET = "PAYOUT_REFUND_EXCEEDS_NET"

_ITEM_ORDER = {
    "capture": 0,
    "refund": 1,
    "fee": 2,
    "tax": 3,
    "chargeback": 4,
    "adjustment": 5,
}


def _error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status_code,
        detail={"code": code, "message": message},
    )


def _find_payout(
    db: Session, *, workspace_id: uuid.UUID, provider_payout_id: str
) -> Payout | None:
    return db.scalar(
        select(Payout).where(
            Payout.workspace_id == workspace_id,
            Payout.provider == SETTLEMENT_PROVIDER,
            Payout.provider_payout_id == provider_payout_id,
        )
    )


def _receipt_for_payout(db: Session, payout: Payout) -> Receipt | None:
    return db.scalar(
        select(Receipt)
        .where(
            Receipt.workspace_id == payout.workspace_id,
            Receipt.payout_id == payout.id,
        )
        .order_by(Receipt.created_at.asc(), Receipt.id.asc())
        .limit(1)
    )


def _iso_utc(value: datetime | None) -> str | None:
    """Serialize timestamps as stable UTC ISO-8601 regardless of DB session TZ."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _payment_for_receipt(
    db: Session, receipt: Receipt | None
) -> SandboxPayment | None:
    if receipt is None or not receipt.gateway_payment_id:
        return None
    try:
        payment_id = uuid.UUID(receipt.gateway_payment_id)
    except (ValueError, AttributeError):
        return None
    return db.scalar(
        select(SandboxPayment).where(
            SandboxPayment.workspace_id == receipt.workspace_id,
            SandboxPayment.id == payment_id,
        )
    )


def serialize_payout(db: Session, payout: Payout) -> dict[str, Any]:
    """Serialize one payout with actuals, preserved estimate, and item ledger."""
    receipt = _receipt_for_payout(db, payout)
    payment = _payment_for_receipt(db, receipt)
    items = list(
        db.scalars(
            select(PayoutItem).where(
                PayoutItem.workspace_id == payout.workspace_id,
                PayoutItem.payout_id == payout.id,
            )
        ).all()
    )
    items.sort(
        key=lambda item: (
            _ITEM_ORDER.get(item.item_type, 99),
            item.created_at or payout.created_at,
            str(item.id),
        )
    )

    est_fee = payment.estimated_fee_minor if payment is not None else None
    est_tax = payment.estimated_tax_minor if payment is not None else None
    est_net = payment.estimated_net_minor if payment is not None else None
    estimate_known = (
        est_fee is not None and est_tax is not None and est_net is not None
    )
    if estimate_known:
        fee_variance = payout.fee_minor - est_fee
        tax_variance = payout.tax_on_fee_minor - est_tax
        # Capture actual net before deductions = payout net + chargeback + refund deductions.
        net_variance = (
            payout.net_minor + payout.chargeback_minor + payout.refund_minor
        ) - est_net
    else:
        fee_variance = None
        tax_variance = None
        net_variance = None

    items_payload = [
        {
            "id": str(item.id),
            "item_type": item.item_type,
            "provider_ref_id": item.provider_ref_id,
            "amount_minor": item.amount_minor,
        }
        for item in items
    ]
    linked_chargeback_items = [
        item for item in items if item.chargeback_debit_id is not None
    ]
    chargeback_items_payload: list[dict[str, Any]] = []
    if linked_chargeback_items:
        ref_rows = db.execute(
            select(ChargebackDebit.id, Chargeback.provider_chargeback_id)
            .join(
                Chargeback,
                and_(
                    Chargeback.workspace_id == ChargebackDebit.workspace_id,
                    Chargeback.id == ChargebackDebit.chargeback_id,
                ),
            )
            .where(
                ChargebackDebit.workspace_id == payout.workspace_id,
                ChargebackDebit.id.in_(
                    [item.chargeback_debit_id for item in linked_chargeback_items]
                ),
            )
        ).all()
        ref_by_debit = {row[0]: row[1] for row in ref_rows}
        for item in linked_chargeback_items:
            chargeback_items_payload.append(
                {
                    "chargeback_debit_id": str(item.chargeback_debit_id),
                    "provider_chargeback_id": ref_by_debit.get(
                        item.chargeback_debit_id
                    ),
                    "amount_minor": item.amount_minor,
                }
            )
    pending_chargebacks_remaining = int(
        db.scalar(
            select(func.count(ChargebackDebit.id))
            .join(
                Chargeback,
                and_(
                    Chargeback.workspace_id == ChargebackDebit.workspace_id,
                    Chargeback.id == ChargebackDebit.chargeback_id,
                ),
            )
            .where(
                ChargebackDebit.workspace_id == payout.workspace_id,
                ChargebackDebit.currency_code == payout.currency_code,
                Chargeback.provider == SETTLEMENT_PROVIDER,
                ~select(PayoutItem.id)
                .where(
                    PayoutItem.workspace_id == ChargebackDebit.workspace_id,
                    PayoutItem.chargeback_debit_id == ChargebackDebit.id,
                )
                .exists(),
            )
        )
        or 0
    )
    linked_refund_items = [
        item for item in items if item.refund_id is not None
    ]
    refund_items_payload = [
        {
            "refund_id": str(item.refund_id),
            "provider_refund_id": item.provider_ref_id,
            "amount_minor": item.amount_minor,
        }
        for item in linked_refund_items
    ]
    pending_refunds_remaining = int(
        db.scalar(
            select(func.count(Refund.id)).where(
                Refund.workspace_id == payout.workspace_id,
                Refund.currency_code == payout.currency_code,
                Refund.provider == SETTLEMENT_PROVIDER,
                Refund.status == "processed",
                ~select(PayoutItem.id)
                .where(
                    PayoutItem.workspace_id == Refund.workspace_id,
                    PayoutItem.refund_id == Refund.id,
                )
                .exists(),
            )
        )
        or 0
    )
    return {
        "payout_id": str(payout.id),
        "workspace_id": str(payout.workspace_id),
        "provider": payout.provider,
        "provider_payout_id": payout.provider_payout_id,
        "settlement_date": payout.settlement_date.isoformat(),
        "currency_code": payout.currency_code,
        "status": payout.status,
        "version": payout.version,
        "gross_minor": payout.gross_minor,
        "fee_minor": payout.fee_minor,
        "tax_on_fee_minor": payout.tax_on_fee_minor,
        "chargeback_minor": payout.chargeback_minor,
        "refund_minor": payout.refund_minor,
        "net_minor": payout.net_minor,
        "receipt_id": str(receipt.id) if receipt is not None else None,
        "payment_id": str(payment.id) if payment is not None else None,
        "invoice_id": str(payment.invoice_id) if payment is not None else None,
        "estimate_known": estimate_known,
        "estimated_fee_minor": est_fee if estimate_known else None,
        "estimated_tax_minor": est_tax if estimate_known else None,
        "estimated_net_minor": est_net if estimate_known else None,
        "fee_variance_minor": fee_variance,
        "tax_variance_minor": tax_variance,
        "net_variance_minor": net_variance,
        "items": items_payload,
        "items_sum_minor": sum(item["amount_minor"] for item in items_payload),
        "chargeback_items": chargeback_items_payload,
        "pending_chargeback_debits_remaining": pending_chargebacks_remaining,
        "refund_items": refund_items_payload,
        "pending_refunds_remaining": pending_refunds_remaining,
        "created_at": _iso_utc(payout.created_at),
        "updated_at": _iso_utc(payout.updated_at),
    }


def _resolve_existing_payout(
    db: Session,
    *,
    payout: Payout,
    payment: SandboxPayment,
    settlement_date: date,
    fee_minor: int,
    tax_on_fee_minor: int,
    net_minor: int,
) -> tuple[int, dict[str, Any]]:
    """Replay an identical settlement request or return a generic 409."""
    receipt = _receipt_for_payout(db, payout)
    if (
        receipt is None
        or receipt.gateway_payment_id != str(payment.id)
        or payout.gross_minor != payment.amount_minor
        or payout.currency_code != payment.currency_code
        or payout.settlement_date != settlement_date
        or payout.fee_minor != fee_minor
        or payout.tax_on_fee_minor != tax_on_fee_minor
        or (
            payout.net_minor + payout.chargeback_minor + payout.refund_minor
        ) != net_minor
    ):
        raise _error(
            status.HTTP_409_CONFLICT,
            PAYOUT_ID_CONFLICT,
            "Provider payout ID conflicts with an existing payout.",
        )
    return status.HTTP_200_OK, serialize_payout(db, payout)


def settle_sandbox_payment(
    db: Session,
    *,
    ctx: WorkspaceContext,
    payment_id: uuid.UUID,
    provider_payout_id: str,
    settlement_date: date,
    fee_minor: int,
    tax_on_fee_minor: int,
    net_minor: int,
) -> tuple[int, dict[str, Any]]:
    """Settle one succeeded sandbox capture into a single settled payout.

    The caller has already enforced session authentication, workspace
    permission, trusted origin, and sandbox-mode availability.
    """
    workspace_id = ctx.workspace.id
    payout_ref = provider_payout_id.strip()
    if not payout_ref or len(payout_ref) > 255:
        raise HTTPException(422, "provider_payout_id must be 1-255 characters.")

    # Authorization + workspace validation: payment must belong to the route
    # workspace before any payout replay lookup.
    payment = db.scalar(
        select(SandboxPayment).where(
            SandboxPayment.workspace_id == workspace_id,
            SandboxPayment.id == payment_id,
        )
    )
    if payment is None:
        raise HTTPException(404, "Sandbox payment not found in workspace.")

    # Replay/conflict before mutable eligibility and period state checks.
    existing = _find_payout(
        db, workspace_id=workspace_id, provider_payout_id=payout_ref
    )
    if existing is not None:
        return _resolve_existing_payout(
            db,
            payout=existing,
            payment=payment,
            settlement_date=settlement_date,
            fee_minor=fee_minor,
            tax_on_fee_minor=tax_on_fee_minor,
            net_minor=net_minor,
        )

    # Unified lock order: workspace first.
    ws = lock_financial_workspace(db, workspace_id)

    # Recheck under the workspace lock for a concurrent identical settlement.
    existing = _find_payout(
        db, workspace_id=workspace_id, provider_payout_id=payout_ref
    )
    if existing is not None:
        return _resolve_existing_payout(
            db,
            payout=existing,
            payment=payment,
            settlement_date=settlement_date,
            fee_minor=fee_minor,
            tax_on_fee_minor=tax_on_fee_minor,
            net_minor=net_minor,
        )

    # Lock sandbox payment next.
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
    if payment.status != "succeeded":
        raise _error(
            status.HTTP_409_CONFLICT,
            PAYMENT_INELIGIBLE,
            "Only succeeded sandbox payments can be settled.",
        )

    # Lock the linked confirmed gateway receipt next.
    receipt = db.scalar(
        select(Receipt)
        .where(
            Receipt.workspace_id == workspace_id,
            Receipt.gateway_payment_id == str(payment.id),
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        receipt is None
        or receipt.source_type != "gateway"
        or receipt.status != "confirmed"
        or receipt.amount_minor != payment.amount_minor
        or receipt.currency_code != payment.currency_code
    ):
        raise _error(
            status.HTTP_409_CONFLICT,
            PAYMENT_INELIGIBLE,
            "Succeeded sandbox payment has no eligible confirmed gateway receipt.",
        )
    if receipt.payout_id is not None:
        raise _error(
            status.HTTP_409_CONFLICT,
            PAYMENT_ALREADY_SETTLED,
            "This payment receipt has already been settled.",
        )

    gross_minor = payment.amount_minor
    if (
        fee_minor < 0
        or tax_on_fee_minor < 0
        or net_minor < 0
        or net_minor != gross_minor - fee_minor - tax_on_fee_minor
    ):
        raise _error(
            status.HTTP_422_UNPROCESSABLE_ENTITY,
            INVALID_SETTLEMENT_AMOUNTS,
            "net_minor must equal gross_minor - fee_minor - tax_on_fee_minor.",
        )

    # Lock and claim every pending lost chargeback debit for this
    # workspace/currency in deterministic (effective_date, id) order.
    pending_chargeback_rows = list(
        db.execute(
            select(ChargebackDebit, Chargeback.provider_chargeback_id)
            .join(
                Chargeback,
                and_(
                    Chargeback.workspace_id == ChargebackDebit.workspace_id,
                    Chargeback.id == ChargebackDebit.chargeback_id,
                ),
            )
            .where(
                ChargebackDebit.workspace_id == workspace_id,
                ChargebackDebit.currency_code == payment.currency_code,
                Chargeback.provider == SETTLEMENT_PROVIDER,
                ~select(PayoutItem.id)
                .where(
                    PayoutItem.workspace_id == ChargebackDebit.workspace_id,
                    PayoutItem.chargeback_debit_id == ChargebackDebit.id,
                )
                .exists(),
            )
            .order_by(
                ChargebackDebit.effective_date.asc(),
                ChargebackDebit.id.asc(),
            )
            .with_for_update(of=ChargebackDebit)
        ).all()
    )
    chargeback_minor = sum(debit.amount_minor for debit, _ in pending_chargeback_rows)
    if chargeback_minor > net_minor:
        raise _error(
            status.HTTP_409_CONFLICT,
            PAYOUT_CHARGEBACK_EXCEEDS_NET,
            "Pending chargeback debits exceed the settlement net amount.",
        )

    pending_refunds = list(
        db.scalars(
            select(Refund)
            .where(
                Refund.workspace_id == workspace_id,
                Refund.currency_code == payment.currency_code,
                Refund.provider == SETTLEMENT_PROVIDER,
                Refund.status == "processed",
                ~select(PayoutItem.id)
                .where(
                    PayoutItem.workspace_id == Refund.workspace_id,
                    PayoutItem.refund_id == Refund.id,
                )
                .exists(),
            )
            .order_by(Refund.refund_date.asc(), Refund.id.asc())
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    )
    refund_minor = sum(r.amount_minor for r in pending_refunds)
    if chargeback_minor + refund_minor > net_minor:
        raise _error(
            status.HTTP_409_CONFLICT,
            PAYOUT_REFUND_EXCEEDS_NET,
            "Pending refund and chargeback debits exceed the settlement net amount.",
        )
    payout_net_minor = net_minor - chargeback_minor - refund_minor

    guard_periods(db, ctx, ws, "payout.settled", [settlement_date])

    est_fee = payment.estimated_fee_minor
    est_tax = payment.estimated_tax_minor
    est_net = payment.estimated_net_minor
    estimate_known = (
        est_fee is not None and est_tax is not None and est_net is not None
    )
    if not estimate_known and (
        est_fee is not None or est_tax is not None or est_net is not None
    ):
        raise RuntimeError("Sandbox payment capture estimate is incomplete.")

    try:
        payout = Payout(
            workspace_id=workspace_id,
            provider=SETTLEMENT_PROVIDER,
            provider_payout_id=payout_ref,
            settlement_date=settlement_date,
            currency_code=payment.currency_code,
            gross_minor=gross_minor,
            fee_minor=fee_minor,
            tax_on_fee_minor=tax_on_fee_minor,
            net_minor=payout_net_minor,
            chargeback_minor=chargeback_minor,
            refund_minor=refund_minor,
            status="settled",
            version=1,
        )
        db.add(payout)
        db.flush()

        lines: list[tuple[str, str, int, uuid.UUID | None]] = [
            ("capture", str(payment.id), gross_minor, None)
        ]
        if estimate_known:
            if est_fee > 0:
                lines.append(("fee", payout_ref, -est_fee, None))
            if est_tax > 0:
                lines.append(("tax", payout_ref, -est_tax, None))
            fee_variance = fee_minor - est_fee
            tax_variance = tax_on_fee_minor - est_tax
            if fee_variance != 0:
                lines.append(
                    (
                        "adjustment",
                        f"{payout_ref}:fee-adjustment",
                        -fee_variance,
                        None,
                    )
                )
            if tax_variance != 0:
                lines.append(
                    (
                        "adjustment",
                        f"{payout_ref}:tax-adjustment",
                        -tax_variance,
                        None,
                    )
                )
            net_variance = net_minor - est_net
        else:
            if fee_minor > 0:
                lines.append(("fee", payout_ref, -fee_minor, None))
            if tax_on_fee_minor > 0:
                lines.append(("tax", payout_ref, -tax_on_fee_minor, None))
            fee_variance = None
            tax_variance = None
            net_variance = None

        for debit, provider_chargeback_id in pending_chargeback_rows:
            lines.append(
                (
                    "chargeback",
                    provider_chargeback_id,
                    -debit.amount_minor,
                    debit.id,
                )
            )

        refund_lines: list[tuple[str, str, int, uuid.UUID]] = [
            ("refund", r.provider_refund_id, -r.amount_minor, r.id)
            for r in pending_refunds
        ]

        if (
            sum(amount for _, _, amount, _ in lines)
            + sum(amount for _, _, amount, _ in refund_lines)
        ) != payout_net_minor:
            raise RuntimeError("Payout items do not sum to payout net_minor.")

        payout_items: list[PayoutItem] = []
        for item_type, provider_ref_id, amount_minor, chargeback_debit_id in lines:
            item = PayoutItem(
                workspace_id=workspace_id,
                payout_id=payout.id,
                item_type=item_type,
                provider_ref_id=provider_ref_id,
                amount_minor=amount_minor,
                chargeback_debit_id=chargeback_debit_id,
            )
            db.add(item)
            payout_items.append(item)
        for item_type, provider_ref_id, amount_minor, refund_id in refund_lines:
            item = PayoutItem(
                workspace_id=workspace_id,
                payout_id=payout.id,
                item_type=item_type,
                provider_ref_id=provider_ref_id,
                amount_minor=amount_minor,
                refund_id=refund_id,
            )
            db.add(item)
            payout_items.append(item)
        db.flush()

        persisted_sum = int(
            db.scalar(
                select(func.coalesce(func.sum(PayoutItem.amount_minor), 0)).where(
                    PayoutItem.workspace_id == workspace_id,
                    PayoutItem.payout_id == payout.id,
                )
            )
            or 0
        )
        if persisted_sum != payout_net_minor:
            raise RuntimeError("Persisted payout items do not sum to net_minor.")

        receipt.payout_id = payout.id
        db.flush()

        record_audit_event(
            db,
            workspace_id=workspace_id,
            actor_id=ctx.user.id,
            actor_role=ctx.membership.role,
            action="payout.settled",
            resource_type="payout",
            resource_id=payout.id,
            payload={
                "payout_id": str(payout.id),
                "payment_id": str(payment.id),
                "invoice_id": str(payment.invoice_id),
                "receipt_id": str(receipt.id),
                "provider": SETTLEMENT_PROVIDER,
                "provider_payout_id": payout_ref,
                "settlement_date": settlement_date.isoformat(),
                "gross_minor": gross_minor,
                "fee_minor": fee_minor,
                "tax_on_fee_minor": tax_on_fee_minor,
                "chargeback_minor": chargeback_minor,
                "refund_minor": refund_minor,
                "net_minor": payout_net_minor,
                "capture_net_minor": net_minor,
                "status": "settled",
                "estimate_known": estimate_known,
                "estimated_fee_minor": est_fee if estimate_known else None,
                "estimated_tax_minor": est_tax if estimate_known else None,
                "estimated_net_minor": est_net if estimate_known else None,
                "fee_variance_minor": fee_variance,
                "tax_variance_minor": tax_variance,
                "net_variance_minor": net_variance,
                "items": [
                    {
                        "id": str(item.id),
                        "item_type": item.item_type,
                        "provider_ref_id": item.provider_ref_id,
                        "amount_minor": item.amount_minor,
                        "chargeback_debit_id": (
                            str(item.chargeback_debit_id)
                            if item.chargeback_debit_id is not None
                            else None
                        ),
                    }
                    for item in payout_items
                ],
                "items_sum_minor": persisted_sum,
                "chargeback_debit_ids": [
                    str(debit.id) for debit, _ in pending_chargeback_rows
                ],
                "refund_ids": [str(r.id) for r in pending_refunds],
            },
        )
        db.flush()
        body = serialize_payout(db, payout)
        db.commit()
        return status.HTTP_201_CREATED, body
    except Exception:
        db.rollback()
        raise


def get_payout(
    db: Session, *, workspace_id: uuid.UUID, payout_id: uuid.UUID
) -> dict[str, Any]:
    """Read one workspace-scoped payout with actuals, estimate, and items."""
    payout = db.scalar(
        select(Payout).where(
            Payout.workspace_id == workspace_id,
            Payout.id == payout_id,
        )
    )
    if payout is None:
        raise HTTPException(404, "Payout not found in workspace.")
    return serialize_payout(db, payout)
