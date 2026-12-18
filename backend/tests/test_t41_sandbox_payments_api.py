"""T4.1: in-house sandbox payments - focused API tests.

Run once against disposable PostgreSQL port 55432 at head t41a1b2c3d4e:
    DATABASE_URL=postgresql+psycopg2://invoice_app:<pw>@127.0.0.1:55432/invoice_tracker \
        python -m pytest tests/test_t41_sandbox_payments_api.py -v

Covers:
- schema objects at revision t41a1b2c3d4e (sandbox_payments, gateway_events,
  receipts.gateway_payment_id and their uniqueness indexes);
- authorization, trusted-origin and payment-workspace checks before any
  gateway-event lookup;
- sandbox-disabled gate for simulation and portal pay;
- portal pay initiation, replay, stale-pending replacement and paid denial;
- simulated success/failure persistence, gateway receipt + allocation creation;
- replay of a matching stored result before invoice/period state rechecks,
  including replay after invoice void, period close and period reopen;
- generic 409 for conflicting event IDs (outcome, payment or workspace mismatch);
- newly rejected success (inconsistent invoice, closed period, stale balance)
  atomically committing the superseded payment + stored 409/422 result with
  zero receipt/allocation writes;
- real-transaction rejection persistence;
- barrier-synchronized concurrent success (same event ID and distinct event IDs)
  yielding exactly one gateway receipt and one active allocation.
"""

import sys
import threading
import uuid
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, func, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import settings
from app.core.database import get_db
from app.core.portal_tokens import hash_portal_token
from app.core.security import SESSION_COOKIE_NAME, hash_password
from app.domain.periods import workspace_day
from app.main import app
from app.models.base import utc_now
from app.models.core import (
    AuditEvent,
    ClosedPeriod,
    Customer,
    GatewayEvent,
    Invoice,
    Membership,
    PaymentAllocation,
    Receipt,
    SandboxPayment,
    User,
    Workspace,
)

TRUSTED_ORIGIN = {"Origin": "http://localhost:3000"}
UNTRUSTED_ORIGIN = {"Origin": "https://evil.example"}
PASSWORD = "StrongPass!123"


@pytest.fixture(scope="module")
def db_engine():
    """Fail-closed guard: disposable DB identity and T4.1 Alembic head."""
    parsed = make_url(settings.database_url)
    safe_url = parsed.render_as_string(hide_password=True)
    assert parsed.port == 55432, f"Expected port 55432 for {safe_url!r}, got {parsed.port}"
    assert parsed.database == "invoice_tracker", f"Unexpected database in {safe_url!r}"
    assert parsed.username == "invoice_app", f"Unexpected user in {safe_url!r}"

    engine = create_engine(settings.database_url, connect_args={"connect_timeout": 5})
    with engine.connect() as conn:
        db_name, db_user, srv_port = conn.execute(
            text("SELECT current_database(), current_user, inet_server_port()")
        ).fetchone()
        assert (db_name, db_user, srv_port) == (
            "invoice_tracker",
            "invoice_app",
            55432,
        ), f"Unexpected live DB identity {(db_name, db_user, srv_port)!r}"
        revs = [
            row[0]
            for row in conn.execute(
                text("SELECT version_num FROM alembic_version")
            ).fetchall()
        ]
        assert revs == ["t46a1b2c3d4e"], f"Expected ['t46a1b2c3d4e'], got {revs!r}"
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def db_session(db_engine):
    """Per-test PostgreSQL session wrapped in a rolled-back outer transaction."""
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
    """FastAPI TestClient backed by the rolled-back db_session."""

    def _override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app, headers=TRUSTED_ORIGIN) as tc:
        yield tc
    app.dependency_overrides.clear()


@pytest.fixture()
def real_factory(db_engine):
    """Real-commit session factory for atomicity/concurrency tests."""
    return sessionmaker(bind=db_engine, autocommit=False, autoflush=False)


def _install_real_db_override(factory) -> None:
    def _override_get_db():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db


def _cleanup_real_workspace(factory, workspace_ids, user_ids) -> None:
    with factory() as cleanup_db:
        for ws_id in workspace_ids:
            cleanup_db.execute(delete(Workspace).where(Workspace.id == ws_id))
        if user_ids:
            cleanup_db.execute(delete(User).where(User.id.in_(user_ids)))
        cleanup_db.commit()


def _seed_member(db: Session, workspace_id: uuid.UUID, label: str, role: str) -> User:
    suffix = uuid.uuid4().hex[:8]
    user = User(
        email=f"t41-{label}-{suffix}@acme.in",
        full_name=f"T4.1 {label}",
        password_hash=hash_password(PASSWORD),
        is_active=True,
    )
    db.add(user)
    db.flush()
    db.add(
        Membership(
            workspace_id=workspace_id,
            user_id=user.id,
            role=role,
            status="active",
        )
    )
    db.flush()
    return user


def _seed_workspace_owner(
    db: Session, label: str
) -> tuple[Workspace, User, Customer]:
    suffix = uuid.uuid4().hex[:8]
    ws = Workspace(name=f"T4.1 {label} {suffix}", timezone="Asia/Kolkata", base_currency="INR")
    db.add(ws)
    db.flush()
    owner = _seed_member(db, ws.id, f"owner-{label}", "owner")
    customer = Customer(
        workspace_id=ws.id,
        name=f"Customer {label}",
        email=f"cust-{label}-{suffix}@client.in",
    )
    db.add(customer)
    db.flush()
    return ws, owner, customer


def _seed_invoice(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    customer_id: uuid.UUID,
    total_minor: int = 11800,
    lifecycle_status: str = "issued",
    payment_status: str = "unpaid",
    is_opening_balance: bool = False,
    opening_balance_effective_date: date | None = None,
    portal_token: str | None = None,
    portal_token_expires_at=None,
) -> Invoice:
    issued = lifecycle_status != "draft"
    inv = Invoice(
        workspace_id=workspace_id,
        customer_id=customer_id,
        invoice_number=f"INV-{uuid.uuid4().hex[:8].upper()}" if issued else None,
        financial_year="2026-27" if issued else None,
        lifecycle_status=lifecycle_status,
        payment_status=payment_status,
        issue_date=date(2026, 12, 1) if issued else None,
        due_date=date(2026, 12, 15) if issued else None,
        currency_code="INR",
        subtotal_minor=total_minor,
        tax_total_minor=0,
        total_minor=total_minor,
        void_reason="Voided for T4.1 test" if lifecycle_status == "void" else None,
        voided_at=utc_now() if lifecycle_status == "void" else None,
        is_opening_balance=is_opening_balance,
        opening_balance_effective_date=opening_balance_effective_date,
        portal_token_hash=hash_portal_token(portal_token) if portal_token else None,
        portal_token_expires_at=portal_token_expires_at,
    )
    db.add(inv)
    db.flush()
    return inv


def _seed_payment(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    invoice_id: uuid.UUID,
    amount_minor: int,
    currency_code: str = "INR",
    status: str = "pending",
) -> SandboxPayment:
    payment = SandboxPayment(
        workspace_id=workspace_id,
        invoice_id=invoice_id,
        amount_minor=amount_minor,
        currency_code=currency_code,
        status=status,
    )
    db.add(payment)
    db.flush()
    return payment


def _add_manual_allocation(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    customer_id: uuid.UUID,
    invoice_id: uuid.UUID,
    amount_minor: int,
) -> tuple[Receipt, PaymentAllocation]:
    receipt = Receipt(
        workspace_id=workspace_id,
        customer_id=customer_id,
        source_type="manual",
        receipt_date=date(2026, 12, 10),
        currency_code="INR",
        amount_minor=amount_minor,
        reference="manual-partial",
        status="confirmed",
        version=1,
    )
    db.add(receipt)
    db.flush()
    allocation = PaymentAllocation(
        workspace_id=workspace_id,
        receipt_id=receipt.id,
        invoice_id=invoice_id,
        amount_minor=amount_minor,
        allocated_at=utc_now(),
        status="active",
        version=1,
    )
    db.add(allocation)
    db.flush()
    return receipt, allocation


def _login(client: TestClient, email: str) -> str:
    res = client.post(
        "/v1/auth/login",
        json={"email": email, "password": PASSWORD},
        headers=TRUSTED_ORIGIN,
    )
    assert res.status_code == 200, res.text
    cookie = res.cookies.get(SESSION_COOKIE_NAME)
    assert cookie, "login did not return a session cookie"
    return cookie


def _use_cookie(client: TestClient, cookie: str) -> None:
    client.cookies.clear()
    client.cookies.set(SESSION_COOKIE_NAME, cookie)


def _simulate(
    client: TestClient,
    workspace_id: uuid.UUID,
    payment_id: uuid.UUID,
    payload: dict,
    *,
    origin: dict | None = None,
):
    return client.post(
        f"/v1/workspaces/{workspace_id}/sandbox-payments/{payment_id}/simulate",
        json=payload,
        headers=origin or TRUSTED_ORIGIN,
    )


def _count(db: Session, model, *conditions) -> int:
    return int(
        db.scalar(select(func.count()).select_from(model).where(*conditions)) or 0
    )


def _seed_real_setup(
    factory,
    label: str,
    *,
    total_minor: int = 11800,
    partial_minor: int = 0,
) -> dict:
    """Seed one committed workspace/user/customer/issued invoice/pending payment."""
    suffix = uuid.uuid4().hex[:8]
    ws_id = uuid.uuid4()
    user_id = uuid.uuid4()
    cust_id = uuid.uuid4()
    inv_id = uuid.uuid4()
    pay_id = uuid.uuid4()
    email = f"t41-real-{label}-{suffix}@acme.in"

    with factory() as db:
        db.add(
            Workspace(
                id=ws_id,
                name=f"T4.1 Real {label} {suffix}",
                timezone="Asia/Kolkata",
                base_currency="INR",
            )
        )
        db.add(
            User(
                id=user_id,
                email=email,
                full_name=f"T4.1 Real {label}",
                password_hash=hash_password(PASSWORD),
                is_active=True,
            )
        )
        db.flush()
        db.add(
            Membership(
                workspace_id=ws_id,
                user_id=user_id,
                role="owner",
                status="active",
            )
        )
        db.add(
            Customer(
                id=cust_id,
                workspace_id=ws_id,
                name=f"Real Customer {label}",
                email=f"t41-real-cust-{label}-{suffix}@client.in",
            )
        )
        db.flush()
        db.add(
            Invoice(
                id=inv_id,
                workspace_id=ws_id,
                customer_id=cust_id,
                invoice_number=f"INV-T41-{uuid.uuid4().hex[:8].upper()}",
                financial_year="2026-27",
                lifecycle_status="issued",
                payment_status="unpaid",
                issue_date=date(2026, 12, 1),
                due_date=date(2026, 12, 15),
                currency_code="INR",
                subtotal_minor=total_minor,
                tax_total_minor=0,
                total_minor=total_minor,
            )
        )
        db.flush()
        db.add(
            SandboxPayment(
                id=pay_id,
                workspace_id=ws_id,
                invoice_id=inv_id,
                amount_minor=total_minor,
                currency_code="INR",
                status="pending",
            )
        )
        if partial_minor:
            receipt = Receipt(
                workspace_id=ws_id,
                customer_id=cust_id,
                source_type="manual",
                receipt_date=date(2026, 12, 10),
                currency_code="INR",
                amount_minor=partial_minor,
                reference="real-partial",
                status="confirmed",
                version=1,
            )
            db.add(receipt)
            db.flush()
            db.add(
                PaymentAllocation(
                    workspace_id=ws_id,
                    receipt_id=receipt.id,
                    invoice_id=inv_id,
                    amount_minor=partial_minor,
                    allocated_at=utc_now(),
                    status="active",
                    version=1,
                )
            )
        db.commit()

    return {
        "workspace_id": ws_id,
        "user_id": user_id,
        "customer_id": cust_id,
        "invoice_id": inv_id,
        "payment_id": pay_id,
        "email": email,
    }


# ---------------------------------------------------------------------------
# Schema / authorization / gate tests
# ---------------------------------------------------------------------------


def test_t41_schema_objects_exist(db_session: Session):
    inspector = inspect(db_session.get_bind())
    tables = set(inspector.get_table_names())
    assert {"sandbox_payments", "gateway_events"} <= tables

    receipt_columns = {c["name"] for c in inspector.get_columns("receipts")}
    assert "gateway_payment_id" in receipt_columns

    sp_indexes = {
        idx["name"]: idx for idx in inspector.get_indexes("sandbox_payments")
    }
    assert sp_indexes["uq_sandbox_payments_pending_invoice"]["unique"] is True

    ge_unique = {
        uc["name"] for uc in inspector.get_unique_constraints("gateway_events")
    }
    assert "uq_gateway_events_provider_event" in ge_unique

    receipt_indexes = {idx["name"]: idx for idx in inspector.get_indexes("receipts")}
    assert receipt_indexes["uq_receipts_ws_gateway_payment"]["unique"] is True


def test_authorization_and_payment_workspace_checked_before_event_lookup(
    client: TestClient, db_session: Session
):
    ws, owner, customer = _seed_workspace_owner(db_session, "auth-ws1")
    inv = _seed_invoice(
        db_session, workspace_id=ws.id, customer_id=customer.id, total_minor=11800
    )
    payment = _seed_payment(
        db_session, workspace_id=ws.id, invoice_id=inv.id, amount_minor=11800
    )
    auditor = _seed_member(db_session, ws.id, "auditor", "auditor")

    other_ws, other_owner, other_customer = _seed_workspace_owner(
        db_session, "auth-ws2"
    )
    other_inv = _seed_invoice(
        db_session,
        workspace_id=other_ws.id,
        customer_id=other_customer.id,
        total_minor=11800,
    )
    other_payment = _seed_payment(
        db_session, workspace_id=other_ws.id, invoice_id=other_inv.id, amount_minor=11800
    )

    event_id = f"evt-auth-{uuid.uuid4().hex[:8]}"
    stored_body = {"detail": {"code": "STORED_PRIOR", "message": "stored event"}}
    db_session.add(
        GatewayEvent(
            workspace_id=ws.id,
            provider="sandbox",
            provider_event_id=event_id,
            sandbox_payment_id=payment.id,
            outcome="success",
            result_status=200,
            result_body=stored_body,
            processed_at=utc_now(),
        )
    )
    db_session.flush()
    payload = {"event_id": event_id, "outcome": "success"}

    # 1. Unauthenticated -> 401 before event lookup.
    client.cookies.clear()
    r_unauth = _simulate(client, ws.id, payment.id, payload)
    assert r_unauth.status_code == 401, r_unauth.text

    # 2. Missing/untrusted origin -> 403 before event lookup.
    owner_cookie = _login(client, owner.email)
    _use_cookie(client, owner_cookie)
    r_untrusted = _simulate(
        client, ws.id, payment.id, payload, origin=UNTRUSTED_ORIGIN
    )
    assert r_untrusted.status_code == 403, r_untrusted.text

    # 3. Authenticated but lacking reconciliation:write -> 403, not replay/conflict.
    auditor_cookie = _login(client, auditor.email)
    _use_cookie(client, auditor_cookie)
    r_auditor = _simulate(client, ws.id, payment.id, payload)
    assert r_auditor.status_code == 403, r_auditor.text

    # 4. Authenticated owner of another workspace -> 403 for target path.
    other_cookie = _login(client, other_owner.email)
    _use_cookie(client, other_cookie)
    r_nonmember = _simulate(client, ws.id, payment.id, payload)
    assert r_nonmember.status_code == 403, r_nonmember.text

    # 5. Payment workspace checked BEFORE gateway-event lookup: payment belongs
    #    to another workspace while event_id already exists in caller workspace.
    #    A lookup-first implementation would return 409 (conflict), not 404.
    _use_cookie(client, owner_cookie)
    r_cross_payment = _simulate(client, ws.id, other_payment.id, payload)
    assert r_cross_payment.status_code == 404, r_cross_payment.text
    assert "not found" in r_cross_payment.text.lower()

    db_session.expire_all()
    assert _count(db_session, GatewayEvent, GatewayEvent.workspace_id == ws.id) == 1
    assert (
        _count(db_session, GatewayEvent, GatewayEvent.workspace_id == other_ws.id)
        == 0
    )
    existing = db_session.scalar(
        select(GatewayEvent).where(GatewayEvent.provider_event_id == event_id)
    )
    assert existing is not None and existing.result_body == stored_body
    assert db_session.get(SandboxPayment, payment.id).status == "pending"
    assert db_session.get(SandboxPayment, other_payment.id).status == "pending"
    assert _count(db_session, AuditEvent, AuditEvent.workspace_id == ws.id) == 0


def test_sandbox_disabled_blocks_simulate_and_portal_pay(
    client: TestClient, db_session: Session, monkeypatch
):
    ws, owner, customer = _seed_workspace_owner(db_session, "disabled")
    inv = _seed_invoice(
        db_session, workspace_id=ws.id, customer_id=customer.id, total_minor=11800
    )
    payment = _seed_payment(
        db_session, workspace_id=ws.id, invoice_id=inv.id, amount_minor=11800
    )
    token = f"tok-disabled-{uuid.uuid4().hex}"
    inv_portal = _seed_invoice(
        db_session,
        workspace_id=ws.id,
        customer_id=customer.id,
        total_minor=11800,
        portal_token=token,
        portal_token_expires_at=utc_now() + timedelta(hours=2),
    )

    monkeypatch.setattr(settings, "payment_provider", "razorpay")

    owner_cookie = _login(client, owner.email)
    _use_cookie(client, owner_cookie)
    r_sim = _simulate(
        client,
        ws.id,
        payment.id,
        {"event_id": f"evt-off-{uuid.uuid4().hex[:8]}", "outcome": "success"},
    )
    assert r_sim.status_code == 403, r_sim.text
    assert r_sim.json()["detail"]["code"] == "SANDBOX_DISABLED"
    assert r_sim.headers.get("cache-control") == "no-store"

    client.cookies.clear()
    r_pay = client.post(f"/v1/portal/invoices/{token}/pay")
    assert r_pay.status_code == 403, r_pay.text
    assert r_pay.json()["detail"]["code"] == "SANDBOX_DISABLED"
    assert r_pay.headers.get("cache-control") == "no-store"

    db_session.expire_all()
    assert _count(db_session, GatewayEvent, GatewayEvent.workspace_id == ws.id) == 0
    # Only the one seeded payment exists; portal pay created zero pending rows.
    assert (
        _count(db_session, SandboxPayment, SandboxPayment.workspace_id == ws.id) == 1
    )
    assert (
        _count(
            db_session,
            SandboxPayment,
            SandboxPayment.workspace_id == ws.id,
            SandboxPayment.invoice_id == inv_portal.id,
        )
        == 0
    )
    assert db_session.get(SandboxPayment, payment.id).status == "pending"
    assert _count(db_session, AuditEvent, AuditEvent.workspace_id == ws.id) == 0


# ---------------------------------------------------------------------------
# Portal pay tests
# ---------------------------------------------------------------------------


def test_portal_pay_creates_pending_payment_then_replays(
    client: TestClient, db_session: Session
):
    ws, owner, customer = _seed_workspace_owner(db_session, "portal-create")
    token = f"tok-pay-{uuid.uuid4().hex}"
    inv = _seed_invoice(
        db_session,
        workspace_id=ws.id,
        customer_id=customer.id,
        total_minor=11800,
        portal_token=token,
        portal_token_expires_at=utc_now() + timedelta(hours=2),
    )

    first = client.post(f"/v1/portal/invoices/{token}/pay")
    assert first.status_code == 201, first.text
    body = first.json()
    assert body["replayed"] is False
    assert body["provider"] == "sandbox"
    assert body["status"] == "pending"
    assert body["invoice_id"] == str(inv.id)
    assert body["amount_minor"] == 11800
    assert body["currency_code"] == "INR"
    assert first.headers.get("cache-control") == "no-store"

    payment_id = uuid.UUID(body["payment_id"])
    db_session.expire_all()
    payment = db_session.get(SandboxPayment, payment_id)
    assert payment is not None
    assert payment.workspace_id == ws.id
    assert payment.invoice_id == inv.id
    assert payment.amount_minor == 11800
    assert payment.currency_code == "INR"
    assert payment.status == "pending"
    assert (
        _count(db_session, SandboxPayment, SandboxPayment.workspace_id == ws.id) == 1
    )
    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "sandbox_payment.initiated",
        )
        == 1
    )

    replay = client.post(f"/v1/portal/invoices/{token}/pay")
    assert replay.status_code == 200, replay.text
    replay_body = replay.json()
    assert replay_body["replayed"] is True
    assert replay_body["payment_id"] == body["payment_id"]
    assert replay_body["status"] == "pending"
    assert replay_body["amount_minor"] == 11800
    assert replay.headers.get("cache-control") == "no-store"

    db_session.expire_all()
    assert (
        _count(db_session, SandboxPayment, SandboxPayment.workspace_id == ws.id) == 1
    )
    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "sandbox_payment.initiated",
        )
        == 1
    )
    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "sandbox_payment.superseded",
        )
        == 0
    )


def test_portal_pay_replaces_stale_pending_payment(
    client: TestClient, db_session: Session
):
    ws, owner, customer = _seed_workspace_owner(db_session, "portal-stale")
    token = f"tok-stale-{uuid.uuid4().hex}"
    inv = _seed_invoice(
        db_session,
        workspace_id=ws.id,
        customer_id=customer.id,
        total_minor=11800,
        portal_token=token,
        portal_token_expires_at=utc_now() + timedelta(hours=2),
    )

    first = client.post(f"/v1/portal/invoices/{token}/pay")
    assert first.status_code == 201, first.text
    old_payment_id = uuid.UUID(first.json()["payment_id"])

    # Outstanding drops from 11800 to 10000 while the old pending payment exists.
    _add_manual_allocation(
        db_session,
        workspace_id=ws.id,
        customer_id=customer.id,
        invoice_id=inv.id,
        amount_minor=1800,
    )

    replacement = client.post(f"/v1/portal/invoices/{token}/pay")
    assert replacement.status_code == 201, replacement.text
    replacement_body = replacement.json()
    assert replacement_body["replayed"] is False
    assert replacement_body["payment_id"] != str(old_payment_id)
    assert replacement_body["amount_minor"] == 10000
    assert replacement_body["currency_code"] == "INR"

    db_session.expire_all()
    old_payment = db_session.get(SandboxPayment, old_payment_id)
    new_payment = db_session.get(
        SandboxPayment, uuid.UUID(replacement_body["payment_id"])
    )
    assert old_payment is not None
    assert old_payment.status == "superseded"
    assert old_payment.supersede_reason == "outstanding_changed"
    assert new_payment is not None
    assert new_payment.status == "pending"
    assert new_payment.amount_minor == 10000
    assert (
        _count(
            db_session,
            SandboxPayment,
            SandboxPayment.workspace_id == ws.id,
            SandboxPayment.invoice_id == inv.id,
            SandboxPayment.status == "pending",
        )
        == 1
    )
    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "sandbox_payment.superseded",
            AuditEvent.resource_id == old_payment.id,
        )
        == 1
    )
    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "sandbox_payment.initiated",
        )
        == 2
    )


def test_portal_pay_rejects_paid_invoice_and_supersedes_pending(
    client: TestClient, db_session: Session
):
    ws, owner, customer = _seed_workspace_owner(db_session, "portal-paid")
    token = f"tok-paid-{uuid.uuid4().hex}"
    inv = _seed_invoice(
        db_session,
        workspace_id=ws.id,
        customer_id=customer.id,
        total_minor=11800,
        portal_token=token,
        portal_token_expires_at=utc_now() + timedelta(hours=2),
    )
    first = client.post(f"/v1/portal/invoices/{token}/pay")
    assert first.status_code == 201, first.text
    old_payment_id = uuid.UUID(first.json()["payment_id"])

    _add_manual_allocation(
        db_session,
        workspace_id=ws.id,
        customer_id=customer.id,
        invoice_id=inv.id,
        amount_minor=11800,
    )
    inv_db = db_session.get(Invoice, inv.id)
    inv_db.payment_status = "paid"
    db_session.flush()

    res = client.post(f"/v1/portal/invoices/{token}/pay")
    assert res.status_code == 409, res.text
    assert res.json()["detail"]["code"] == "INVOICE_INELIGIBLE"
    assert res.headers.get("cache-control") == "no-store"

    db_session.expire_all()
    old_payment = db_session.get(SandboxPayment, old_payment_id)
    assert old_payment is not None
    assert old_payment.status == "superseded"
    assert old_payment.supersede_reason == "INVOICE_INELIGIBLE"
    assert (
        _count(
            db_session,
            SandboxPayment,
            SandboxPayment.workspace_id == ws.id,
            SandboxPayment.status == "pending",
        )
        == 0
    )
    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "sandbox_payment.superseded",
            AuditEvent.resource_id == old_payment.id,
        )
        == 1
    )


# ---------------------------------------------------------------------------
# Simulation success / failure / replay / conflict tests
# ---------------------------------------------------------------------------


def test_simulate_success_creates_gateway_receipt_and_allocation(
    client: TestClient, db_session: Session
):
    ws, owner, customer = _seed_workspace_owner(db_session, "sim-ok")
    inv = _seed_invoice(
        db_session, workspace_id=ws.id, customer_id=customer.id, total_minor=11800
    )
    payment = _seed_payment(
        db_session, workspace_id=ws.id, invoice_id=inv.id, amount_minor=11800
    )
    owner_cookie = _login(client, owner.email)
    _use_cookie(client, owner_cookie)

    event_id = f"evt-ok-{uuid.uuid4().hex[:8]}"
    expected_receipt_date = workspace_day(utc_now(), ws)
    res = _simulate(
        client, ws.id, payment.id, {"event_id": event_id, "outcome": "success"}
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert set(body) == {
        "payment_id",
        "invoice_id",
        "status",
        "outcome",
        "event_id",
        "amount_minor",
        "currency_code",
        "receipt_id",
        "receipt_date",
        "invoice_payment_status",
    }
    assert body["payment_id"] == str(payment.id)
    assert body["invoice_id"] == str(inv.id)
    assert body["status"] == "succeeded"
    assert body["outcome"] == "success"
    assert body["event_id"] == event_id
    assert body["amount_minor"] == 11800
    assert body["currency_code"] == "INR"
    assert body["receipt_date"] == expected_receipt_date.isoformat()
    assert body["invoice_payment_status"] == "paid"
    receipt_id = uuid.UUID(body["receipt_id"])

    db_session.expire_all()
    payment_db = db_session.get(SandboxPayment, payment.id)
    inv_db = db_session.get(Invoice, inv.id)
    assert payment_db.status == "succeeded"
    assert inv_db.payment_status == "paid"

    receipts = list(
        db_session.scalars(
            select(Receipt).where(
                Receipt.workspace_id == ws.id,
                Receipt.gateway_payment_id == str(payment.id),
            )
        ).all()
    )
    assert len(receipts) == 1
    receipt = receipts[0]
    assert receipt.id == receipt_id
    assert receipt.customer_id == customer.id
    assert receipt.source_type == "gateway"
    assert receipt.status == "confirmed"
    assert receipt.amount_minor == 11800
    assert receipt.currency_code == "INR"
    assert receipt.receipt_date == expected_receipt_date
    assert receipt.reference == f"sandbox:{payment.id}"

    allocations = list(
        db_session.scalars(
            select(PaymentAllocation).where(
                PaymentAllocation.workspace_id == ws.id,
                PaymentAllocation.invoice_id == inv.id,
            )
        ).all()
    )
    assert len(allocations) == 1
    allocation = allocations[0]
    assert allocation.receipt_id == receipt.id
    assert allocation.invoice_id == inv.id
    assert allocation.amount_minor == 11800
    assert allocation.status == "active"

    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "sandbox_payment.succeeded",
            AuditEvent.resource_id == payment.id,
        )
        == 1
    )
    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "sandbox_payment.superseded",
        )
        == 0
    )

    event = db_session.scalar(
        select(GatewayEvent).where(
            GatewayEvent.provider == "sandbox",
            GatewayEvent.provider_event_id == event_id,
        )
    )
    assert event is not None
    assert event.workspace_id == ws.id
    assert event.sandbox_payment_id == payment.id
    assert event.outcome == "success"
    assert event.result_status == 200
    assert event.result_body == body
    assert event.processed_at is not None


def test_simulate_failure_marks_pending_failed(client: TestClient, db_session: Session):
    ws, owner, customer = _seed_workspace_owner(db_session, "sim-fail")
    inv = _seed_invoice(
        db_session, workspace_id=ws.id, customer_id=customer.id, total_minor=11800
    )
    payment = _seed_payment(
        db_session, workspace_id=ws.id, invoice_id=inv.id, amount_minor=11800
    )
    owner_cookie = _login(client, owner.email)
    _use_cookie(client, owner_cookie)

    event_id = f"evt-fail-{uuid.uuid4().hex[:8]}"
    payload = {
        "event_id": event_id,
        "outcome": "failure",
        "failure_reason": "Card declined",
    }
    res = _simulate(client, ws.id, payment.id, payload)
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "failed"
    assert body["outcome"] == "failure"
    assert body["failure_reason"] == "Card declined"
    assert body["receipt_id"] is None
    assert body["event_id"] == event_id

    db_session.expire_all()
    payment_db = db_session.get(SandboxPayment, payment.id)
    assert payment_db.status == "failed"
    assert payment_db.failure_reason == "Card declined"
    assert _count(db_session, Receipt, Receipt.workspace_id == ws.id) == 0
    assert (
        _count(db_session, PaymentAllocation, PaymentAllocation.workspace_id == ws.id)
        == 0
    )
    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "sandbox_payment.failed",
            AuditEvent.resource_id == payment.id,
        )
        == 1
    )
    event = db_session.scalar(
        select(GatewayEvent).where(
            GatewayEvent.provider == "sandbox",
            GatewayEvent.provider_event_id == event_id,
        )
    )
    assert event is not None
    assert event.result_status == 200
    assert event.result_body == body

    replay = _simulate(client, ws.id, payment.id, payload)
    assert replay.status_code == 200, replay.text
    assert replay.json() == body
    db_session.expire_all()
    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "sandbox_payment.failed",
        )
        == 1
    )


def test_success_replay_returns_stored_result_after_invoice_and_period_changes(
    client: TestClient, db_session: Session
):
    ws, owner, customer = _seed_workspace_owner(db_session, "replay-ok")
    inv = _seed_invoice(
        db_session, workspace_id=ws.id, customer_id=customer.id, total_minor=11800
    )
    payment = _seed_payment(
        db_session, workspace_id=ws.id, invoice_id=inv.id, amount_minor=11800
    )
    owner_cookie = _login(client, owner.email)
    _use_cookie(client, owner_cookie)

    event_id = f"evt-replay-ok-{uuid.uuid4().hex[:8]}"
    payload = {"event_id": event_id, "outcome": "success"}
    first = _simulate(client, ws.id, payment.id, payload)
    assert first.status_code == 200, first.text
    stored_body = first.json()

    receipt_date = date.fromisoformat(stored_body["receipt_date"])
    period_ym = f"{receipt_date.year:04d}-{receipt_date.month:02d}"
    inv_db = db_session.get(Invoice, inv.id)
    inv_db.lifecycle_status = "void"
    inv_db.void_reason = "Voided after sandbox capture"
    inv_db.voided_at = utc_now()
    inv_db.payment_status = "unpaid"
    db_session.add(
        ClosedPeriod(
            workspace_id=ws.id,
            period_ym=period_ym,
            status="closed",
            closed_by=owner.id,
            closed_at=utc_now(),
        )
    )
    db_session.flush()

    replay = _simulate(client, ws.id, payment.id, payload)
    assert replay.status_code == 200, replay.text
    assert replay.json() == stored_body

    db_session.expire_all()
    assert _count(db_session, Receipt, Receipt.workspace_id == ws.id) == 1
    assert (
        _count(db_session, PaymentAllocation, PaymentAllocation.workspace_id == ws.id)
        == 1
    )
    assert _count(db_session, GatewayEvent, GatewayEvent.workspace_id == ws.id) == 1
    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "sandbox_payment.succeeded",
        )
        == 1
    )
    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "sandbox_payment.superseded",
        )
        == 0
    )
    assert db_session.get(SandboxPayment, payment.id).status == "succeeded"


def test_period_closed_rejection_is_stored_and_replayed_before_recheck(
    client: TestClient, db_session: Session
):
    ws, owner, customer = _seed_workspace_owner(db_session, "period-closed")
    inv = _seed_invoice(
        db_session, workspace_id=ws.id, customer_id=customer.id, total_minor=11800
    )
    payment = _seed_payment(
        db_session, workspace_id=ws.id, invoice_id=inv.id, amount_minor=11800
    )
    receipt_date = workspace_day(utc_now(), ws)
    period_ym = f"{receipt_date.year:04d}-{receipt_date.month:02d}"
    closed_period = ClosedPeriod(
        workspace_id=ws.id,
        period_ym=period_ym,
        status="closed",
        closed_by=owner.id,
        closed_at=utc_now(),
    )
    db_session.add(closed_period)
    db_session.flush()

    owner_cookie = _login(client, owner.email)
    _use_cookie(client, owner_cookie)
    event_id = f"evt-closed-{uuid.uuid4().hex[:8]}"
    payload = {"event_id": event_id, "outcome": "success"}
    res = _simulate(client, ws.id, payment.id, payload)
    assert res.status_code == 422, res.text
    body = res.json()
    assert body["detail"]["code"] == "PERIOD_CLOSED"
    assert period_ym in body["detail"]["periods"]
    assert receipt_date.isoformat() in body["detail"]["effective_dates"]

    db_session.expire_all()
    payment_db = db_session.get(SandboxPayment, payment.id)
    assert payment_db.status == "superseded"
    assert payment_db.supersede_reason == "PERIOD_CLOSED"
    event = db_session.scalar(
        select(GatewayEvent).where(
            GatewayEvent.provider == "sandbox",
            GatewayEvent.provider_event_id == event_id,
        )
    )
    assert event is not None
    assert event.result_status == 422
    assert event.result_body == body
    assert event.outcome == "success"
    assert event.processed_at is not None
    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "sandbox_payment.superseded",
        )
        == 1
    )
    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "sandbox_payment.succeeded",
        )
        == 0
    )
    assert _count(db_session, Receipt, Receipt.workspace_id == ws.id) == 0
    assert (
        _count(db_session, PaymentAllocation, PaymentAllocation.workspace_id == ws.id)
        == 0
    )
    assert db_session.get(Invoice, inv.id).payment_status == "unpaid"

    # Reopen the period and also restore the invoice to an eligible state; the
    # stored 422 result must still replay verbatim without re-running guards.
    closed_db = db_session.get(ClosedPeriod, closed_period.id)
    closed_db.status = "reopened"
    closed_db.reopened_by = owner.id
    closed_db.reopened_at = utc_now()
    closed_db.reopen_reason = "T4.1 replay test"
    inv_db = db_session.get(Invoice, inv.id)
    inv_db.lifecycle_status = "issued"
    inv_db.payment_status = "unpaid"
    db_session.flush()

    replay = _simulate(client, ws.id, payment.id, payload)
    assert replay.status_code == 422, replay.text
    assert replay.json() == body

    db_session.expire_all()
    assert _count(db_session, GatewayEvent, GatewayEvent.workspace_id == ws.id) == 1
    assert _count(db_session, Receipt, Receipt.workspace_id == ws.id) == 0
    assert (
        _count(db_session, PaymentAllocation, PaymentAllocation.workspace_id == ws.id)
        == 0
    )
    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "sandbox_payment.superseded",
        )
        == 1
    )


def test_conflicting_event_id_returns_generic_409(
    client: TestClient, db_session: Session
):
    ws1, owner1, customer1 = _seed_workspace_owner(db_session, "conflict-ws1")
    inv1 = _seed_invoice(
        db_session, workspace_id=ws1.id, customer_id=customer1.id, total_minor=11800
    )
    payment1 = _seed_payment(
        db_session, workspace_id=ws1.id, invoice_id=inv1.id, amount_minor=11800
    )
    inv1b = _seed_invoice(
        db_session, workspace_id=ws1.id, customer_id=customer1.id, total_minor=11800
    )
    payment1b = _seed_payment(
        db_session, workspace_id=ws1.id, invoice_id=inv1b.id, amount_minor=11800
    )
    ws2, owner2, customer2 = _seed_workspace_owner(db_session, "conflict-ws2")
    inv2 = _seed_invoice(
        db_session, workspace_id=ws2.id, customer_id=customer2.id, total_minor=11800
    )
    payment2 = _seed_payment(
        db_session, workspace_id=ws2.id, invoice_id=inv2.id, amount_minor=11800
    )

    event_id = f"evt-conflict-{uuid.uuid4().hex[:8]}"
    owner1_cookie = _login(client, owner1.email)
    _use_cookie(client, owner1_cookie)
    original = _simulate(
        client, ws1.id, payment1.id, {"event_id": event_id, "outcome": "success"}
    )
    assert original.status_code == 200, original.text
    stored_body = original.json()
    receipt_id = stored_body["receipt_id"]

    # 1. Same event ID, same payment, different outcome -> generic 409.
    r_outcome = _simulate(
        client,
        ws1.id,
        payment1.id,
        {"event_id": event_id, "outcome": "failure", "failure_reason": "changed"},
    )
    assert r_outcome.status_code == 409, r_outcome.text
    detail = r_outcome.json()["detail"]
    assert set(detail) == {"code", "message"}
    assert detail["code"] == "EVENT_ID_CONFLICT"
    assert detail["message"] == "Event ID conflicts with an existing event."
    assert receipt_id not in r_outcome.text

    # 2. Same event ID, same workspace, different payment -> generic 409.
    r_other_payment = _simulate(
        client, ws1.id, payment1b.id, {"event_id": event_id, "outcome": "success"}
    )
    assert r_other_payment.status_code == 409, r_other_payment.text
    assert r_other_payment.json()["detail"]["code"] == "EVENT_ID_CONFLICT"
    assert set(r_other_payment.json()["detail"]) == {"code", "message"}
    assert str(payment1b.id) not in r_other_payment.text

    # 3. Same event ID, different workspace/payment -> generic 409, not replay.
    owner2_cookie = _login(client, owner2.email)
    _use_cookie(client, owner2_cookie)
    r_other_workspace = _simulate(
        client, ws2.id, payment2.id, {"event_id": event_id, "outcome": "success"}
    )
    assert r_other_workspace.status_code == 409, r_other_workspace.text
    assert r_other_workspace.json()["detail"]["code"] == "EVENT_ID_CONFLICT"
    assert set(r_other_workspace.json()["detail"]) == {"code", "message"}
    assert receipt_id not in r_other_workspace.text

    db_session.expire_all()
    assert _count(db_session, GatewayEvent, GatewayEvent.workspace_id == ws1.id) == 1
    assert _count(db_session, GatewayEvent, GatewayEvent.workspace_id == ws2.id) == 0
    assert _count(db_session, Receipt, Receipt.workspace_id == ws1.id) == 1
    assert _count(db_session, Receipt, Receipt.workspace_id == ws2.id) == 0
    assert (
        _count(db_session, PaymentAllocation, PaymentAllocation.workspace_id == ws1.id)
        == 1
    )
    assert (
        _count(db_session, PaymentAllocation, PaymentAllocation.workspace_id == ws2.id)
        == 0
    )
    assert db_session.get(SandboxPayment, payment1.id).status == "succeeded"
    assert db_session.get(SandboxPayment, payment1b.id).status == "pending"
    assert db_session.get(SandboxPayment, payment2.id).status == "pending"
    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws1.id,
            AuditEvent.action == "sandbox_payment.superseded",
        )
        == 0
    )
    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws2.id,
        )
        == 0
    )


@pytest.mark.parametrize("case", ["void", "opening_balance"])
def test_new_success_rejected_when_invoice_ineligible(
    client: TestClient, db_session: Session, case: str
):
    ws, owner, customer = _seed_workspace_owner(db_session, f"ineligible-{case}")
    if case == "void":
        inv = _seed_invoice(
            db_session,
            workspace_id=ws.id,
            customer_id=customer.id,
            total_minor=11800,
            lifecycle_status="void",
        )
    else:
        inv = _seed_invoice(
            db_session,
            workspace_id=ws.id,
            customer_id=customer.id,
            total_minor=11800,
            is_opening_balance=True,
            opening_balance_effective_date=date(2026, 12, 1),
        )
    payment = _seed_payment(
        db_session, workspace_id=ws.id, invoice_id=inv.id, amount_minor=11800
    )
    owner_cookie = _login(client, owner.email)
    _use_cookie(client, owner_cookie)

    event_id = f"evt-ineligible-{case}-{uuid.uuid4().hex[:8]}"
    payload = {"event_id": event_id, "outcome": "success"}
    res = _simulate(client, ws.id, payment.id, payload)
    assert res.status_code == 409, res.text
    body = res.json()
    assert body["detail"]["code"] == "INVOICE_INELIGIBLE"

    db_session.expire_all()
    payment_db = db_session.get(SandboxPayment, payment.id)
    assert payment_db.status == "superseded"
    assert payment_db.supersede_reason == "INVOICE_INELIGIBLE"
    event = db_session.scalar(
        select(GatewayEvent).where(
            GatewayEvent.provider == "sandbox",
            GatewayEvent.provider_event_id == event_id,
        )
    )
    assert event is not None
    assert event.result_status == 409
    assert event.result_body == body
    assert event.processed_at is not None
    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "sandbox_payment.superseded",
            AuditEvent.resource_id == payment.id,
        )
        == 1
    )
    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "sandbox_payment.succeeded",
        )
        == 0
    )
    assert _count(db_session, Receipt, Receipt.workspace_id == ws.id) == 0
    assert (
        _count(db_session, PaymentAllocation, PaymentAllocation.workspace_id == ws.id)
        == 0
    )
    assert db_session.get(Invoice, inv.id).payment_status == "unpaid"

    replay = _simulate(client, ws.id, payment.id, payload)
    assert replay.status_code == 409, replay.text
    assert replay.json() == body
    db_session.expire_all()
    assert _count(db_session, GatewayEvent, GatewayEvent.workspace_id == ws.id) == 1
    assert _count(db_session, Receipt, Receipt.workspace_id == ws.id) == 0


def test_new_success_rejected_when_balance_stale(
    client: TestClient, db_session: Session
):
    ws, owner, customer = _seed_workspace_owner(db_session, "stale-balance")
    inv = _seed_invoice(
        db_session, workspace_id=ws.id, customer_id=customer.id, total_minor=11800
    )
    payment = _seed_payment(
        db_session, workspace_id=ws.id, invoice_id=inv.id, amount_minor=11800
    )
    _, manual_allocation = _add_manual_allocation(
        db_session,
        workspace_id=ws.id,
        customer_id=customer.id,
        invoice_id=inv.id,
        amount_minor=1800,
    )
    owner_cookie = _login(client, owner.email)
    _use_cookie(client, owner_cookie)

    event_id = f"evt-stale-{uuid.uuid4().hex[:8]}"
    payload = {"event_id": event_id, "outcome": "success"}
    res = _simulate(client, ws.id, payment.id, payload)
    assert res.status_code == 409, res.text
    body = res.json()
    assert body["detail"]["code"] == "CONFLICT_STALE_BALANCE"
    assert body["detail"]["outstanding_minor"] == 10000

    db_session.expire_all()
    payment_db = db_session.get(SandboxPayment, payment.id)
    assert payment_db.status == "superseded"
    assert payment_db.supersede_reason == "CONFLICT_STALE_BALANCE"
    event = db_session.scalar(
        select(GatewayEvent).where(
            GatewayEvent.provider == "sandbox",
            GatewayEvent.provider_event_id == event_id,
        )
    )
    assert event is not None
    assert event.result_status == 409
    assert event.result_body == body
    assert event.processed_at is not None
    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "sandbox_payment.superseded",
            AuditEvent.resource_id == payment.id,
        )
        == 1
    )
    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "sandbox_payment.succeeded",
        )
        == 0
    )

    receipts = list(
        db_session.scalars(select(Receipt).where(Receipt.workspace_id == ws.id)).all()
    )
    assert len(receipts) == 1
    assert receipts[0].source_type == "manual"
    assert receipts[0].gateway_payment_id is None
    allocations = list(
        db_session.scalars(
            select(PaymentAllocation).where(
                PaymentAllocation.workspace_id == ws.id
            )
        ).all()
    )
    assert len(allocations) == 1
    assert allocations[0].id == manual_allocation.id
    assert allocations[0].amount_minor == 1800

    replay = _simulate(client, ws.id, payment.id, payload)
    assert replay.status_code == 409, replay.text
    assert replay.json() == body
    db_session.expire_all()
    assert (
        _count(db_session, Receipt, Receipt.workspace_id == ws.id) == 1
    )
    assert (
        _count(db_session, PaymentAllocation, PaymentAllocation.workspace_id == ws.id)
        == 1
    )


# ---------------------------------------------------------------------------
# Real-transaction atomicity and concurrency tests
# ---------------------------------------------------------------------------


def test_rejected_success_commits_superseded_payment_and_result_atomically(
    real_factory,
):
    setup = _seed_real_setup(real_factory, "atomic-reject", partial_minor=1800)
    ws_id = setup["workspace_id"]
    user_id = setup["user_id"]
    inv_id = setup["invoice_id"]
    pay_id = setup["payment_id"]
    email = setup["email"]
    event_id = f"evt-real-reject-{uuid.uuid4().hex[:8]}"

    _install_real_db_override(real_factory)
    try:
        with TestClient(app, headers=TRUSTED_ORIGIN) as tc:
            cookie = _login(tc, email)
            _use_cookie(tc, cookie)
            res = _simulate(
                tc, ws_id, pay_id, {"event_id": event_id, "outcome": "success"}
            )
            assert res.status_code == 409, res.text
            body = res.json()
            assert body["detail"]["code"] == "CONFLICT_STALE_BALANCE"
            assert body["detail"]["outstanding_minor"] == 10000

        with real_factory() as read_db:
            payment = read_db.get(SandboxPayment, pay_id)
            assert payment is not None
            assert payment.status == "superseded"
            assert payment.supersede_reason == "CONFLICT_STALE_BALANCE"

            event = read_db.scalar(
                select(GatewayEvent).where(
                    GatewayEvent.provider == "sandbox",
                    GatewayEvent.provider_event_id == event_id,
                )
            )
            assert event is not None
            assert event.workspace_id == ws_id
            assert event.sandbox_payment_id == pay_id
            assert event.outcome == "success"
            assert event.result_status == 409
            assert event.result_body == body
            assert event.processed_at is not None

            assert _count(read_db, GatewayEvent, GatewayEvent.workspace_id == ws_id) == 1
            assert (
                _count(
                    read_db,
                    AuditEvent,
                    AuditEvent.workspace_id == ws_id,
                    AuditEvent.action == "sandbox_payment.superseded",
                    AuditEvent.resource_id == pay_id,
                )
                == 1
            )
            assert (
                _count(
                    read_db,
                    AuditEvent,
                    AuditEvent.workspace_id == ws_id,
                    AuditEvent.action == "sandbox_payment.succeeded",
                )
                == 0
            )
            gateway_receipts = list(
                read_db.scalars(
                    select(Receipt).where(
                        Receipt.workspace_id == ws_id,
                        Receipt.gateway_payment_id.is_not(None),
                    )
                ).all()
            )
            assert gateway_receipts == []
            allocations = list(
                read_db.scalars(
                    select(PaymentAllocation).where(
                        PaymentAllocation.workspace_id == ws_id
                    )
                ).all()
            )
            assert len(allocations) == 1
            assert allocations[0].amount_minor == 1800
            assert read_db.get(Invoice, inv_id).payment_status == "unpaid"
    finally:
        app.dependency_overrides.clear()
        _cleanup_real_workspace(real_factory, [ws_id], [user_id])


def _run_concurrent_success(real_factory, event_ids: list[str]) -> tuple[dict, list[tuple[int, dict]]]:
    setup = _seed_real_setup(real_factory, f"conc-{uuid.uuid4().hex[:6]}")
    ws_id = setup["workspace_id"]
    user_id = setup["user_id"]
    inv_id = setup["invoice_id"]
    pay_id = setup["payment_id"]
    email = setup["email"]

    _install_real_db_override(real_factory)
    try:
        with TestClient(app, headers=TRUSTED_ORIGIN) as main_tc:
            cookie = _login(main_tc, email)

        results: list[tuple[int, dict]] = []
        errors: list[BaseException] = []
        barrier = threading.Barrier(len(event_ids))

        def worker(worker_event_id: str):
            try:
                with TestClient(app, headers=TRUSTED_ORIGIN) as tc:
                    _use_cookie(tc, cookie)
                    barrier.wait(timeout=30)
                    res = _simulate(
                        tc,
                        ws_id,
                        pay_id,
                        {"event_id": worker_event_id, "outcome": "success"},
                    )
                    results.append((res.status_code, res.json()))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(event_id,))
            for event_id in event_ids
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        assert all(not thread.is_alive() for thread in threads), (
            "concurrent success workers did not finish (possible deadlock)"
        )
        assert not errors, f"worker errors: {errors!r}"
        assert len(results) == len(event_ids)

        with real_factory() as read_db:
            events = list(
                read_db.scalars(
                    select(GatewayEvent).where(GatewayEvent.workspace_id == ws_id)
                ).all()
            )
            receipts = list(
                read_db.scalars(
                    select(Receipt).where(
                        Receipt.workspace_id == ws_id,
                        Receipt.gateway_payment_id.is_not(None),
                    )
                ).all()
            )
            allocations = list(
                read_db.scalars(
                    select(PaymentAllocation).where(
                        PaymentAllocation.workspace_id == ws_id
                    )
                ).all()
            )
            payment = read_db.get(SandboxPayment, pay_id)
            invoice = read_db.get(Invoice, inv_id)
            assert payment is not None and payment.status == "succeeded"
            assert invoice is not None and invoice.payment_status == "paid"
            assert len(receipts) == 1
            assert receipts[0].source_type == "gateway"
            assert receipts[0].status == "confirmed"
            assert receipts[0].amount_minor == 11800
            assert len(allocations) == 1
            assert allocations[0].receipt_id == receipts[0].id
            assert allocations[0].invoice_id == inv_id
            assert allocations[0].amount_minor == 11800
            assert allocations[0].status == "active"
            assert len(events) == len(set(event_ids))
            assert {event.provider_event_id for event in events} == set(event_ids)
            assert all(event.result_status == 200 for event in events)
            assert all(event.outcome == "success" for event in events)
            assert (
                _count(
                    read_db,
                    AuditEvent,
                    AuditEvent.workspace_id == ws_id,
                    AuditEvent.action == "sandbox_payment.succeeded",
                )
                == 1
            )
            assert (
                _count(
                    read_db,
                    AuditEvent,
                    AuditEvent.workspace_id == ws_id,
                    AuditEvent.action == "sandbox_payment.superseded",
                )
                == 0
            )
        return setup, results
    finally:
        app.dependency_overrides.clear()
        _cleanup_real_workspace(real_factory, [ws_id], [user_id])


def test_concurrent_same_success_event_creates_one_receipt_and_allocation(
    real_factory,
):
    event_id = f"evt-conc-same-{uuid.uuid4().hex[:8]}"
    _, results = _run_concurrent_success(real_factory, [event_id, event_id])

    for status_code, body in results:
        assert status_code == 200, body
        assert body["event_id"] == event_id
        assert body["status"] == "succeeded"
        assert body["outcome"] == "success"
        assert body["receipt_id"] is not None
        assert body["invoice_payment_status"] == "paid"
    assert results[0][1] == results[1][1], (
        f"concurrent duplicate deliveries returned different results: {results!r}"
    )


def test_concurrent_distinct_success_events_keep_one_receipt_and_allocation(
    real_factory,
):
    event_a = f"evt-conc-a-{uuid.uuid4().hex[:8]}"
    event_b = f"evt-conc-b-{uuid.uuid4().hex[:8]}"
    _, results = _run_concurrent_success(real_factory, [event_a, event_b])

    for status_code, body in results:
        assert status_code == 200, body
        assert body["status"] == "succeeded"
        assert body["outcome"] == "success"
        assert body["receipt_id"] is not None
        assert body["invoice_payment_status"] == "paid"
    assert {body["event_id"] for _, body in results} == {event_a, event_b}
    assert results[0][1]["receipt_id"] == results[1][1]["receipt_id"], (
        f"distinct concurrent success events produced different receipts: {results!r}"
    )


# ---------------------------------------------------------------------------
# Portal pay -> simulate -> gateway-linked portal receipt integration
# ---------------------------------------------------------------------------


def test_portal_pay_then_simulate_success_and_portal_receipt_download(
    client: TestClient, db_session: Session
):
    ws, owner, customer = _seed_workspace_owner(db_session, "portal-e2e")
    token = f"tok-e2e-{uuid.uuid4().hex}"
    inv = _seed_invoice(
        db_session,
        workspace_id=ws.id,
        customer_id=customer.id,
        total_minor=11800,
        portal_token=token,
        portal_token_expires_at=utc_now() + timedelta(hours=2),
    )

    pay = client.post(f"/v1/portal/invoices/{token}/pay")
    assert pay.status_code == 201, pay.text
    payment_id = uuid.UUID(pay.json()["payment_id"])

    owner_cookie = _login(client, owner.email)
    _use_cookie(client, owner_cookie)
    sim = _simulate(
        client,
        ws.id,
        payment_id,
        {"event_id": f"evt-e2e-{uuid.uuid4().hex[:8]}", "outcome": "success"},
    )
    assert sim.status_code == 200, sim.text
    assert sim.json()["invoice_payment_status"] == "paid"

    db_session.expire_all()
    assert db_session.get(Invoice, inv.id).payment_status == "paid"
    assert (
        _count(
            db_session,
            Receipt,
            Receipt.workspace_id == ws.id,
            Receipt.gateway_payment_id == str(payment_id),
            Receipt.status == "confirmed",
        )
        == 1
    )
    assert (
        _count(
            db_session,
            PaymentAllocation,
            PaymentAllocation.workspace_id == ws.id,
            PaymentAllocation.invoice_id == inv.id,
            PaymentAllocation.status == "active",
        )
        == 1
    )

    client.cookies.clear()
    receipt_pdf = client.get(f"/v1/portal/invoices/{token}/receipt")
    assert receipt_pdf.status_code == 200, receipt_pdf.text
    assert receipt_pdf.headers["content-type"].startswith("application/pdf")
    assert receipt_pdf.headers.get("cache-control") == "no-store"
    assert receipt_pdf.content.startswith(b"%PDF")
    assert payment_id.bytes not in receipt_pdf.content
