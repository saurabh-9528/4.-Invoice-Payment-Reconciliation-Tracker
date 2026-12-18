"""T2.5: Direct bank match confirmation API verification.

Covers:
  - Ambiguous ₹8,000 credit: explicit invoice A confirmation; invoice B unchanged.
  - Created-receipt path (provenance 'created') and linked-receipt path
    (provenance 'linked') without duplicate receipt or re-applied allocation.
  - Partial payment, larger credit with remainder, stale versions/balances,
    wrong-workspace IDs, ineligible bank transactions.
  - Identical retries, same-key different payload, concurrent confirmations
    competing for the same available credit.
  - Atomic failure leaves no partial receipt, allocation, match, invoice update
    or audit event.
"""

import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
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
from app.models.core import (
    AuditEvent,
    BankAccount,
    BankTransaction,
    Customer,
    IdempotencyKey,
    ImportBatch,
    Invoice,
    Membership,
    PaymentAllocation,
    Receipt,
    ReconciliationMatch,
    User,
    Workspace,
)

TRUSTED_ORIGIN = {"Origin": "http://localhost:3000"}
ENDPOINT = "/v1/workspaces/{ws}/reconciliations"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture()
def db_session():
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
# Seed helpers
# ---------------------------------------------------------------------------

def _seed_user(db: Session, email: str) -> User:
    u = User(
        email=email,
        full_name=email.split("@")[0],
        password_hash=hash_password("StrongPass!123"),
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


def _seed_membership(db: Session, ws: Workspace, user: User) -> Membership:
    m = Membership(
        workspace_id=ws.id, user_id=user.id, role="accountant", status="active"
    )
    db.add(m)
    db.flush()
    return m


def _seed_customer(db: Session, ws: Workspace, name: str) -> Customer:
    c = Customer(workspace_id=ws.id, name=name)
    db.add(c)
    db.flush()
    return c


def _seed_bank_account(db: Session, ws: Workspace) -> BankAccount:
    ba = BankAccount(
        workspace_id=ws.id,
        account_name="Main",
        bank_name="Test Bank",
        masked_account_no="XXXX1234",
        currency_code="INR",
    )
    db.add(ba)
    db.flush()
    return ba


def _seed_import_batch(db: Session, ws: Workspace, ba: BankAccount, user: User) -> ImportBatch:
    batch = ImportBatch(
        workspace_id=ws.id,
        bank_account_id=ba.id,
        uploaded_by=user.id,
        filename="stmt.csv",
        file_sha256="a" * 64,
        storage_key="s3://bucket/key.csv",
        status="committed",
    )
    db.add(batch)
    db.flush()
    return batch


def _seed_invoice(
    db: Session,
    ws: Workspace,
    cust: Customer,
    amount_minor: int,
    invoice_number: str,
    payment_status: str = "unpaid",
    version: int = 1,
) -> Invoice:
    inv = Invoice(
        workspace_id=ws.id,
        customer_id=cust.id,
        invoice_number=invoice_number,
        financial_year="2026-27",
        lifecycle_status="issued",
        payment_status=payment_status,
        issue_date=date(2026, 11, 1),
        due_date=date(2026, 11, 30),
        currency_code="INR",
        subtotal_minor=amount_minor,
        tax_total_minor=0,
        total_minor=amount_minor,
        version=version,
    )
    db.add(inv)
    db.flush()
    return inv


def _seed_bank_txn(
    db: Session,
    ws: Workspace,
    ba: BankAccount,
    batch: ImportBatch,
    amount_minor: int,
    *,
    direction: str = "credit",
    reconciliation_status: str = "unmatched",
    duplicate_review_status: str = "none",
    version: int = 1,
) -> BankTransaction:
    txn = BankTransaction(
        workspace_id=ws.id,
        bank_account_id=ba.id,
        import_batch_id=batch.id,
        txn_date=date(2026, 11, 16),
        direction=direction,
        amount_minor=amount_minor,
        running_balance_minor=25_000_000,
        external_txn_ref="UTR-" + uuid.uuid4().hex[:8],
        raw_description="NEFT Credit",
        normalized_description="neft credit",
        dedup_fingerprint="fp-" + uuid.uuid4().hex,
        duplicate_review_status=duplicate_review_status,
        reconciliation_status=reconciliation_status,
        version=version,
    )
    db.add(txn)
    db.flush()
    return txn


def _seed_receipt(
    db: Session,
    ws: Workspace,
    cust: Customer,
    amount_minor: int,
    *,
    source_type: str = "manual",
    status: str = "confirmed",
    currency_code: str = "INR",
) -> Receipt:
    r = Receipt(
        workspace_id=ws.id,
        customer_id=cust.id,
        source_type=source_type,
        receipt_date=date(2026, 11, 5),
        currency_code=currency_code,
        amount_minor=amount_minor,
        status=status,
        version=1,
    )
    db.add(r)
    db.flush()
    return r


def _seed_allocation(
    db: Session, ws: Workspace, receipt: Receipt, invoice: Invoice, amount_minor: int
) -> PaymentAllocation:
    a = PaymentAllocation(
        workspace_id=ws.id,
        receipt_id=receipt.id,
        invoice_id=invoice.id,
        amount_minor=amount_minor,
        allocated_at=datetime.now(timezone.utc),
        status="active",
        version=1,
    )
    db.add(a)
    db.flush()
    return a


def _login(client: TestClient, email: str) -> str:
    res = client.post(
        "/v1/auth/login",
        json={"email": email, "password": "StrongPass!123"},
        headers=TRUSTED_ORIGIN,
    )
    assert res.status_code == 200, res.text
    return res.cookies[SESSION_COOKIE_NAME]


def _confirm(
    client: TestClient,
    cookie: str,
    ws_id: uuid.UUID,
    *,
    bank_transaction_id: uuid.UUID,
    allocations: list[dict],
    expected_bank_txn_version: int = 1,
    existing_receipt_id: uuid.UUID | None = None,
    expected_receipt_version: int | None = None,
    idempotency_key: str | None = None,
    matched_amount_minor: int | None = None,
    expect_status: int = 201,
):
    headers = dict(TRUSTED_ORIGIN)
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    body = {
        "bank_transaction_id": str(bank_transaction_id),
        "mode": "direct_invoice",
        "allocations": allocations,
        "expected_bank_txn_version": expected_bank_txn_version,
    }
    if matched_amount_minor is not None:
        body["matched_amount_minor"] = matched_amount_minor
    if existing_receipt_id is not None:
        body["existing_receipt_id"] = str(existing_receipt_id)
    if expected_receipt_version is not None:
        body["expected_receipt_version"] = expected_receipt_version
    res = client.post(
        ENDPOINT.format(ws=ws_id),
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=headers,
        json=body,
    )
    assert res.status_code == expect_status, (
        f"Expected {expect_status}, got {res.status_code}: {res.text}"
    )
    return res


def _count(db: Session, model, workspace_id: uuid.UUID | None = None) -> int:
    stmt = select(func.count()).select_from(model)
    if workspace_id is not None:
        stmt = stmt.where(model.workspace_id == workspace_id)
    return int(db.scalar(stmt) or 0)


def _cleanup_committed(db: Session, ws_id: uuid.UUID, user_id: uuid.UUID) -> None:
    for stmt in (
        "DELETE FROM reconciliation_matches WHERE workspace_id = :id",
        "DELETE FROM payment_allocations WHERE workspace_id = :id",
        "DELETE FROM receipts WHERE workspace_id = :id",
        "DELETE FROM bank_transactions WHERE workspace_id = :id",
        "DELETE FROM import_batches WHERE workspace_id = :id",
        "DELETE FROM bank_accounts WHERE workspace_id = :id",
        "DELETE FROM invoice_lines WHERE workspace_id = :id",
        "DELETE FROM invoices WHERE workspace_id = :id",
        "DELETE FROM credit_notes WHERE workspace_id = :id",
        "DELETE FROM customers WHERE workspace_id = :id",
        "DELETE FROM audit_events WHERE workspace_id = :id",
        "DELETE FROM idempotency_keys WHERE workspace_id = :id",
        "DELETE FROM memberships WHERE workspace_id = :id",
        "DELETE FROM sessions WHERE user_id = :uid",
        "DELETE FROM workspaces WHERE id = :id",
        "DELETE FROM users WHERE id = :uid",
    ):
        db.execute(text(stmt), {"id": ws_id, "uid": user_id})
    db.commit()


# ===========================================================================
# Tests
# ===========================================================================

def test_ambiguous_8000_credit_confirm_invoice_a(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "Ambiguous T2.5")
    user = _seed_user(db_session, "t25-ambig@acme.in")
    _seed_membership(db_session, ws, user)
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust_a = _seed_customer(db_session, ws, "Client A")
    cust_b = _seed_customer(db_session, ws, "Client B")
    inv_a = _seed_invoice(db_session, ws, cust_a, 800_000, "INV-015")
    inv_b = _seed_invoice(db_session, ws, cust_b, 800_000, "INV-019")
    txn = _seed_bank_txn(db_session, ws, ba, batch, 800_000)
    db_session.commit()
    cookie = _login(client, "t25-ambig@acme.in")

    res = _confirm(
        client,
        cookie,
        ws.id,
        bank_transaction_id=txn.id,
        allocations=[
            {"invoice_id": str(inv_a.id), "amount_minor": 800_000,
             "expected_invoice_version": 1}
        ],
    )
    body = res.json()
    assert body["receipt_provenance"] == "created"
    assert body["bank_transaction_status"] == "matched"
    assert body["bank_transaction_version"] == 2
    assert body["bank_transaction_remaining_minor"] == 0
    assert body["receipt_source_type"] == "bank_direct"
    assert body["receipt_amount_minor"] == 800_000
    assert body["receipt_available_minor"] == 0
    assert body["allocations"][0]["reconciliation_match_id"] == body["match_id"]

    db_session.expire_all()
    inv_a_db = db_session.get(Invoice, inv_a.id)
    inv_b_db = db_session.get(Invoice, inv_b.id)
    assert inv_a_db.payment_status == "paid"
    assert inv_a_db.version == 2
    assert inv_b_db.payment_status == "unpaid"  # untouched
    assert inv_b_db.version == 1

    receipts = db_session.scalars(
        select(Receipt).where(Receipt.workspace_id == ws.id)
    ).all()
    assert len(receipts) == 1
    assert receipts[0].customer_id == cust_a.id
    assert receipts[0].bank_transaction_id == txn.id

    match = db_session.get(ReconciliationMatch, uuid.UUID(body["match_id"]))
    assert match.receipt_provenance == "created"
    assert match.matched_amount_minor == 800_000
    assert match.target_id == receipts[0].id

    allocs = db_session.scalars(
        select(PaymentAllocation).where(PaymentAllocation.workspace_id == ws.id)
    ).all()
    assert len(allocs) == 1
    assert allocs[0].reconciliation_match_id == match.id
    assert allocs[0].invoice_id == inv_a.id

    actions = [
        e.action
        for e in db_session.scalars(
            select(AuditEvent).where(AuditEvent.workspace_id == ws.id)
        ).all()
    ]
    assert "receipt.created" in actions
    assert "allocation.created" in actions
    assert "reconciliation.match_confirmed" in actions
    assert "bank_transaction.matched" in actions


def test_link_existing_receipt_creates_allocation_only(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "Link T2.5")
    user = _seed_user(db_session, "t25-link@acme.in")
    _seed_membership(db_session, ws, user)
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Link Client")
    inv = _seed_invoice(db_session, ws, cust, 800_000, "INV-LINK-1")
    receipt = _seed_receipt(db_session, ws, cust, 800_000)
    txn = _seed_bank_txn(db_session, ws, ba, batch, 800_000)
    db_session.commit()
    cookie = _login(client, "t25-link@acme.in")

    res = _confirm(
        client,
        cookie,
        ws.id,
        bank_transaction_id=txn.id,
        existing_receipt_id=receipt.id,
        expected_receipt_version=1,
        allocations=[{"invoice_id": str(inv.id), "amount_minor": 800_000}],
    )
    body = res.json()
    assert body["receipt_provenance"] == "linked"
    assert body["receipt_id"] == str(receipt.id)
    assert body["receipt_source_type"] == "manual"
    assert body["receipt_version"] == 2
    assert body["receipt_available_minor"] == 0

    db_session.expire_all()
    # No duplicate receipt was created.
    receipts = db_session.scalars(
        select(Receipt).where(Receipt.workspace_id == ws.id)
    ).all()
    assert len(receipts) == 1
    assert receipts[0].id == receipt.id
    assert receipts[0].source_type == "manual"
    assert receipts[0].bank_transaction_id is None

    allocs = db_session.scalars(
        select(PaymentAllocation).where(
            PaymentAllocation.receipt_id == receipt.id,
            PaymentAllocation.status == "active",
        )
    ).all()
    assert len(allocs) == 1
    assert allocs[0].reconciliation_match_id is not None

    match = db_session.get(ReconciliationMatch, uuid.UUID(body["match_id"]))
    assert match.receipt_provenance == "linked"
    assert db_session.get(Invoice, inv.id).payment_status == "paid"


def test_link_does_not_reapply_existing_allocation(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "DupAlloc T2.5")
    user = _seed_user(db_session, "t25-dup@acme.in")
    _seed_membership(db_session, ws, user)
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Dup Client")
    inv = _seed_invoice(db_session, ws, cust, 1_600_000, "INV-DUP-1")
    receipt = _seed_receipt(db_session, ws, cust, 1_600_000)
    _seed_allocation(db_session, ws, receipt, inv, 800_000)
    txn = _seed_bank_txn(db_session, ws, ba, batch, 800_000)
    db_session.commit()
    cookie = _login(client, "t25-dup@acme.in")

    res = _confirm(
        client,
        cookie,
        ws.id,
        bank_transaction_id=txn.id,
        existing_receipt_id=receipt.id,
        allocations=[{"invoice_id": str(inv.id), "amount_minor": 800_000}],
        expect_status=409,
    )
    assert "CONFLICT_DUPLICATE_ALLOCATION" in res.json()["detail"]

    db_session.expire_all()
    assert _count(db_session, ReconciliationMatch, ws.id) == 0
    allocs = db_session.scalars(
        select(PaymentAllocation).where(PaymentAllocation.receipt_id == receipt.id)
    ).all()
    assert len(allocs) == 1
    assert db_session.get(Receipt, receipt.id).version == 1
    assert db_session.get(Invoice, inv.id).version == 1
    txn_db = db_session.get(BankTransaction, txn.id)
    assert txn_db.reconciliation_status == "unmatched"
    assert txn_db.version == 1
    assert _count(db_session, AuditEvent, ws.id) == 0


def test_partial_payment_leaves_invoice_partial(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "Partial T2.5")
    user = _seed_user(db_session, "t25-partial@acme.in")
    _seed_membership(db_session, ws, user)
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Partial Client")
    inv = _seed_invoice(db_session, ws, cust, 2_000_000, "INV-PART-1")
    txn = _seed_bank_txn(db_session, ws, ba, batch, 1_200_000)
    db_session.commit()
    cookie = _login(client, "t25-partial@acme.in")

    body = _confirm(
        client,
        cookie,
        ws.id,
        bank_transaction_id=txn.id,
        allocations=[{"invoice_id": str(inv.id), "amount_minor": 1_200_000}],
    ).json()
    assert body["updated_invoices"][0]["payment_status"] == "partial"
    assert body["updated_invoices"][0]["outstanding_minor"] == 800_000
    assert body["bank_transaction_status"] == "matched"


def test_larger_credit_fully_matched_with_receipt_remainder(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "Remainder T2.5")
    user = _seed_user(db_session, "t25-rem@acme.in")
    _seed_membership(db_session, ws, user)
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Remainder Client")
    inv = _seed_invoice(db_session, ws, cust, 800_000, "INV-REM-1")
    txn = _seed_bank_txn(db_session, ws, ba, batch, 1_500_000)
    db_session.commit()
    cookie = _login(client, "t25-rem@acme.in")

    body = _confirm(
        client,
        cookie,
        ws.id,
        bank_transaction_id=txn.id,
        allocations=[{"invoice_id": str(inv.id), "amount_minor": 800_000}],
    ).json()
    # The created receipt holds the full credit, so the whole bank credit is
    # matched. The unapplied Rs 7,000 is receipt availability, not unmatched
    # bank cash (docs/02 §2, §4.2).
    assert body["receipt_amount_minor"] == 1_500_000
    assert body["receipt_available_minor"] == 700_000
    assert body["matched_amount_minor"] == 1_500_000
    assert body["allocated_amount_minor"] == 800_000
    assert body["bank_transaction_status"] == "matched"
    assert body["bank_transaction_matched_minor"] == 1_500_000
    assert body["bank_transaction_remaining_minor"] == 0
    assert body["updated_invoices"][0]["payment_status"] == "paid"

    db_session.expire_all()
    assert db_session.get(Invoice, inv.id).payment_status == "paid"
    assert db_session.get(BankTransaction, txn.id).reconciliation_status == "matched"
    match = db_session.get(ReconciliationMatch, uuid.UUID(body["match_id"]))
    assert match.matched_amount_minor == 1_500_000


def test_stale_bank_transaction_version_rejected(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "StaleBank T2.5")
    user = _seed_user(db_session, "t25-stalebank@acme.in")
    _seed_membership(db_session, ws, user)
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Stale Client")
    inv = _seed_invoice(db_session, ws, cust, 800_000, "INV-STALE-1")
    txn = _seed_bank_txn(db_session, ws, ba, batch, 800_000)
    db_session.commit()
    cookie = _login(client, "t25-stalebank@acme.in")

    res = _confirm(
        client,
        cookie,
        ws.id,
        bank_transaction_id=txn.id,
        expected_bank_txn_version=9,
        allocations=[{"invoice_id": str(inv.id), "amount_minor": 800_000}],
        expect_status=409,
    )
    assert "CONFLICT_STALE_BALANCE" in res.json()["detail"]

    db_session.expire_all()
    assert _count(db_session, Receipt, ws.id) == 0
    assert _count(db_session, ReconciliationMatch, ws.id) == 0
    assert _count(db_session, PaymentAllocation, ws.id) == 0
    assert _count(db_session, AuditEvent, ws.id) == 0
    assert db_session.get(Invoice, inv.id).payment_status == "unpaid"
    assert db_session.get(BankTransaction, txn.id).version == 1


def test_stale_invoice_version_rejected(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "StaleInv T2.5")
    user = _seed_user(db_session, "t25-staleinv@acme.in")
    _seed_membership(db_session, ws, user)
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Stale Inv Client")
    inv = _seed_invoice(db_session, ws, cust, 800_000, "INV-STALE-2")
    txn = _seed_bank_txn(db_session, ws, ba, batch, 800_000)
    db_session.commit()
    cookie = _login(client, "t25-staleinv@acme.in")

    res = _confirm(
        client,
        cookie,
        ws.id,
        bank_transaction_id=txn.id,
        allocations=[
            {"invoice_id": str(inv.id), "amount_minor": 800_000,
             "expected_invoice_version": 7}
        ],
        expect_status=409,
    )
    assert "CONFLICT_STALE_BALANCE" in res.json()["detail"]
    db_session.expire_all()
    assert _count(db_session, Receipt, ws.id) == 0
    assert db_session.get(Invoice, inv.id).version == 1


def test_balance_changed_after_suggestion_rejected(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "Changed T2.5")
    user = _seed_user(db_session, "t25-changed@acme.in")
    _seed_membership(db_session, ws, user)
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Changed Client")
    inv = _seed_invoice(db_session, ws, cust, 800_000, "INV-CHG-1")
    # Another receipt allocated ₹8,000 after the suggestion was loaded.
    other = _seed_receipt(db_session, ws, cust, 800_000)
    _seed_allocation(db_session, ws, other, inv, 800_000)
    inv.payment_status = "paid"
    inv.version = 2
    txn = _seed_bank_txn(db_session, ws, ba, batch, 800_000)
    db_session.commit()
    cookie = _login(client, "t25-changed@acme.in")

    res = _confirm(
        client,
        cookie,
        ws.id,
        bank_transaction_id=txn.id,
        allocations=[{"invoice_id": str(inv.id), "amount_minor": 800_000}],
        expect_status=409,
    )
    assert "CONFLICT_STALE_BALANCE" in res.json()["detail"]
    db_session.expire_all()
    assert _count(db_session, Receipt, ws.id) == 1  # only the pre-existing receipt
    assert _count(db_session, ReconciliationMatch, ws.id) == 0


def test_wrong_workspace_ids_rejected(client: TestClient, db_session: Session):
    ws_a = _seed_workspace(db_session, "T25 WS A")
    ws_b = _seed_workspace(db_session, "T25 WS B")
    user = _seed_user(db_session, "t25-iso@acme.in")
    _seed_membership(db_session, ws_a, user)
    _seed_membership(db_session, ws_b, user)
    ba_a = _seed_bank_account(db_session, ws_a)
    ba_b = _seed_bank_account(db_session, ws_b)
    batch_a = _seed_import_batch(db_session, ws_a, ba_a, user)
    batch_b = _seed_import_batch(db_session, ws_b, ba_b, user)
    cust_a = _seed_customer(db_session, ws_a, "A Client")
    cust_b = _seed_customer(db_session, ws_b, "B Client")
    inv_a = _seed_invoice(db_session, ws_a, cust_a, 800_000, "INV-A-1")
    inv_b = _seed_invoice(db_session, ws_b, cust_b, 800_000, "INV-B-1")
    txn_a = _seed_bank_txn(db_session, ws_a, ba_a, batch_a, 800_000)
    txn_b = _seed_bank_txn(db_session, ws_b, ba_b, batch_b, 800_000)
    receipt_b = _seed_receipt(db_session, ws_b, cust_b, 800_000)
    db_session.commit()
    cookie = _login(client, "t25-iso@acme.in")

    # Bank transaction from ws_b requested in ws_a.
    res = _confirm(
        client,
        cookie,
        ws_a.id,
        bank_transaction_id=txn_b.id,
        allocations=[{"invoice_id": str(inv_a.id), "amount_minor": 800_000}],
        expect_status=404,
    )
    assert "Bank transaction" in res.json()["detail"]

    # Invoice from ws_b requested in ws_a.
    res = _confirm(
        client,
        cookie,
        ws_a.id,
        bank_transaction_id=txn_a.id,
        allocations=[{"invoice_id": str(inv_b.id), "amount_minor": 800_000}],
        expect_status=404,
    )
    assert "invoices" in res.json()["detail"]

    # Receipt from ws_b requested in ws_a.
    res = _confirm(
        client,
        cookie,
        ws_a.id,
        bank_transaction_id=txn_a.id,
        existing_receipt_id=receipt_b.id,
        allocations=[{"invoice_id": str(inv_a.id), "amount_minor": 800_000}],
        expect_status=404,
    )
    assert "Receipt" in res.json()["detail"]

    db_session.expire_all()
    assert _count(db_session, ReconciliationMatch, ws_a.id) == 0
    assert db_session.get(BankTransaction, txn_a.id).version == 1


@pytest.mark.parametrize(
    "txn_kwargs,code",
    [
        ({"direction": "debit"}, "CONFLICT_INELIGIBLE_BANK_TRANSACTION"),
        ({"reconciliation_status": "exception"}, "CONFLICT_INELIGIBLE_BANK_TRANSACTION"),
        ({"reconciliation_status": "ignored"}, "CONFLICT_INELIGIBLE_BANK_TRANSACTION"),
        ({"duplicate_review_status": "confirmed_duplicate"}, "CONFLICT_INELIGIBLE_BANK_TRANSACTION"),
        ({"duplicate_review_status": "skipped_duplicate"}, "CONFLICT_INELIGIBLE_BANK_TRANSACTION"),
    ],
)
def test_ineligible_bank_transactions_rejected(
    client: TestClient, db_session: Session, txn_kwargs, code
):
    ws = _seed_workspace(db_session, f"Ineligible {uuid.uuid4().hex[:6]}")
    user = _seed_user(db_session, f"t25-inel-{uuid.uuid4().hex[:8]}@acme.in")
    _seed_membership(db_session, ws, user)
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Ineligible Client")
    inv = _seed_invoice(db_session, ws, cust, 800_000, "INV-INEL-1")
    txn = _seed_bank_txn(db_session, ws, ba, batch, 800_000, **txn_kwargs)
    db_session.commit()
    cookie = _login(client, user.email)

    res = _confirm(
        client,
        cookie,
        ws.id,
        bank_transaction_id=txn.id,
        allocations=[{"invoice_id": str(inv.id), "amount_minor": 800_000}],
        expect_status=409,
    )
    assert code in res.json()["detail"]
    db_session.expire_all()
    assert _count(db_session, Receipt, ws.id) == 0
    assert _count(db_session, ReconciliationMatch, ws.id) == 0


def test_missing_invoice_selection_rejected(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "NoSelection T2.5")
    user = _seed_user(db_session, "t25-nosel@acme.in")
    _seed_membership(db_session, ws, user)
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    txn = _seed_bank_txn(db_session, ws, ba, batch, 800_000)
    db_session.commit()
    cookie = _login(client, "t25-nosel@acme.in")

    res = _confirm(
        client,
        cookie,
        ws.id,
        bank_transaction_id=txn.id,
        allocations=[],
        expect_status=422,
    )
    assert res.status_code == 422


def test_identical_retry_returns_cached_result(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "Idem T2.5")
    user = _seed_user(db_session, "t25-idem@acme.in")
    _seed_membership(db_session, ws, user)
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Idem Client")
    inv = _seed_invoice(db_session, ws, cust, 800_000, "INV-IDEM-1")
    txn = _seed_bank_txn(db_session, ws, ba, batch, 800_000)
    db_session.commit()
    cookie = _login(client, "t25-idem@acme.in")

    allocations = [{"invoice_id": str(inv.id), "amount_minor": 800_000}]
    first = _confirm(
        client, cookie, ws.id, bank_transaction_id=txn.id,
        allocations=allocations, idempotency_key="t25-idem-key",
    ).json()
    second = _confirm(
        client, cookie, ws.id, bank_transaction_id=txn.id,
        allocations=allocations, idempotency_key="t25-idem-key",
    ).json()

    assert first["match_id"] == second["match_id"]
    assert first["receipt_id"] == second["receipt_id"]
    db_session.expire_all()
    assert _count(db_session, Receipt, ws.id) == 1
    assert _count(db_session, ReconciliationMatch, ws.id) == 1
    assert _count(db_session, PaymentAllocation, ws.id) == 1
    assert _count(db_session, IdempotencyKey, ws.id) == 1
    assert _count(db_session, AuditEvent, ws.id) == 4  # one set only


def test_same_key_different_payload_conflict(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "IdemDiff T2.5")
    user = _seed_user(db_session, "t25-idemdiff@acme.in")
    _seed_membership(db_session, ws, user)
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Idem Diff Client")
    inv = _seed_invoice(db_session, ws, cust, 800_000, "INV-IDEM-2")
    txn = _seed_bank_txn(db_session, ws, ba, batch, 800_000)
    db_session.commit()
    cookie = _login(client, "t25-idemdiff@acme.in")

    _confirm(
        client, cookie, ws.id, bank_transaction_id=txn.id,
        allocations=[{"invoice_id": str(inv.id), "amount_minor": 800_000}],
        idempotency_key="t25-idem-diff",
    )
    res = _confirm(
        client, cookie, ws.id, bank_transaction_id=txn.id,
        allocations=[{"invoice_id": str(inv.id), "amount_minor": 400_000}],
        idempotency_key="t25-idem-diff",
        expect_status=409,
    )
    assert "different request body" in res.json()["detail"]
    db_session.expire_all()
    assert _count(db_session, ReconciliationMatch, ws.id) == 1
    assert _count(db_session, PaymentAllocation, ws.id) == 1


def test_atomic_failure_leaves_no_partial_state(monkeypatch):
    """Force an audit failure after financial rows are staged; all roll back."""
    engine = create_engine(settings.database_url)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    ws_id = user_id = None
    try:
        email = f"t25-atomic-{uuid.uuid4().hex[:8]}@acme.in"
        with SessionLocal() as db:
            ws = _seed_workspace(db, "Atomic T2.5")
            user = User(
                email=email,
                full_name="atomic",
                password_hash=hash_password("StrongPass!123"),
                is_active=True,
            )
            db.add(user)
            db.flush()
            cust = _seed_customer(db, ws, "Atomic Client")
            inv = _seed_invoice(db, ws, cust, 800_000, "INV-ATOMIC-1")
            ba = _seed_bank_account(db, ws)
            batch = _seed_import_batch(db, ws, ba, user)
            txn = _seed_bank_txn(db, ws, ba, batch, 800_000)
            db.add(Membership(workspace_id=ws.id, user_id=user.id, role="accountant", status="active"))
            db.commit()
            ws_id, user_id = ws.id, user.id
            inv_id, txn_id = inv.id, txn.id

        def _boom(*args, **kwargs):
            raise RuntimeError("forced audit failure")

        monkeypatch.setattr("app.api.reconciliations.record_audit_event", _boom)

        app.dependency_overrides.clear()
        with TestClient(app, raise_server_exceptions=False) as tc:
            res = tc.post(
                "/v1/auth/login",
                json={"email": email, "password": "StrongPass!123"},
                headers=TRUSTED_ORIGIN,
            )
            assert res.status_code == 200, res.text
            cookie = res.cookies[SESSION_COOKIE_NAME]
            res = tc.post(
                ENDPOINT.format(ws=ws_id),
                cookies={SESSION_COOKIE_NAME: cookie},
                headers=TRUSTED_ORIGIN,
                json={
                    "bank_transaction_id": str(txn_id),
                    "mode": "direct_invoice",
                    "allocations": [
                        {"invoice_id": str(inv_id), "amount_minor": 800_000}
                    ],
                    "expected_bank_txn_version": 1,
                },
            )
            assert res.status_code == 500, res.text

        with SessionLocal() as db:
            assert _count(db, Receipt, ws_id) == 0
            assert _count(db, ReconciliationMatch, ws_id) == 0
            assert _count(db, PaymentAllocation, ws_id) == 0
            assert _count(db, AuditEvent, ws_id) == 0
            inv_db = db.get(Invoice, inv_id)
            assert inv_db.payment_status == "unpaid"
            assert inv_db.version == 1
            txn_db = db.get(BankTransaction, txn_id)
            assert txn_db.reconciliation_status == "unmatched"
            assert txn_db.version == 1
            _cleanup_committed(db, ws_id, user_id)
    finally:
        monkeypatch.undo()
        engine.dispose()


def test_concurrent_confirmations_compete_for_credit():
    """Two bank credits race for one invoice's ₹8,000 outstanding: one wins."""
    engine = create_engine(settings.database_url)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    ws_id = user_id = None
    try:
        email = f"t25-race-{uuid.uuid4().hex[:8]}@acme.in"
        with SessionLocal() as db:
            ws = _seed_workspace(db, "Race T2.5")
            user = User(
                email=email,
                full_name="race",
                password_hash=hash_password("StrongPass!123"),
                is_active=True,
            )
            db.add(user)
            db.flush()
            cust = _seed_customer(db, ws, "Race Client")
            inv = _seed_invoice(db, ws, cust, 800_000, "INV-RACE-1")
            ba = _seed_bank_account(db, ws)
            batch = _seed_import_batch(db, ws, ba, user)
            txn_1 = _seed_bank_txn(db, ws, ba, batch, 800_000)
            txn_2 = _seed_bank_txn(db, ws, ba, batch, 800_000)
            db.add(Membership(workspace_id=ws.id, user_id=user.id, role="accountant", status="active"))
            db.commit()
            ws_id, user_id = ws.id, user.id
            inv_id, txn_1_id, txn_2_id = inv.id, txn_1.id, txn_2.id

        app.dependency_overrides.clear()

        def _attempt(txn_id: uuid.UUID, key: str):
            with TestClient(app) as local_tc:
                res = local_tc.post(
                    "/v1/auth/login",
                    json={"email": email, "password": "StrongPass!123"},
                    headers=TRUSTED_ORIGIN,
                )
                assert res.status_code == 200, res.text
                cookie = res.cookies[SESSION_COOKIE_NAME]
                return local_tc.post(
                    ENDPOINT.format(ws=ws_id),
                    cookies={SESSION_COOKIE_NAME: cookie},
                    headers={**TRUSTED_ORIGIN, "Idempotency-Key": key},
                    json={
                        "bank_transaction_id": str(txn_id),
                        "mode": "direct_invoice",
                        "allocations": [
                            {"invoice_id": str(inv_id), "amount_minor": 800_000}
                        ],
                        "expected_bank_txn_version": 1,
                    },
                )

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(_attempt, txn_1_id, "t25-race-1"),
                pool.submit(_attempt, txn_2_id, "t25-race-2"),
            ]
            results = [f.result() for f in futures]

        statuses = sorted(r.status_code for r in results)
        assert statuses == [201, 409], [r.text for r in results]

        with SessionLocal() as db:
            assert _count(db, ReconciliationMatch, ws_id) == 1
            allocs = db.scalars(
                select(PaymentAllocation).where(
                    PaymentAllocation.workspace_id == ws_id,
                    PaymentAllocation.status == "active",
                )
            ).all()
            assert len(allocs) == 1
            inv_db = db.get(Invoice, inv_id)
            assert inv_db.payment_status == "paid"
            txn_statuses = sorted(
                db.scalars(
                    select(BankTransaction.reconciliation_status).where(
                        BankTransaction.id.in_([txn_1_id, txn_2_id])
                    )
                ).all()
            )
            assert txn_statuses == ["matched", "unmatched"]
            _cleanup_committed(db, ws_id, user_id)
    finally:
        engine.dispose()


def test_link_only_then_create_receipt_for_remaining_credit(client, db_session):
    db = db_session
    ws = _seed_workspace(db, "Workbench")
    other = _seed_workspace(db, "Other Workbench")
    user = _seed_user(db, "t25b-workbench@acme.in")
    _seed_membership(db, ws, user)
    _seed_membership(db, other, user)
    customer = _seed_customer(db, ws, "Workbench client")
    paid = _seed_invoice(db, ws, customer, 800_000, "INV-T25B-PAID")
    due = _seed_invoice(db, ws, customer, 200_000, "INV-T25B-DUE")
    receipt = _seed_receipt(db, ws, customer, 800_000)
    independent = _seed_allocation(db, ws, receipt, paid, 800_000)
    paid.payment_status = "paid"
    account = _seed_bank_account(db, ws)
    batch = _seed_import_batch(db, ws, account, user)
    bank = _seed_bank_txn(db, ws, account, batch, 1_000_000)
    second_bank = _seed_bank_txn(db, ws, account, batch, 800_000)
    db.commit()

    cookie = _login(client, user.email)
    prefix = f"/v1/workspaces/{ws.id}"
    headers = {"Cookie": f"{SESSION_COOKIE_NAME}={cookie}"}

    def get(path):
        response = client.get(prefix + path, headers=headers)
        assert response.status_code == 200, response.text
        return response.json()

    invoice_before = get(f"/invoices/{paid.id}")
    first_request = dict(
        bank_transaction_id=bank.id, allocations=[], existing_receipt_id=receipt.id,
        matched_amount_minor=800_000, expected_receipt_version=1, idempotency_key="t25b-link",
    )
    first = _confirm(client, cookie, ws.id, **first_request).json()
    assert first["bank_transaction_status"] == "partially_matched"
    assert first["bank_transaction_remaining_minor"] == 200_000
    assert first["receipt_provenance"] == "linked"
    assert first["allocated_amount_minor"] == 0
    assert first["allocations"] == []
    assert get(f"/invoices/{paid.id}") == invoice_before
    assert independent.reconciliation_match_id is None
    assert receipt.bank_transaction_id is None

    balances = get(f"/receipts/{receipt.id}")
    assert balances["payment_available_minor"] == 0
    assert balances["bank_covered_minor"] == 800_000
    assert balances["bank_coverage_remaining_minor"] == 0
    assert balances["version"] == 2
    assert get(f"/receipts?customer_id={customer.id}")[0] == balances
    rejected = _confirm(
        client, cookie, ws.id, bank_transaction_id=second_bank.id, allocations=[],
        existing_receipt_id=receipt.id, matched_amount_minor=1, expect_status=409,
    )
    assert "remaining receipt coverage of 0" in rejected.text

    partial = get(f"/bank-transactions/{bank.id}")
    assert partial["remaining_minor"] == 200_000
    assert partial["active_matches"] == [{"id": first["match_id"], "version": 1}]
    suggestions = get(f"/bank-transactions/{bank.id}/suggestions")
    assert suggestions["available_amount_minor"] == 200_000
    assert suggestions["candidates"][0]["invoice_id"] == str(due.id)
    assert suggestions["candidates"][0]["amount_delta_minor"] == 0
    assert suggestions["candidates"][0]["invoice_version"] == due.version

    over_credit = _confirm(
        client, cookie, ws.id, bank_transaction_id=bank.id, allocations=[],
        existing_receipt_id=receipt.id, matched_amount_minor=200_001,
        expected_bank_txn_version=partial["version"], expect_status=409,
    )
    assert "exceeds available bank credit of 200000" in over_credit.text

    second_request = dict(
        bank_transaction_id=bank.id,
        allocations=[{"invoice_id": str(due.id), "amount_minor": 200_000}],
    )
    _confirm(client, cookie, ws.id, **second_request, expect_status=409)
    second = _confirm(
        client, cookie, ws.id, **second_request, expected_bank_txn_version=partial["version"],
    ).json()
    assert second["receipt_provenance"] == "created"
    assert second["receipt_amount_minor"] == 200_000
    assert second["bank_transaction_status"] == "matched"
    assert second["bank_transaction_remaining_minor"] == 0
    assert second["bank_transaction_matched_minor"] == 1_000_000
    assert _confirm(client, cookie, ws.id, **first_request).json() == first
    assert get(f"/bank-transactions/{bank.id}/suggestions")["candidates"] == []
    assert len(get(f"/bank-transactions/{bank.id}")["active_matches"]) == 2
    page = get("/bank-transactions?limit=1")
    next_page = get(f"/bank-transactions?limit=1&offset={page['next_offset']}")
    assert {page["items"][0]["bank_transaction_id"], next_page["items"][0]["bank_transaction_id"]} == {
        str(bank.id), str(second_bank.id),
    }
    assert next_page["next_offset"] is None

    linked = get(f"/reconciliations/{first['match_id']}")
    created = get(f"/reconciliations/{second['match_id']}")
    assert linked["receipt_provenance"] == "linked"
    assert linked["allocations"] == []
    assert created["receipt_provenance"] == "created"
    assert created["allocations"][0]["id"] == second["allocations"][0]["id"]
    assert get(f"/receipts/{second['receipt_id']}")["bank_transaction_id"] == str(bank.id)

    other_prefix = f"/v1/workspaces/{other.id}"
    assert client.get(other_prefix + "/bank-transactions", headers=headers).json()["items"] == []
    for path in (f"/bank-transactions/{bank.id}", f"/receipts/{receipt.id}",
                 f"/reconciliations/{first['match_id']}"):
        assert client.get(other_prefix + path, headers=headers).status_code == 404


@pytest.mark.parametrize("cap", ["bank", "receipt"])
def test_concurrent_link_only_confirmations_respect_cash_caps(cap):
    engine = create_engine(settings.database_url)
    local_session = sessionmaker(bind=engine, autoflush=False)
    ws_id = user_id = None
    try:
        with local_session() as db:
            user = _seed_user(db, f"t25b-{uuid.uuid4().hex}@acme.in")
            ws = _seed_workspace(db, f"T2.5B {cap} cap")
            _seed_membership(db, ws, user)
            cust = _seed_customer(db, ws, "Cash caps")
            ba = _seed_bank_account(db, ws)
            batch = _seed_import_batch(db, ws, ba, user)
            bank = _seed_bank_txn(db, ws, ba, batch, 1_000_000)
            receipt = _seed_receipt(db, ws, cust, 1_000_000)
            bank2 = bank if cap == "bank" else _seed_bank_txn(db, ws, ba, batch, 1_000_000)
            receipt2 = receipt if cap == "receipt" else _seed_receipt(db, ws, cust, 1_000_000)
            ws_id, user_id, email = ws.id, user.id, user.email
            pairs = [(bank.id, receipt.id), (bank2.id, receipt2.id)]
            db.commit()

        def attempt(pair):
            with TestClient(app) as tc:
                cookie = _login(tc, email)
                return tc.post(
                    ENDPOINT.format(ws=ws_id),
                    headers={**TRUSTED_ORIGIN, "Cookie": f"{SESSION_COOKIE_NAME}={cookie}"},
                    json={
                        "bank_transaction_id": str(pair[0]),
                        "existing_receipt_id": str(pair[1]),
                        "matched_amount_minor": 800_000,
                        "expected_bank_txn_version": 1,
                    },
                )

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(attempt, pairs))
        assert sorted(res.status_code for res in results) == [201, 409], [res.text for res in results]
        if cap == "receipt":
            assert any("remaining receipt coverage of 200000" in res.text for res in results)
        with local_session() as db:
            assert _count(db, ReconciliationMatch, ws_id) == 1
            assert _count(db, PaymentAllocation, ws_id) == 0
    finally:
        if ws_id is not None:
            with local_session() as db:
                _cleanup_committed(db, ws_id, user_id)
        engine.dispose()
