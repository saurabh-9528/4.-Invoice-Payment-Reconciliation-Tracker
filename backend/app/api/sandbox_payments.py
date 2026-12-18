"""Staff API for in-house sandbox gateway events and settlement (T4.1/T4.2).

Endpoints:
    POST /v1/workspaces/{workspace_id}/sandbox-payments/{payment_id}/simulate
    POST /v1/workspaces/{workspace_id}/sandbox-payments/{payment_id}/settle

Auth: HttpOnly session cookie + workspace-scoped ``RECONCILIATION_WRITE``.
Writes: trusted-origin CSRF check + sandbox-mode gate.
No external provider calls or credentials are used.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.deps import WorkspaceContext, require_permission, verify_trusted_origin
from app.core.permissions import Permission
from app.domain.chargebacks import simulate_sandbox_chargeback
from app.domain.refunds import simulate_sandbox_refund
from app.domain.sandbox_payments import (
    sandbox_disabled_error,
    simulate_sandbox_payment,
)
from app.domain.settlement import settle_sandbox_payment

router = APIRouter(
    prefix="/v1/workspaces/{workspace_id}/sandbox-payments",
    tags=["sandbox-payments"],
)


class SandboxSimulateRequest(BaseModel):
    event_id: str = Field(min_length=1, max_length=255)
    outcome: Literal["success", "failure"]
    failure_reason: str | None = Field(default=None, max_length=500)


class SandboxSettleRequest(BaseModel):
    provider_payout_id: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)
    ]
    settlement_date: date
    fee_minor: int = Field(ge=0)
    tax_on_fee_minor: int = Field(default=0, ge=0)
    net_minor: int = Field(ge=0)


class SandboxChargebackSimulateRequest(BaseModel):
    event_id: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)
    ]
    provider_chargeback_id: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)
    ]
    outcome: Literal["provisional", "lost", "won"]
    amount_minor: int = Field(gt=0)
    reason: str | None = Field(default=None, max_length=500)


class SandboxRefundSimulateRequest(BaseModel):
    event_id: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)
    ]
    provider_refund_id: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)
    ]
    outcome: Literal["pending", "processed", "failed"]
    amount_minor: int = Field(gt=0)
    reason: str | None = Field(default=None, max_length=500)


@router.post(
    "/{payment_id}/simulate",
    dependencies=[Depends(verify_trusted_origin)],
)
def simulate_sandbox_payment_endpoint(
    payment_id: uuid.UUID,
    payload: SandboxSimulateRequest,
    ctx: WorkspaceContext = Depends(
        require_permission(Permission.RECONCILIATION_WRITE)
    ),
    db: Session = Depends(get_db),
) -> JSONResponse:
    """Simulate a local sandbox payment success or failure event."""
    if not settings.sandbox_payments_enabled:
        raise sandbox_disabled_error()

    status_code, body = simulate_sandbox_payment(
        db,
        ctx=ctx,
        payment_id=payment_id,
        event_id=payload.event_id,
        outcome=payload.outcome,
        failure_reason=payload.failure_reason,
    )
    return JSONResponse(status_code=status_code, content=body)


@router.post(
    "/{payment_id}/chargebacks/simulate",
    dependencies=[Depends(verify_trusted_origin)],
)
def simulate_sandbox_chargeback_endpoint(
    payment_id: uuid.UUID,
    payload: SandboxChargebackSimulateRequest,
    ctx: WorkspaceContext = Depends(
        require_permission(Permission.RECONCILIATION_WRITE)
    ),
    db: Session = Depends(get_db),
) -> JSONResponse:
    """Simulate a sandbox chargeback lifecycle event (T4.4 / DEC-08)."""
    if not settings.sandbox_payments_enabled:
        raise sandbox_disabled_error()

    status_code, body = simulate_sandbox_chargeback(
        db,
        ctx=ctx,
        payment_id=payment_id,
        event_id=payload.event_id,
        provider_chargeback_id=payload.provider_chargeback_id,
        outcome=payload.outcome,
        amount_minor=payload.amount_minor,
        reason=payload.reason,
    )
    return JSONResponse(
        status_code=status_code,
        content=body,
        headers={"Cache-Control": "no-store"},
    )


@router.post(
    "/{payment_id}/refunds/simulate",
    dependencies=[Depends(verify_trusted_origin)],
)
def simulate_sandbox_refund_endpoint(
    payment_id: uuid.UUID,
    payload: SandboxRefundSimulateRequest,
    ctx: WorkspaceContext = Depends(
        require_permission(Permission.RECONCILIATION_WRITE)
    ),
    db: Session = Depends(get_db),
) -> JSONResponse:
    """Simulate a sandbox refund lifecycle event (T4.6 / FR-11 / QA-09)."""
    if not settings.sandbox_payments_enabled:
        raise sandbox_disabled_error()

    status_code, body = simulate_sandbox_refund(
        db,
        ctx=ctx,
        payment_id=payment_id,
        event_id=payload.event_id,
        provider_refund_id=payload.provider_refund_id,
        outcome=payload.outcome,
        amount_minor=payload.amount_minor,
        reason=payload.reason,
    )
    return JSONResponse(
        status_code=status_code,
        content=body,
        headers={"Cache-Control": "no-store"},
    )


@router.post(
    "/{payment_id}/settle",
    dependencies=[Depends(verify_trusted_origin)],
)
def settle_sandbox_payment_endpoint(
    payment_id: uuid.UUID,
    payload: SandboxSettleRequest,
    ctx: WorkspaceContext = Depends(
        require_permission(Permission.RECONCILIATION_WRITE)
    ),
    db: Session = Depends(get_db),
) -> JSONResponse:
    """Settle a succeeded sandbox capture into one settled sandbox payout."""
    if not settings.sandbox_payments_enabled:
        raise sandbox_disabled_error()

    status_code, body = settle_sandbox_payment(
        db,
        ctx=ctx,
        payment_id=payment_id,
        provider_payout_id=payload.provider_payout_id,
        settlement_date=payload.settlement_date,
        fee_minor=payload.fee_minor,
        tax_on_fee_minor=payload.tax_on_fee_minor,
        net_minor=payload.net_minor,
    )
    return JSONResponse(status_code=status_code, content=body)
