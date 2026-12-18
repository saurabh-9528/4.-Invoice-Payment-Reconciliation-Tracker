"""Delivery Jobs API (T3.11-C1).

Endpoints:
    POST /v1/workspaces/{workspace_id}/delivery-jobs
    GET  /v1/workspaces/{workspace_id}/delivery-jobs/{job_id}
    GET  /v1/workspaces/{workspace_id}/delivery-jobs?status=failed

Auth: HttpOnly session cookie + route-scoped workspace authorization.
Writes: trusted-origin CSRF check + RECONCILIATION_WRITE permission
(Owner and Accountant; Staff and Auditor are rejected).

Idempotency: same Idempotency-Key + same full canonical request returns
existing job; changed request or legacy row without verifiable request
returns 409. Concurrent same-key requests serialize through the
workspace-scoped unique constraint on (workspace_id, idempotency_key).

All money is integer paise (INR).
"""

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Annotated, Optional

from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    Request,
    Query,
    status,
)
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import WorkspaceContext, require_permission, verify_trusted_origin
from app.core import idempotency
from app.core.permissions import Permission
from app.models.core import Invoice
from app.models.delivery_jobs import DeliveryJob, DeliveryJobAttempt, DeliveryStatus


router = APIRouter(
    prefix="/v1/workspaces/{workspace_id}/delivery-jobs",
    tags=["delivery-jobs"],
)

# Route template for idempotency (matches the enqueue endpoint)
_ENQUEUE_ROUTE_TEMPLATE = "/v1/workspaces/{workspace_id}/delivery-jobs"


def _canonical_request(
    channel: str,
    entity_type: str,
    entity_id: uuid.UUID,
    payload: dict,
    purpose: Optional[str] = None,
) -> dict:
    """Return the canonical form of the request for idempotency hashing."""
    canonical: dict = {
        "channel": channel,
        "entity_type": entity_type,
        "entity_id": str(entity_id),
        "payload": payload,
    }
    if purpose is not None:
        canonical["purpose"] = purpose
    return canonical


def _request_hash(canonical: dict) -> str:
    """Return SHA-256 of canonical request."""
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


# ---------------------------------------------------------------------------
# Request / response schemas
# ---------------------------------------------------------------------------


class DeliveryJobEnqueueRequest(BaseModel):
    channel: str = Field(pattern="^(email|webhook)$")
    entity_type: str = Field(min_length=1, max_length=32)
    entity_id: uuid.UUID
    payload: dict
    purpose: Optional[str] = Field(default=None, min_length=1, max_length=32)


class DeliveryJobAttemptOut(BaseModel):
    attempt_number: int
    started_at: datetime
    finished_at: Optional[datetime] = None
    status: str
    error_text: Optional[str] = None


class DeliveryJobOut(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    channel: str
    entity_type: str
    entity_id: uuid.UUID
    idempotency_key: str
    status: str
    attempt_count: int
    last_error: Optional[str] = None
    next_attempt_at: datetime
    created_at: datetime
    updated_at: datetime
    attempts: list[DeliveryJobAttemptOut] = Field(default_factory=list)


class DeliveryJobListItem(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    channel: str
    entity_type: str
    entity_id: uuid.UUID
    idempotency_key: str
    status: str
    attempt_count: int
    last_error: Optional[str] = None
    next_attempt_at: datetime
    created_at: datetime
    updated_at: datetime


class EnqueueResponse(BaseModel):
    job_id: uuid.UUID
    status: str
    attempt_count: int
    next_attempt_at: datetime


def _job_to_out(job: DeliveryJob) -> DeliveryJobOut:
    attempts = []
    for attempt in job.attempts:
        attempts.append(
            DeliveryJobAttemptOut(
                attempt_number=attempt.attempt_number,
                started_at=attempt.started_at,
                finished_at=attempt.finished_at,
                status=attempt.status,
                error_text=attempt.error_text,
            )
        )
    attempts.sort(key=lambda a: a.attempt_number)
    return DeliveryJobOut(
        id=job.id,
        workspace_id=job.workspace_id,
        channel=job.channel,
        entity_type=job.entity_type,
        entity_id=job.entity_id,
        idempotency_key=job.idempotency_key,
        status=job.status,
        attempt_count=job.attempt_count,
        last_error=job.last_error,
        next_attempt_at=job.next_attempt_at,
        created_at=job.created_at,
        updated_at=job.updated_at,
        attempts=attempts,
    )


def _job_to_list_item(job: DeliveryJob) -> DeliveryJobListItem:
    return DeliveryJobListItem(
        id=job.id,
        workspace_id=job.workspace_id,
        channel=job.channel,
        entity_type=job.entity_type,
        entity_id=job.entity_id,
        idempotency_key=job.idempotency_key,
        status=job.status,
        attempt_count=job.attempt_count,
        last_error=job.last_error,
        next_attempt_at=job.next_attempt_at,
        created_at=job.created_at,
        updated_at=job.updated_at,
    )


def _validate_reminder_target(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    entity_type: str,
    entity_id: uuid.UUID,
) -> None:
    """Validate that a new reminder job targets an eligible issued invoice in workspace."""
    if entity_type != "invoice":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Reminder delivery jobs require entity_type 'invoice'.",
        )
    invoice = db.scalar(
        select(Invoice).where(
            Invoice.id == entity_id,
            Invoice.workspace_id == workspace_id,
        )
    )
    if invoice is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Invoice not found.",
        )
    if invoice.lifecycle_status != "issued":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"Reminders are only allowed for issued invoices "
                f"(got lifecycle_status='{invoice.lifecycle_status}')."
            ),
        )
    if invoice.payment_status not in ("unpaid", "partial"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"Reminders are not allowed for paid invoices "
                f"(got payment_status='{invoice.payment_status}')."
            ),
        )


def _enqueue_response(job: DeliveryJob) -> EnqueueResponse:
    return EnqueueResponse(
        job_id=job.id,
        status=job.status,
        attempt_count=job.attempt_count,
        next_attempt_at=job.next_attempt_at,
    )


# ---------------------------------------------------------------------------
# POST /v1/workspaces/{workspace_id}/delivery-jobs  — Enqueue
# ---------------------------------------------------------------------------


@router.post(
    "",
    response_model=EnqueueResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(verify_trusted_origin)],
)
def enqueue_delivery_job(
    request: Request,
    body: DeliveryJobEnqueueRequest,
    idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    ctx: WorkspaceContext = Depends(
        require_permission(Permission.RECONCILIATION_WRITE)
    ),
    db: Session = Depends(get_db),
):
    """Enqueue a delivery job.

    Same Idempotency-Key with identical full canonical request returns the
    existing job (200). Changed request or legacy row without verifiable
    request returns 409. Concurrent same-key requests serialize through the
    workspace-scoped unique constraint on (workspace_id, idempotency_key).
    """
    canonical = _canonical_request(
        channel=body.channel,
        entity_type=body.entity_type,
        entity_id=body.entity_id,
        payload=body.payload,
        purpose=body.purpose,
    )
    canonical_hash = _request_hash(canonical)
    request_payload = {"canonical": canonical}

    # If key provided, check for existing job with same key in this workspace FIRST
    # This ensures replay returns 200 (not cached 201 from idempotency layer)
    if idempotency_key is not None:
        existing_job = db.scalar(
            select(DeliveryJob).where(
                DeliveryJob.workspace_id == ctx.workspace.id,
                DeliveryJob.idempotency_key == idempotency_key,
            )
        )
        if existing_job:
            # Legacy row without verifiable request?
            if (
                existing_job.request_jsonb is None
                or existing_job.payload_hash == ""
            ):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Legacy job lacks verifiable request; cannot replay",
                )
            # Full canonical comparison: compare incoming request hash with stored payload_hash
            if existing_job.payload_hash == canonical_hash:
                # Replay: return existing job with 200
                response_body = _enqueue_response(existing_job).model_dump(mode="json")
                idempotency.upsert_idempotency(
                    db,
                    workspace_id=ctx.workspace.id,
                    route=_ENQUEUE_ROUTE_TEMPLATE,
                    key=idempotency_key,
                    request_payload=request_payload,
                    response_status=status.HTTP_200_OK,
                    response_body=response_body,
                )
                db.commit()
                return JSONResponse(content=response_body, status_code=status.HTTP_200_OK)
            else:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Idempotency-Key reused with changed payload",
                )

    # Idempotency check (for exact request match, e.g., if job was deleted but key remains)
    hit, cached_status, cached_body = idempotency.check_idempotency(
        db,
        workspace_id=ctx.workspace.id,
        route=_ENQUEUE_ROUTE_TEMPLATE,
        key=idempotency_key,
        request_payload=request_payload,
    )
    if hit and cached_body is not None:
        return JSONResponse(content=cached_body, status_code=cached_status)

    # For new reminder requests, enforce invoice existence & eligibility before writing
    if body.purpose == "reminder":
        _validate_reminder_target(
            db,
            workspace_id=ctx.workspace.id,
            entity_type=body.entity_type,
            entity_id=body.entity_id,
        )

    # Create new job
    job = DeliveryJob(
        workspace_id=ctx.workspace.id,
        channel=body.channel,
        entity_type=body.entity_type,
        entity_id=body.entity_id,
        idempotency_key=idempotency_key or uuid.uuid4().hex,
        status="queued",
        attempt_count=0,
        next_attempt_at=datetime.now(timezone.utc),
        payload_hash=canonical_hash,
        request_jsonb=canonical,
    )
    db.add(job)
    db.flush()

    # Store idempotency result
    response_obj = _enqueue_response(job)
    if idempotency_key is not None:
        idempotency.upsert_idempotency(
            db,
            workspace_id=ctx.workspace.id,
            route=_ENQUEUE_ROUTE_TEMPLATE,
            key=idempotency_key,
            request_payload=request_payload,
            response_status=status.HTTP_201_CREATED,
            response_body=response_obj.model_dump(mode="json"),
        )

    db.commit()
    return response_obj


# ---------------------------------------------------------------------------
# GET /v1/workspaces/{workspace_id}/delivery-jobs/{job_id}  — Job detail
# ---------------------------------------------------------------------------


@router.get("/{job_id}", response_model=DeliveryJobOut)
def get_delivery_job(
    job_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(require_permission(Permission.RECONCILIATION_WRITE)),
    db: Session = Depends(get_db),
):
    """Get delivery job with attempt history."""
    job = db.scalar(
        select(DeliveryJob).where(
            DeliveryJob.id == job_id,
            DeliveryJob.workspace_id == ctx.workspace.id,
        )
    )
    if not job:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Delivery job not found.",
        )
    return _job_to_out(job)


# ---------------------------------------------------------------------------
# GET /v1/workspaces/{workspace_id}/delivery-jobs?status=failed  — Failed jobs
# ---------------------------------------------------------------------------


@router.get("", response_model=list[DeliveryJobListItem])
def list_delivery_jobs(
    status: Optional[str] = Query(default=None),
    ctx: WorkspaceContext = Depends(require_permission(Permission.RECONCILIATION_WRITE)),
    db: Session = Depends(get_db),
):
    """List delivery jobs, optionally filtered by status."""
    query = select(DeliveryJob).where(
        DeliveryJob.workspace_id == ctx.workspace.id
    )
    if status:
        query = query.where(DeliveryJob.status == status)
    query = query.order_by(DeliveryJob.created_at.desc())
    jobs = db.scalars(query).all()
    return [_job_to_list_item(job) for job in jobs]
