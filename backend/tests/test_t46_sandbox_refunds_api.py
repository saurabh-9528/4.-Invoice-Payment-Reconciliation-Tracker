"""T4.6: in-house sandbox refunds (FR-11 / QA-09) — focused API tests.

Run once against disposable PostgreSQL port 55432 at head ``t46a1b2c3d4e``:
    DATABASE_URL=postgresql+psycopg2://invoice_app:<pw>@127.0.0.1:55432/invoice_tracker \
        python -m pytest tests/test_t46_sandbox_refunds_api.py -v

Covers:
- Schema, constraints, partial unique payout_items.refund_id, processed-refund
  immutability trigger (rejects direct UPDATE/DELETE; permits user DELETE->NULL
  and workspace cascade delete);
- QA-09: ₹3,000 processed refund on ₹10,000 capture reopens exact ₹3,000
  outstanding (`partial`) while preserving original receipt and allocation;
- Pending/failed lifecycle and `pending -> processed` replacing its own
  reservation without double-counting in the capture cap;
- Combined refund + chargeback capture exposure cap (`F + P_ref + L_cb + P_cb <= R`)
  enforced symmetrically on both refund and chargeback endpoints;
- Verbatim event replay before state/period checks and 409 conflicts on event ID
  mismatch; auth, trusted-origin, sandbox-flag, and workspace-isolation gates;
- Preserved settled/reconciled payouts & bank matches, exact-once deduction from
  a later sufficient payout, and 409 net-insufficiency rejection with zero writes;
- Closed-period guard (422 PERIOD_CLOSED) on processed refunds and historical
  aging / snapshot cutoff consistency (`refund_date <= as_of`);
- Refunded funds unavailable for reallocation (`0` available), including after
  reversal paths (`reverse_match`);
- Real-commit rollback atomicity and concurrent race safety.
"""

from __future__ import annotations

import sys
import threading
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, func, inspect, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import settings
from app.core.database import get_db
from app.core.portal_tokens import hash_portal_token
from app.core.security import SESSION_COOKIE_NAME, hash_password
from app.domain import refunds as refunds_domain
from app.domain import settlement as settlement_domain
from app.domain.payments import (
    compute_invoice_outstanding_minor,
    receipt_availability_minor,
)
from app.domain.periods import workspace_day
from app.main import app
from app.models.base import utc_now
from app.models.core import (
    AuditEvent,
    BankAccount,
    BankTransaction,
    ClosedPeriod,
    CreditNote,
    Customer,
    ImportBatch,
    Invoice,
    Membership,
    PaymentAllocation,
    Payout,
    PayoutItem,
    Receipt,
    ReconciliationMatch,
    Refund,
    RefundEvent,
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
    """Fail-closed guard: disposable DB identity and T4.6 Alembic head."""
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
    """Real-commit session factory for trigger/atomicity/concurrency tests."""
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
            cleanup_db.execute(
                delete(PayoutItem).where(PayoutItem.workspace_id == ws_id)
            )
            cleanup_db.execute(
                delete(RefundEvent).where(RefundEvent.workspace_id == ws_id)
            )
            cleanup_db.execute(delete(Workspace).where(Workspace.id == ws_id))
        if user_ids:
            cleanup_db.execute(delete(User).where(User.id.in_(user_ids)))
        cleanup_db.commit()


def _seed_member(db: Session, workspace_id: uuid.UUID, label: str, role: str) -> User:
    suffix = uuid.uuid4().hex[:8]
    user = User(
        email=f"t46-{label}-{suffix}@acme.in",
        full_name=f"T4.6 {label}",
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
        name=f"T4.6 {label} {suffix}", timezone="Asia/Kolkata", base_currency="INR"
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
    issue_date: date = date(2026, 12, 1),
    due_date: date = date(2026, 12, 31),
) -> Invoice:
    inv_id = uuid.uuid4()
    inv = Invoice(
        id=inv_id,
        workspace_id=workspace_id,
        customer_id=customer_id,
        invoice_number=f"INV-{uuid.uuid4().hex[:8].upper()}",
        financial_year="2026-27",
        lifecycle_status="issued",
        payment_status="unpaid",
        issue_date=issue_date,
        due_date=due_date,
        currency_code="INR",
        subtotal_minor=total_minor,
        tax_total_minor=0,
        total_minor=total_minor,
        portal_token_hash=hash_portal_token(f"tok-{inv_id}"),
        portal_token_expires_at=utc_now() + timedelta(hours=2),
    )
    db.add(inv)
    db.flush()
    return inv


def _login_cookie(client: TestClient, email: str) -> dict[str, str]:
    resp = client.post(
        "/v1/auth/login",
        json={"email": email, "password": PASSWORD},
        headers=TRUSTED_ORIGIN,
    )
    assert resp.status_code == 200, resp.text
    cookie = resp.cookies.get(SESSION_COOKIE_NAME)
    assert cookie
    client.cookies.clear()
    return {SESSION_COOKIE_NAME: cookie}


def _create_captured_sandbox_payment(
    db: Session,
    client: TestClient,
    cookies: dict[str, str],
    workspace_id: uuid.UUID,
    invoice_id: uuid.UUID,
    *,
    suffix: str | None = None,
) -> dict[str, str]:
    tag = suffix or uuid.uuid4().hex[:8]
    init_resp = client.post(
        f"/v1/portal/invoices/tok-{invoice_id}/pay",
        headers=TRUSTED_ORIGIN,
    )
    assert init_resp.status_code in (200, 201), init_resp.text
    payment_id = init_resp.json()["payment_id"]

    sim_resp = client.post(
        f"/v1/workspaces/{workspace_id}/sandbox-payments/{payment_id}/simulate",
        json={"event_id": f"evt-cap-{tag}", "outcome": "success"},
        cookies=cookies,
        headers=TRUSTED_ORIGIN,
    )
    assert sim_resp.status_code in (200, 201), sim_resp.text
    sim_body = sim_resp.json()
    receipt_id = sim_body["receipt_id"]
    alloc_id = db.scalar(
        select(PaymentAllocation.id).where(
            PaymentAllocation.workspace_id == workspace_id,
            PaymentAllocation.receipt_id == uuid.UUID(receipt_id),
            PaymentAllocation.status == "active",
        )
    )
    assert alloc_id is not None
    return {
        "payment_id": payment_id,
        "receipt_id": receipt_id,
        "allocation_id": str(alloc_id),
    }


def _sim_refund(
    client: TestClient,
    cookies: dict[str, str],
    workspace_id: uuid.UUID,
    payment_id: str | uuid.UUID,
    *,
    event_id: str,
    provider_refund_id: str,
    outcome: str,
    amount_minor: int,
    reason: str | None = None,
    headers: dict[str, str] | None = None,
):
    payload: dict[str, object] = {
        "event_id": event_id,
        "provider_refund_id": provider_refund_id,
        "outcome": outcome,
        "amount_minor": amount_minor,
    }
    if reason is not None:
        payload["reason"] = reason
    return client.post(
        f"/v1/workspaces/{workspace_id}/sandbox-payments/{payment_id}/refunds/simulate",
        json=payload,
        cookies=cookies,
        headers=headers or TRUSTED_ORIGIN,
    )


def _sim_chargeback(
    client: TestClient,
    cookies: dict[str, str],
    workspace_id: uuid.UUID,
    payment_id: str | uuid.UUID,
    *,
    event_id: str,
    provider_chargeback_id: str,
    outcome: str,
    amount_minor: int,
):
    return client.post(
        f"/v1/workspaces/{workspace_id}/sandbox-payments/{payment_id}/chargebacks/simulate",
        json={
            "event_id": event_id,
            "provider_chargeback_id": provider_chargeback_id,
            "outcome": outcome,
            "amount_minor": amount_minor,
        },
        cookies=cookies,
        headers=TRUSTED_ORIGIN,
    )


def _settle(
    client: TestClient,
    cookies: dict[str, str],
    workspace_id: uuid.UUID,
    payment_id: str | uuid.UUID,
    *,
    payout_id: str,
    gross_minor: int,
    fee_minor: int = 20_000,
    tax_minor: int = 3_600,
    settlement_date: str = SETTLEMENT_DATE,
):
    return client.post(
        f"/v1/workspaces/{workspace_id}/sandbox-payments/{payment_id}/settle",
        json={
            "provider_payout_id": payout_id,
            "settlement_date": settlement_date,
            "fee_minor": fee_minor,
            "tax_on_fee_minor": tax_minor,
            "net_minor": gross_minor - fee_minor - tax_minor,
        },
        cookies=cookies,
        headers=TRUSTED_ORIGIN,
    )


# ---------------------------------------------------------------------------
# 1. Schema, constraints, and processed-refund immutability trigger
# ---------------------------------------------------------------------------


def test_schema_constraints_and_immutability_trigger(db_engine, real_factory):
    inspector = inspect(db_engine)
    tables = set(inspector.get_table_names())
    assert {"refunds", "refund_events"} <= tables

    payout_cols = {col["name"] for col in inspector.get_columns("payouts")}
    assert "refund_minor" in payout_cols

    item_cols = {col["name"] for col in inspector.get_columns("payout_items")}
    assert "refund_id" in item_cols

    item_indexes = {idx["name"] for idx in inspector.get_indexes("payout_items")}
    assert "uq_payout_items_ws_refund" in item_indexes

    refund_event_uqs = {
        uq["name"] for uq in inspector.get_unique_constraints("refund_events")
    }
    assert "uq_refund_events_provider_event_id" in refund_event_uqs

    # Exercise trigger in real transactions:
    ws_ids: list[uuid.UUID] = []
    user_ids: list[uuid.UUID] = []
    try:
        with real_factory() as db:
            ws, owner, customer = _seed_workspace_owner(db, "trig")
            ws_ids.append(ws.id)
            user_ids.append(owner.id)
            inv = _seed_invoice(db, workspace_id=ws.id, customer_id=customer.id)
            pay = SandboxPayment(
                workspace_id=ws.id,
                invoice_id=inv.id,
                status="succeeded",
                amount_minor=1_000_000,
                currency_code="INR",
                estimated_fee_minor=20_000,
                estimated_tax_minor=3_600,
                estimated_net_minor=976_400,
            )
            db.add(pay)
            db.flush()
            rcpt = Receipt(
                workspace_id=ws.id,
                customer_id=customer.id,
                source_type="gateway",
                reference=f"sandbox:{pay.id}",
                receipt_date=date(2026, 12, 10),
                currency_code="INR",
                amount_minor=1_000_000,
                status="confirmed",
                gateway_payment_id=str(pay.id),
                version=1,
            )
            db.add(rcpt)
            db.flush()
            alloc = PaymentAllocation(
                workspace_id=ws.id,
                receipt_id=rcpt.id,
                invoice_id=inv.id,
                amount_minor=1_000_000,
                status="active",
                allocated_at=utc_now(),
                version=1,
            )
            db.add(alloc)
            db.flush()

            pending_ref = Refund(
                workspace_id=ws.id,
                provider="sandbox",
                provider_refund_id="rfnd-trig-pend",
                sandbox_payment_id=pay.id,
                receipt_id=rcpt.id,
                payment_allocation_id=alloc.id,
                invoice_id=inv.id,
                amount_minor=200_000,
                currency_code="INR",
                refund_date=date(2026, 12, 15),
                status="pending",
                opened_at=utc_now(),
                processed_at=None,
                created_by=owner.id,
                version=1,
            )
            proc_ref = Refund(
                workspace_id=ws.id,
                provider="sandbox",
                provider_refund_id="rfnd-trig-proc",
                sandbox_payment_id=pay.id,
                receipt_id=rcpt.id,
                payment_allocation_id=alloc.id,
                invoice_id=inv.id,
                amount_minor=300_000,
                currency_code="INR",
                refund_date=date(2026, 12, 15),
                status="processed",
                opened_at=utc_now(),
                processed_at=utc_now(),
                created_by=owner.id,
                version=1,
            )
            db.add_all([pending_ref, proc_ref])
            db.commit()
            pending_id = pending_ref.id
            proc_id = proc_ref.id
            owner_id = owner.id
            ws_id = ws.id

        # Pending row CAN be updated cleanly.
        with real_factory() as db:
            db.execute(
                text(
                    "UPDATE refunds SET reason = 'updated-pending' WHERE id = :id"
                ),
                {"id": pending_id},
            )
            db.commit()

        # Processed row rejects direct UPDATE.
        with real_factory() as db:
            with pytest.raises(DBAPIError, match="Processed refund records are immutable"):
                db.execute(
                    text("UPDATE refunds SET amount_minor = 100 WHERE id = :id"),
                    {"id": proc_id},
                )
            db.rollback()

        # Processed row rejects direct DELETE while workspace exists.
        with real_factory() as db:
            with pytest.raises(DBAPIError, match="Processed refund records are immutable"):
                db.execute(text("DELETE FROM refunds WHERE id = :id"), {"id": proc_id})
            db.rollback()

        # User deletion sets created_by -> NULL cleanly despite immutability trigger.
        with real_factory() as db:
            db.execute(text("DELETE FROM users WHERE id = :uid"), {"uid": owner_id})
            db.commit()
        with real_factory() as db:
            cb_by = db.scalar(
                select(Refund.created_by).where(Refund.id == proc_id)
            )
            assert cb_by is None

        # Workspace cascade teardown deletes processed refund cleanly.
        with real_factory() as db:
            db.execute(text("DELETE FROM workspaces WHERE id = :wid"), {"wid": ws_id})
            db.commit()
        ws_ids.clear()
        user_ids.clear()
    finally:
        _cleanup_real_workspace(real_factory, ws_ids, user_ids)


# ---------------------------------------------------------------------------
# 2. QA-09: ₹3,000 refund on ₹10,000 capture reopens exact ₹3,000 outstanding
# ---------------------------------------------------------------------------


def test_qa09_partial_refund_reopens_exact_outstanding_and_preserves_receipt_allocation(
    client: TestClient, db_session: Session
):
    ws, owner, customer = _seed_workspace_owner(db_session, "qa09")
    inv = _seed_invoice(
        db_session, workspace_id=ws.id, customer_id=customer.id, total_minor=1_000_000
    )
    cookies = _login_cookie(client, owner.email)
    cap = _create_captured_sandbox_payment(
        db_session, client, cookies, ws.id, inv.id, suffix="qa09"
    )

    # Paid in full prior to refund.
    inv_before = client.get(
        f"/v1/workspaces/{ws.id}/invoices/{inv.id}", cookies=cookies
    ).json()
    assert inv_before["payment_status"] == "paid"
    assert inv_before["outstanding_minor"] == 0

    resp = _sim_refund(
        client,
        cookies,
        ws.id,
        cap["payment_id"],
        event_id="evt-qa09-1",
        provider_refund_id="rfnd-qa09-1",
        outcome="processed",
        amount_minor=300_000,
        reason="Customer returned 30% of order",
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["status"] == "processed"
    assert body["amount_minor"] == 300_000
    assert body["invoice_payment_status"] == "partial"
    assert body["invoice_outstanding_minor"] == 300_000
    assert body["receipt_available_minor"] == 0
    assert body["remaining_capture_capacity_minor"] == 700_000

    # Shared invoice detail reflects exact ₹3,000 outstanding (`partial`).
    inv_after = client.get(
        f"/v1/workspaces/{ws.id}/invoices/{inv.id}", cookies=cookies
    ).json()
    assert inv_after["payment_status"] == "partial"
    assert inv_after["outstanding_minor"] == 300_000

    # Original receipt & allocation remain intact (`amount_minor == 1_000_000`, `active`).
    rcpt_row = db_session.get(Receipt, uuid.UUID(cap["receipt_id"]))
    alloc_row = db_session.get(PaymentAllocation, uuid.UUID(cap["allocation_id"]))
    assert rcpt_row is not None and rcpt_row.amount_minor == 1_000_000
    assert rcpt_row.status == "confirmed"
    assert alloc_row is not None and alloc_row.amount_minor == 1_000_000
    assert alloc_row.status == "active"

    # Second ₹7,000 refund brings invoice back to ₹10,000 `unpaid`.
    resp2 = _sim_refund(
        client,
        cookies,
        ws.id,
        cap["payment_id"],
        event_id="evt-qa09-2",
        provider_refund_id="rfnd-qa09-2",
        outcome="processed",
        amount_minor=700_000,
    )
    assert resp2.status_code == 201, resp2.text
    assert resp2.json()["invoice_payment_status"] == "unpaid"
    assert resp2.json()["invoice_outstanding_minor"] == 1_000_000
    assert resp2.json()["remaining_capture_capacity_minor"] == 0


# ---------------------------------------------------------------------------
# 3. Pending/failed lifecycle and pending -> processed reservation replacement
# ---------------------------------------------------------------------------


def test_pending_failed_and_pending_to_processed_reservation_replacement(
    client: TestClient, db_session: Session
):
    ws, owner, customer = _seed_workspace_owner(db_session, "lifecycle")
    inv = _seed_invoice(
        db_session, workspace_id=ws.id, customer_id=customer.id, total_minor=1_000_000
    )
    cookies = _login_cookie(client, owner.email)
    cap = _create_captured_sandbox_payment(
        db_session, client, cookies, ws.id, inv.id, suffix="lc"
    )

    # 1) Pending ₹4,000 refund: invoice unchanged (`paid`, 0 outstanding), cap = 600k.
    r_pend = _sim_refund(
        client,
        cookies,
        ws.id,
        cap["payment_id"],
        event_id="evt-lc-1",
        provider_refund_id="rfnd-lc-a",
        outcome="pending",
        amount_minor=400_000,
    )
    assert r_pend.status_code == 201, r_pend.text
    assert r_pend.json()["status"] == "pending"
    assert r_pend.json()["processed_at"] is None
    assert r_pend.json()["invoice_payment_status"] == "paid"
    assert r_pend.json()["invoice_outstanding_minor"] == 0
    assert r_pend.json()["remaining_capture_capacity_minor"] == 600_000

    # 2) Competing ₹7,000 refund blocked by reservation (409 REFUND_EXCEEDS_CAPTURE).
    r_over = _sim_refund(
        client,
        cookies,
        ws.id,
        cap["payment_id"],
        event_id="evt-lc-over",
        provider_refund_id="rfnd-lc-b",
        outcome="pending",
        amount_minor=700_000,
    )
    assert r_over.status_code == 409
    assert r_over.json()["detail"]["code"] == "REFUND_EXCEEDS_CAPTURE"

    # 3) Failed frees the reservation (`remaining_capture_capacity_minor == 1_000_000`).
    r_fail = _sim_refund(
        client,
        cookies,
        ws.id,
        cap["payment_id"],
        event_id="evt-lc-2",
        provider_refund_id="rfnd-lc-a",
        outcome="failed",
        amount_minor=400_000,
    )
    assert r_fail.status_code == 200, r_fail.text
    assert r_fail.json()["status"] == "failed"
    assert r_fail.json()["remaining_capture_capacity_minor"] == 1_000_000
    assert r_fail.json()["invoice_outstanding_minor"] == 0

    # Failed is terminal for that provider_refund_id.
    r_retry_bad = _sim_refund(
        client,
        cookies,
        ws.id,
        cap["payment_id"],
        event_id="evt-lc-2b",
        provider_refund_id="rfnd-lc-a",
        outcome="processed",
        amount_minor=400_000,
    )
    assert r_retry_bad.status_code == 409
    assert r_retry_bad.json()["detail"]["code"] == "REFUND_STATE_CONFLICT"

    # 4) New pending ₹4,000 -> processed replaces the SAME reservation!
    r_pend2 = _sim_refund(
        client,
        cookies,
        ws.id,
        cap["payment_id"],
        event_id="evt-lc-3",
        provider_refund_id="rfnd-lc-c",
        outcome="pending",
        amount_minor=400_000,
    )
    assert r_pend2.status_code == 201

    r_proc2 = _sim_refund(
        client,
        cookies,
        ws.id,
        cap["payment_id"],
        event_id="evt-lc-4",
        provider_refund_id="rfnd-lc-c",
        outcome="processed",
        amount_minor=400_000,
    )
    assert r_proc2.status_code == 200, r_proc2.text
    assert r_proc2.json()["status"] == "processed"
    assert r_proc2.json()["processed_at"] is not None
    assert r_proc2.json()["invoice_payment_status"] == "partial"
    assert r_proc2.json()["invoice_outstanding_minor"] == 400_000
    # Remaining cap is 600k (NOT 200k): pending -> processed replaced same reservation.
    assert r_proc2.json()["remaining_capture_capacity_minor"] == 600_000

    # Full remaining ₹6,000 succeeds right after, proving no double-count.
    r_rem = _sim_refund(
        client,
        cookies,
        ws.id,
        cap["payment_id"],
        event_id="evt-lc-5",
        provider_refund_id="rfnd-lc-d",
        outcome="processed",
        amount_minor=600_000,
    )
    assert r_rem.status_code == 201, r_rem.text
    assert r_rem.json()["remaining_capture_capacity_minor"] == 0
    assert r_rem.json()["invoice_outstanding_minor"] == 1_000_000

    # Processed -> failed rejected with 409 REFUND_STATE_CONFLICT.
    r_bad_after = _sim_refund(
        client,
        cookies,
        ws.id,
        cap["payment_id"],
        event_id="evt-lc-6",
        provider_refund_id="rfnd-lc-c",
        outcome="failed",
        amount_minor=400_000,
    )
    assert r_bad_after.status_code == 409
    assert r_bad_after.json()["detail"]["code"] == "REFUND_STATE_CONFLICT"


# ---------------------------------------------------------------------------
# 4. Combined refund + chargeback capture exposure cap
# ---------------------------------------------------------------------------


def test_combined_refund_and_chargeback_capture_cap(
    client: TestClient, db_session: Session
):
    ws, owner, customer = _seed_workspace_owner(db_session, "combo")
    inv = _seed_invoice(
        db_session, workspace_id=ws.id, customer_id=customer.id, total_minor=1_000_000
    )
    cookies = _login_cookie(client, owner.email)
    cap = _create_captured_sandbox_payment(
        db_session, client, cookies, ws.id, inv.id, suffix="cmb"
    )

    # ₹4,000 processed refund + ₹3,000 pending refund = ₹7,000 exposure.
    assert (
        _sim_refund(
            client,
            cookies,
            ws.id,
            cap["payment_id"],
            event_id="evt-cmb-r1",
            provider_refund_id="rfnd-cmb-1",
            outcome="processed",
            amount_minor=400_000,
        ).status_code
        == 201
    )
    assert (
        _sim_refund(
            client,
            cookies,
            ws.id,
            cap["payment_id"],
            event_id="evt-cmb-r2",
            provider_refund_id="rfnd-cmb-2",
            outcome="pending",
            amount_minor=300_000,
        ).status_code
        == 201
    )

    # ₹4,000 chargeback exceeds combined remaining ₹3,000 -> 409 CHARGEBACK_EXCEEDS_CAPTURE.
    cb_over = _sim_chargeback(
        client,
        cookies,
        ws.id,
        cap["payment_id"],
        event_id="evt-cmb-cb-over",
        provider_chargeback_id="cb-cmb-over",
        outcome="provisional",
        amount_minor=400_000,
    )
    assert cb_over.status_code == 409
    assert cb_over.json()["detail"]["code"] == "CHARGEBACK_EXCEEDS_CAPTURE"

    # ₹3,000 provisional chargeback fills remaining cap to exact 0.
    cb_fit = _sim_chargeback(
        client,
        cookies,
        ws.id,
        cap["payment_id"],
        event_id="evt-cmb-cb1",
        provider_chargeback_id="cb-cmb-1",
        outcome="provisional",
        amount_minor=300_000,
    )
    assert cb_fit.status_code in (200, 201), cb_fit.text

    # Pending refund -> processed replaces its own reservation even when remaining == 0!
    r2_proc = _sim_refund(
        client,
        cookies,
        ws.id,
        cap["payment_id"],
        event_id="evt-cmb-r2-proc",
        provider_refund_id="rfnd-cmb-2",
        outcome="processed",
        amount_minor=300_000,
    )
    assert r2_proc.status_code == 200, r2_proc.text
    assert r2_proc.json()["remaining_capture_capacity_minor"] == 0
    assert r2_proc.json()["invoice_outstanding_minor"] == 700_000

    # Provisional chargeback -> lost replaces its own reservation -> total outstanding 1,000k.
    cb_lost = _sim_chargeback(
        client,
        cookies,
        ws.id,
        cap["payment_id"],
        event_id="evt-cmb-cb1-lost",
        provider_chargeback_id="cb-cmb-1",
        outcome="lost",
        amount_minor=300_000,
    )
    assert cb_lost.status_code == 200, cb_lost.text
    assert cb_lost.json()["invoice_outstanding_minor"] == 1_000_000

    # Even ₹1 refund now fails with 409 REFUND_EXCEEDS_CAPTURE.
    r_one = _sim_refund(
        client,
        cookies,
        ws.id,
        cap["payment_id"],
        event_id="evt-cmb-r-one",
        provider_refund_id="rfnd-cmb-one",
        outcome="pending",
        amount_minor=1,
    )
    assert r_one.status_code == 409
    assert r_one.json()["detail"]["code"] == "REFUND_EXCEEDS_CAPTURE"


# ---------------------------------------------------------------------------
# 5. Event replay, conflict guards, auth, origin, sandbox & workspace isolation
# ---------------------------------------------------------------------------


def test_event_replay_conflicts_and_auth_origin_sandbox_gates(
    client: TestClient, db_session: Session, monkeypatch
):
    ws1, owner1, cust1 = _seed_workspace_owner(db_session, "auth1")
    ws2, owner2, _cust2 = _seed_workspace_owner(db_session, "auth2")
    auditor = _seed_member(db_session, ws1.id, "auditor", "auditor")
    inv1 = _seed_invoice(
        db_session, workspace_id=ws1.id, customer_id=cust1.id, total_minor=1_000_000
    )
    inv1_b = _seed_invoice(
        db_session, workspace_id=ws1.id, customer_id=cust1.id, total_minor=500_000
    )

    owner_cookies = _login_cookie(client, owner1.email)
    auditor_cookies = _login_cookie(client, auditor.email)
    other_cookies = _login_cookie(client, owner2.email)

    cap1 = _create_captured_sandbox_payment(
        db_session, client, owner_cookies, ws1.id, inv1.id, suffix="a1"
    )
    cap1_b = _create_captured_sandbox_payment(
        db_session, client, owner_cookies, ws1.id, inv1_b.id, suffix="a1b"
    )

    # Unauthenticated -> 401
    assert (
        client.post(
            f"/v1/workspaces/{ws1.id}/sandbox-payments/{cap1['payment_id']}/refunds/simulate",
            json={
                "event_id": "evt-unauth",
                "provider_refund_id": "rfnd-unauth",
                "outcome": "processed",
                "amount_minor": 100_000,
            },
            headers=TRUSTED_ORIGIN,
        ).status_code
        == 401
    )

    # Untrusted origin -> 403
    assert (
        _sim_refund(
            client,
            owner_cookies,
            ws1.id,
            cap1["payment_id"],
            event_id="evt-bad-orig",
            provider_refund_id="rfnd-bad-orig",
            outcome="processed",
            amount_minor=100_000,
            headers=UNTRUSTED_ORIGIN,
        ).status_code
        == 403
    )

    # Auditor lacks RECONCILIATION_WRITE -> 403
    assert (
        _sim_refund(
            client,
            auditor_cookies,
            ws1.id,
            cap1["payment_id"],
            event_id="evt-auditor",
            provider_refund_id="rfnd-auditor",
            outcome="processed",
            amount_minor=100_000,
        ).status_code
        == 403
    )

    # Cross-workspace actor -> 403
    assert (
        _sim_refund(
            client,
            other_cookies,
            ws1.id,
            cap1["payment_id"],
            event_id="evt-xws",
            provider_refund_id="rfnd-xws",
            outcome="processed",
            amount_minor=100_000,
        ).status_code
        == 403
    )

    # Create first refund event.
    first = _sim_refund(
        client,
        owner_cookies,
        ws1.id,
        cap1["payment_id"],
        event_id="evt-replay-1",
        provider_refund_id="rfnd-replay-1",
        outcome="processed",
        amount_minor=300_000,
        reason="exact",
    )
    assert first.status_code == 201, first.text

    # Replaying identical event after closing the period & changing invoice state
    # still returns the verbatim stored response (before period/mutable checks).
    ws_today = workspace_day(utc_now(), ws1)
    cur_ym = f"{ws_today.year:04d}-{ws_today.month:02d}"
    close_resp = client.post(
        f"/v1/workspaces/{ws1.id}/periods/{cur_ym}/close",
        cookies=owner_cookies,
        headers={**TRUSTED_ORIGIN, "Idempotency-Key": f"close-rpl-{uuid.uuid4().hex[:6]}"},
    )
    assert close_resp.status_code in (200, 201), close_resp.text

    replay = _sim_refund(
        client,
        owner_cookies,
        ws1.id,
        cap1["payment_id"],
        event_id="evt-replay-1",
        provider_refund_id="rfnd-replay-1",
        outcome="processed",
        amount_minor=300_000,
        reason="exact",
    )
    assert replay.status_code == 201
    assert replay.json() == first.json()

    # Sandbox disabled check happens before replay too.
    with monkeypatch.context() as mp:
        mp.setattr(settings, "payment_provider", "razorpay")
        disabled = _sim_refund(
            client,
            owner_cookies,
            ws1.id,
            cap1["payment_id"],
            event_id="evt-replay-1",
            provider_refund_id="rfnd-replay-1",
            outcome="processed",
            amount_minor=300_000,
            reason="exact",
        )
        assert disabled.status_code in (403, 404)

    # Reusing same event_id with altered amount / outcome / reason / payment -> 409 conflict.
    for kwargs in [
        {
            "payment_id": cap1["payment_id"],
            "provider_refund_id": "rfnd-replay-1",
            "outcome": "processed",
            "amount_minor": 200_000,
            "reason": "exact",
        },
        {
            "payment_id": cap1["payment_id"],
            "provider_refund_id": "rfnd-replay-other",
            "outcome": "processed",
            "amount_minor": 300_000,
            "reason": "exact",
        },
        {
            "payment_id": cap1_b["payment_id"],
            "provider_refund_id": "rfnd-replay-1",
            "outcome": "processed",
            "amount_minor": 300_000,
            "reason": "exact",
        },
    ]:
        pid = kwargs.pop("payment_id")
        conflict = _sim_refund(
            client,
            owner_cookies,
            ws1.id,
            pid,
            event_id="evt-replay-1",
            **kwargs,  # type: ignore[arg-type]
        )
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["code"] == "REFUND_EVENT_ID_CONFLICT"


# ---------------------------------------------------------------------------
# 6. Preserved settled/reconciled payout + later payout deduction + insufficiency
# ---------------------------------------------------------------------------


def test_settled_reconciled_payout_preserved_and_later_payout_deduction(
    client: TestClient, db_session: Session
):
    ws, owner, customer = _seed_workspace_owner(db_session, "settle")
    inv1 = _seed_invoice(
        db_session, workspace_id=ws.id, customer_id=customer.id, total_minor=1_000_000
    )
    inv2 = _seed_invoice(
        db_session, workspace_id=ws.id, customer_id=customer.id, total_minor=200_000
    )
    inv3 = _seed_invoice(
        db_session, workspace_id=ws.id, customer_id=customer.id, total_minor=800_000
    )
    inv4 = _seed_invoice(
        db_session, workspace_id=ws.id, customer_id=customer.id, total_minor=500_000
    )
    cookies = _login_cookie(client, owner.email)

    cap1 = _create_captured_sandbox_payment(
        db_session, client, cookies, ws.id, inv1.id, suffix="s1"
    )
    cap2 = _create_captured_sandbox_payment(
        db_session, client, cookies, ws.id, inv2.id, suffix="s2"
    )
    cap3 = _create_captured_sandbox_payment(
        db_session, client, cookies, ws.id, inv3.id, suffix="s3"
    )
    cap4 = _create_captured_sandbox_payment(
        db_session, client, cookies, ws.id, inv4.id, suffix="s4"
    )

    # Settle Capture #1 -> net_minor = 976_400; match it to a bank transaction so it is reconciled.
    s1 = _settle(
        client,
        cookies,
        ws.id,
        cap1["payment_id"],
        payout_id="pout-t46-1",
        gross_minor=1_000_000,
    )
    assert s1.status_code == 201, s1.text
    payout1_id = uuid.UUID(s1.json()["payout_id"])
    payout1_net = s1.json()["net_minor"]

    acct = BankAccount(
        workspace_id=ws.id,
        account_name="Main",
        bank_name="HDFC",
        masked_account_no="XXXX1234",
        currency_code="INR",
    )
    db_session.add(acct)
    db_session.flush()
    imp = ImportBatch(
        workspace_id=ws.id,
        bank_account_id=acct.id,
        filename="stmt.csv",
        file_sha256="a" * 64,
        storage_key="s3://bucket/stmt.csv",
        status="committed",
        uploaded_by=owner.id,
    )
    db_session.add(imp)
    db_session.flush()
    btxn = BankTransaction(
        workspace_id=ws.id,
        bank_account_id=acct.id,
        import_batch_id=imp.id,
        txn_date=date(2026, 12, 16),
        amount_minor=payout1_net,
        direction="credit",
        external_txn_ref=f"UTR-{uuid.uuid4().hex[:10]}",
        raw_description="Razorpay Settlement 1",
        normalized_description="razorpay settlement 1",
        dedup_fingerprint=f"fp-{uuid.uuid4().hex}",
        duplicate_review_status="none",
        reconciliation_status="unmatched",
        version=1,
    )
    db_session.add(btxn)
    db_session.flush()

    m_resp = client.post(
        f"/v1/workspaces/{ws.id}/reconciliations",
        json={
            "bank_transaction_id": str(btxn.id),
            "mode": "payout",
            "payout_id": str(payout1_id),
            "expected_bank_txn_version": 1,
            "expected_payout_version": 1,
        },
        cookies=cookies,
        headers={**TRUSTED_ORIGIN, "Idempotency-Key": f"match-p1-{uuid.uuid4().hex[:6]}"},
    )
    assert m_resp.status_code in (200, 201), m_resp.text
    payout1_row = db_session.get(Payout, payout1_id)
    assert payout1_row is not None and payout1_row.status == "reconciled"
    items1_before = [
        (i.id, i.item_type, i.amount_minor)
        for i in db_session.scalars(
            select(PayoutItem).where(PayoutItem.payout_id == payout1_id)
        ).all()
    ]

    # Process ₹3,000 refund against Capture #1.
    r1 = _sim_refund(
        client,
        cookies,
        ws.id,
        cap1["payment_id"],
        event_id="evt-s1-r1",
        provider_refund_id="rfnd-s1-1",
        outcome="processed",
        amount_minor=300_000,
    )
    assert r1.status_code == 201, r1.text
    refund_id = uuid.UUID(r1.json()["id"])

    # Original reconciled Payout #1 and its items remain completely untouched!
    db_session.expire_all()
    payout1_after = db_session.get(Payout, payout1_id)
    assert payout1_after is not None
    assert payout1_after.status == "reconciled"
    assert payout1_after.net_minor == payout1_net
    assert payout1_after.refund_minor == 0
    assert [
        (i.id, i.item_type, i.amount_minor)
        for i in db_session.scalars(
            select(PayoutItem).where(PayoutItem.payout_id == payout1_id)
        ).all()
    ] == items1_before

    # Insufficient settlement on Capture #2 (net ~ 195k < 300k refund) rejects cleanly with 409.
    s2 = _settle(
        client,
        cookies,
        ws.id,
        cap2["payment_id"],
        payout_id="pout-t46-2-insuff",
        gross_minor=200_000,
        fee_minor=4_000,
        tax_minor=720,
    )
    assert s2.status_code == 409, s2.text
    assert s2.json()["detail"]["code"] == "PAYOUT_REFUND_EXCEEDS_NET"
    assert (
        db_session.scalar(
            select(Payout).where(
                Payout.workspace_id == ws.id, Payout.provider_payout_id == "pout-t46-2-insuff"
            )
        )
        is None
    )

    # Sufficient settlement on Capture #3 (net = 781_120) deducts ₹3,000 refund once!
    s3 = _settle(
        client,
        cookies,
        ws.id,
        cap3["payment_id"],
        payout_id="pout-t46-3",
        gross_minor=800_000,
        fee_minor=16_000,
        tax_minor=2_880,
    )
    assert s3.status_code == 201, s3.text
    b3 = s3.json()
    assert b3["refund_minor"] == 300_000
    assert b3["net_minor"] == 781_120 - 300_000
    assert b3["items_sum_minor"] == b3["net_minor"]
    assert b3["pending_refunds_remaining"] == 0
    assert b3["refund_items"] == [
        {
            "refund_id": str(refund_id),
            "provider_refund_id": "rfnd-s1-1",
            "amount_minor": -300_000,
        }
    ]

    # Idempotent settle replay on Capture #3 returns 200 cleanly.
    s3_replay = _settle(
        client,
        cookies,
        ws.id,
        cap3["payment_id"],
        payout_id="pout-t46-3",
        gross_minor=800_000,
        fee_minor=16_000,
        tax_minor=2_880,
    )
    assert s3_replay.status_code == 200
    assert s3_replay.json()["refund_minor"] == 300_000

    # Capture #4 does NOT re-deduct the same refund, and Inv #1 stays 300k outstanding.
    s4 = _settle(
        client,
        cookies,
        ws.id,
        cap4["payment_id"],
        payout_id="pout-t46-4",
        gross_minor=500_000,
        fee_minor=10_000,
        tax_minor=1_800,
    )
    assert s4.status_code == 201, s4.text
    assert s4.json()["refund_minor"] == 0
    assert compute_invoice_outstanding_minor(
        db_session, workspace_id=ws.id, invoice_id=inv1.id
    ) == 300_000


# ---------------------------------------------------------------------------
# 7. Closed-period guard & historical aging / snapshot cutoff
# ---------------------------------------------------------------------------


def test_closed_period_guard_and_historical_aging_and_snapshot_cutoff(
    client: TestClient, db_session: Session
):
    ws, owner, customer = _seed_workspace_owner(db_session, "period")
    inv = _seed_invoice(
        db_session,
        workspace_id=ws.id,
        customer_id=customer.id,
        total_minor=1_000_000,
        issue_date=date(2026, 11, 5),
        due_date=date(2026, 11, 15),
    )
    cookies = _login_cookie(client, owner.email)

    ws_today = workspace_day(utc_now(), ws)
    prev_end = ws_today.replace(day=1) - timedelta(days=1)
    inv.issue_date = prev_end.replace(day=5)
    inv.due_date = prev_end.replace(day=15)
    db_session.flush()

    # Capture while period is still open, then close the current period.
    cap = _create_captured_sandbox_payment(
        db_session, client, cookies, ws.id, inv.id, suffix="per"
    )
    cur_ym = f"{ws_today.year:04d}-{ws_today.month:02d}"
    close_cur = client.post(
        f"/v1/workspaces/{ws.id}/periods/{cur_ym}/close",
        cookies=cookies,
        headers={**TRUSTED_ORIGIN, "Idempotency-Key": f"close-guard-{uuid.uuid4().hex[:6]}"},
    )
    assert close_cur.status_code in (200, 201), close_cur.text

    # Pending allowed? Yes (not a balance-changing recognition).
    r_pend = _sim_refund(
        client,
        cookies,
        ws.id,
        cap["payment_id"],
        event_id="evt-per-pend",
        provider_refund_id="rfnd-per-1",
        outcome="pending",
        amount_minor=300_000,
    )
    assert r_pend.status_code == 201

    # Processed blocked by closed current period -> 422 PERIOD_CLOSED!
    r_closed = _sim_refund(
        client,
        cookies,
        ws.id,
        cap["payment_id"],
        event_id="evt-per-proc-closed",
        provider_refund_id="rfnd-per-1",
        outcome="processed",
        amount_minor=300_000,
    )
    assert r_closed.status_code == 422
    assert r_closed.json()["detail"]["code"] == "PERIOD_CLOSED"

    # Reopen current period -> retry processed succeeds.
    reopen_resp = client.post(
        f"/v1/workspaces/{ws.id}/periods/{ws_today.year:04d}-{ws_today.month:02d}/reopen",
        json={"reason": "Book sandbox refund"},
        cookies=cookies,
        headers=TRUSTED_ORIGIN,
    )
    assert reopen_resp.status_code in (200, 201), reopen_resp.text

    r_open = _sim_refund(
        client,
        cookies,
        ws.id,
        cap["payment_id"],
        event_id="evt-per-proc-open",
        provider_refund_id="rfnd-per-1",
        outcome="processed",
        amount_minor=300_000,
    )
    assert r_open.status_code == 200, r_open.text
    eff_date = date.fromisoformat(r_open.json()["refund_date"])

    # Backdate receipt & allocation into prev_end's month so prior month-end
    # snapshot shows 0 outstanding while refund_date (`eff_date`) reopens 300k.
    rcpt_row = db_session.get(Receipt, uuid.UUID(cap["receipt_id"]))
    alloc_row = db_session.get(PaymentAllocation, uuid.UUID(cap["allocation_id"]))
    assert rcpt_row is not None and alloc_row is not None
    rcpt_row.receipt_date = prev_end.replace(day=20)
    alloc_row.allocated_at = datetime(
        prev_end.year, prev_end.month, 20, 6, 0, tzinfo=timezone.utc
    )
    db_session.flush()

    day_before = (eff_date - timedelta(days=1)).isoformat()
    aging_before = client.get(
        f"/v1/workspaces/{ws.id}/reports/aging?as_of={day_before}", cookies=cookies
    )
    assert aging_before.status_code == 200, aging_before.text
    assert aging_before.json()["total_outstanding_minor"] == 0

    aging_on = client.get(
        f"/v1/workspaces/{ws.id}/reports/aging?as_of={eff_date.isoformat()}",
        cookies=cookies,
    )
    assert aging_on.status_code == 200, aging_on.text
    assert aging_on.json()["total_outstanding_minor"] == 300_000

    # Month-end snapshot for prior month excludes current-month refund; current month includes it.
    prev_ym = f"{prev_end.year:04d}-{prev_end.month:02d}"
    prev_close = client.post(
        f"/v1/workspaces/{ws.id}/periods/{prev_ym}/close",
        cookies=cookies,
        headers={**TRUSTED_ORIGIN, "Idempotency-Key": f"close-prev-{uuid.uuid4().hex[:6]}"},
    )
    assert prev_close.status_code in (200, 201), prev_close.text
    prev_snap = client.get(
        f"/v1/workspaces/{ws.id}/periods/{prev_ym}/snapshots/latest", cookies=cookies
    )
    assert prev_snap.status_code == 200
    assert prev_snap.json()["payload_json"]["aging"]["total_outstanding_minor"] == 0

    cur_ym = f"{ws_today.year:04d}-{ws_today.month:02d}"
    cur_close = client.post(
        f"/v1/workspaces/{ws.id}/periods/{cur_ym}/close",
        cookies=cookies,
        headers={**TRUSTED_ORIGIN, "Idempotency-Key": f"close-cur-{uuid.uuid4().hex[:6]}"},
    )
    assert cur_close.status_code in (200, 201), cur_close.text
    cur_snap = client.get(
        f"/v1/workspaces/{ws.id}/periods/{cur_ym}/snapshots/latest", cookies=cookies
    )
    assert cur_snap.status_code == 200
    assert cur_snap.json()["payload_json"]["aging"]["total_outstanding_minor"] == 300_000


# ---------------------------------------------------------------------------
# 8. Refunded funds unavailable for reallocation, including reversal paths
# ---------------------------------------------------------------------------


def test_refunded_funds_unavailable_for_reallocation_including_reversal_paths(
    client: TestClient, db_session: Session
):
    ws, owner, customer = _seed_workspace_owner(db_session, "realloc")
    inv1 = _seed_invoice(
        db_session, workspace_id=ws.id, customer_id=customer.id, total_minor=1_000_000
    )
    inv2 = _seed_invoice(
        db_session, workspace_id=ws.id, customer_id=customer.id, total_minor=500_000
    )
    cookies = _login_cookie(client, owner.email)
    cap = _create_captured_sandbox_payment(
        db_session, client, cookies, ws.id, inv1.id, suffix="real"
    )
    rcpt_id = uuid.UUID(cap["receipt_id"])
    alloc_id = uuid.UUID(cap["allocation_id"])

    # Simulate ₹3,000 processed refund on Capture #1.
    r = _sim_refund(
        client,
        cookies,
        ws.id,
        cap["payment_id"],
        event_id="evt-real-1",
        provider_refund_id="rfnd-real-1",
        outcome="processed",
        amount_minor=300_000,
    )
    assert r.status_code == 201

    # Receipt availability is 0; trying to allocate to inv2 fails.
    assert (
        receipt_availability_minor(db_session, workspace_id=ws.id, receipt_id=rcpt_id)
        == 0
    )
    rcpt_list = client.get(
        f"/v1/workspaces/{ws.id}/receipts", cookies=cookies
    ).json()
    matched_rcpt = next(item for item in rcpt_list if item["id"] == str(rcpt_id))
    assert matched_rcpt["payment_available_minor"] == 0

    bad_alloc = client.post(
        f"/v1/workspaces/{ws.id}/receipts/{rcpt_id}/allocations",
        json={"allocations": [{"invoice_id": str(inv2.id), "amount_minor": 100_000}]},
        cookies=cookies,
        headers={**TRUSTED_ORIGIN, "Idempotency-Key": "alloc-after-refund"},
    )
    assert bad_alloc.status_code in (409, 422), bad_alloc.text

    # Reversal path check: suppose a reconciliation match owned that allocation
    # and is reversed via POST /reconciliations/{id}/reverse.
    # The remaining non-refunded portion (₹7,000) might unlock,
    # NEVER the refunded ₹3,000!
    acct = BankAccount(
        workspace_id=ws.id,
        account_name="Main",
        bank_name="ICICI",
        masked_account_no="XXXX9876",
        currency_code="INR",
    )
    db_session.add(acct)
    db_session.flush()
    imp = ImportBatch(
        workspace_id=ws.id,
        bank_account_id=acct.id,
        filename="rev.csv",
        file_sha256="b" * 64,
        storage_key="s3://bucket/rev.csv",
        status="committed",
        uploaded_by=owner.id,
    )
    db_session.add(imp)
    db_session.flush()
    btxn = BankTransaction(
        workspace_id=ws.id,
        bank_account_id=acct.id,
        import_batch_id=imp.id,
        txn_date=date(2026, 12, 16),
        amount_minor=1_000_000,
        direction="credit",
        external_txn_ref=f"UTR-{uuid.uuid4().hex[:10]}",
        raw_description="Receipt match",
        normalized_description="receipt match",
        dedup_fingerprint=f"fp-{uuid.uuid4().hex}",
        duplicate_review_status="none",
        reconciliation_status="matched",
        version=2,
    )
    db_session.add(btxn)
    db_session.flush()

    match = ReconciliationMatch(
        workspace_id=ws.id,
        bank_transaction_id=btxn.id,
        target_type="receipt",
        target_id=rcpt_id,
        matched_amount_minor=1_000_000,
        match_mode="manual",
        receipt_provenance="linked",
        status="active",
        confirmed_by=owner.id,
        confirmed_at=utc_now(),
        version=1,
    )
    db_session.add(match)
    db_session.flush()

    alloc_row = db_session.get(PaymentAllocation, alloc_id)
    assert alloc_row is not None
    alloc_row.reconciliation_match_id = match.id
    db_session.flush()

    rev_resp = client.post(
        f"/v1/workspaces/{ws.id}/reconciliations/{match.id}/reverse",
        json={"reason": "Test reversal with refund present", "expected_version": 1},
        cookies=cookies,
        headers={**TRUSTED_ORIGIN, "Idempotency-Key": f"rev-t46-{uuid.uuid4().hex[:6]}"},
    )
    assert rev_resp.status_code == 200, rev_resp.text
    # At most R - F = 700_000 available, NEVER 1_000_000!
    assert rev_resp.json()["receipt_available_minor"] == 700_000
    assert (
        receipt_availability_minor(db_session, workspace_id=ws.id, receipt_id=rcpt_id)
        == 700_000
    )

    # Allocating ₹8,000 (which taps into the refunded ₹3,000) is STILL rejected!
    over_alloc = client.post(
        f"/v1/workspaces/{ws.id}/receipts/{rcpt_id}/allocations",
        json={"allocations": [{"invoice_id": str(inv1.id), "amount_minor": 800_000}]},
        cookies=cookies,
        headers={**TRUSTED_ORIGIN, "Idempotency-Key": "alloc-rev-over"},
    )
    assert over_alloc.status_code in (409, 422), over_alloc.text


# ---------------------------------------------------------------------------
# 9. Real-commit rollback atomicity and concurrency safety
# ---------------------------------------------------------------------------


def test_real_commit_concurrency_and_rollback(real_factory, monkeypatch):
    ws_ids: list[uuid.UUID] = []
    user_ids: list[uuid.UUID] = []
    try:
        with real_factory() as db:
            ws, owner, customer = _seed_workspace_owner(db, "conc")
            inv1 = _seed_invoice(
                db, workspace_id=ws.id, customer_id=customer.id, total_minor=1_000_000
            )
            inv2 = _seed_invoice(
                db, workspace_id=ws.id, customer_id=customer.id, total_minor=1_000_000
            )
            inv3 = _seed_invoice(
                db, workspace_id=ws.id, customer_id=customer.id, total_minor=1_000_000
            )
            db.commit()
            ws_id = ws.id
            owner_email = owner.email
            inv1_id, inv2_id, inv3_id = inv1.id, inv2.id, inv3.id
            ws_ids.append(ws.id)
            user_ids.append(owner.id)

        _install_real_db_override(real_factory)
        with TestClient(app, headers=TRUSTED_ORIGIN) as tc:
            cookies = _login_cookie(tc, owner_email)
            with real_factory() as helper_db:
                cap1 = _create_captured_sandbox_payment(
                    helper_db, tc, cookies, ws_id, inv1_id, suffix="c1"
                )
                cap2 = _create_captured_sandbox_payment(
                    helper_db, tc, cookies, ws_id, inv2_id, suffix="c2"
                )
                cap3 = _create_captured_sandbox_payment(
                    helper_db, tc, cookies, ws_id, inv3_id, suffix="c3"
                )

        # (a) Audit failure rolls back refund atomically (zero Refund / RefundEvent rows).
        def _boom(*args, **kwargs):
            raise RuntimeError("Simulated audit boom")

        with monkeypatch.context() as mp:
            mp.setattr(refunds_domain, "record_audit_event", _boom)
            with TestClient(
                app, headers=TRUSTED_ORIGIN, raise_server_exceptions=False
            ) as tc_err:
                resp = _sim_refund(
                    tc_err,
                    cookies,
                    ws_id,
                    cap1["payment_id"],
                    event_id="evt-rb-1",
                    provider_refund_id="rfnd-rb-1",
                    outcome="processed",
                    amount_minor=300_000,
                )
                assert resp.status_code == 500

        with real_factory() as check_db:
            assert (
                check_db.scalar(
                    select(func.count(Refund.id)).where(Refund.workspace_id == ws_id)
                )
                == 0
            )
            assert (
                check_db.scalar(
                    select(func.count(RefundEvent.id)).where(
                        RefundEvent.workspace_id == ws_id
                    )
                )
                == 0
            )

        # (b) Concurrent ₹6,000 refund race on cap1 (₹10,000 total) -> 1 succeeds (201), 1 gets 409.
        barrier = threading.Barrier(2)
        results: list[tuple[int, str]] = []
        results_lock = threading.Lock()

        def _race_refund(tag: str):
            with TestClient(app, headers=TRUSTED_ORIGIN) as tc_w:
                barrier.wait(timeout=10)
                r = _sim_refund(
                    tc_w,
                    cookies,
                    ws_id,
                    cap1["payment_id"],
                    event_id=f"evt-race-{tag}",
                    provider_refund_id=f"rfnd-race-{tag}",
                    outcome="processed",
                    amount_minor=600_000,
                )
                with results_lock:
                    results.append((r.status_code, r.text))

        t1 = threading.Thread(target=_race_refund, args=("a",))
        t2 = threading.Thread(target=_race_refund, args=("b",))
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)

        statuses = sorted(code for code, _ in results)
        assert statuses == [201, 409], results

        # (c) Concurrent settlement race on cap2 & cap3 -> single pending refund claimed ONCE.
        settle_barrier = threading.Barrier(2)
        settle_results: list[tuple[int, dict]] = []

        def _race_settle(pid: str, tag: str):
            with TestClient(app, headers=TRUSTED_ORIGIN) as tc_s:
                settle_barrier.wait(timeout=10)
                r = _settle(
                    tc_s,
                    cookies,
                    ws_id,
                    pid,
                    payout_id=f"pout-race-{tag}",
                    gross_minor=1_000_000,
                )
                with results_lock:
                    settle_results.append((r.status_code, r.json()))

        st1 = threading.Thread(target=_race_settle, args=(cap2["payment_id"], "s2"))
        st2 = threading.Thread(target=_race_settle, args=(cap3["payment_id"], "s3"))
        st1.start()
        st2.start()
        st1.join(timeout=15)
        st2.join(timeout=15)

        assert sorted(code for code, _ in settle_results) == [201, 201], settle_results
        refund_minors = sorted(body["refund_minor"] for _, body in settle_results)
        assert refund_minors == [0, 600_000], settle_results

        # (d) Audit failure during settlement rolls back payout + payout_items atomically.
        with monkeypatch.context() as mp:
            mp.setattr(settlement_domain, "record_audit_event", _boom)
            with real_factory() as db:
                inv4 = _seed_invoice(
                    db,
                    workspace_id=ws_id,
                    customer_id=db.scalar(
                        select(Customer.id).where(Customer.workspace_id == ws_id)
                    ),
                    total_minor=500_000,
                )
                db.commit()
                inv4_id = inv4.id
            with TestClient(app, headers=TRUSTED_ORIGIN) as tc_ok:
                with real_factory() as helper_db:
                    cap4 = _create_captured_sandbox_payment(
                        helper_db, tc_ok, cookies, ws_id, inv4_id, suffix="s4"
                    )
            with TestClient(
                app, headers=TRUSTED_ORIGIN, raise_server_exceptions=False
            ) as tc_err:
                s_err = _settle(
                    tc_err,
                    cookies,
                    ws_id,
                    cap4["payment_id"],
                    payout_id="pout-rb-4",
                    gross_minor=500_000,
                    fee_minor=10_000,
                    tax_minor=1_800,
                )
                assert s_err.status_code == 500
            with real_factory() as check_db:
                assert (
                    check_db.scalar(
                        select(Payout).where(
                            Payout.workspace_id == ws_id,
                            Payout.provider_payout_id == "pout-rb-4",
                        )
                    )
                    is None
                )
    finally:
        app.dependency_overrides.clear()
        _cleanup_real_workspace(real_factory, ws_ids, user_ids)
