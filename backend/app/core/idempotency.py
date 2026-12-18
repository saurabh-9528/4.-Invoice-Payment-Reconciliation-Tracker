"""Shared idempotency helpers for write endpoints.

The implementation was originally local to the bank CSV import API (T2.3) and
is shared with the opening-balance import preview API (T3.10-P) so both routes
follow the same conventions:

* the same ``Idempotency-Key`` with the same request body returns the cached
  response without repeating the write;
* the same key with a different request body is rejected with ``409``;
* keys expire after 24 hours.
"""

import hashlib
import json
import uuid
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.core import IdempotencyKey


def body_hash(payload: dict | None) -> str:
    """Return a stable SHA-256 digest of a request payload."""
    if payload is None:
        return hashlib.sha256(b"").hexdigest()
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()


def check_idempotency(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    route: str,
    key: str | None,
    request_payload: dict | None,
) -> tuple[bool, int, dict | None]:
    """Look up a cached response for (workspace, route, key).

    Returns (hit, cached_status, cached_body). Raises 409 when the key was
    already used with a different request body.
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
    incoming_hash = body_hash(request_payload)
    if row.request_body_hash != incoming_hash:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Idempotency-Key reused with a different request body. "
                "Use a new key for a different request."
            ),
        )
    return True, row.response_status, row.response_body


def store_idempotency(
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
    """Cache a response for an idempotency key."""
    if key is None:
        return
    db.add(
        IdempotencyKey(
            workspace_id=workspace_id,
            route=route,
            key=key,
            request_body_hash=body_hash(request_payload),
            response_status=response_status,
            response_body=response_body,
            expires_at=datetime.now(timezone.utc) + timedelta(hours=ttl_hours),
        )
    )


def reserve_idempotency_key(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    route: str,
    key: str | None,
    request_payload: dict | None,
) -> bool:
    """Try to reserve an idempotency key before a financial write.

    Returns True when this caller won the race (key inserted), False when
    another request already reserved it. Uses a savepoint so a failed insert
    does not roll back the main transaction.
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
                    request_body_hash=body_hash(request_payload),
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


def upsert_idempotency(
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
    """Store the response of a write endpoint, replacing an existing record.

    An idempotency key is unique per (workspace, route, key), so a key that
    was used earlier and has since expired must be refreshed instead of
    inserted. The existing record (reserved before the write, or an expired
    one) is updated in place; a missing record is inserted.
    """
    if key is None:
        return
    row = db.scalar(
        select(IdempotencyKey).where(
            IdempotencyKey.workspace_id == workspace_id,
            IdempotencyKey.route == route,
            IdempotencyKey.key == key,
        )
    )
    if row is None:
        store_idempotency(
            db,
            workspace_id=workspace_id,
            route=route,
            key=key,
            request_payload=request_payload,
            response_status=response_status,
            response_body=response_body,
            ttl_hours=ttl_hours,
        )
        return
    row.request_body_hash = body_hash(request_payload)
    row.response_status = response_status
    row.response_body = response_body
    row.expires_at = datetime.now(timezone.utc) + timedelta(hours=ttl_hours)


def idempotent_response(hit: bool, status_code: int, body: dict | None):
    """Return a cached JSONResponse when an idempotent replay was detected."""
    if hit and body is not None:
        from fastapi.responses import JSONResponse

        return JSONResponse(content=body, status_code=status_code)
    return None
