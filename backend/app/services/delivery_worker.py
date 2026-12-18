"""Delivery worker for processing delivery jobs.

T3.11-C2: Worker implementation with mock transport.

* Claims due queued jobs atomically and creates one numbered attempt.
* Reclaims expired leases with a fresh token and the same attempt number.
* Skips legacy jobs without a verifiable request.
* Finalizes the job and its matching started attempt in one transaction,
  guarded by processing status, current token, and valid lease.
* Rolls back if either update fails.
* Retry after 30/60/120/240 seconds (exponential backoff).
* Fifth failure is terminal; preserves next_attempt_at on terminal failure.
* Verifies zero sixth attempts.
* T3.12 (RC-3): For reminder jobs (request_jsonb["purpose"] == "reminder"),
  reloads the same-workspace invoice immediately before each transport call
  (including retries and lease reclaims) and suppresses ineligible reminders
  (not issued, or payment_status not in ('unpaid', 'partial')) atomically
  without calling the transport.

Check-to-send race limitation:
Because PostgreSQL transactions cannot roll back an external email/webhook
transport call, a narrow TOCTOU window remains between the final invoice
eligibility SELECT and transport.send(). If an invoice is paid or voided
concurrently after that SELECT and before/during the external send, the
in-flight send cannot be recalled by DB locking alone.
"""

import uuid
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models.core import Invoice
from app.models.delivery_jobs import (
    DeliveryJob,
    DeliveryJobAttempt,
    DeliveryStatus,
    DeliveryAttemptStatus,
)


# Retry delays in seconds: attempt 1->2: 30s, 2->3: 60s, 3->4: 120s, 4->5: 240s
RETRY_DELAYS = [30, 60, 120, 240]
MAX_ATTEMPTS = 5
LEASE_DURATION_SECONDS = 300  # 5 minutes lease


class MockTransport:
    """Mock transport for testing. Replace with real email/webhook client in production."""

    def __init__(self):
        self.sent_messages: list[dict] = []
        self.fail_next: bool = False
        self.fail_count: int = 0

    def send(self, job: DeliveryJob) -> tuple[bool, str | None]:
        """Send a delivery job. Returns (success, error_message)."""
        self.sent_messages.append({
            "job_id": str(job.id),
            "channel": job.channel,
            "entity_type": job.entity_type,
            "entity_id": str(job.entity_id),
            "payload": job.request_jsonb,
        })
        if self.fail_next:
            self.fail_next = False
            self.fail_count += 1
            return False, "Simulated send failure"
        return True, None

    def reset(self):
        self.sent_messages.clear()
        self.fail_next = False
        self.fail_count = 0


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _claim_job(db: Session, worker_id: str) -> Optional[DeliveryJob]:
    """Atomically claim a due queued job or reclaim an expired lease.

    Returns the claimed job with status=processing, lease_expires_at set,
    claim_token set, and attempt_count incremented (new attempt created).
    Returns None if no job available.
    """
    now = _utc_now()

    # First, try to claim a queued job (status='queued' AND next_attempt_at <= now)
    # Use FOR UPDATE SKIP LOCKED to avoid deadlocks with concurrent workers
    job = db.execute(
        select(DeliveryJob)
        .where(
            DeliveryJob.status == DeliveryStatus.queued,
            DeliveryJob.next_attempt_at <= now,
            DeliveryJob.attempt_count < MAX_ATTEMPTS,
        )
        .order_by(DeliveryJob.next_attempt_at.asc(), DeliveryJob.id.asc())
        .with_for_update(skip_locked=True)
        .limit(1)
    ).scalar_one_or_none()

    if job:
        # Check if legacy job (no verifiable request)
        if job.request_jsonb is None or job.payload_hash == "":
            # Skip legacy job - mark as failed
            job.status = DeliveryStatus.failed
            job.last_error = "Legacy job lacks verifiable request"
            db.flush()
            return None

        return _start_attempt(db, job, job.attempt_count + 1, now)

    # No queued jobs, try to reclaim expired leases
    # (status='processing' AND lease_expires_at < now)
    job = db.execute(
        select(DeliveryJob)
        .where(
            DeliveryJob.status == DeliveryStatus.processing,
            DeliveryJob.lease_expires_at < now,
            DeliveryJob.attempt_count <= MAX_ATTEMPTS,
        )
        .order_by(DeliveryJob.lease_expires_at.asc(), DeliveryJob.id.asc())
        .with_for_update(skip_locked=True)
        .limit(1)
    ).scalar_one_or_none()

    if job:
        # Reclaim with same attempt number, fresh token
        return _reclaim_job(db, job, now)

    return None


def _start_attempt(db: Session, job: DeliveryJob, attempt_number: int, now: datetime) -> DeliveryJob:
    """Start a new attempt for the job."""
    claim_token = uuid.uuid4()
    lease_expires_at = now + timedelta(seconds=LEASE_DURATION_SECONDS)

    # Create attempt record
    attempt = DeliveryJobAttempt(
        workspace_id=job.workspace_id,
        delivery_job_id=job.id,
        attempt_number=attempt_number,
        started_at=now,
        status=DeliveryAttemptStatus.started,
    )
    db.add(attempt)

    # Update job
    job.status = DeliveryStatus.processing
    job.attempt_count = attempt_number
    job.claim_token = claim_token
    job.lease_expires_at = lease_expires_at
    # next_attempt_at will be updated on failure/finalization
    db.flush()

    return job


def _reclaim_job(db: Session, job: DeliveryJob, now: datetime) -> DeliveryJob:
    """Reclaim an expired lease with fresh token, same attempt number."""
    claim_token = uuid.uuid4()
    lease_expires_at = now + timedelta(seconds=LEASE_DURATION_SECONDS)

    # Update the existing attempt (should be in 'started' status)
    attempt = db.execute(
        select(DeliveryJobAttempt)
        .where(
            DeliveryJobAttempt.workspace_id == job.workspace_id,
            DeliveryJobAttempt.delivery_job_id == job.id,
            DeliveryJobAttempt.attempt_number == job.attempt_count,
            DeliveryJobAttempt.status == DeliveryAttemptStatus.started,
        )
    ).scalar_one_or_none()

    if attempt:
        # Restart the attempt timer
        attempt.started_at = now
        attempt.status = DeliveryAttemptStatus.started
        attempt.finished_at = None
        attempt.error_text = None

    # Update job with fresh token and lease
    job.claim_token = claim_token
    job.lease_expires_at = lease_expires_at
    job.status = DeliveryStatus.processing
    db.flush()

    return job


def _finalize_attempt(
    db: Session,
    job: DeliveryJob,
    claim_token: uuid.UUID,
    success: bool,
    error: str | None,
    now: datetime,
) -> bool:
    """Finalize the attempt and job in one transaction.

    Guards: job.status == 'processing', job.claim_token == claim_token,
    job.lease_expires_at > now.

    Returns True if finalized, False if guards failed (stale token/lease).
    """
    # Verify guards
    if job.status != DeliveryStatus.processing:
        return False
    if job.claim_token != claim_token:
        return False
    if job.lease_expires_at is None or job.lease_expires_at <= now:
        return False

    attempt = db.execute(
        select(DeliveryJobAttempt)
        .where(
            DeliveryJobAttempt.workspace_id == job.workspace_id,
            DeliveryJobAttempt.delivery_job_id == job.id,
            DeliveryJobAttempt.attempt_number == job.attempt_count,
            DeliveryJobAttempt.status == DeliveryAttemptStatus.started,
        )
    ).scalar_one_or_none()

    if attempt is None:
        return False

    if success:
        # Job succeeded
        job.status = DeliveryStatus.sent
        job.last_error = None
        job.next_attempt_at = now  # Not used for sent jobs
        attempt.status = DeliveryAttemptStatus.succeeded
        attempt.finished_at = now
        attempt.error_text = None
    else:
        # Job failed - schedule retry or mark terminal
        attempt.status = DeliveryAttemptStatus.failed
        attempt.finished_at = now
        attempt.error_text = error

        if job.attempt_count >= MAX_ATTEMPTS:
            # Terminal failure
            job.status = DeliveryStatus.failed
            job.last_error = error
            # Preserve next_attempt_at (don't schedule more retries)
        else:
            # Schedule next retry
            delay = RETRY_DELAYS[job.attempt_count - 1] if job.attempt_count <= len(RETRY_DELAYS) else RETRY_DELAYS[-1]
            job.next_attempt_at = now + timedelta(seconds=delay)
            job.status = DeliveryStatus.queued
            job.last_error = error
            job.claim_token = None
            job.lease_expires_at = None

    db.flush()
    return True


def _is_reminder_job(job: DeliveryJob) -> bool:
    """Return True if the delivery job has persisted purpose == 'reminder'."""
    return isinstance(job.request_jsonb, dict) and job.request_jsonb.get("purpose") == "reminder"


def _check_reminder_eligibility(db: Session, job: DeliveryJob) -> str | None:
    """Reload the same-workspace invoice and return a suppression reason if ineligible."""
    if job.entity_type != "invoice":
        return "invalid_entity_type"

    invoice = db.execute(
        select(Invoice)
        .where(
            Invoice.id == job.entity_id,
            Invoice.workspace_id == job.workspace_id,
        )
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()

    if invoice is None:
        return "invoice_not_found"
    if invoice.lifecycle_status != "issued":
        return f"invoice_{invoice.lifecycle_status}"
    if invoice.payment_status not in ("unpaid", "partial"):
        return f"invoice_{invoice.payment_status}"
    return None


def _suppress_attempt(
    db: Session,
    job: DeliveryJob,
    claim_token: uuid.UUID | None,
    reason: str,
    now: datetime,
) -> bool:
    """Atomically suppress a processing job and its matching started attempt.

    Guards: job.status == 'processing', job.claim_token == claim_token,
    job.lease_expires_at > now. Preserves attempt_count and clears the lease.
    Rolls back both updates if either update fails.
    """
    if (
        claim_token is None
        or job.status != DeliveryStatus.processing
        or job.claim_token != claim_token
        or job.lease_expires_at is None
        or job.lease_expires_at <= now
    ):
        return False

    sp = db.begin_nested()
    try:
        job_res = db.execute(
            update(DeliveryJob)
            .where(
                DeliveryJob.id == job.id,
                DeliveryJob.workspace_id == job.workspace_id,
                DeliveryJob.status == DeliveryStatus.processing,
                DeliveryJob.claim_token == claim_token,
                DeliveryJob.lease_expires_at.is_not(None),
                DeliveryJob.lease_expires_at > now,
            )
            .values(
                status=DeliveryStatus.suppressed,
                suppression_reason=reason,
                claim_token=None,
                lease_expires_at=None,
                last_error=None,
                updated_at=now,
            )
            .execution_options(synchronize_session="fetch")
        )
        if job_res.rowcount != 1:
            sp.rollback()
            return False

        attempt_res = db.execute(
            update(DeliveryJobAttempt)
            .where(
                DeliveryJobAttempt.workspace_id == job.workspace_id,
                DeliveryJobAttempt.delivery_job_id == job.id,
                DeliveryJobAttempt.attempt_number == job.attempt_count,
                DeliveryJobAttempt.status == DeliveryAttemptStatus.started,
            )
            .values(
                status=DeliveryAttemptStatus.suppressed,
                finished_at=now,
                error_text=reason,
            )
            .execution_options(synchronize_session="fetch")
        )
        if attempt_res.rowcount != 1:
            sp.rollback()
            db.expire(job)
            return False

        sp.commit()
    except Exception:
        sp.rollback()
        db.expire(job)
        raise

    db.flush()
    db.expire(job)
    return True


def process_delivery_jobs(
    db: Session,
    transport: MockTransport,
    worker_id: str = "worker-1",
    max_jobs: int | None = None,
) -> int:
    """Process delivery jobs from the queue.

    Args:
        db: Database session
        transport: Transport implementation (mock for testing)
        worker_id: Identifier for this worker instance
        max_jobs: Maximum jobs to process in this call (None = no limit)

    Returns:
        Number of jobs processed
    """
    processed = 0

    while max_jobs is None or processed < max_jobs:
        job = _claim_job(db, worker_id)
        if job is None:
            break

        claim_token = job.claim_token

        # T3.12: Re-check invoice eligibility immediately before transport call
        if _is_reminder_job(job):
            suppression_reason = _check_reminder_eligibility(db, job)
            if suppression_reason is not None:
                now = _utc_now()
                suppressed = _suppress_attempt(
                    db, job, claim_token, suppression_reason, now
                )
                if not suppressed:
                    db.rollback()
                    continue
                db.commit()
                processed += 1
                continue

        # Send via transport
        success, error = transport.send(job)

        # Finalize
        now = _utc_now()
        finalized = _finalize_attempt(db, job, claim_token, success, error, now)

        if not finalized:
            # Stale token/lease - rollback this attempt
            db.rollback()
            continue

        db.commit()
        processed += 1

    return processed


def get_job_for_retry(db: Session, job_id: uuid.UUID, workspace_id: uuid.UUID) -> Optional[DeliveryJob]:
    """Get a job for manual retry (e.g., after fixing an issue)."""
    return db.execute(
        select(DeliveryJob).where(
            DeliveryJob.id == job_id,
            DeliveryJob.workspace_id == workspace_id,
            DeliveryJob.status.in_([DeliveryStatus.failed, DeliveryStatus.queued]),
        )
    ).scalar_one_or_none()


def reset_job_for_retry(db: Session, job: DeliveryJob) -> DeliveryJob:
    """Reset a failed/queued job for retry (clears attempt history)."""
    # Delete existing attempts
    db.execute(
        update(DeliveryJobAttempt)
        .where(
            DeliveryJobAttempt.workspace_id == job.workspace_id,
            DeliveryJobAttempt.delivery_job_id == job.id,
        )
        .values(status=DeliveryAttemptStatus.failed)
    )

    # Reset job
    job.status = DeliveryStatus.queued
    job.attempt_count = 0
    job.next_attempt_at = _utc_now()
    job.last_error = None
    job.claim_token = None
    job.lease_expires_at = None
    db.flush()
    return job
