"""T2.5A: Workbench contract verification for the T2.5 confirmation API.

Focuses on the data the Reconciliation Workbench (T2.6) must show:

  - Bank ``remaining`` means **unmatched bank cash**, not unapplied receipt
    funds. A create-path confirmation covers the whole bank credit, so the
    bank transaction ends ``matched`` with ``remaining == 0`` even when the
    invoice allocations are smaller. The unallocated part is
    ``receipt_available_minor`` (unapplied cash, docs/02 §4.2 formula 3).
  - The same manual receipt may link to more than one bank credit, but the
    total linked value can never exceed the receipt amount.
  - A fully allocated receipt cannot be linked to a bank credit through this
    endpoint, because confirmation always requires a new allocation. This
    test documents the contract gap for founder review.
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
from app.models.core import (
    AuditEvent,
    BankAccount,
    BankTransaction,
    Customer,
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
RECEIPTS_ENDPOINT = "/v1/workspaces/{ws}/receipts"
ALLOCATIONS_ENDPOINT = "/v1/workspaces/{ws}/receipts/{receipt}/allocations"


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


def _seed_import_batch(
    db: Session, ws: Workspace, ba: BankAccount, user: User
) -> ImportBatch:
    batch = ImportBatch(
        workspace_id=ws.id,
        bank_account_id=ba.id,
        uploaded_by=user.id,
        filename="stmt.csv",
        file_sha256=uuid.uuid4().hex * 2,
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
    *,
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
) -> BankTransaction:
    txn = BankTransaction(
        workspace_id=ws.id,
        bank_account_id=ba.id,
        import_batch_id=batch.id,
        txn_date=date(2026, 11, 16),
        direction="credit",
        amount_minor=amount_minor,
        running_balance_minor=25_000_000,
        external_txn_ref="UTR-" + uuid.uuid4().hex[:8],
        raw_description="NEFT Credit",
        normalized_description="neft credit",
        dedup_fingerprint="fp-" + uuid.uuid4().hex,
        duplicate_review_status="none",
        reconciliation_status="unmatched",
        version=1,
    )
    db.add(txn)
    db.flush()
    return txn


def _seed_receipt(
    db: Session, ws: Workspace, cust: Customer, amount_minor: int
) -> Receipt:
    r = Receipt(
        workspace_id=ws.id,
        customer_id=cust.id,
        source_type="manual",
        receipt_date=date(2026, 11, 5),
        currency_code="INR",
        amount_minor=amount_minor,
        status="confirmed",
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
    expect_status: int = 201,
):
    body = {
        "bank_transaction_id": str(bank_transaction_id),
        "mode": "direct_invoice",
        "allocations": allocations,
        "expected_bank_txn_version": expected_bank_txn_version,
    }
    if existing_receipt_id is not None:
        body["existing_receipt_id"] = str(existing_receipt_id)
    res = client.post(
        ENDPOINT.format(ws=ws_id),
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=dict(TRUSTED_ORIGIN),
        json=body,
    )
    assert res.status_code == expect_status, (
        f"Expected {expect_status}, got {res.status_code}: {res.text}"
    )
    return res


def _allocate(
    client: TestClient,
    cookie: str,
    ws_id: uuid.UUID,
    receipt_id: uuid.UUID,
    invoice_id: uuid.UUID,
    amount_minor: int,
    expect_status: int = 201,
):
    res = client.post(
        ALLOCATIONS_ENDPOINT.format(ws=ws_id, receipt=receipt_id),
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=dict(TRUSTED_ORIGIN),
        json={"allocations": [{"invoice_id": str(invoice_id), "amount_minor": amount_minor}]},
    )
    assert res.status_code == expect_status, (
        f"Expected {expect_status}, got {res.status_code}: {res.text}"
    )
    return res


def _count(db: Session, model, workspace_id: uuid.UUID) -> int:
    return int(
        db.scalar(
            select(func.count()).select_from(model).where(model.workspace_id == workspace_id)
        )
        or 0
    )


# ===========================================================================
# 1. Rs 10,000 credit, Rs 8,000 allocation, then Rs 2,000 receipt allocation
# ===========================================================================

def test_bank_remaining_tracks_unmatched_cash_not_receipt_funds(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "Workbench 10k")
    user = _seed_user(db_session, "t25a-10k@acme.in")
    _seed_membership(db_session, ws, user)
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Client A")
    inv = _seed_invoice(db_session, ws, cust, 1_000_000, "INV-10K")
    txn = _seed_bank_txn(db_session, ws, ba, batch, 1_000_000)
    db_session.commit()
    cookie = _login(client, "t25a-10k@acme.in")

    # --- Step 1: confirm the Rs 10,000 credit with a Rs 8,000 allocation ----
    body = _confirm(
        client,
        cookie,
        ws.id,
        bank_transaction_id=txn.id,
        allocations=[{"invoice_id": str(inv.id), "amount_minor": 800_000}],
    ).json()

    assert body["receipt_provenance"] == "created"
    assert body["matched_amount_minor"] == 1_000_000
    assert body["allocated_amount_minor"] == 800_000
    # The full credit is matched to a receipt, so no bank cash is unmatched.
    assert body["bank_transaction_status"] == "matched"
    assert body["bank_transaction_matched_minor"] == 1_000_000
    assert body["bank_transaction_remaining_minor"] == 0
    # Rs 2,000 is unapplied receipt availability, not unmatched bank cash.
    assert body["receipt_amount_minor"] == 1_000_000
    assert body["receipt_available_minor"] == 200_000
    assert body["updated_invoices"][0]["payment_status"] == "partial"
    assert body["updated_invoices"][0]["outstanding_minor"] == 200_000

    receipt_id = uuid.UUID(body["receipt_id"])

    # --- Step 2: apply the remaining Rs 2,000 through the receipt endpoint --
    alloc_body = _allocate(
        client, cookie, ws.id, receipt_id, inv.id, 200_000
    ).json()
    assert alloc_body["receipt_available_minor"] == 0
    assert alloc_body["updated_invoices"][0]["payment_status"] == "paid"
    assert alloc_body["updated_invoices"][0]["outstanding_minor"] == 0

    # --- Bank state must not become stale after the second allocation ------
    db_session.expire_all()
    txn_db = db_session.get(BankTransaction, txn.id)
    assert txn_db.reconciliation_status == "matched"
    assert txn_db.version == 2  # unchanged by the receipt allocation
    match = db_session.scalar(
        select(ReconciliationMatch).where(
            ReconciliationMatch.workspace_id == ws.id,
            ReconciliationMatch.bank_transaction_id == txn.id,
        )
    )
    assert match.matched_amount_minor == 1_000_000
    assert db_session.get(Receipt, receipt_id).version == 3
    assert db_session.get(Invoice, inv.id).payment_status == "paid"

    active_allocated = int(
        db_session.scalar(
            select(func.coalesce(func.sum(PaymentAllocation.amount_minor), 0)).where(
                PaymentAllocation.workspace_id == ws.id,
                PaymentAllocation.receipt_id == receipt_id,
                PaymentAllocation.status == "active",
            )
        )
        or 0
    )
    assert active_allocated == 1_000_000


def test_linked_path_keeps_unmatched_cash_on_bank_transaction(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "Workbench link remainder")
    user = _seed_user(db_session, "t25a-linkrem@acme.in")
    _seed_membership(db_session, ws, user)
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Link Client")
    inv = _seed_invoice(db_session, ws, cust, 800_000, "INV-LINK-REM")
    receipt = _seed_receipt(db_session, ws, cust, 1_000_000)
    txn = _seed_bank_txn(db_session, ws, ba, batch, 1_000_000)
    db_session.commit()
    cookie = _login(client, "t25a-linkrem@acme.in")

    body = _confirm(
        client,
        cookie,
        ws.id,
        bank_transaction_id=txn.id,
        existing_receipt_id=receipt.id,
        allocations=[{"invoice_id": str(inv.id), "amount_minor": 800_000}],
    ).json()

    assert body["receipt_provenance"] == "linked"
    assert body["matched_amount_minor"] == 800_000
    assert body["allocated_amount_minor"] == 800_000
    # Rs 2,000 of the credit is still unmatched bank cash here.
    assert body["bank_transaction_status"] == "partially_matched"
    assert body["bank_transaction_matched_minor"] == 800_000
    assert body["bank_transaction_remaining_minor"] == 200_000
    assert body["receipt_available_minor"] == 200_000

    # A second match may consume the remainder through another receipt.
    # The existing active association to this receipt stays unique.
    res = client.post(
        f"/v1/workspaces/{ws.id}/reconciliations",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
        json={
            "bank_transaction_id": str(txn.id),
            "existing_receipt_id": str(receipt.id),
            "expected_bank_txn_version": 2,
            "matched_amount_minor": 100_000,
        },
    )
    assert res.status_code == 409
    assert "CONFLICT_DUPLICATE_MATCH" in res.json()["detail"]



def test_invoice_read_balance_nets_active_allocations(
    client: TestClient, db_session: Session
):
    """The invoice read the Workbench refreshes must show the true balance."""
    ws = _seed_workspace(db_session, "Workbench invoice read")
    user = _seed_user(db_session, "t25a-invread@acme.in")
    _seed_membership(db_session, ws, user)
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Read Client")
    inv = _seed_invoice(db_session, ws, cust, 1_000_000, "INV-READ-1")
    txn = _seed_bank_txn(db_session, ws, ba, batch, 1_000_000)
    db_session.commit()
    cookie = _login(client, "t25a-invread@acme.in")

    body = _confirm(
        client,
        cookie,
        ws.id,
        bank_transaction_id=txn.id,
        allocations=[{"invoice_id": str(inv.id), "amount_minor": 800_000}],
    ).json()
    receipt_id = uuid.UUID(body["receipt_id"])

    inv_url = f"/v1/workspaces/{ws.id}/invoices/{inv.id}"
    detail = client.get(inv_url, cookies={SESSION_COOKIE_NAME: cookie})
    assert detail.status_code == 200, detail.text
    assert detail.json()["outstanding_minor"] == 200_000
    assert detail.json()["payment_status"] == "partial"
    assert detail.json()["version"] == 2

    _allocate(client, cookie, ws.id, receipt_id, inv.id, 200_000)

    detail = client.get(inv_url, cookies={SESSION_COOKIE_NAME: cookie})
    assert detail.json()["outstanding_minor"] == 0
    assert detail.json()["payment_status"] == "paid"


# ===========================================================================
# 2. Existing-receipt cardinality and eligibility
# ===========================================================================

def test_one_receipt_links_two_credits_within_receipt_amount(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "Workbench 2 credits")
    user = _seed_user(db_session, "t25a-2credits@acme.in")
    _seed_membership(db_session, ws, user)
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Two Credit Client")
    inv_a = _seed_invoice(db_session, ws, cust, 600_000, "INV-2C-A")
    inv_b = _seed_invoice(db_session, ws, cust, 400_000, "INV-2C-B")
    receipt = _seed_receipt(db_session, ws, cust, 1_000_000)
    txn_a = _seed_bank_txn(db_session, ws, ba, batch, 600_000)
    txn_b = _seed_bank_txn(db_session, ws, ba, batch, 400_000)
    txn_c = _seed_bank_txn(db_session, ws, ba, batch, 100_000)
    db_session.commit()
    cookie = _login(client, "t25a-2credits@acme.in")

    first = _confirm(
        client,
        cookie,
        ws.id,
        bank_transaction_id=txn_a.id,
        existing_receipt_id=receipt.id,
        allocations=[{"invoice_id": str(inv_a.id), "amount_minor": 600_000}],
    ).json()
    assert first["receipt_provenance"] == "linked"
    assert first["receipt_available_minor"] == 400_000

    second = _confirm(
        client,
        cookie,
        ws.id,
        bank_transaction_id=txn_b.id,
        existing_receipt_id=receipt.id,
        allocations=[{"invoice_id": str(inv_b.id), "amount_minor": 400_000}],
    ).json()
    assert second["receipt_id"] == first["receipt_id"]
    assert second["receipt_available_minor"] == 0
    assert second["bank_transaction_status"] == "matched"

    # Total linked bank value is now Rs 10,000 = receipt amount. One more
    # rupee of linked value must be rejected.
    res = _confirm(
        client,
        cookie,
        ws.id,
        bank_transaction_id=txn_c.id,
        existing_receipt_id=receipt.id,
        allocations=[{"invoice_id": str(inv_b.id), "amount_minor": 100}],
        expect_status=409,
    )
    assert "CONFLICT_STALE_BALANCE" in res.json()["detail"]

    db_session.expire_all()
    assert _count(db_session, ReconciliationMatch, ws.id) == 2
    active_linked = int(
        db_session.scalar(
            select(func.coalesce(func.sum(ReconciliationMatch.matched_amount_minor), 0))
            .where(
                ReconciliationMatch.workspace_id == ws.id,
                ReconciliationMatch.target_id == receipt.id,
                ReconciliationMatch.status == "active",
            )
        )
        or 0
    )
    assert active_linked == 1_000_000
    assert db_session.get(BankTransaction, txn_c.id).reconciliation_status == "unmatched"
    assert db_session.get(BankTransaction, txn_c.id).version == 1
    assert _count(db_session, AuditEvent, ws.id) == 6  # 3 per linked confirmation


def test_fully_allocated_receipt_cannot_link_bank_credit(
    client: TestClient, db_session: Session
):
    """Documents a contract gap: link-only association is not supported."""
    ws = _seed_workspace(db_session, "Workbench fully allocated")
    user = _seed_user(db_session, "t25a-full@acme.in")
    _seed_membership(db_session, ws, user)
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Full Client")
    paid_inv = _seed_invoice(
        db_session, ws, cust, 800_000, "INV-FULL-1", payment_status="paid", version=2
    )
    other_inv = _seed_invoice(db_session, ws, cust, 800_000, "INV-FULL-2")
    receipt = _seed_receipt(db_session, ws, cust, 800_000)
    _seed_allocation(db_session, ws, receipt, paid_inv, 800_000)
    txn = _seed_bank_txn(db_session, ws, ba, batch, 800_000)
    db_session.commit()
    cookie = _login(client, "t25a-full@acme.in")

    # The receipt is fully applied: availability is zero, so confirmation
    # cannot link it while also requiring a new allocation.
    res = _confirm(
        client,
        cookie,
        ws.id,
        bank_transaction_id=txn.id,
        existing_receipt_id=receipt.id,
        allocations=[{"invoice_id": str(other_inv.id), "amount_minor": 800_000}],
        expect_status=409,
    )
    assert "exceeds receipt availability" in res.json()["detail"]

    db_session.expire_all()
    assert _count(db_session, ReconciliationMatch, ws.id) == 0
    assert _count(db_session, PaymentAllocation, ws.id) == 1
    assert db_session.get(BankTransaction, txn.id).reconciliation_status == "unmatched"
    assert db_session.get(Receipt, receipt.id).version == 1
    assert db_session.get(Invoice, other_inv.id).payment_status == "unpaid"
