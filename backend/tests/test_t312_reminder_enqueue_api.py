"""T3.12: Reminder enqueue API — focused API tests.

Tests cover:
- Unpaid issued invoice -> 201 queued, request_jsonb persists purpose='reminder'
- Partial issued invoice -> 201 queued, request_jsonb persists purpose='reminder'
- Paid issued invoice -> 422 with zero job writes
- Void invoice -> 422 with zero job writes
- Draft invoice -> 422 with zero job writes
- Missing invoice -> 404 with zero job writes
- Cross-workspace invoice (workspace isolation) -> 404 with zero job writes
- Idempotent replay -> 200 with same job_id (even after invoice becomes paid)
- Changed-purpose conflict -> 409 (reminder -> omitted, reminder -> other)
- Ordinary delivery regression (no purpose, arbitrary entity_id) -> 201, replay 200, purpose conflict 409

Run against disposable PostgreSQL port 55432:
    DATABASE_URL=postgresql+psycopg2://invoice_app:<pw>@127.0.0.1:55432/invoice_tracker \
        python -m pytest tests/test_t312_reminder_enqueue_api.py -v
"""

import sys
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session, sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import settings
from app.core.database import get_db
from app.core.security import SESSION_COOKIE_NAME, hash_password
from app.main import app
from app.models.core import Customer, Invoice, Membership, User, Workspace
from app.models.delivery_jobs import DeliveryJob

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
def db_session(db_engine):
    """Provide a PostgreSQL session wrapped in a rolled-back transaction."""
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
def client(db_session: Session):
    """FastAPI TestClient with dependency override for db_session."""
    def _override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app, headers=TRUSTED_ORIGIN) as tc:
        yield tc
    app.dependency_overrides.clear()


def _seed_workspace_owner(db: Session, label: str) -> tuple[Workspace, User, Customer]:
    suffix = uuid.uuid4().hex[:8]
    user = User(
        email=f"t312-{label}-{suffix}@acme.in",
        full_name=f"Owner {label}",
        password_hash=hash_password("StrongPass!123"),
        is_active=True,
    )
    ws = Workspace(name=f"T3.12 {label} {suffix}")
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
        name=f"Customer {label}",
        email=f"cust-{label}-{suffix}@client.in",
    )
    db.add(customer)
    db.flush()
    return ws, user, customer


def _login(client: TestClient, email: str) -> str:
    resp = client.post(
        "/v1/auth/login",
        json={"email": email, "password": "StrongPass!123"},
        headers=TRUSTED_ORIGIN,
    )
    assert resp.status_code == 200, resp.text
    cookie = resp.cookies.get(SESSION_COOKIE_NAME)
    assert cookie
    return cookie


def _seed_invoice(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    customer_id: uuid.UUID,
    lifecycle_status: str,
    payment_status: str,
) -> Invoice:
    is_draft = lifecycle_status == "draft"
    inv = Invoice(
        workspace_id=workspace_id,
        customer_id=customer_id,
        invoice_number=None if is_draft else f"INV-{uuid.uuid4().hex[:8].upper()}",
        financial_year=None if is_draft else "2026-27",
        lifecycle_status=lifecycle_status,
        payment_status=payment_status,
        issue_date=None if is_draft else date(2026, 12, 1),
        due_date=None if is_draft else date(2026, 12, 15),
        subtotal_minor=10000,
        tax_total_minor=1800,
        total_minor=11800,
        void_reason="Cancelled" if lifecycle_status == "void" else None,
        voided_at=datetime.now(timezone.utc) if lifecycle_status == "void" else None,
    )
    db.add(inv)
    db.flush()
    return inv


def _job_count(db: Session, workspace_id: uuid.UUID) -> int:
    return int(
        db.scalar(
            select(func.count(DeliveryJob.id)).where(
                DeliveryJob.workspace_id == workspace_id
            )
        )
        or 0
    )


def _enqueue_payload(entity_id: uuid.UUID, *, purpose: str | None = "reminder", subject: str = "Payment reminder") -> dict:
    body: dict = {
        "channel": "email",
        "entity_type": "invoice",
        "entity_id": str(entity_id),
        "payload": {"subject": subject, "amount_due_minor": 11800},
    }
    if purpose is not None:
        body["purpose"] = purpose
    return body


class TestT312ReminderEnqueueAPI:
    """Focused T3.12 reminder enqueue API tests."""

    @pytest.mark.parametrize("payment_status", ["unpaid", "partial"])
    def test_reminder_allows_issued_unpaid_or_partial(
        self, client: TestClient, db_session: Session, payment_status: str
    ):
        ws, user, customer = _seed_workspace_owner(db_session, f"ok-{payment_status}")
        inv = _seed_invoice(
            db_session,
            workspace_id=ws.id,
            customer_id=customer.id,
            lifecycle_status="issued",
            payment_status=payment_status,
        )
        cookie = _login(client, user.email)
        client.cookies.set(SESSION_COOKIE_NAME, cookie)

        idem_key = f"rem-{payment_status}-{uuid.uuid4().hex[:8]}"
        resp = client.post(
            f"/v1/workspaces/{ws.id}/delivery-jobs",
            json=_enqueue_payload(inv.id, purpose="reminder"),
            headers={"Idempotency-Key": idem_key},
        )
        assert resp.status_code == 201, resp.text
        data = resp.json()
        assert data["status"] == "queued"
        assert data["attempt_count"] == 0

        job = db_session.get(DeliveryJob, uuid.UUID(data["job_id"]))
        assert job is not None
        assert job.workspace_id == ws.id
        assert job.entity_id == inv.id
        assert job.request_jsonb is not None
        assert job.request_jsonb.get("purpose") == "reminder"
        assert job.payload_hash != ""

    @pytest.mark.parametrize(
        ("lifecycle_status", "payment_status"),
        [
            ("issued", "paid"),
            ("void", "unpaid"),
            ("draft", "unpaid"),
        ],
    )
    def test_reminder_rejects_paid_void_draft_with_422_and_zero_writes(
        self,
        client: TestClient,
        db_session: Session,
        lifecycle_status: str,
        payment_status: str,
    ):
        ws, user, customer = _seed_workspace_owner(db_session, f"rej-{lifecycle_status}-{payment_status}")
        inv = _seed_invoice(
            db_session,
            workspace_id=ws.id,
            customer_id=customer.id,
            lifecycle_status=lifecycle_status,
            payment_status=payment_status,
        )
        cookie = _login(client, user.email)
        client.cookies.set(SESSION_COOKIE_NAME, cookie)

        assert _job_count(db_session, ws.id) == 0
        resp = client.post(
            f"/v1/workspaces/{ws.id}/delivery-jobs",
            json=_enqueue_payload(inv.id, purpose="reminder"),
            headers={"Idempotency-Key": f"rej-{uuid.uuid4().hex[:8]}"},
        )
        assert resp.status_code == 422, resp.text
        assert _job_count(db_session, ws.id) == 0

    def test_reminder_missing_and_cross_workspace_invoice_return_404_zero_writes(
        self, client: TestClient, db_session: Session
    ):
        ws_a, user_a, _ = _seed_workspace_owner(db_session, "ws-a")
        ws_b, _, customer_b = _seed_workspace_owner(db_session, "ws-b")
        inv_b = _seed_invoice(
            db_session,
            workspace_id=ws_b.id,
            customer_id=customer_b.id,
            lifecycle_status="issued",
            payment_status="unpaid",
        )

        cookie_a = _login(client, user_a.email)
        client.cookies.set(SESSION_COOKIE_NAME, cookie_a)

        # Missing invoice in ws_a
        resp_missing = client.post(
            f"/v1/workspaces/{ws_a.id}/delivery-jobs",
            json=_enqueue_payload(uuid.uuid4(), purpose="reminder"),
            headers={"Idempotency-Key": f"missing-{uuid.uuid4().hex[:8]}"},
        )
        assert resp_missing.status_code == 404, resp_missing.text
        assert _job_count(db_session, ws_a.id) == 0

        # Cross-workspace invoice owned by ws_b, requested from ws_a
        resp_cross = client.post(
            f"/v1/workspaces/{ws_a.id}/delivery-jobs",
            json=_enqueue_payload(inv_b.id, purpose="reminder"),
            headers={"Idempotency-Key": f"cross-{uuid.uuid4().hex[:8]}"},
        )
        assert resp_cross.status_code == 404, resp_cross.text
        assert _job_count(db_session, ws_a.id) == 0
        assert _job_count(db_session, ws_b.id) == 0

    def test_reminder_idempotent_replay_and_changed_purpose_conflict(
        self, client: TestClient, db_session: Session
    ):
        ws, user, customer = _seed_workspace_owner(db_session, "idem")
        inv = _seed_invoice(
            db_session,
            workspace_id=ws.id,
            customer_id=customer.id,
            lifecycle_status="issued",
            payment_status="unpaid",
        )
        cookie = _login(client, user.email)
        client.cookies.set(SESSION_COOKIE_NAME, cookie)

        idem_key = f"rem-idem-{uuid.uuid4().hex[:8]}"
        body_reminder = _enqueue_payload(inv.id, purpose="reminder")

        # Initial enqueue -> 201
        r1 = client.post(
            f"/v1/workspaces/{ws.id}/delivery-jobs",
            json=body_reminder,
            headers={"Idempotency-Key": idem_key},
        )
        assert r1.status_code == 201, r1.text
        job_id = r1.json()["job_id"]

        # Exact replay -> 200 with same job_id
        r2 = client.post(
            f"/v1/workspaces/{ws.id}/delivery-jobs",
            json=body_reminder,
            headers={"Idempotency-Key": idem_key},
        )
        assert r2.status_code == 200, r2.text
        assert r2.json()["job_id"] == job_id

        # Replay remains 200 even if invoice becomes paid later
        inv.payment_status = "paid"
        db_session.flush()
        r3 = client.post(
            f"/v1/workspaces/{ws.id}/delivery-jobs",
            json=body_reminder,
            headers={"Idempotency-Key": idem_key},
        )
        assert r3.status_code == 200, r3.text
        assert r3.json()["job_id"] == job_id

        # Changed purpose (omitted vs 'reminder') -> 409
        r4 = client.post(
            f"/v1/workspaces/{ws.id}/delivery-jobs",
            json=_enqueue_payload(inv.id, purpose=None),
            headers={"Idempotency-Key": idem_key},
        )
        assert r4.status_code == 409, r4.text

        # Changed purpose ('statement' vs 'reminder') -> 409
        r5 = client.post(
            f"/v1/workspaces/{ws.id}/delivery-jobs",
            json=_enqueue_payload(inv.id, purpose="statement"),
            headers={"Idempotency-Key": idem_key},
        )
        assert r5.status_code == 409, r5.text
        assert _job_count(db_session, ws.id) == 1

    def test_ordinary_delivery_regression(
        self, client: TestClient, db_session: Session
    ):
        ws, user, _ = _seed_workspace_owner(db_session, "ordinary")
        cookie = _login(client, user.email)
        client.cookies.set(SESSION_COOKIE_NAME, cookie)

        idem_key = f"ord-{uuid.uuid4().hex[:8]}"
        arbitrary_entity_id = uuid.uuid4()
        body_ordinary = _enqueue_payload(arbitrary_entity_id, purpose=None, subject="Invoice issued")

        r1 = client.post(
            f"/v1/workspaces/{ws.id}/delivery-jobs",
            json=body_ordinary,
            headers={"Idempotency-Key": idem_key},
        )
        assert r1.status_code == 201, r1.text
        job_id = r1.json()["job_id"]

        job = db_session.get(DeliveryJob, uuid.UUID(job_id))
        assert job is not None
        assert job.request_jsonb is not None
        assert "purpose" not in job.request_jsonb

        r2 = client.post(
            f"/v1/workspaces/{ws.id}/delivery-jobs",
            json=body_ordinary,
            headers={"Idempotency-Key": idem_key},
        )
        assert r2.status_code == 200, r2.text
        assert r2.json()["job_id"] == job_id

        # Reusing ordinary key with purpose='reminder' -> 409 conflict
        r3 = client.post(
            f"/v1/workspaces/{ws.id}/delivery-jobs",
            json=_enqueue_payload(arbitrary_entity_id, purpose="reminder", subject="Invoice issued"),
            headers={"Idempotency-Key": idem_key},
        )
        assert r3.status_code == 409, r3.text
        assert _job_count(db_session, ws.id) == 1
