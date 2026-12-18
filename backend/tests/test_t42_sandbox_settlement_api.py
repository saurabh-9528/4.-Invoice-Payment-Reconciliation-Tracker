"""T4.2: in-house sandbox settlement ledger - focused API tests.

Run once against disposable PostgreSQL port 55432 at head t42a1b2c3d4e:
    DATABASE_URL=postgresql+psycopg2://invoice_app:<pw>@127.0.0.1:55432/invoice_tracker \
        python -m pytest tests/test_t42_sandbox_settlement_api.py -v

Covers:
- schema objects at revision t42a1b2c3d4e (payouts, payout_items,
  receipts.payout_id linkage, nullable capture-estimate columns);
- capture-time estimate persistence and immutability across settlement;
- baseline Rs 10,000 gross / Rs 200 fee / Rs 9,800 net acceptance case;
- Rs 9,775 fee-variance case with one signed adjustment and no double count;
- legacy unknown-estimate capture settled with actual fee/tax lines and no
  adjustment;
- unchanged invoice balance/allocations across settlement;
- identical replay before mutable eligibility and period checks, plus generic
  payout-id conflicts and second-payout-id conflicts;
- authorization and earlier payment-workspace validation before replay;
- invalid amounts, ineligible payment/receipt states, closed periods and
  sandbox-disabled fail-closed behavior;
- payout read authorization and workspace isolation;
- barrier-synchronized concurrency for same and distinct payout IDs;
- atomic rollback on mid-transaction audit failure.
"""

import sys
import threading
import uuid
from datetime import date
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
from app.core.security import SESSION_COOKIE_NAME, hash_password
from app.domain.payments import compute_invoice_outstanding_minor
from app.main import app
from app.models.base import utc_now
from app.models.core import (
    AuditEvent,
    ClosedPeriod,
    Customer,
    Invoice,
    Membership,
    PaymentAllocation,
    Payout,
    PayoutItem,
    Receipt,
    SandboxPayment,
    User,
    Workspace,
)

TRUSTED_ORIGIN = {"Origin": "http://localhost:3000"}
UNTRUSTED_ORIGIN = {"Origin": "https://evil.example"}
PASSWORD = "StrongPass!123"
EXPECTED_REVISION = "t46a1b2c3d4e"
SETTLEMENT_DATE = "2026-12-16"


@pytest.fixture(scope="module")
def db_engine():
    """Fail-closed guard: disposable DB identity and T4.2 Alembic head."""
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
        assert revs == [EXPECTED_REVISION], (
            f"Expected [{EXPECTED_REVISION!r}], got {revs!r}"
        )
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
        email=f"t42-{label}-{suffix}@acme.in",
        full_name=f"T4.2 {label}",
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
    ws = Workspace(
        name=f"T4.2 {label} {suffix}", timezone="Asia/Kolkata", base_currency="INR"
    )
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
    total_minor: int = 1_000_000,
    lifecycle_status: str = "issued",
    payment_status: str = "unpaid",
) -> Invoice:
    issued = lifecycle_status != "draft"
    inv = Invoice(
        workspace_id=workspace_id,
        customer_id=customer_id,
        invoice_number=f"INV-T42-{uuid.uuid4().hex[:8].upper()}" if issued else None,
        financial_year="2026-27" if issued else None,
        lifecycle_status=lifecycle_status,
        payment_status=payment_status,
        issue_date=date(2026, 12, 1) if issued else None,
        due_date=date(2026, 12, 15) if issued else None,
        currency_code="INR",
        subtotal_minor=total_minor,
        tax_total_minor=0,
        total_minor=total_minor,
        void_reason="Voided for T4.2 test" if lifecycle_status == "void" else None,
        voided_at=utc_now() if lifecycle_status == "void" else None,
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
    status: str = "pending",
    estimated_fee_minor: int | None = None,
    estimated_tax_minor: int | None = None,
    estimated_net_minor: int | None = None,
) -> SandboxPayment:
    payment = SandboxPayment(
        workspace_id=workspace_id,
        invoice_id=invoice_id,
        amount_minor=amount_minor,
        currency_code="INR",
        status=status,
        estimated_fee_minor=estimated_fee_minor,
        estimated_tax_minor=estimated_tax_minor,
        estimated_net_minor=estimated_net_minor,
    )
    db.add(payment)
    db.flush()
    return payment


def _seed_legacy_capture(
    db: Session, label: str, *, amount_minor: int = 1_000_000
) -> dict:
    """Seed a pre-T4.2 succeeded sandbox capture with unknown (NULL) estimates."""
    ws, owner, customer = _seed_workspace_owner(db, label)
    inv = _seed_invoice(
        db,
        workspace_id=ws.id,
        customer_id=customer.id,
        total_minor=amount_minor,
        payment_status="paid",
    )
    payment = _seed_payment(
        db,
        workspace_id=ws.id,
        invoice_id=inv.id,
        amount_minor=amount_minor,
        status="succeeded",
    )
    receipt = Receipt(
        workspace_id=ws.id,
        customer_id=customer.id,
        source_type="gateway",
        receipt_date=date(2026, 12, 15),
        currency_code="INR",
        amount_minor=amount_minor,
        reference=f"sandbox:{payment.id}",
        gateway_payment_id=str(payment.id),
        status="confirmed",
        version=1,
    )
    db.add(receipt)
    db.flush()
    allocation = PaymentAllocation(
        workspace_id=ws.id,
        receipt_id=receipt.id,
        invoice_id=inv.id,
        amount_minor=amount_minor,
        allocated_at=utc_now(),
        status="active",
        version=1,
    )
    db.add(allocation)
    db.flush()
    return {
        "workspace": ws,
        "owner": owner,
        "customer": customer,
        "invoice": inv,
        "payment": payment,
        "receipt": receipt,
        "allocation": allocation,
    }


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
):
    return client.post(
        f"/v1/workspaces/{workspace_id}/sandbox-payments/{payment_id}/simulate",
        json=payload,
        headers=TRUSTED_ORIGIN,
    )


def _settle(
    client: TestClient,
    workspace_id: uuid.UUID,
    payment_id: uuid.UUID,
    payload: dict,
    *,
    origin: dict | None = None,
):
    return client.post(
        f"/v1/workspaces/{workspace_id}/sandbox-payments/{payment_id}/settle",
        json=payload,
        headers=origin or TRUSTED_ORIGIN,
    )


def _payload(
    provider_payout_id: str,
    *,
    settlement_date: str = SETTLEMENT_DATE,
    fee_minor: int = 20_000,
    tax_on_fee_minor: int = 0,
    net_minor: int = 980_000,
) -> dict:
    return {
        "provider_payout_id": provider_payout_id,
        "settlement_date": settlement_date,
        "fee_minor": fee_minor,
        "tax_on_fee_minor": tax_on_fee_minor,
        "net_minor": net_minor,
    }


def _count(db: Session, model, *conditions) -> int:
    return int(
        db.scalar(select(func.count()).select_from(model).where(*conditions)) or 0
    )


def _capture_via_api(
    client: TestClient,
    db: Session,
    label: str,
    *,
    amount_minor: int = 1_000_000,
) -> dict:
    ws, owner, customer = _seed_workspace_owner(db, label)
    inv = _seed_invoice(
        db,
        workspace_id=ws.id,
        customer_id=customer.id,
        total_minor=amount_minor,
    )
    payment = _seed_payment(
        db,
        workspace_id=ws.id,
        invoice_id=inv.id,
        amount_minor=amount_minor,
    )
    cookie = _login(client, owner.email)
    _use_cookie(client, cookie)
    sim = _simulate(
        client,
        ws.id,
        payment.id,
        {"event_id": f"evt-t42-{label}-{uuid.uuid4().hex[:8]}", "outcome": "success"},
    )
    assert sim.status_code == 200, sim.text
    return {
        "workspace": ws,
        "owner": owner,
        "customer": customer,
        "invoice": inv,
        "payment": payment,
        "sim_body": sim.json(),
        "cookie": cookie,
    }


def _invoice_snapshot(db: Session, invoice_id: uuid.UUID) -> dict:
    db.expire_all()
    inv = db.get(Invoice, invoice_id)
    assert inv is not None
    active_sum = int(
        db.scalar(
            select(func.coalesce(func.sum(PaymentAllocation.amount_minor), 0)).where(
                PaymentAllocation.workspace_id == inv.workspace_id,
                PaymentAllocation.invoice_id == inv.id,
                PaymentAllocation.status == "active",
            )
        )
        or 0
    )
    active_count = _count(
        db,
        PaymentAllocation,
        PaymentAllocation.workspace_id == inv.workspace_id,
        PaymentAllocation.invoice_id == inv.id,
        PaymentAllocation.status == "active",
    )
    outstanding = compute_invoice_outstanding_minor(
        db,
        workspace_id=inv.workspace_id,
        invoice_id=inv.id,
    )
    return {
        "lifecycle_status": inv.lifecycle_status,
        "payment_status": inv.payment_status,
        "version": inv.version,
        "total_minor": inv.total_minor,
        "active_allocation_minor": active_sum,
        "active_allocation_count": active_count,
        "outstanding_minor": outstanding,
    }


def _seed_real_capture_setup(
    factory,
    label: str,
    *,
    gross_minor: int = 1_000_000,
    fee_minor: int = 20_000,
    tax_minor: int = 0,
    net_minor: int = 980_000,
    estimates_known: bool = True,
) -> dict:
    """Seed one committed workspace + succeeded sandbox capture for real TX tests."""
    suffix = uuid.uuid4().hex[:8]
    ws_id = uuid.uuid4()
    user_id = uuid.uuid4()
    cust_id = uuid.uuid4()
    inv_id = uuid.uuid4()
    pay_id = uuid.uuid4()
    receipt_id = uuid.uuid4()
    alloc_id = uuid.uuid4()
    email = f"t42-real-{label}-{suffix}@acme.in"

    with factory() as db:
        db.add(
            Workspace(
                id=ws_id,
                name=f"T4.2 Real {label} {suffix}",
                timezone="Asia/Kolkata",
                base_currency="INR",
            )
        )
        db.add(
            User(
                id=user_id,
                email=email,
                full_name=f"T4.2 Real {label}",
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
                email=f"t42-real-cust-{label}-{suffix}@client.in",
            )
        )
        db.flush()
        db.add(
            Invoice(
                id=inv_id,
                workspace_id=ws_id,
                customer_id=cust_id,
                invoice_number=f"INV-T42-{uuid.uuid4().hex[:8].upper()}",
                financial_year="2026-27",
                lifecycle_status="issued",
                payment_status="paid",
                issue_date=date(2026, 12, 1),
                due_date=date(2026, 12, 15),
                currency_code="INR",
                subtotal_minor=gross_minor,
                tax_total_minor=0,
                total_minor=gross_minor,
                version=1,
            )
        )
        db.flush()
        db.add(
            SandboxPayment(
                id=pay_id,
                workspace_id=ws_id,
                invoice_id=inv_id,
                amount_minor=gross_minor,
                currency_code="INR",
                status="succeeded",
                estimated_fee_minor=20_000 if estimates_known else None,
                estimated_tax_minor=0 if estimates_known else None,
                estimated_net_minor=980_000 if estimates_known else None,
            )
        )
        db.flush()
        db.add(
            Receipt(
                id=receipt_id,
                workspace_id=ws_id,
                customer_id=cust_id,
                source_type="gateway",
                receipt_date=date(2026, 12, 15),
                currency_code="INR",
                amount_minor=gross_minor,
                reference=f"sandbox:{pay_id}",
                gateway_payment_id=str(pay_id),
                status="confirmed",
                version=1,
            )
        )
        db.flush()
        db.add(
            PaymentAllocation(
                id=alloc_id,
                workspace_id=ws_id,
                receipt_id=receipt_id,
                invoice_id=inv_id,
                amount_minor=gross_minor,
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
        "receipt_id": receipt_id,
        "allocation_id": alloc_id,
        "email": email,
    }


def _item_pairs(body: dict) -> list[tuple[str, int]]:
    return [(item["item_type"], item["amount_minor"]) for item in body["items"]]


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------


def test_t42_schema_objects_exist(db_session: Session):
    inspector = inspect(db_session.get_bind())
    tables = set(inspector.get_table_names())
    assert {"payouts", "payout_items"} <= tables

    sp_cols = {c["name"]: c for c in inspector.get_columns("sandbox_payments")}
    for column in (
        "estimated_fee_minor",
        "estimated_tax_minor",
        "estimated_net_minor",
    ):
        assert column in sp_cols
        assert sp_cols[column]["nullable"] is True

    payout_uniques = {
        uc["name"] for uc in inspector.get_unique_constraints("payouts")
    }
    assert "uq_payouts_ws_provider_payout" in payout_uniques
    assert "uq_payouts_ws_id" in payout_uniques

    payout_checks = {
        c["name"] for c in inspector.get_check_constraints("payouts")
    }
    assert {
        "ck_payouts_provider_sandbox",
        "ck_payouts_net_equation",
        "ck_payouts_status",
    } <= payout_checks

    item_fks = {fk["name"] for fk in inspector.get_foreign_keys("payout_items")}
    assert "fk_payout_items_ws_payout" in item_fks

    receipt_cols = {c["name"]: c for c in inspector.get_columns("receipts")}
    assert "payout_id" in receipt_cols
    assert receipt_cols["payout_id"]["nullable"] is True
    receipt_fks = {
        fk["name"]: fk for fk in inspector.get_foreign_keys("receipts")
    }
    receipt_payout_fk = receipt_fks["fk_receipts_ws_payout"]
    assert receipt_payout_fk["referred_table"] == "payouts"
    assert set(receipt_payout_fk["constrained_columns"]) == {
        "workspace_id",
        "payout_id",
    }
    assert set(receipt_payout_fk["referred_columns"]) == {"workspace_id", "id"}

    receipt_indexes = {idx["name"] for idx in inspector.get_indexes("receipts")}
    assert "ix_receipts_ws_payout" in receipt_indexes
    item_indexes = {idx["name"] for idx in inspector.get_indexes("payout_items")}
    assert "ix_payout_items_ws_payout" in item_indexes


# ---------------------------------------------------------------------------
# Acceptance, variance, legacy, read, and invoice-balance tests
# ---------------------------------------------------------------------------


def test_baseline_r9800_settlement_persists_estimate_and_ledger(
    client: TestClient, db_session: Session
):
    setup = _capture_via_api(client, db_session, "baseline")
    ws = setup["workspace"]
    inv = setup["invoice"]
    payment = setup["payment"]

    db_session.expire_all()
    payment_db = db_session.get(SandboxPayment, payment.id)
    assert payment_db is not None
    assert payment_db.status == "succeeded"
    assert payment_db.estimated_fee_minor == 20_000
    assert payment_db.estimated_tax_minor == 0
    assert payment_db.estimated_net_minor == 980_000

    before_invoice = _invoice_snapshot(db_session, inv.id)
    assert before_invoice["payment_status"] == "paid"
    assert before_invoice["outstanding_minor"] == 0
    assert before_invoice["active_allocation_minor"] == 1_000_000

    res = _settle(
        client,
        ws.id,
        payment.id,
        _payload("sandbox-payout-baseline"),
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["provider"] == "sandbox"
    assert body["provider_payout_id"] == "sandbox-payout-baseline"
    assert body["status"] == "settled"
    assert body["settlement_date"] == SETTLEMENT_DATE
    assert body["currency_code"] == "INR"
    assert body["gross_minor"] == 1_000_000
    assert body["fee_minor"] == 20_000
    assert body["tax_on_fee_minor"] == 0
    assert body["net_minor"] == 980_000
    assert body["payment_id"] == str(payment.id)
    assert body["invoice_id"] == str(inv.id)
    assert body["estimate_known"] is True
    assert body["estimated_fee_minor"] == 20_000
    assert body["estimated_tax_minor"] == 0
    assert body["estimated_net_minor"] == 980_000
    assert body["fee_variance_minor"] == 0
    assert body["tax_variance_minor"] == 0
    assert body["net_variance_minor"] == 0
    assert body["items_sum_minor"] == 980_000
    assert _item_pairs(body) == [("capture", 1_000_000), ("fee", -20_000)]
    assert body["receipt_id"] is not None
    receipt_id = uuid.UUID(body["receipt_id"])
    payout_id = uuid.UUID(body["payout_id"])

    db_session.expire_all()
    payout = db_session.get(Payout, payout_id)
    assert payout is not None
    assert payout.workspace_id == ws.id
    assert payout.provider == "sandbox"
    assert payout.status == "settled"
    assert payout.version == 1
    assert payout.gross_minor == 1_000_000
    assert payout.fee_minor == 20_000
    assert payout.tax_on_fee_minor == 0
    assert payout.net_minor == 980_000

    items = list(
        db_session.scalars(
            select(PayoutItem)
            .where(PayoutItem.payout_id == payout_id)
            .order_by(PayoutItem.created_at.asc(), PayoutItem.id.asc())
        ).all()
    )
    assert len(items) == 2
    assert sum(item.amount_minor for item in items) == payout.net_minor
    assert {(item.item_type, item.amount_minor) for item in items} == {
        ("capture", 1_000_000),
        ("fee", -20_000),
    }

    receipt = db_session.get(Receipt, receipt_id)
    assert receipt is not None
    assert receipt.payout_id == payout_id
    assert receipt.amount_minor == 1_000_000
    assert receipt.status == "confirmed"
    assert receipt.source_type == "gateway"

    payment_after = db_session.get(SandboxPayment, payment.id)
    assert payment_after.estimated_fee_minor == 20_000
    assert payment_after.estimated_tax_minor == 0
    assert payment_after.estimated_net_minor == 980_000

    event = db_session.scalar(
        select(AuditEvent).where(
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "payout.settled",
        )
    )
    assert event is not None
    assert event.resource_type == "payout"
    assert event.resource_id == payout_id
    assert event.payload["gross_minor"] == 1_000_000
    assert event.payload["fee_minor"] == 20_000
    assert event.payload["tax_on_fee_minor"] == 0
    assert event.payload["net_minor"] == 980_000
    assert event.payload["estimate_known"] is True
    assert event.payload["estimated_fee_minor"] == 20_000
    assert event.payload["estimated_tax_minor"] == 0
    assert event.payload["estimated_net_minor"] == 980_000
    assert event.payload["fee_variance_minor"] == 0
    assert event.payload["tax_variance_minor"] == 0
    assert event.payload["net_variance_minor"] == 0
    assert event.payload["items_sum_minor"] == 980_000
    assert [(i["item_type"], i["amount_minor"]) for i in event.payload["items"]] == [
        ("capture", 1_000_000),
        ("fee", -20_000),
    ]

    after_invoice = _invoice_snapshot(db_session, inv.id)
    assert after_invoice == before_invoice

    read = client.get(f"/v1/workspaces/{ws.id}/payouts/{payout_id}")
    assert read.status_code == 200, read.text
    assert read.json() == body


def test_fee_mismatch_r9775_books_single_adjustment_without_double_count(
    client: TestClient, db_session: Session
):
    setup = _capture_via_api(client, db_session, "fee-variance")
    ws = setup["workspace"]
    inv = setup["invoice"]
    payment = setup["payment"]
    before_invoice = _invoice_snapshot(db_session, inv.id)

    res = _settle(
        client,
        ws.id,
        payment.id,
        _payload(
            "sandbox-payout-variance",
            fee_minor=22_500,
            tax_on_fee_minor=0,
            net_minor=977_500,
        ),
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["status"] == "settled"
    assert body["gross_minor"] == 1_000_000
    assert body["fee_minor"] == 22_500
    assert body["tax_on_fee_minor"] == 0
    assert body["net_minor"] == 977_500
    assert body["estimate_known"] is True
    assert body["estimated_fee_minor"] == 20_000
    assert body["estimated_tax_minor"] == 0
    assert body["estimated_net_minor"] == 980_000
    assert body["fee_variance_minor"] == 2_500
    assert body["tax_variance_minor"] == 0
    assert body["net_variance_minor"] == -2_500
    assert body["items_sum_minor"] == 977_500
    assert _item_pairs(body) == [
        ("capture", 1_000_000),
        ("fee", -20_000),
        ("adjustment", -2_500),
    ]
    assert all(item["item_type"] != "fee" or item["amount_minor"] == -20_000 for item in body["items"])

    db_session.expire_all()
    payout = db_session.get(Payout, uuid.UUID(body["payout_id"]))
    assert payout is not None
    assert (payout.gross_minor, payout.fee_minor, payout.tax_on_fee_minor, payout.net_minor) == (
        1_000_000,
        22_500,
        0,
        977_500,
    )
    items = list(
        db_session.scalars(
            select(PayoutItem).where(PayoutItem.payout_id == payout.id)
        ).all()
    )
    assert len(items) == 3
    assert sum(i.amount_minor for i in items) == 977_500
    assert (
        _count(
            db_session,
            PayoutItem,
            PayoutItem.payout_id == payout.id,
            PayoutItem.item_type == "adjustment",
        )
        == 1
    )

    payment_db = db_session.get(SandboxPayment, payment.id)
    assert payment_db.estimated_fee_minor == 20_000
    assert payment_db.estimated_tax_minor == 0
    assert payment_db.estimated_net_minor == 980_000

    event = db_session.scalar(
        select(AuditEvent).where(
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "payout.settled",
        )
    )
    assert event is not None
    assert event.payload["fee_variance_minor"] == 2_500
    assert event.payload["net_variance_minor"] == -2_500
    assert event.payload["estimated_fee_minor"] == 20_000
    assert event.payload["items_sum_minor"] == 977_500

    after_invoice = _invoice_snapshot(db_session, inv.id)
    assert after_invoice == before_invoice


def test_legacy_capture_uses_actual_fee_tax_lines_without_adjustment(
    client: TestClient, db_session: Session
):
    setup = _seed_legacy_capture(db_session, "legacy")
    ws = setup["workspace"]
    owner = setup["owner"]
    inv = setup["invoice"]
    payment = setup["payment"]
    receipt = setup["receipt"]
    assert payment.estimated_fee_minor is None
    assert payment.estimated_tax_minor is None
    assert payment.estimated_net_minor is None

    cookie = _login(client, owner.email)
    _use_cookie(client, cookie)
    before_invoice = _invoice_snapshot(db_session, inv.id)

    res = _settle(
        client,
        ws.id,
        payment.id,
        _payload(
            "sandbox-payout-legacy",
            fee_minor=22_500,
            tax_on_fee_minor=1_800,
            net_minor=975_700,
        ),
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["status"] == "settled"
    assert body["gross_minor"] == 1_000_000
    assert body["fee_minor"] == 22_500
    assert body["tax_on_fee_minor"] == 1_800
    assert body["net_minor"] == 975_700
    assert body["estimate_known"] is False
    assert body["estimated_fee_minor"] is None
    assert body["estimated_tax_minor"] is None
    assert body["estimated_net_minor"] is None
    assert body["fee_variance_minor"] is None
    assert body["tax_variance_minor"] is None
    assert body["net_variance_minor"] is None
    assert body["items_sum_minor"] == 975_700
    assert _item_pairs(body) == [
        ("capture", 1_000_000),
        ("fee", -22_500),
        ("tax", -1_800),
    ]

    db_session.expire_all()
    payment_db = db_session.get(SandboxPayment, payment.id)
    assert payment_db.estimated_fee_minor is None
    assert payment_db.estimated_tax_minor is None
    assert payment_db.estimated_net_minor is None
    receipt_db = db_session.get(Receipt, receipt.id)
    assert receipt_db.payout_id == uuid.UUID(body["payout_id"])

    payout_items = list(
        db_session.scalars(
            select(PayoutItem).where(
                PayoutItem.payout_id == uuid.UUID(body["payout_id"])
            )
        ).all()
    )
    assert sum(i.amount_minor for i in payout_items) == 975_700
    assert (
        _count(
            db_session,
            PayoutItem,
            PayoutItem.payout_id == uuid.UUID(body["payout_id"]),
            PayoutItem.item_type == "adjustment",
        )
        == 0
    )

    after_invoice = _invoice_snapshot(db_session, inv.id)
    assert after_invoice == before_invoice

    read = client.get(f"/v1/workspaces/{ws.id}/payouts/{body['payout_id']}")
    assert read.status_code == 200, read.text
    assert read.json() == body


# ---------------------------------------------------------------------------
# Replay, conflict, authorization, validation, and read isolation
# ---------------------------------------------------------------------------


def test_identical_replay_precedes_period_and_eligibility_checks(
    client: TestClient, db_session: Session
):
    setup = _capture_via_api(client, db_session, "replay")
    ws = setup["workspace"]
    owner = setup["owner"]
    inv = setup["invoice"]
    payment = setup["payment"]
    cookie = _login(client, owner.email)
    _use_cookie(client, cookie)
    payload = _payload("sandbox-payout-replay")

    first = _settle(client, ws.id, payment.id, payload)
    assert first.status_code == 201, first.text
    first_body = first.json()

    # Close the settlement period and mutate eligibility inputs; an identical
    # retry must still replay the stored payout before those checks.
    db_session.add(
        ClosedPeriod(
            workspace_id=ws.id,
            period_ym="2026-12",
            status="closed",
            closed_by=owner.id,
            closed_at=utc_now(),
        )
    )
    receipt_db = db_session.get(Receipt, uuid.UUID(first_body["receipt_id"]))
    assert receipt_db is not None
    receipt_db.status = "reversed"
    inv_db = db_session.get(Invoice, inv.id)
    assert inv_db is not None
    inv_db.lifecycle_status = "void"
    inv_db.void_reason = "Voided after settlement for replay test"
    inv_db.voided_at = utc_now()
    inv_db.payment_status = "unpaid"
    db_session.flush()

    replay = _settle(client, ws.id, payment.id, payload)
    assert replay.status_code == 200, replay.text
    assert replay.json() == first_body

    db_session.expire_all()
    assert _count(db_session, Payout, Payout.workspace_id == ws.id) == 1
    assert _count(db_session, PayoutItem, PayoutItem.workspace_id == ws.id) == 2
    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "payout.settled",
        )
        == 1
    )
    assert (
        db_session.get(Receipt, uuid.UUID(first_body["receipt_id"])).payout_id
        == uuid.UUID(first_body["payout_id"])
    )


def test_replay_conflicts_and_second_payout_id_are_rejected_without_writes(
    client: TestClient, db_session: Session
):
    setup = _capture_via_api(client, db_session, "conflict")
    ws = setup["workspace"]
    owner = setup["owner"]
    customer = setup["customer"]
    payment = setup["payment"]
    cookie = _login(client, owner.email)
    _use_cookie(client, cookie)
    payload = _payload("sandbox-payout-conflict")
    first = _settle(client, ws.id, payment.id, payload)
    assert first.status_code == 201, first.text
    first_body = first.json()

    # Second capture in the same workspace for cross-payment conflict checks.
    inv2 = _seed_invoice(
        db_session,
        workspace_id=ws.id,
        customer_id=customer.id,
        total_minor=1_000_000,
    )
    payment2 = _seed_payment(
        db_session,
        workspace_id=ws.id,
        invoice_id=inv2.id,
        amount_minor=1_000_000,
    )
    _use_cookie(client, cookie)
    sim2 = _simulate(
        client,
        ws.id,
        payment2.id,
        {"event_id": f"evt-t42-conflict-2-{uuid.uuid4().hex[:8]}", "outcome": "success"},
    )
    assert sim2.status_code == 200, sim2.text

    # Same provider payout ID, same payment, changed payload -> generic 409.
    changed = _payload(
        "sandbox-payout-conflict",
        fee_minor=21_000,
        tax_on_fee_minor=0,
        net_minor=979_000,
    )
    r_changed = _settle(client, ws.id, payment.id, changed)
    assert r_changed.status_code == 409, r_changed.text
    detail = r_changed.json()["detail"]
    assert set(detail) == {"code", "message"}
    assert detail["code"] == "PAYOUT_ID_CONFLICT"

    # Same provider payout ID, different payment -> generic 409.
    r_other_payment = _settle(client, ws.id, payment2.id, payload)
    assert r_other_payment.status_code == 409, r_other_payment.text
    assert r_other_payment.json()["detail"]["code"] == "PAYOUT_ID_CONFLICT"
    assert str(payment2.id) not in r_other_payment.text

    # New provider payout ID for an already-settled payment -> 409.
    r_second_id = _settle(
        client, ws.id, payment.id, _payload("sandbox-payout-second-id")
    )
    assert r_second_id.status_code == 409, r_second_id.text
    assert r_second_id.json()["detail"]["code"] == "PAYMENT_ALREADY_SETTLED"

    db_session.expire_all()
    assert _count(db_session, Payout, Payout.workspace_id == ws.id) == 1
    assert _count(db_session, PayoutItem, PayoutItem.workspace_id == ws.id) == 2
    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "payout.settled",
        )
        == 1
    )
    receipt1 = db_session.get(Receipt, uuid.UUID(first_body["receipt_id"]))
    assert receipt1.payout_id == uuid.UUID(first_body["payout_id"])
    receipt2 = db_session.scalar(
        select(Receipt).where(
            Receipt.workspace_id == ws.id,
            Receipt.gateway_payment_id == str(payment2.id),
        )
    )
    assert receipt2 is not None and receipt2.payout_id is None


def test_authorization_and_workspace_validation_precede_replay(
    client: TestClient, db_session: Session
):
    setup = _capture_via_api(client, db_session, "auth")
    ws = setup["workspace"]
    owner = setup["owner"]
    payment = setup["payment"]
    owner_cookie = setup["cookie"]
    payload = _payload("sandbox-payout-auth")
    first = _settle(client, ws.id, payment.id, payload)
    assert first.status_code == 201, first.text

    auditor = _seed_member(db_session, ws.id, "auditor", "auditor")
    other_ws, other_owner, other_customer = _seed_workspace_owner(db_session, "auth-other")
    other_inv = _seed_invoice(
        db_session,
        workspace_id=other_ws.id,
        customer_id=other_customer.id,
        total_minor=1_000_000,
    )
    other_payment = _seed_payment(
        db_session,
        workspace_id=other_ws.id,
        invoice_id=other_inv.id,
        amount_minor=1_000_000,
        status="succeeded",
    )

    # 1. Unauthenticated -> 401 before replay.
    client.cookies.clear()
    assert _settle(client, ws.id, payment.id, payload).status_code == 401

    # 2. Missing/untrusted origin -> 403 before replay.
    _use_cookie(client, owner_cookie)
    assert (
        _settle(client, ws.id, payment.id, payload, origin=UNTRUSTED_ORIGIN).status_code
        == 403
    )

    # 3. Auditor lacks reconciliation:write -> 403 before replay.
    _use_cookie(client, _login(client, auditor.email))
    assert _settle(client, ws.id, payment.id, payload).status_code == 403

    # 4. Owner of another workspace -> 403 target-workspace denial.
    _use_cookie(client, _login(client, other_owner.email))
    assert _settle(client, ws.id, payment.id, payload).status_code == 403

    # 5. Payment must belong to route workspace BEFORE payout replay lookup.
    #    An existing payout ID is present in ws1; using a ws2 payment must be
    #    404, not 409 conflict or 200 replay.
    _use_cookie(client, owner_cookie)
    r_cross = _settle(client, ws.id, other_payment.id, payload)
    assert r_cross.status_code == 404, r_cross.text
    assert "not found" in r_cross.text.lower()

    db_session.expire_all()
    assert _count(db_session, Payout, Payout.workspace_id == ws.id) == 1
    assert _count(db_session, Payout, Payout.workspace_id == other_ws.id) == 0
    assert _count(db_session, PayoutItem, PayoutItem.workspace_id == ws.id) == 2
    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "payout.settled",
        )
        == 1
    )


def test_invalid_amounts_write_nothing(client: TestClient, db_session: Session):
    setup = _capture_via_api(client, db_session, "bad-amounts")
    ws = setup["workspace"]
    payment = setup["payment"]

    r_mismatch = _settle(
        client,
        ws.id,
        payment.id,
        _payload("bad-net", fee_minor=20_000, net_minor=979_999),
    )
    assert r_mismatch.status_code == 422, r_mismatch.text
    assert r_mismatch.json()["detail"]["code"] == "INVALID_SETTLEMENT_AMOUNTS"

    r_negative = _settle(
        client,
        ws.id,
        payment.id,
        _payload("bad-negative", fee_minor=-1, net_minor=1_000_001),
    )
    assert r_negative.status_code == 422, r_negative.text

    r_tax_mismatch = _settle(
        client,
        ws.id,
        payment.id,
        _payload(
            "bad-tax", fee_minor=20_000, tax_on_fee_minor=1_000, net_minor=980_000
        ),
    )
    assert r_tax_mismatch.status_code == 422, r_tax_mismatch.text
    assert r_tax_mismatch.json()["detail"]["code"] == "INVALID_SETTLEMENT_AMOUNTS"

    db_session.expire_all()
    assert _count(db_session, Payout, Payout.workspace_id == ws.id) == 0
    assert _count(db_session, PayoutItem, PayoutItem.workspace_id == ws.id) == 0
    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "payout.settled",
        )
        == 0
    )
    receipt = db_session.scalar(
        select(Receipt).where(
            Receipt.workspace_id == ws.id,
            Receipt.gateway_payment_id == str(payment.id),
        )
    )
    assert receipt is not None and receipt.payout_id is None


@pytest.mark.parametrize("payment_status", ["pending", "failed", "superseded"])
def test_non_succeeded_payment_rejected_without_writes(
    client: TestClient, db_session: Session, payment_status: str
):
    ws, owner, customer = _seed_workspace_owner(db_session, f"status-{payment_status}")
    inv = _seed_invoice(
        db_session,
        workspace_id=ws.id,
        customer_id=customer.id,
        total_minor=1_000_000,
    )
    payment = _seed_payment(
        db_session,
        workspace_id=ws.id,
        invoice_id=inv.id,
        amount_minor=1_000_000,
        status=payment_status,
    )
    _use_cookie(client, _login(client, owner.email))

    res = _settle(client, ws.id, payment.id, _payload(f"status-{payment_status}"))
    assert res.status_code == 409, res.text
    assert res.json()["detail"]["code"] == "PAYMENT_INELIGIBLE"

    db_session.expire_all()
    assert _count(db_session, Payout, Payout.workspace_id == ws.id) == 0
    assert _count(db_session, PayoutItem, PayoutItem.workspace_id == ws.id) == 0


def test_succeeded_payment_without_confirmed_receipt_rejected(
    client: TestClient, db_session: Session
):
    ws, owner, customer = _seed_workspace_owner(db_session, "no-receipt")
    inv = _seed_invoice(
        db_session,
        workspace_id=ws.id,
        customer_id=customer.id,
        total_minor=1_000_000,
    )
    payment = _seed_payment(
        db_session,
        workspace_id=ws.id,
        invoice_id=inv.id,
        amount_minor=1_000_000,
        status="succeeded",
    )
    _use_cookie(client, _login(client, owner.email))

    res = _settle(client, ws.id, payment.id, _payload("no-receipt-payout"))
    assert res.status_code == 409, res.text
    assert res.json()["detail"]["code"] == "PAYMENT_INELIGIBLE"
    db_session.expire_all()
    assert _count(db_session, Payout, Payout.workspace_id == ws.id) == 0
    assert _count(db_session, PayoutItem, PayoutItem.workspace_id == ws.id) == 0


def test_reversed_receipt_rejected_without_writes(client: TestClient, db_session: Session):
    setup = _seed_legacy_capture(db_session, "reversed-receipt")
    ws = setup["workspace"]
    owner = setup["owner"]
    payment = setup["payment"]
    receipt = setup["receipt"]
    receipt.status = "reversed"
    db_session.flush()
    _use_cookie(client, _login(client, owner.email))

    res = _settle(client, ws.id, payment.id, _payload("reversed-payout"))
    assert res.status_code == 409, res.text
    assert res.json()["detail"]["code"] == "PAYMENT_INELIGIBLE"
    db_session.expire_all()
    assert _count(db_session, Payout, Payout.workspace_id == ws.id) == 0
    assert _count(db_session, PayoutItem, PayoutItem.workspace_id == ws.id) == 0
    assert db_session.get(Receipt, receipt.id).payout_id is None


def test_closed_period_and_sandbox_disabled_reject_with_no_writes(
    client: TestClient, db_session: Session, monkeypatch
):
    setup = _capture_via_api(client, db_session, "period-disabled")
    ws = setup["workspace"]
    owner = setup["owner"]
    payment = setup["payment"]
    _use_cookie(client, _login(client, owner.email))

    db_session.add(
        ClosedPeriod(
            workspace_id=ws.id,
            period_ym="2026-12",
            status="closed",
            closed_by=owner.id,
            closed_at=utc_now(),
        )
    )
    db_session.flush()
    r_closed = _settle(client, ws.id, payment.id, _payload("closed-payout"))
    assert r_closed.status_code == 422, r_closed.text
    assert r_closed.json()["detail"]["code"] == "PERIOD_CLOSED"
    db_session.expire_all()
    assert _count(db_session, Payout, Payout.workspace_id == ws.id) == 0
    assert _count(db_session, PayoutItem, PayoutItem.workspace_id == ws.id) == 0

    monkeypatch.setattr(settings, "payment_provider", "razorpay")
    r_disabled = _settle(client, ws.id, payment.id, _payload("disabled-payout"))
    assert r_disabled.status_code == 403, r_disabled.text
    assert r_disabled.json()["detail"]["code"] == "SANDBOX_DISABLED"
    assert r_disabled.headers.get("cache-control") == "no-store"
    db_session.expire_all()
    assert _count(db_session, Payout, Payout.workspace_id == ws.id) == 0
    assert _count(db_session, PayoutItem, PayoutItem.workspace_id == ws.id) == 0
    receipt = db_session.scalar(
        select(Receipt).where(
            Receipt.workspace_id == ws.id,
            Receipt.gateway_payment_id == str(payment.id),
        )
    )
    assert receipt is not None and receipt.payout_id is None


def test_payout_read_authorization_and_workspace_isolation(
    client: TestClient, db_session: Session
):
    setup = _capture_via_api(client, db_session, "read")
    ws = setup["workspace"]
    owner = setup["owner"]
    payment = setup["payment"]
    first = _settle(client, ws.id, payment.id, _payload("sandbox-payout-read"))
    assert first.status_code == 201, first.text
    body = first.json()
    payout_id = body["payout_id"]

    auditor = _seed_member(db_session, ws.id, "auditor-read", "auditor")
    other_ws, other_owner, _ = _seed_workspace_owner(db_session, "read-other")

    # Owner and auditor can read; workspace isolation returns 404.
    _use_cookie(client, setup["cookie"])
    owner_read = client.get(f"/v1/workspaces/{ws.id}/payouts/{payout_id}")
    assert owner_read.status_code == 200, owner_read.text
    assert owner_read.json() == body

    _use_cookie(client, _login(client, auditor.email))
    auditor_read = client.get(f"/v1/workspaces/{ws.id}/payouts/{payout_id}")
    assert auditor_read.status_code == 200, auditor_read.text
    assert auditor_read.json() == body

    _use_cookie(client, _login(client, other_owner.email))
    cross_read = client.get(f"/v1/workspaces/{other_ws.id}/payouts/{payout_id}")
    assert cross_read.status_code == 404, cross_read.text
    foreign_path = client.get(f"/v1/workspaces/{ws.id}/payouts/{payout_id}")
    assert foreign_path.status_code == 403, foreign_path.text

    _use_cookie(client, setup["cookie"])
    missing = client.get(f"/v1/workspaces/{ws.id}/payouts/{uuid.uuid4()}")
    assert missing.status_code == 404, missing.text

    client.cookies.clear()
    unauth = client.get(f"/v1/workspaces/{ws.id}/payouts/{payout_id}")
    assert unauth.status_code == 401, unauth.text


# ---------------------------------------------------------------------------
# Real-transaction concurrency and rollback
# ---------------------------------------------------------------------------


def _run_concurrent_settlement(real_factory, payloads: list[dict]):
    setup = _seed_real_capture_setup(real_factory, f"conc-{uuid.uuid4().hex[:6]}")
    ws_id = setup["workspace_id"]
    user_id = setup["user_id"]
    pay_id = setup["payment_id"]
    receipt_id = setup["receipt_id"]
    email = setup["email"]

    _install_real_db_override(real_factory)
    try:
        with TestClient(app, headers=TRUSTED_ORIGIN) as main_tc:
            cookie = _login(main_tc, email)

        results: list[tuple[int, dict]] = []
        errors: list[BaseException] = []
        barrier = threading.Barrier(len(payloads))

        def worker(worker_payload: dict):
            try:
                with TestClient(app, headers=TRUSTED_ORIGIN) as tc:
                    _use_cookie(tc, cookie)
                    barrier.wait(timeout=30)
                    res = _settle(tc, ws_id, pay_id, worker_payload)
                    results.append((res.status_code, res.json()))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(payload,))
            for payload in payloads
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        assert all(not thread.is_alive() for thread in threads), (
            "concurrent settlement workers did not finish (possible deadlock)"
        )
        assert not errors, f"worker errors: {errors!r}"
        assert len(results) == len(payloads)

        with real_factory() as read_db:
            payouts = list(
                read_db.scalars(
                    select(Payout).where(Payout.workspace_id == ws_id)
                ).all()
            )
            items = list(
                read_db.scalars(
                    select(PayoutItem).where(PayoutItem.workspace_id == ws_id)
                ).all()
            )
            receipt = read_db.get(Receipt, receipt_id)
            snapshot = {
                "payout_ids": [str(p.id) for p in payouts],
                "payout_refs": [p.provider_payout_id for p in payouts],
                "payout_nets": [p.net_minor for p in payouts],
                "item_pairs": sorted(
                    (i.item_type, i.amount_minor) for i in items
                ),
                "item_sum": sum(i.amount_minor for i in items),
                "receipt_payout_id": (
                    str(receipt.payout_id) if receipt.payout_id else None
                ),
                "audit_count": _count(
                    read_db,
                    AuditEvent,
                    AuditEvent.workspace_id == ws_id,
                    AuditEvent.action == "payout.settled",
                ),
            }
        return setup, results, snapshot
    finally:
        app.dependency_overrides.clear()
        _cleanup_real_workspace(real_factory, [ws_id], [user_id])


def test_concurrent_same_payout_id_creates_one_and_replays(real_factory):
    payload = _payload("sandbox-conc-same")
    _, results, snapshot = _run_concurrent_settlement(
        real_factory, [payload, payload]
    )
    assert sorted(status for status, _ in results) == [200, 201]
    assert results[0][1] == results[1][1]
    body = results[0][1]
    assert body["provider_payout_id"] == "sandbox-conc-same"
    assert body["net_minor"] == 980_000
    assert snapshot["payout_ids"] == [body["payout_id"]]
    assert snapshot["payout_refs"] == ["sandbox-conc-same"]
    assert snapshot["payout_nets"] == [980_000]
    assert snapshot["item_pairs"] == [("capture", 1_000_000), ("fee", -20_000)]
    assert snapshot["item_sum"] == 980_000
    assert snapshot["receipt_payout_id"] == body["payout_id"]
    assert snapshot["audit_count"] == 1


def test_concurrent_distinct_payout_ids_only_one_wins(real_factory):
    payloads = [
        _payload("sandbox-conc-a"),
        _payload("sandbox-conc-b"),
    ]
    _, results, snapshot = _run_concurrent_settlement(real_factory, payloads)
    assert sorted(status for status, _ in results) == [201, 409]
    winner = next(body for status, body in results if status == 201)
    loser = next(body for status, body in results if status == 409)
    assert loser["detail"]["code"] == "PAYMENT_ALREADY_SETTLED"
    assert winner["provider_payout_id"] in {"sandbox-conc-a", "sandbox-conc-b"}
    assert len(snapshot["payout_ids"]) == 1
    assert snapshot["payout_refs"] == [winner["provider_payout_id"]]
    assert snapshot["payout_nets"] == [980_000]
    assert snapshot["item_pairs"] == [("capture", 1_000_000), ("fee", -20_000)]
    assert snapshot["item_sum"] == 980_000
    assert snapshot["receipt_payout_id"] == winner["payout_id"]
    assert snapshot["audit_count"] == 1


def test_settlement_rolls_back_atomically_on_audit_failure(
    real_factory, monkeypatch
):
    import app.domain.settlement as settlement_domain

    setup = _seed_real_capture_setup(real_factory, "rollback")
    ws_id = setup["workspace_id"]
    user_id = setup["user_id"]
    inv_id = setup["invoice_id"]
    pay_id = setup["payment_id"]
    receipt_id = setup["receipt_id"]
    email = setup["email"]

    def _boom(*args, **kwargs):
        raise RuntimeError("forced audit failure")

    monkeypatch.setattr(settlement_domain, "record_audit_event", _boom)
    _install_real_db_override(real_factory)
    try:
        with TestClient(
            app, headers=TRUSTED_ORIGIN, raise_server_exceptions=False
        ) as tc:
            cookie = _login(tc, email)
            _use_cookie(tc, cookie)
            res = _settle(
                tc, ws_id, pay_id, _payload("sandbox-rollback")
            )
            assert res.status_code == 500, res.text

        with real_factory() as read_db:
            assert _count(read_db, Payout, Payout.workspace_id == ws_id) == 0
            assert (
                _count(read_db, PayoutItem, PayoutItem.workspace_id == ws_id) == 0
            )
            assert (
                _count(
                    read_db,
                    AuditEvent,
                    AuditEvent.workspace_id == ws_id,
                    AuditEvent.action == "payout.settled",
                )
                == 0
            )
            receipt = read_db.get(Receipt, receipt_id)
            assert receipt is not None and receipt.payout_id is None
            payment = read_db.get(SandboxPayment, pay_id)
            assert payment is not None
            assert payment.status == "succeeded"
            assert payment.estimated_fee_minor == 20_000
            assert payment.estimated_tax_minor == 0
            assert payment.estimated_net_minor == 980_000
            inv = read_db.get(Invoice, inv_id)
            assert inv is not None
            assert inv.payment_status == "paid"
            assert inv.version == 1
            active_alloc = int(
                read_db.scalar(
                    select(
                        func.coalesce(func.sum(PaymentAllocation.amount_minor), 0)
                    ).where(
                        PaymentAllocation.workspace_id == ws_id,
                        PaymentAllocation.invoice_id == inv_id,
                        PaymentAllocation.status == "active",
                    )
                )
                or 0
            )
            assert active_alloc == 1_000_000
    finally:
        app.dependency_overrides.clear()
        _cleanup_real_workspace(real_factory, [ws_id], [user_id])
