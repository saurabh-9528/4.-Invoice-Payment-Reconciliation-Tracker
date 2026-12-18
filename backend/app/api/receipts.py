"""Manual receipts and payment allocations API (T2.2).

Endpoints:
    POST   /v1/workspaces/{workspace_id}/receipts
    GET    /v1/workspaces/{workspace_id}/receipts
    POST   /v1/workspaces/{workspace_id}/receipts/{receipt_id}/allocations

Auth: HttpOnly session cookie + route-scoped workspace authorization.
Writes: trusted-origin CSRF check + RECONCILIATION_WRITE permission.
All money in integer paise (INR). Single ACID transaction per write.
"""

import hashlib
import json
import uuid
from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import WorkspaceContext, require_permission, verify_trusted_origin
from app.core.permissions import Permission
from app.domain.audit import record_audit_event
from app.domain.opening_balance import receipt_has_bank_cash, receipt_visible_on
from app.domain.payments import (
    apply_allocations,
    compute_invoice_outstanding_minor,
    compute_payment_status,
    receipt_allocated_query,
    receipt_availability_minor,
    receipt_refunded_query,
)
from app.domain.periods import guard_periods, workspace_day
from app.domain.reconciliation import active_bank_coverage_query
from app.models.core import (
    CreditNote,
    Customer,
    IdempotencyKey,
    Invoice,
    PaymentAllocation,
    Receipt,
    ReconciliationMatch,
    Workspace,
)

router = APIRouter(
    prefix="/v1/workspaces/{workspace_id}/receipts",
    tags=["receipts"],
)


# ---------------------------------------------------------------------------
# Request / response schemas
# ---------------------------------------------------------------------------

class ReceiptCreate(BaseModel):
    customer_id: uuid.UUID
    receipt_date: date
    amount_minor: int = Field(gt=0)
    reference: str | None = None


class ReceiptOut(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    customer_id: uuid.UUID
    source_type: str
    receipt_date: date
    currency_code: str
    amount_minor: int
    reference: str | None
    status: str
    version: int
    created_at: datetime
    updated_at: datetime


class ReceiptRead(ReceiptOut):
    bank_transaction_id: uuid.UUID | None
    payment_available_minor: int
    bank_covered_minor: int
    bank_coverage_remaining_minor: int


class AllocationItem(BaseModel):
    invoice_id: uuid.UUID
    amount_minor: int = Field(gt=0)


class AllocationsCreate(BaseModel):
    allocations: list[AllocationItem] = Field(min_length=1)


class InvoiceSummary(BaseModel):
    invoice_id: uuid.UUID
    invoice_number: str | None
    payment_status: str
    outstanding_minor: int


class AllocationsOut(BaseModel):
    receipt_id: uuid.UUID
    receipt_available_minor: int
    allocations: list[dict]
    updated_invoices: list[InvoiceSummary]


# ---------------------------------------------------------------------------
# Idempotency helpers
# ---------------------------------------------------------------------------

def _body_hash(payload: dict | None) -> str:
    """Stable SHA-256 of the request body for idempotency mismatch detection."""
    if payload is None:
        return hashlib.sha256(b"").hexdigest()
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def _check_idempotency(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    route: str,
    key: str | None,
    request_payload: dict | None,
) -> tuple[bool, int, dict | None]:
    """Return (hit, status, body) for an idempotency key.

    hit=True means a cached response exists and should be returned.
    hit=False means the key is absent and processing should proceed.
    Raises HTTPException(409) if the key exists with a different body hash.
    """
    if key is None:
        return False, 0, None

    row = db.scalar(
        select(IdempotencyKey).where(
            IdempotencyKey.workspace_id == workspace_id,
            IdempotencyKey.route == route,
            IdempotencyKey.key == key,
            IdempotencyKey.expires_at > datetime.now(timezone.utc),
        )
    )
    if row is None:
        return False, 0, None

    incoming_hash = _body_hash(request_payload)
    if row.request_body_hash != incoming_hash:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Idempotency-Key reused with a different request body. "
                "Use a new key for a different request."
            ),
        )

    return True, row.response_status, row.response_body


def _store_idempotency(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    route: str,
    key: str | None,
    request_payload: dict | None,
    response_status: int,
    response_body: dict,
    ttl_hours: int = 24,
) -> None:
    """Persist idempotency record atomically with the financial write."""
    if key is None:
        return
    db.add(
        IdempotencyKey(
            workspace_id=workspace_id,
            route=route,
            key=key,
            request_body_hash=_body_hash(request_payload),
            response_status=response_status,
            response_body=response_body,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=ttl_hours),
        )
    )


def _reserve_idempotency_key(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    route: str,
    key: str | None,
    request_payload: dict | None,
) -> bool:
    """Try to reserve an idempotency key before the financial write.

    Returns True if we won the race (key inserted), False if another request
    already reserved it (IntegrityError on unique constraint).
    Uses a savepoint so a failed insert doesn't roll back the main transaction.
    """
    if key is None:
        return True
    try:
        with db.begin_nested():
            db.add(
                IdempotencyKey(
                    workspace_id=workspace_id,
                    route=route,
                    key=key,
                    request_body_hash=_body_hash(request_payload),
                    response_status=202,  # placeholder - updated after write
                    response_body={},
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=24),
                )
            )
            db.flush()
        return True
    except IntegrityError:
        # Savepoint rolled back; another request won the race.
        return False


def _idempotent_response(hit: bool, status_code: int, body: dict | None):
    """Return a JSONResponse when idempotency hits, otherwise None."""
    if hit and body is not None:
        return JSONResponse(content=body, status_code=status_code)
    return None


# ---------------------------------------------------------------------------
# POST /receipts
# ---------------------------------------------------------------------------

@router.post(
    "",
    response_model=ReceiptOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(verify_trusted_origin)],
)
def create_receipt(
    request: Request,
    payload: ReceiptCreate | None = None,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: WorkspaceContext = Depends(
        require_permission(Permission.RECONCILIATION_WRITE)
    ),
    db: Session = Depends(get_db),
):
    """Record a manual receipt (INR, positive paise) in the workspace.

    Locks the workspace row first (unified lock order step 1). Validates the
    customer belongs to the workspace. Creates exactly one receipt row and one
    audit_events row inside a single ACID transaction.
    """
    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Request body is required.",
        )

    route = str(request.url)
    # Lock workspace row first (lock order step 1).
    ws = db.scalar(
        select(Workspace)
        .where(Workspace.id == ctx.workspace.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if ws is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Workspace not found.",
        )

    hit, status_code, cached_body = _check_idempotency(
        db,
        workspace_id=ctx.workspace.id,
        route=route,
        key=idempotency_key,
        request_payload=payload.model_dump(),
    )
    cached = _idempotent_response(hit, status_code, cached_body)
    if cached is not None:
        return cached

    # Validate customer exists in this workspace.
    customer = db.scalar(
        select(Customer).where(
            Customer.workspace_id == ctx.workspace.id,
            Customer.id == payload.customer_id,
            Customer.is_archived.is_(False),
        )
    )
    if not customer:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Active customer not found in workspace.",
        )

    guard_periods(db, ctx, ws, "receipt.created", [payload.receipt_date])

    # Reserve the idempotency key BEFORE the financial write so that
    # concurrent same-key requests serialize: only one proceeds, the other
    # returns the cached response from the winner.
    if idempotency_key is not None:
        won_race = _reserve_idempotency_key(
            db,
            workspace_id=ctx.workspace.id,
            route=route,
            key=idempotency_key,
            request_payload=payload.model_dump(),
        )
        if not won_race:
            # Another request won the race - return its cached response.
            existing = db.scalar(
                select(IdempotencyKey).where(
                    IdempotencyKey.workspace_id == ctx.workspace.id,
                    IdempotencyKey.route == route,
                    IdempotencyKey.key == idempotency_key,
                    IdempotencyKey.expires_at > datetime.now(timezone.utc),
                )
            )
            if existing:
                return JSONResponse(
                    content=existing.response_body,
                    status_code=existing.response_status,
                )
            # Should not happen, but fall through to normal processing.

    now = datetime.now(timezone.utc)
    receipt = Receipt(
        workspace_id=ctx.workspace.id,
        customer_id=customer.id,
        source_type="manual",
        receipt_date=payload.receipt_date,
        currency_code="INR",
        amount_minor=payload.amount_minor,
        reference=payload.reference,
        status="confirmed",
        version=1,
    )
    db.add(receipt)
    db.flush()

    record_audit_event(
        db,
        workspace_id=ctx.workspace.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="receipt.created",
        resource_type="receipt",
        resource_id=receipt.id,
        payload={
            "customer_id": str(customer.id),
            "amount_minor": receipt.amount_minor,
            "receipt_date": receipt.receipt_date.isoformat(),
        },
    )

    response_body = {
        "id": str(receipt.id),
        "workspace_id": str(receipt.workspace_id),
        "customer_id": str(receipt.customer_id),
        "source_type": receipt.source_type,
        "receipt_date": receipt.receipt_date.isoformat(),
        "currency_code": receipt.currency_code,
        "amount_minor": receipt.amount_minor,
        "reference": receipt.reference,
        "status": receipt.status,
        "version": receipt.version,
        "created_at": receipt.created_at.isoformat(),
        "updated_at": receipt.updated_at.isoformat(),
    }

    # Update the idempotency record with the final response.
    if idempotency_key is not None:
        idem_row = db.scalar(
            select(IdempotencyKey).where(
                IdempotencyKey.workspace_id == ctx.workspace.id,
                IdempotencyKey.route == route,
                IdempotencyKey.key == idempotency_key,
            )
        )
        if idem_row:
            idem_row.response_status = status.HTTP_201_CREATED
            idem_row.response_body = response_body

    db.commit()
    db.refresh(receipt)
    return ReceiptOut.model_validate(response_body)


# ---------------------------------------------------------------------------
# GET /receipts
# ---------------------------------------------------------------------------

def _receipt_balances_query(workspace_id: uuid.UUID):
    allocated = receipt_allocated_query(workspace_id, Receipt.id).scalar_subquery()
    covered = active_bank_coverage_query(workspace_id).where(
        ReconciliationMatch.target_type == "receipt",
        ReconciliationMatch.target_id == Receipt.id,
    ).scalar_subquery()
    refunded = receipt_refunded_query(workspace_id, Receipt.id).scalar_subquery()
    return select(Receipt, allocated, covered, refunded).where(
        Receipt.workspace_id == workspace_id
    )


def _receipt_read(
    receipt: Receipt,
    allocated: int,
    covered: int,
    refunded: int = 0,
    *,
    balance_date: date | None = None,
) -> ReceiptRead:
    """Serialize a receipt with its available-funds and bank-coverage balances.

    DEC-06 (T3.10-R): an opening credit contributes to available funds only
    from its effective date onward, and it is pre-system funds, so it has no
    bank cash behind it (`bank_coverage_remaining_minor` stays 0) and can
    never become a current cash collection.
    """
    confirmed = receipt.status == "confirmed"
    visible = receipt_visible_on(receipt, balance_date)
    available = (
        max(0, receipt.amount_minor - int(allocated) - int(refunded))
        if (confirmed and visible)
        else 0
    )
    bank_remaining = (
        receipt.amount_minor - int(covered)
        if (confirmed and receipt_has_bank_cash(receipt))
        else 0
    )
    return ReceiptRead.model_validate(
        {
            **{name: getattr(receipt, name) for name in ReceiptOut.model_fields},
            "bank_transaction_id": receipt.bank_transaction_id,
            "payment_available_minor": available,
            "bank_covered_minor": int(covered),
            "bank_coverage_remaining_minor": bank_remaining,
        }
    )


@router.get("", response_model=list[ReceiptRead])
def list_receipts(
    customer_id: uuid.UUID | None = None,
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_READ)),
    db: Session = Depends(get_db),
) -> list[ReceiptRead]:
    """List workspace receipts, optionally filtered by customer."""
    balance_date = workspace_day(datetime.now(timezone.utc), ctx.workspace)
    query = _receipt_balances_query(ctx.workspace.id)
    if customer_id is not None:
        query = query.where(Receipt.customer_id == customer_id)
    rows = db.execute(query.order_by(Receipt.created_at.desc())).all()
    return [_receipt_read(*row, balance_date=balance_date) for row in rows]


@router.get("/{receipt_id}", response_model=ReceiptRead)
def get_receipt(
    receipt_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_READ)),
    db: Session = Depends(get_db),
) -> ReceiptRead:
    balance_date = workspace_day(datetime.now(timezone.utc), ctx.workspace)
    row = db.execute(
        _receipt_balances_query(ctx.workspace.id).where(Receipt.id == receipt_id)
    ).one_or_none()
    if row is None:
        raise HTTPException(404, "Receipt not found in workspace.")
    return _receipt_read(*row, balance_date=balance_date)


# ---------------------------------------------------------------------------
# POST /receipts/{receipt_id}/allocations
# ---------------------------------------------------------------------------

@router.post(
    "/{receipt_id}/allocations",
    response_model=AllocationsOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(verify_trusted_origin)],
)
def create_allocations(
    receipt_id: uuid.UUID,
    request: Request,
    payload: AllocationsCreate | None = None,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: WorkspaceContext = Depends(
        require_permission(Permission.RECONCILIATION_WRITE)
    ),
    db: Session = Depends(get_db),
):
    """Allocate a manual receipt across one or more invoices of the same
    customer.

    Unified lock order (docs/12 §5):
        1. workspaces FOR UPDATE
        2. invoices FOR UPDATE (ordered by id)
        3. receipts FOR UPDATE

    After acquiring locks, all ORM objects are refreshed and balances are
    recomputed from current database state. Allocation inserts, invoice
    payment_status/version updates, receipt version bump, and audit events
    all commit in one ACID transaction.
    """
    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Request body is required.",
        )

    route = str(request.url)
    # --- Step 1: lock workspace row ---------------------------------------
    ws = db.scalar(
        select(Workspace)
        .where(Workspace.id == ctx.workspace.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if ws is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Workspace not found.",
        )

    now = datetime.now(timezone.utc)

    hit, status_code, cached_body = _check_idempotency(
        db,
        workspace_id=ctx.workspace.id,
        route=route,
        key=idempotency_key,
        request_payload=payload.model_dump(),
    )
    cached = _idempotent_response(hit, status_code, cached_body)
    if cached is not None:
        return cached


    # --- Load receipt (unlocked, to discover customer_id) ------------------
    receipt = db.scalar(
        select(Receipt).where(
            Receipt.id == receipt_id,
            Receipt.workspace_id == ctx.workspace.id,
        )
    )
    if not receipt:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Receipt not found in workspace.",
        )

    # --- Load target invoices (unlocked) -----------------------------------
    invoice_ids = [item.invoice_id for item in payload.allocations]
    invoices = db.scalars(
        select(Invoice)
        .where(
            Invoice.id.in_(invoice_ids),
            Invoice.workspace_id == ctx.workspace.id,
        )
    ).all()
    if len(invoices) != len(set(invoice_ids)):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="One or more invoices not found in workspace.",
        )

    # --- Step 2: lock invoices FOR UPDATE, ordered by id -------------------
    for inv in sorted(invoices, key=lambda x: x.id):
        db.scalar(
            select(Invoice)
            .where(Invoice.id == inv.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    # --- Step 3: lock receipt FOR UPDATE -----------------------------------
    receipt = db.scalar(
        select(Receipt)
        .where(Receipt.id == receipt_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not receipt:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Receipt not found in workspace.",
        )

    # --- Revalidate under lock --------------------------------------------
    items = [
        {"invoice_id": item.invoice_id, "amount_minor": item.amount_minor}
        for item in payload.allocations
    ]

    # Same-customer check.
    for item in items:
        inv = next((i for i in invoices if i.id == item["invoice_id"]), None)
        if inv is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Invoice {item['invoice_id']} not found.",
            )
        if inv.lifecycle_status != "issued":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Invoice {inv.invoice_number or inv.id} is not issued "
                    f"(lifecycle_status={inv.lifecycle_status}); "
                    "allocations are only allowed on issued invoices."
                ),
            )
        if inv.customer_id != receipt.customer_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Invoice {inv.invoice_number or inv.id} belongs to a "
                    "different customer than the receipt."
                ),
            )

    # Receipt availability cap.
    # DEC-06 (T3.10-R): an opening credit is available from its effective
    # date onward only; the workspace-local balance date drives that rule.
    balance_date = workspace_day(now, ws)
    available = receipt_availability_minor(
        db,
        workspace_id=ctx.workspace.id,
        receipt_id=receipt.id,
        as_of=now,
        balance_date=balance_date,
    )
    total_requested = sum(item["amount_minor"] for item in items)
    if total_requested > available:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                f"Total allocation {total_requested} paise exceeds receipt "
                f"availability {available} paise."
            ),
        )

    # Per-invoice outstanding caps (recomputed under lock).
    for item in items:
        inv = next(i for i in invoices if i.id == item["invoice_id"])
        outstanding = compute_invoice_outstanding_minor(
            db,
            workspace_id=ctx.workspace.id,
            invoice_id=inv.id,
            as_of=None,
            balance_date=balance_date,
        )
        if item["amount_minor"] > outstanding:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    f"Allocation of {item['amount_minor']} paise to invoice "
                    f"{inv.invoice_number or inv.id} exceeds outstanding "
                    f"{outstanding} paise."
                ),
            )

    guard_periods(db, ctx, ws, "allocation.created", [workspace_day(now, ws)])

    # Reserve the idempotency key BEFORE the financial write so that
    # concurrent same-key requests serialize: only one proceeds, the other
    # returns the cached response from the winner.
    if idempotency_key is not None:
        won_race = _reserve_idempotency_key(
            db,
            workspace_id=ctx.workspace.id,
            route=route,
            key=idempotency_key,
            request_payload=payload.model_dump(),
        )
        if not won_race:
            existing = db.scalar(
                select(IdempotencyKey).where(
                    IdempotencyKey.workspace_id == ctx.workspace.id,
                    IdempotencyKey.route == route,
                    IdempotencyKey.key == idempotency_key,
                    IdempotencyKey.expires_at > datetime.now(timezone.utc),
                )
            )
            if existing:
                return JSONResponse(
                    content=existing.response_body,
                    status_code=existing.response_status,
                )

    # --- Apply allocations (single transaction) ---------------------------
    created = apply_allocations(
        db,
        receipt=receipt,
        invoices=invoices,
        items=items,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        now=now,
    )

    # Audit event for the allocation batch.
    record_audit_event(
        db,
        workspace_id=ctx.workspace.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="allocation.created",
        resource_type="receipt",
        resource_id=receipt.id,
        payload={
            "receipt_id": str(receipt.id),
            "allocations": [
                {
                    "invoice_id": str(a.invoice_id),
                    "amount_minor": a.amount_minor,
                }
                for a in created
            ],
            "total_minor": total_requested,
        },
    )

    # Build response.
    alloc_out = []
    for a in created:
        alloc_out.append(
            {
                "id": str(a.id),
                "receipt_id": str(a.receipt_id),
                "invoice_id": str(a.invoice_id),
                "amount_minor": a.amount_minor,
                "status": a.status,
                "allocated_at": a.allocated_at.isoformat(),
            }
        )

    updated_invoices = []
    for inv in invoices:
        outstanding = compute_invoice_outstanding_minor(
            db,
            workspace_id=ctx.workspace.id,
            invoice_id=inv.id,
            as_of=None,
            balance_date=balance_date,
        )
        updated_invoices.append(
            InvoiceSummary(
                invoice_id=inv.id,
                invoice_number=inv.invoice_number,
                payment_status=inv.payment_status,
                outstanding_minor=outstanding,
            )
        )

    receipt_available = receipt_availability_minor(
        db,
        workspace_id=ctx.workspace.id,
        receipt_id=receipt.id,
        as_of=now,
        balance_date=balance_date,
    )

    response_body = {
        "receipt_id": str(receipt.id),
        "receipt_available_minor": receipt_available,
        "allocations": alloc_out,
        "updated_invoices": [
            {
                "invoice_id": str(i.invoice_id),
                "invoice_number": i.invoice_number,
                "payment_status": i.payment_status,
                "outstanding_minor": i.outstanding_minor,
            }
            for i in updated_invoices
        ],
    }

    # Update the reserved idempotency record with the final response.
    if idempotency_key is not None:
        idem_row = db.scalar(
            select(IdempotencyKey).where(
                IdempotencyKey.workspace_id == ctx.workspace.id,
                IdempotencyKey.route == route,
                IdempotencyKey.key == idempotency_key,
            )
        )
        if idem_row:
            idem_row.response_status = status.HTTP_201_CREATED
            idem_row.response_body = response_body

    db.commit()
    return AllocationsOut.model_validate(response_body)
