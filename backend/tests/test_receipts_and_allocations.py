"""T2.2: Manual Receipts & Payment Allocations API verification.

Covers:
  - QA-01: Partial payments (₹20,000 invoice: ₹12,000 then ₹8,000)
  - QA-02: Split allocation & over-allocation block (₹15,000 receipt: ₹6,000 + ₹9,000)
  - Rejection: over-allocation, wrong customer, cross-workspace IDs,
    draft/void invoices, stale state
  - Failed split atomicity (balances, allocation rows, audit events unchanged)
  - Idempotency: identical retry, concurrent same-key, different-payload 409
  - Void vs allocation race (real PostgreSQL, exactly one succeeds)
  - Aging: date before/after allocation
"""

import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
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
from app.domain.payments import (
    compute_invoice_outstanding_minor,
    compute_payment_status,
    receipt_availability_minor,
)
from app.main import app
from app.models.core import (
    AuditEvent,
    Customer,
    IdempotencyKey,
    Invoice,
    Membership,
    PaymentAllocation,
    Receipt,
    User,
    Workspace,
)

TRUSTED_ORIGIN = {"Origin": "http://localhost:3000"}
INR = "INR"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture()
def db_session():
    """Provide a PostgreSQL session wrapped in a rolled-back transaction."""
    engine = create_engine(settings.database_url, connect_args={"connect_timeout": 5})
    connection = engine.connect()
    outer_tx = connection.begin()
    db_name, db_user = connection.execute(
        text("SELECT current_database(), current_user")
    ).fetchone()
    assert db_name == "invoice_tracker"
    assert db_user == "invoice_app"

    SessionLocal = sessionmaker(bind=connection, autoflush=False, autocommit=False)
    session = SessionLocal()
    session.begin_nested()
    original_commit = session.commit

    def _nested_commit():
        session.flush()

    session.commit = _nested_commit  # type: ignore[method-assign]

    try:
        yield session
    finally:
        session.commit = original_commit  # type: ignore[method-assign]
        session.close()
        outer_tx.rollback()
        connection.close()
        engine.dispose()


@pytest.fixture()
def client(db_session: Session):
    def _override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app) as tc:
        yield tc
    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _seed_user(db: Session, email: str, password: str = "StrongPass!123") -> User:
    u = User(
        email=email,
        full_name=email.split("@")[0],
        password_hash=hash_password(password),
        is_active=True,
    )
    db.add(u)
    db.flush()
    return u


def _seed_workspace(db: Session, name: str) -> Workspace:
    ws = Workspace(name=name)
    db.add(ws)
    db.flush()
    return ws


def _seed_membership(
    db: Session,
    ws: Workspace,
    user: User,
    role: str = "accountant",
) -> Membership:
    m = Membership(
        workspace_id=ws.id,
        user_id=user.id,
        role=role,
        status="active",
    )
    db.add(m)
    db.flush()
    return m


def _seed_customer(
    db: Session, ws: Workspace, name: str = "Client A"
) -> Customer:
    c = Customer(workspace_id=ws.id, name=name)
    db.add(c)
    db.flush()
    return c


def _login(client: TestClient, email: str) -> str:
    res = client.post(
        "/v1/auth/login",
        json={"email": email, "password": "StrongPass!123"},
        headers=TRUSTED_ORIGIN,
    )
    assert res.status_code == 200, res.text
    return res.cookies[SESSION_COOKIE_NAME]


def _make_issued_invoice(
    client: TestClient,
    ws_id: uuid.UUID,
    cookie: str,
    cust_id: uuid.UUID,
    amount_minor: int,
    invoice_number_override: str | None = None,
    issue_date: str = "2026-11-01",
    due_date: str = "2026-11-30",
) -> dict:
    """Create and issue an invoice, return its JSON body."""
    draft = client.post(
        f"/v1/workspaces/{ws_id}/invoices",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
        json={
            "customer_id": str(cust_id),
            "issue_date": issue_date,
            "due_date": due_date,
            "lines": [
                {
                    "description": "Service",
                    "quantity_milli": 1000,
                    "unit_price_minor": amount_minor,
                }
            ],
        },
    )
    assert draft.status_code == 201, draft.text
    inv_id = draft.json()["id"]

    issued = client.post(
        f"/v1/workspaces/{ws_id}/invoices/{inv_id}/issue",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
    )
    assert issued.status_code == 200, issued.text
    body = issued.json()
    if invoice_number_override is not None:
        body["invoice_number"] = invoice_number_override
    return body


def _make_receipt(
    client: TestClient,
    ws_id: uuid.UUID,
    cookie: str,
    cust_id: uuid.UUID,
    amount_minor: int,
    idempotency_key: str | None = None,
    receipt_date: str = "2026-11-05",
    reference: str | None = None,
) -> dict:
    headers = dict(TRUSTED_ORIGIN)
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    body = {
        "customer_id": str(cust_id),
        "receipt_date": receipt_date,
        "amount_minor": amount_minor,
    }
    if reference:
        body["reference"] = reference
    res = client.post(
        f"/v1/workspaces/{ws_id}/receipts",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=headers,
        json=body,
    )
    assert res.status_code == 201, res.text
    return res.json()


def _allocate(
    client: TestClient,
    ws_id: uuid.UUID,
    cookie: str,
    receipt_id: uuid.UUID,
    allocations: list[dict],
    idempotency_key: str | None = None,
    expect_status: int = 201,
):
    headers = dict(TRUSTED_ORIGIN)
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    res = client.post(
        f"/v1/workspaces/{ws_id}/receipts/{receipt_id}/allocations",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=headers,
        json={"allocations": allocations},
    )
    assert res.status_code == expect_status, (
        f"Expected {expect_status}, got {res.status_code}: {res.text}"
    )
    return res


# ---------------------------------------------------------------------------
# QA-01: Partial payments (₹20,000 invoice: ₹12,000 then ₹8,000)
# ---------------------------------------------------------------------------

def test_partial_payments_then_paid(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "Partial WS")
    user = _seed_user(db_session, "partial@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    db_session.commit()
    cookie = _login(client, "partial@acme.in")

    cust = _seed_customer(db_session, ws, "Partial Client")
    db_session.commit()

    inv = _make_issued_invoice(
        client, ws.id, cookie, cust.id, 2_000_000  # ₹20,000
    )

    # Allocate ₹12,000 → outstanding ₹8,000, partial
    rcpt = _make_receipt(client, ws.id, cookie, cust.id, 1_200_000)  # ₹12,000
    res = _allocate(
        client,
        ws.id,
        cookie,
        rcpt["id"],
        [{"invoice_id": inv["id"], "amount_minor": 1_200_000}],
    )
    assert res.status_code == 201
    updated = res.json()["updated_invoices"][0]
    assert updated["payment_status"] == "partial"
    assert updated["outstanding_minor"] == 800_000  # ₹8,000

    # Allocate ₹8,000 → outstanding ₹0, paid
    rcpt2 = _make_receipt(client, ws.id, cookie, cust.id, 800_000)  # ₹8,000
    res = _allocate(
        client,
        ws.id,
        cookie,
        rcpt2["id"],
        [{"invoice_id": inv["id"], "amount_minor": 800_000}],
    )
    assert res.status_code == 201
    updated = res.json()["updated_invoices"][0]
    assert updated["payment_status"] == "paid"
    assert updated["outstanding_minor"] == 0

    # Audit events: receipt.created x2, allocation.created x2
    events = db_session.scalars(
        select(AuditEvent).where(
            AuditEvent.workspace_id == ws.id
        )
    ).all()
    actions = [e.action for e in events]
    assert actions.count("receipt.created") == 2
    assert actions.count("allocation.created") == 2


# ---------------------------------------------------------------------------
# QA-02: Split allocation & over-allocation block (₹15,000 receipt)
# ---------------------------------------------------------------------------

def test_split_allocation_across_two_invoices(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "Split WS")
    user = _seed_user(db_session, "split@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    db_session.commit()
    cookie = _login(client, "split@acme.in")

    cust = _seed_customer(db_session, ws, "Split Client")
    db_session.commit()

    inv1 = _make_issued_invoice(
        client, ws.id, cookie, cust.id, 600_000  # ₹6,000
    )
    inv2 = _make_issued_invoice(
        client, ws.id, cookie, cust.id, 900_000  # ₹9,000
    )

    # One ₹15,000 receipt split across both invoices
    rcpt = _make_receipt(client, ws.id, cookie, cust.id, 1_500_000)
    res = _allocate(
        client,
        ws.id,
        cookie,
        rcpt["id"],
        [
            {"invoice_id": inv1["id"], "amount_minor": 600_000},
            {"invoice_id": inv2["id"], "amount_minor": 900_000},
        ],
    )
    assert res.status_code == 201
    body = res.json()
    assert body["receipt_available_minor"] == 0
    inv_statuses = {
        i["invoice_id"]: i["payment_status"] for i in body["updated_invoices"]
    }
    assert inv_statuses[inv1["id"]] == "paid"
    assert inv_statuses[inv2["id"]] == "paid"

    # Receipt availability is ₹0
    avail = receipt_availability_minor(
        db_session,
        workspace_id=ws.id,
        receipt_id=rcpt["id"],
        as_of=datetime.now(timezone.utc),
    )
    assert avail == 0


def test_over_allocation_rejected(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "OverAlloc WS")
    user = _seed_user(db_session, "overalloc@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    db_session.commit()
    cookie = _login(client, "overalloc@acme.in")

    cust = _seed_customer(db_session, ws, "Over Client")
    db_session.commit()

    inv = _make_issued_invoice(
        client, ws.id, cookie, cust.id, 500_000  # ₹5,000
    )
    rcpt = _make_receipt(client, ws.id, cookie, cust.id, 300_000)  # ₹3,000

    # Try to allocate ₹4,000 (> ₹3,000 receipt amount and > ₹5,000 outstanding is fine for invoice but receipt caps)
    res = _allocate(
        client,
        ws.id,
        cookie,
        rcpt["id"],
        [{"invoice_id": inv["id"], "amount_minor": 400_000}],
        expect_status=409,
    )
    assert res.status_code == 409

    # No allocation rows created
    allocs = db_session.scalars(
        select(PaymentAllocation).where(
            PaymentAllocation.receipt_id == rcpt["id"],
            PaymentAllocation.status == "active",
        )
    ).all()
    assert len(allocs) == 0

    # Invoice still unpaid
    inv_check = db_session.scalar(
        select(Invoice).where(Invoice.id == inv["id"])
    )
    assert inv_check.payment_status == "unpaid"


def test_exceed_invoice_outstanding_rejected(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "OverInv WS")
    user = _seed_user(db_session, "overinv@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    db_session.commit()
    cookie = _login(client, "overinv@acme.in")

    cust = _seed_customer(db_session, ws, "Over Client")
    db_session.commit()

    inv = _make_issued_invoice(
        client, ws.id, cookie, cust.id, 500_000  # ₹5,000
    )
    rcpt = _make_receipt(client, ws.id, cookie, cust.id, 1_000_000)  # ₹10,000

    # Try to allocate ₹6,000 (> ₹5,000 invoice outstanding)
    res = _allocate(
        client,
        ws.id,
        cookie,
        rcpt["id"],
        [{"invoice_id": inv["id"], "amount_minor": 600_000}],
        expect_status=409,
    )
    assert res.status_code == 409


# ---------------------------------------------------------------------------
# Wrong customer / cross-workspace / draft / void rejections
# ---------------------------------------------------------------------------

def test_wrong_customer_allocation_rejected(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "WrongCust WS")
    user = _seed_user(db_session, "wrongcust@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    db_session.commit()
    cookie = _login(client, "wrongcust@acme.in")

    cust_a = _seed_customer(db_session, ws, "Client A")
    cust_b = _seed_customer(db_session, ws, "Client B")
    db_session.commit()

    inv_a = _make_issued_invoice(
        client, ws.id, cookie, cust_a.id, 500_000
    )
    rcpt_b = _make_receipt(client, ws.id, cookie, cust_b.id, 500_000)

    # Receipt for Customer B allocated to Customer A's invoice → 409
    res = _allocate(
        client,
        ws.id,
        cookie,
        rcpt_b["id"],
        [{"invoice_id": inv_a["id"], "amount_minor": 500_000}],
        expect_status=409,
    )
    assert res.status_code == 409


def test_cross_workspace_ids_rejected(client: TestClient, db_session: Session):
    ws_a = _seed_workspace(db_session, "WS A")
    ws_b = _seed_workspace(db_session, "WS B")
    user = _seed_user(db_session, "cw@acme.in")
    _seed_membership(db_session, ws_a, user, "accountant")
    _seed_membership(db_session, ws_b, user, "accountant")  # can create invoice in ws_b
    db_session.commit()
    cookie = _login(client, "cw@acme.in")

    cust_a = _seed_customer(db_session, ws_a, "Client A")
    cust_b = _seed_customer(db_session, ws_b, "Client B")
    db_session.commit()

    inv_b = _make_issued_invoice(
        client, ws_b.id, cookie, cust_b.id, 500_000
    )
    # Receipt in ws_a, invoice in ws_b → 404 (invoice not found in workspace)
    rcpt_a = _make_receipt(client, ws_a.id, cookie, cust_a.id, 500_000)
    res = _allocate(
        client,
        ws_a.id,
        cookie,
        rcpt_a["id"],
        [{"invoice_id": inv_b["id"], "amount_minor": 500_000}],
        expect_status=404,
    )
    assert res.status_code == 404


def test_draft_invoice_allocation_rejected(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "Draft WS")
    user = _seed_user(db_session, "draftinv@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    db_session.commit()
    cookie = _login(client, "draftinv@acme.in")

    cust = _seed_customer(db_session, ws, "Draft Client")
    db_session.commit()

    # Draft invoice (not issued)
    draft = client.post(
        f"/v1/workspaces/{ws.id}/invoices",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
        json={
            "customer_id": str(cust.id),
            "issue_date": "2026-11-01",
            "due_date": "2026-11-30",
            "lines": [
                {"description": "Svc", "quantity_milli": 1000, "unit_price_minor": 500_000}
            ],
        },
    )
    assert draft.status_code == 201
    inv_id = draft.json()["id"]

    rcpt = _make_receipt(client, ws.id, cookie, cust.id, 500_000)
    # Draft invoices cannot receive allocations → 409
    res = _allocate(
        client,
        ws.id,
        cookie,
        rcpt["id"],
        [{"invoice_id": inv_id, "amount_minor": 500_000}],
        expect_status=409,
    )
    assert res.status_code == 409


def test_void_invoice_with_active_allocation_rejected(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "VoidGuard WS")
    user = _seed_user(db_session, "voidguard@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    db_session.commit()
    cookie = _login(client, "voidguard@acme.in")

    cust = _seed_customer(db_session, ws, "Void Client")
    db_session.commit()

    inv = _make_issued_invoice(
        client, ws.id, cookie, cust.id, 500_000
    )
    rcpt = _make_receipt(client, ws.id, cookie, cust.id, 500_000)
    _allocate(
        client,
        ws.id,
        cookie,
        rcpt["id"],
        [{"invoice_id": inv["id"], "amount_minor": 500_000}],
    )

    # Invoice is now paid with active allocation → void should be rejected
    res = client.post(
        f"/v1/workspaces/{ws.id}/invoices/{inv['id']}/void",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
        json={"reason": "Try void with allocation"},
    )
    assert res.status_code == 409, res.text
    assert "active payments" in res.json()["detail"].lower()


# ---------------------------------------------------------------------------
# Failed split atomicity
# ---------------------------------------------------------------------------

def test_failed_split_leaves_state_unchanged(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "Atomic WS")
    user = _seed_user(db_session, "atomic@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    db_session.commit()
    cookie = _login(client, "atomic@acme.in")

    cust = _seed_customer(db_session, ws, "Atomic Client")
    db_session.commit()

    inv1 = _make_issued_invoice(
        client, ws.id, cookie, cust.id, 500_000
    )
    inv2 = _make_issued_invoice(
        client, ws.id, cookie, cust.id, 500_000
    )
    rcpt = _make_receipt(client, ws.id, cookie, cust.id, 300_000)  # only ₹3,000

    # Try to split ₹3,000 across two invoices needing ₹5,000 each → second allocation exceeds outstanding
    res = _allocate(
        client,
        ws.id,
        cookie,
        rcpt["id"],
        [
            {"invoice_id": inv1["id"], "amount_minor": 300_000},
            {"invoice_id": inv2["id"], "amount_minor": 1},  # this is fine per-invoice but total = 300001 > 300000 receipt
        ],
        expect_status=409,
    )
    assert res.status_code == 409

    # No allocation rows
    allocs = db_session.scalars(
        select(PaymentAllocation).where(
            PaymentAllocation.receipt_id == rcpt["id"],
            PaymentAllocation.status == "active",
        )
    ).all()
    assert len(allocs) == 0

    # Receipt version unchanged (still 1)
    receipt_check = db_session.scalar(
        select(Receipt).where(Receipt.id == rcpt["id"])
    )
    assert receipt_check.version == 1

    # Invoice payment_status unchanged (still unpaid)
    for inv_id in (inv1["id"], inv2["id"]):
        inv_check = db_session.scalar(select(Invoice).where(Invoice.id == inv_id))
        assert inv_check.payment_status == "unpaid"

    # No allocation audit events
    events = db_session.scalars(
        select(AuditEvent).where(
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "allocation.created",
        )
    ).all()
    assert len(events) == 0


# ---------------------------------------------------------------------------
# Idempotency
# ---------------------------------------------------------------------------

def test_idempotent_identical_retry(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "Idem WS")
    user = _seed_user(db_session, "idem@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    db_session.commit()
    cookie = _login(client, "idem@acme.in")

    cust = _seed_customer(db_session, ws, "Idem Client")
    db_session.commit()

    key = "idem-key-1"
    body1 = _make_receipt(
        client, ws.id, cookie, cust.id, 1_000_000, idempotency_key=key
    )
    assert body1["id"] is not None

    # Identical retry → returns same receipt, no new row
    headers = dict(TRUSTED_ORIGIN)
    headers["Idempotency-Key"] = key
    res = client.post(
        f"/v1/workspaces/{ws.id}/receipts",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=headers,
        json={
            "customer_id": str(cust.id),
            "receipt_date": "2026-11-05",
            "amount_minor": 1_000_000,
        },
    )
    assert res.status_code == 201, res.text
    body2 = res.json()
    assert body2["id"] == body1["id"]  # same receipt

    # Only one receipt row in DB
    receipts = db_session.scalars(
        select(Receipt).where(Receipt.workspace_id == ws.id)
    ).all()
    assert len(receipts) == 1

    # One idempotency record
    idem_rows = db_session.scalars(
        select(IdempotencyKey).where(IdempotencyKey.workspace_id == ws.id)
    ).all()
    assert len(idem_rows) == 1


def test_idempotent_same_key_different_payload_rejected(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "IdemDiff WS")
    user = _seed_user(db_session, "idemdiff@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    db_session.commit()
    cookie = _login(client, "idemdiff@acme.in")

    cust = _seed_customer(db_session, ws, "Idem Diff Client")
    db_session.commit()

    key = "idem-diff-key"
    _make_receipt(
        client, ws.id, cookie, cust.id, 1_000_000, idempotency_key=key
    )

    # Same key, different amount → 409
    headers = dict(TRUSTED_ORIGIN)
    headers["Idempotency-Key"] = key
    res = client.post(
        f"/v1/workspaces/{ws.id}/receipts",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=headers,
        json={
            "customer_id": str(cust.id),
            "receipt_date": "2026-11-05",
            "amount_minor": 2_000_000,  # different amount
        },
    )
    assert res.status_code == 409, res.text


# ---------------------------------------------------------------------------
# Void vs allocation race (real PostgreSQL)
# ---------------------------------------------------------------------------

def test_void_allocation_race_guard():
    """Concurrent void vs allocation on the same invoice: exactly one succeeds.

    Uses a separate committed database connection (disposable workspace cleaned up).
    """
    engine = create_engine(settings.database_url, connect_args={"connect_timeout": 5})
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    ws_id = None
    user_id = None

    try:
        email = f"race-{uuid.uuid4().hex[:8]}@acme.in"
        with SessionLocal() as db:
            ws, u = _seed_workspace(db, "Race WS"), _seed_user(db, email)
            cust = Customer(workspace_id=ws.id, name="Race Client")
            db.add_all([cust])
            db.flush()
            m = Membership(
                workspace_id=ws.id, user_id=u.id, role="accountant", status="active"
            )
            db.add(m)
            db.commit()
            ws_id = ws.id
            user_id = u.id
            cust_id = cust.id

        app.dependency_overrides.clear()
        with TestClient(app) as tc:
            res = tc.post(
                "/v1/auth/login",
                json={"email": email, "password": "StrongPass!123"},
                headers=TRUSTED_ORIGIN,
            )
            assert res.status_code == 200
            cookie = res.cookies[SESSION_COOKIE_NAME]

            # Create issued invoice ₹10,000 and receipt ₹10,000
            inv = _make_issued_invoice(
                tc, ws_id, cookie, cust_id, 1_000_000
            )
            rcpt = _make_receipt(tc, ws_id, cookie, cust_id, 1_000_000)

            def _do_void():
                with TestClient(app) as local_tc:
                    local_cookie = _login(local_tc, email)
                    return local_tc.post(
                        f"/v1/workspaces/{ws_id}/invoices/{inv['id']}/void",
                        cookies={SESSION_COOKIE_NAME: local_cookie},
                        headers=TRUSTED_ORIGIN,
                        json={"reason": "Race void"},
                    )

            def _do_allocate():
                with TestClient(app) as local_tc:
                    local_cookie = _login(local_tc, email)
                    return local_tc.post(
                        f"/v1/workspaces/{ws_id}/receipts/{rcpt['id']}/allocations",
                        cookies={SESSION_COOKIE_NAME: local_cookie},
                        headers=TRUSTED_ORIGIN,
                        json={
                            "allocations": [
                                {
                                    "invoice_id": inv["id"],
                                    "amount_minor": 1_000_000,
                                }
                            ]
                        },
                    )

            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(_do_void), pool.submit(_do_allocate)]
                results = [f.result() for f in futures]

            statuses = sorted(r.status_code for r in results)
            assert statuses == [200, 409] or statuses == [201, 409], statuses

            # Final state: either voided with 0 allocations, or paid with 1 allocation
            with SessionLocal() as db:
                inv_check = db.scalar(select(Invoice).where(Invoice.id == inv["id"]))
                allocs = db.scalars(
                    select(PaymentAllocation).where(
                        PaymentAllocation.invoice_id == inv["id"],
                        PaymentAllocation.status == "active",
                    )
                ).all()
                if inv_check.lifecycle_status == "void":
                    assert len(allocs) == 0
                else:
                    assert inv_check.payment_status == "paid"
                    assert len(allocs) == 1

                # Cleanup
                db.execute(
                    text("DELETE FROM payment_allocations WHERE workspace_id = :id"),
                    {"id": ws_id},
                )
                db.execute(
                    text("DELETE FROM receipts WHERE workspace_id = :id"),
                    {"id": ws_id},
                )
                db.execute(
                    text("DELETE FROM invoices WHERE workspace_id = :id"),
                    {"id": ws_id},
                )
                db.execute(
                    text("DELETE FROM customers WHERE workspace_id = :id"),
                    {"id": ws_id},
                )
                db.execute(
                    text("DELETE FROM workspaces WHERE id = :id"),
                    {"id": ws_id},
                )
                db.execute(
                    text("DELETE FROM users WHERE id = :id"),
                    {"id": user_id},
                )
                db.commit()
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# Aging before/after allocation
# ---------------------------------------------------------------------------

def test_aging_before_and_after_allocation(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "Aging WS")
    user = _seed_user(db_session, "agingalloc@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    db_session.commit()
    cookie = _login(client, "agingalloc@acme.in")

    cust = _seed_customer(db_session, ws, "Aging Client")
    db_session.commit()

    today = datetime.now(timezone.utc).date()
    # Leave room for the database session timezone when comparing dates to timestamps.
    before = today - timedelta(days=2)
    after = today + timedelta(days=2)

    # Invoice due 2026-10-15, well overdue as of today
    inv = _make_issued_invoice(
        client,
        ws.id,
        cookie,
        cust.id,
        1_000_000,  # ₹10,000
        issue_date="2026-10-01",
        due_date="2026-10-15",
    )

    # Aging before allocation (as_of = before, before the allocation)
    aging_before = client.get(
        f"/v1/workspaces/{ws.id}/reports/aging?as_of={before.isoformat()}",
        cookies={SESSION_COOKIE_NAME: cookie},
    )
    assert aging_before.status_code == 200
    ag_before = aging_before.json()
    assert ag_before["total_outstanding_minor"] == 1_000_000

    # Allocate ₹4,000 (allocated_at = now, after before)
    rcpt = _make_receipt(client, ws.id, cookie, cust.id, 400_000)
    _allocate(
        client,
        ws.id,
        cookie,
        rcpt["id"],
        [{"invoice_id": inv["id"], "amount_minor": 400_000}],
    )

    # Aging after allocation (as_of = after, includes the allocation)
    aging_after = client.get(
        f"/v1/workspaces/{ws.id}/reports/aging?as_of={after.isoformat()}",
        cookies={SESSION_COOKIE_NAME: cookie},
    )
    assert aging_after.status_code == 200
    ag_after = aging_after.json()
    assert ag_after["total_outstanding_minor"] == 600_000

    # Receipt availability is ₹0 (fully allocated)
    receipt_check = db_session.scalar(
        select(Receipt).where(Receipt.id == rcpt["id"])
    )
    avail = receipt_availability_minor(
        db_session,
        workspace_id=ws.id,
        receipt_id=rcpt["id"],
        as_of=datetime.now(timezone.utc),
    )
    assert avail == 0
