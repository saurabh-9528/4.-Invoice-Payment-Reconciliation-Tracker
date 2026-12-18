"""T3.12: Reminder Worker (RC-3) — focused worker tests with MockTransport.

Tests cover:
- Paid after enqueue -> suppressed ('invoice_paid'), zero mock sends, attempt_count preserved, lease cleared, zero further claims
- Void after enqueue -> suppressed ('invoice_void'), zero mock sends, attempt_count preserved, lease cleared, zero further claims
- Paid before retry -> attempt 1 fails, invoice becomes paid, attempt 2 suppressed with zero new mock sends
- Void before retry -> attempt 1 fails, invoice becomes void, attempt 2 suppressed with zero new mock sends
- Paid before lease reclaim -> expired lease reclaimed, invoice reloaded, suppressed with zero mock sends
- Visible suppression history via GET /delivery-jobs/{job_id}
- Stale-claim rejection (wrong token, expired lease, missing started attempt -> atomic rollback)
- Eligible control (issued unpaid/partial reminders sent) & ordinary delivery regression

Run against disposable PostgreSQL port 55432:
    DATABASE_URL=postgresql+psycopg2://invoice_app:<pw>@127.0.0.1:55432/invoice_tracker \
        python -m pytest tests/test_t312_reminder_worker.py -v
"""

import hashlib
import json
import sys
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import settings
from app.core.database import get_db
from app.core.security import SESSION_COOKIE_NAME, hash_password
from app.main import app
from app.models.core import Customer, Invoice, Membership, User, Workspace
from app.models.delivery_jobs import (
    DeliveryAttemptStatus,
    DeliveryJob,
    DeliveryJobAttempt,
    DeliveryStatus,
)
from app.services.delivery_worker import (
    MockTransport,
    _start_attempt,
    _suppress_attempt,
    _utc_now,
    process_delivery_jobs,
)

TRUSTED_ORIGIN = {"Origin": "http://localhost:3000"}


@pytest.fixture(scope="module")
def db_engine():
    """Verify disposable PostgreSQL identity on port 55432 at revision t312a1b2c3d4."""
    engine = create_engine(settings.database_url, connect_args={"connect_timeout": 5})
    assert engine.url.port == 55432, f"Expected port 55432, got {engine.url.port}"
    with engine.connect() as conn:
        db_name, db_user, srv_port = conn.execute(
            text("SELECT current_database(), current_user, inet_server_port()")
        ).fetchone()
        assert db_name == "invoice_tracker"
        assert db_user == "invoice_app"
        assert srv_port == 55432
        version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
        assert version == "t312a1b2c3d4", f"Expected t312a1b2c3d4, got {version}"
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def test_session(db_engine):
    """Per-test PostgreSQL session wrapped in a rolled-back transaction."""
    connection = db_engine.connect()
    outer_tx = connection.begin()
    session = sessionmaker(bind=connection, autoflush=False, autocommit=False)()
    session.begin_nested()
    original_commit = session.commit
    session.commit = lambda: session.flush()  # type: ignore[method-assign]

    try:
        yield session
    finally:
        session.commit = original_commit  # type: ignore[method-assign]
        session.close()
        outer_tx.rollback()
        connection.close()


@pytest.fixture()
def client(test_session: Session):
    """FastAPI TestClient backed by test_session."""
    def _override_get_db():
        yield test_session

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app, headers=TRUSTED_ORIGIN) as tc:
        yield tc
    app.dependency_overrides.clear()


def _seed_workspace(db: Session) -> tuple[Workspace, User, Customer]:
    suffix = uuid.uuid4().hex[:8]
    user = User(
        email=f"t312w-{suffix}@acme.in",
        full_name="Worker Test Owner",
        password_hash=hash_password("StrongPass!123"),
        is_active=True,
    )
    ws = Workspace(name=f"T3.12 Worker WS {suffix}")
    db.add_all([user, ws])
    db.flush()

    db.add(
        Membership(
            workspace_id=ws.id,
            user_id=user.id,
            role="owner",
            status="active",
        )
    )
    customer = Customer(
        workspace_id=ws.id,
        name="Worker Customer",
        email=f"cust-{suffix}@client.in",
    )
    db.add(customer)
    db.flush()
    return ws, user, customer


def _seed_invoice(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    customer_id: uuid.UUID,
    lifecycle_status: str = "issued",
    payment_status: str = "unpaid",
) -> Invoice:
    inv = Invoice(
        workspace_id=workspace_id,
        customer_id=customer_id,
        invoice_number=f"INV-{uuid.uuid4().hex[:8].upper()}",
        financial_year="2026-27",
        lifecycle_status=lifecycle_status,
        payment_status=payment_status,
        issue_date=date(2026, 12, 1),
        due_date=date(2026, 12, 15),
        subtotal_minor=10000,
        tax_total_minor=1800,
        total_minor=11800,
    )
    db.add(inv)
    db.flush()
    return inv


def _create_job(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    entity_id: uuid.UUID,
    purpose: str | None = "reminder",
    next_attempt_at: datetime | None = None,
) -> DeliveryJob:
    canonical: dict = {
        "channel": "email",
        "entity_type": "invoice",
        "entity_id": str(entity_id),
        "payload": {"subject": "Reminder", "amount_due_minor": 11800},
    }
    if purpose is not None:
        canonical["purpose"] = purpose
    payload_hash = hashlib.sha256(
        json.dumps(canonical, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    job = DeliveryJob(
        workspace_id=workspace_id,
        channel="email",
        entity_type="invoice",
        entity_id=entity_id,
        idempotency_key=f"t312w-{uuid.uuid4().hex[:8]}",
        status=DeliveryStatus.queued,
        attempt_count=0,
        next_attempt_at=next_attempt_at or _utc_now(),
        payload_hash=payload_hash,
        request_jsonb=canonical,
    )
    db.add(job)
    db.flush()
    return job


def _get_attempts(db: Session, workspace_id: uuid.UUID, job_id: uuid.UUID) -> list[DeliveryJobAttempt]:
    return list(
        db.scalars(
            select(DeliveryJobAttempt)
            .where(
                DeliveryJobAttempt.workspace_id == workspace_id,
                DeliveryJobAttempt.delivery_job_id == job_id,
            )
            .order_by(DeliveryJobAttempt.attempt_number.asc())
        ).all()
    )


class TestT312ReminderWorker:
    """Focused T3.12 reminder worker tests."""

    @pytest.mark.parametrize(
        ("field", "new_value", "expected_reason"),
        [
            ("payment_status", "paid", "invoice_paid"),
            ("lifecycle_status", "void", "invoice_void"),
        ],
    )
    def test_paid_or_void_after_enqueue_suppresses_with_zero_sends(
        self,
        test_session: Session,
        field: str,
        new_value: str,
        expected_reason: str,
    ):
        ws, _, customer = _seed_workspace(test_session)
        inv = _seed_invoice(test_session, workspace_id=ws.id, customer_id=customer.id)
        job = _create_job(test_session, workspace_id=ws.id, entity_id=inv.id, purpose="reminder")

        # Invoice becomes paid or void after enqueue
        setattr(inv, field, new_value)
        if new_value == "void":
            inv.void_reason = "Voided after enqueue"
            inv.voided_at = _utc_now()
        test_session.flush()

        transport = MockTransport()
        processed = process_delivery_jobs(test_session, transport, max_jobs=1)
        assert processed == 1
        assert len(transport.sent_messages) == 0

        test_session.refresh(job)
        assert job.status == DeliveryStatus.suppressed
        assert job.suppression_reason == expected_reason
        assert job.attempt_count == 1
        assert job.claim_token is None
        assert job.lease_expires_at is None

        attempts = _get_attempts(test_session, ws.id, job.id)
        assert len(attempts) == 1
        assert attempts[0].status == DeliveryAttemptStatus.suppressed
        assert attempts[0].finished_at is not None
        assert attempts[0].error_text == expected_reason

        # Zero further claims or retries
        assert process_delivery_jobs(test_session, transport, max_jobs=5) == 0
        assert len(transport.sent_messages) == 0
        test_session.refresh(job)
        assert job.attempt_count == 1

    @pytest.mark.parametrize(
        ("field", "new_value", "expected_reason"),
        [
            ("payment_status", "paid", "invoice_paid"),
            ("lifecycle_status", "void", "invoice_void"),
        ],
    )
    def test_paid_or_void_before_retry_suppresses_with_zero_new_sends(
        self,
        test_session: Session,
        field: str,
        new_value: str,
        expected_reason: str,
    ):
        ws, _, customer = _seed_workspace(test_session)
        inv = _seed_invoice(test_session, workspace_id=ws.id, customer_id=customer.id)
        job = _create_job(test_session, workspace_id=ws.id, entity_id=inv.id, purpose="reminder")

        # Attempt 1 fails while invoice is still unpaid
        transport = MockTransport()
        transport.fail_next = True
        assert process_delivery_jobs(test_session, transport, max_jobs=1) == 1
        assert len(transport.sent_messages) == 1

        test_session.refresh(job)
        assert job.status == DeliveryStatus.queued
        assert job.attempt_count == 1

        # Invoice becomes paid or void before retry; make retry due now
        setattr(inv, field, new_value)
        if new_value == "void":
            inv.void_reason = "Voided before retry"
            inv.voided_at = _utc_now()
        job.next_attempt_at = _utc_now() - timedelta(seconds=1)
        test_session.flush()

        # Attempt 2 must suppress without calling transport
        assert process_delivery_jobs(test_session, transport, max_jobs=1) == 1
        assert len(transport.sent_messages) == 1  # zero new sends

        test_session.refresh(job)
        assert job.status == DeliveryStatus.suppressed
        assert job.suppression_reason == expected_reason
        assert job.attempt_count == 2
        assert job.claim_token is None
        assert job.lease_expires_at is None

        attempts = _get_attempts(test_session, ws.id, job.id)
        assert len(attempts) == 2
        assert attempts[0].status == DeliveryAttemptStatus.failed
        assert attempts[1].status == DeliveryAttemptStatus.suppressed
        assert attempts[1].finished_at is not None
        assert attempts[1].error_text == expected_reason

        # Zero further claims
        assert process_delivery_jobs(test_session, transport, max_jobs=5) == 0
        assert len(transport.sent_messages) == 1

    def test_paid_before_lease_reclaim_suppresses_with_zero_sends(
        self, test_session: Session
    ):
        ws, _, customer = _seed_workspace(test_session)
        inv = _seed_invoice(test_session, workspace_id=ws.id, customer_id=customer.id)
        job = _create_job(test_session, workspace_id=ws.id, entity_id=inv.id, purpose="reminder")

        # Simulate crashed worker with expired lease on attempt 1
        expired_at = _utc_now() - timedelta(minutes=2)
        job.status = DeliveryStatus.processing
        job.attempt_count = 1
        job.claim_token = uuid.uuid4()
        job.lease_expires_at = expired_at
        test_session.add(
            DeliveryJobAttempt(
                workspace_id=ws.id,
                delivery_job_id=job.id,
                attempt_number=1,
                started_at=expired_at - timedelta(minutes=5),
                status=DeliveryAttemptStatus.started,
            )
        )
        inv.payment_status = "paid"
        test_session.flush()

        transport = MockTransport()
        assert process_delivery_jobs(test_session, transport, max_jobs=1) == 1
        assert len(transport.sent_messages) == 0

        test_session.refresh(job)
        assert job.status == DeliveryStatus.suppressed
        assert job.suppression_reason == "invoice_paid"
        assert job.attempt_count == 1
        assert job.claim_token is None
        assert job.lease_expires_at is None

        attempts = _get_attempts(test_session, ws.id, job.id)
        assert len(attempts) == 1
        assert attempts[0].status == DeliveryAttemptStatus.suppressed
        assert attempts[0].finished_at is not None
        assert attempts[0].error_text == "invoice_paid"

    def test_visible_suppression_history_via_api(
        self, client: TestClient, test_session: Session
    ):
        ws, user, customer = _seed_workspace(test_session)
        inv = _seed_invoice(test_session, workspace_id=ws.id, customer_id=customer.id)
        job = _create_job(test_session, workspace_id=ws.id, entity_id=inv.id, purpose="reminder")
        inv.payment_status = "paid"
        test_session.flush()

        transport = MockTransport()
        assert process_delivery_jobs(test_session, transport, max_jobs=1) == 1
        assert len(transport.sent_messages) == 0

        login_resp = client.post(
            "/v1/auth/login",
            json={"email": user.email, "password": "StrongPass!123"},
            headers=TRUSTED_ORIGIN,
        )
        assert login_resp.status_code == 200
        client.cookies.set(SESSION_COOKIE_NAME, login_resp.cookies[SESSION_COOKIE_NAME])

        detail_resp = client.get(f"/v1/workspaces/{ws.id}/delivery-jobs/{job.id}")
        assert detail_resp.status_code == 200, detail_resp.text
        data = detail_resp.json()
        assert data["status"] == "suppressed"
        assert data["attempt_count"] == 1
        assert len(data["attempts"]) == 1
        assert data["attempts"][0]["status"] == "suppressed"
        assert data["attempts"][0]["finished_at"] is not None
        assert data["attempts"][0]["error_text"] == "invoice_paid"

    def test_stale_claim_rejection_and_atomic_rollback(
        self, test_session: Session
    ):
        ws, _, customer = _seed_workspace(test_session)
        inv = _seed_invoice(test_session, workspace_id=ws.id, customer_id=customer.id)
        job = _create_job(test_session, workspace_id=ws.id, entity_id=inv.id, purpose="reminder")

        now = _utc_now()
        job = _start_attempt(test_session, job, 1, now)
        valid_token = job.claim_token
        assert valid_token is not None

        # 1. Wrong claim token rejected
        assert _suppress_attempt(test_session, job, uuid.uuid4(), "invoice_paid", now) is False
        test_session.refresh(job)
        assert job.status == DeliveryStatus.processing
        assert job.claim_token == valid_token
        assert job.suppression_reason is None

        # 2. Expired lease rejected
        expired_now = job.lease_expires_at + timedelta(seconds=1)
        assert _suppress_attempt(test_session, job, valid_token, "invoice_paid", expired_now) is False
        test_session.refresh(job)
        assert job.status == DeliveryStatus.processing
        assert job.suppression_reason is None

        # 3. Missing/non-started attempt causes atomic rollback of job update
        attempt = _get_attempts(test_session, ws.id, job.id)[0]
        attempt.status = DeliveryAttemptStatus.failed
        test_session.flush()
        assert _suppress_attempt(test_session, job, valid_token, "invoice_paid", now) is False
        test_session.refresh(job)
        assert job.status == DeliveryStatus.processing
        assert job.suppression_reason is None
        assert job.claim_token == valid_token
        assert job.lease_expires_at is not None

        # 4. Restore started attempt and verify valid suppression succeeds atomically
        attempt.status = DeliveryAttemptStatus.started
        test_session.flush()
        assert _suppress_attempt(test_session, job, valid_token, "invoice_paid", now) is True
        test_session.refresh(job)
        test_session.refresh(attempt)
        assert job.status == DeliveryStatus.suppressed
        assert job.suppression_reason == "invoice_paid"
        assert job.claim_token is None
        assert job.lease_expires_at is None
        assert job.attempt_count == 1
        assert attempt.status == DeliveryAttemptStatus.suppressed
        assert attempt.finished_at is not None
        assert attempt.error_text == "invoice_paid"

    @pytest.mark.parametrize("payment_status", ["unpaid", "partial"])
    def test_eligible_reminder_control_and_ordinary_delivery_preserved(
        self, test_session: Session, payment_status: str
    ):
        ws, _, customer = _seed_workspace(test_session)
        inv = _seed_invoice(
            test_session,
            workspace_id=ws.id,
            customer_id=customer.id,
            lifecycle_status="issued",
            payment_status=payment_status,
        )
        rem_job = _create_job(test_session, workspace_id=ws.id, entity_id=inv.id, purpose="reminder")
        ord_job = _create_job(test_session, workspace_id=ws.id, entity_id=uuid.uuid4(), purpose=None)

        transport = MockTransport()
        processed = process_delivery_jobs(test_session, transport, max_jobs=5)
        assert processed == 2
        assert len(transport.sent_messages) == 2

        test_session.refresh(rem_job)
        test_session.refresh(ord_job)
        assert rem_job.status == DeliveryStatus.sent
        assert rem_job.suppression_reason is None
        assert ord_job.status == DeliveryStatus.sent
        assert ord_job.suppression_reason is None

        rem_attempts = _get_attempts(test_session, ws.id, rem_job.id)
        ord_attempts = _get_attempts(test_session, ws.id, ord_job.id)
        assert len(rem_attempts) == 1 and rem_attempts[0].status == DeliveryAttemptStatus.succeeded
        assert len(ord_attempts) == 1 and ord_attempts[0].status == DeliveryAttemptStatus.succeeded
