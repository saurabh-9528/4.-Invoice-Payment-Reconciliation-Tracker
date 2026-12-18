"""T2.4: Bank Transaction Match Suggestions API verification.

Covers:
  - Ambiguous ₹8,000 credit vs two ₹8,000 invoices → both candidates,
    review_needed=true, neither invoice changed.
  - Clear invoice reference ranks matching invoice above amount-only candidate.
  - Partial-payment and larger-credit cases.
  - Existing allocations / credit notes change suggested outstanding;
    paid invoice disappears on fresh fetch.
  - Workspace isolation, authorization, ineligible transactions (debit,
    matched), deterministic ordering, unchanged DB state after GET.
"""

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
from app.domain.reconciliation import rank_invoice_candidates, compute_review_needed
from app.main import app
from app.models.core import (
    AuditEvent,
    BankAccount,
    BankTransaction,
    CreditNote,
    Customer,
    ImportBatch,
    IdempotencyKey,
    Invoice,
    Membership,
    PaymentAllocation,
    Receipt,
    ReconciliationMatch,
    User,
    Workspace,
)

TRUSTED_ORIGIN = {"Origin": "http://localhost:3000"}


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
# Helpers
# ---------------------------------------------------------------------------

def _seed_user(db: Session, email: str, password: str = "StrongPass!123") -> User:
    u = User(email=email, full_name=email.split("@")[0],
             password_hash=hash_password(password), is_active=True)
    db.add(u)
    db.flush()
    return u


def _seed_workspace(db: Session, name: str) -> Workspace:
    ws = Workspace(name=name)
    db.add(ws)
    db.flush()
    return ws


def _seed_membership(db: Session, ws: Workspace, user: User, role: str = "accountant") -> Membership:
    m = Membership(workspace_id=ws.id, user_id=user.id, role=role, status="active")
    db.add(m)
    db.flush()
    return m


def _seed_customer(db: Session, ws: Workspace, name: str = "Client A") -> Customer:
    c = Customer(workspace_id=ws.id, name=name)
    db.add(c)
    db.flush()
    return c


def _seed_bank_account(db: Session, ws: Workspace, name: str = "Main Account") -> BankAccount:
    ba = BankAccount(workspace_id=ws.id, account_name=name,
                     bank_name="Test Bank", masked_account_no="XXXX1234",
                     currency_code="INR")
    db.add(ba)
    db.flush()
    return ba


def _seed_import_batch(db: Session, ws: Workspace, ba: BankAccount,
                       uploaded_by) -> ImportBatch:
    b = ImportBatch(
        workspace_id=ws.id, bank_account_id=ba.id, uploaded_by=uploaded_by.id,
        filename="stmt.csv", file_sha256="a" * 64,
        storage_key="s3://bucket/key.csv", status="committed",
    )
    db.add(b)
    db.flush()
    return b


def _make_bank_transaction(
    db: Session,
    ws: Workspace,
    ba: BankAccount,
    batch: ImportBatch,
    amount_minor: int,
    direction: str = "credit",
    reference: str | None = None,
    description: str = "NEFT Credit",
    txn_date: date | None = None,
    reconciliation_status: str = "unmatched",
) -> BankTransaction:
    t = BankTransaction(
        workspace_id=ws.id,
        bank_account_id=ba.id,
        import_batch_id=batch.id,
        txn_date=txn_date or date(2026, 11, 16),
        direction=direction,
        amount_minor=amount_minor,
        running_balance_minor=25000000,
        external_txn_ref=reference,
        raw_description=description,
        normalized_description=_normalize_desc(description),
        dedup_fingerprint="fp-" + uuid.uuid4().hex,
        duplicate_review_status="none",
        reconciliation_status=reconciliation_status,
        version=1,
    )
    db.add(t)
    db.flush()
    return t


def _normalize_desc(s: str) -> str:
    return " ".join(str(s).lower().split())


def _make_issued_invoice(
    db: Session,
    ws: Workspace,
    cust: Customer,
    amount_minor: int,
    invoice_number: str,
    issue_date: date = date(2026, 11, 1),
    due_date: date = date(2026, 11, 30),
    lifecycle_status: str = "issued",
    payment_status: str = "unpaid",
) -> Invoice:
    inv = Invoice(
        workspace_id=ws.id,
        customer_id=cust.id,
        invoice_number=invoice_number,
        financial_year="2026-27",
        lifecycle_status=lifecycle_status,
        payment_status=payment_status,
        issue_date=issue_date,
        due_date=due_date,
        currency_code="INR",
        subtotal_minor=amount_minor,
        tax_total_minor=0,
        total_minor=amount_minor,
        version=1,
    )
    db.add(inv)
    db.flush()
    return inv


def _allocate_receipt(
    db: Session,
    ws: Workspace,
    cust: Customer,
    inv: Invoice,
    amount_minor: int,
) -> None:
    """Record a receipt and allocate it to an invoice (to simulate partial payment)."""
    rcpt = Receipt(
        workspace_id=ws.id,
        customer_id=cust.id,
        source_type="manual",
        receipt_date=date(2026, 11, 5),
        currency_code="INR",
        amount_minor=amount_minor,
        status="confirmed",
        version=1,
    )
    db.add(rcpt)
    db.flush()
    alloc = PaymentAllocation(
        workspace_id=ws.id,
        receipt_id=rcpt.id,
        invoice_id=inv.id,
        amount_minor=amount_minor,
        allocated_at=datetime.now(timezone.utc),
        status="active",
        version=1,
    )
    db.add(alloc)
    db.flush()


def _login(client: TestClient, email: str) -> str:
    res = client.post("/v1/auth/login",
                      json={"email": email, "password": "StrongPass!123"},
                      headers=TRUSTED_ORIGIN)
    assert res.status_code == 200, res.text
    return res.cookies[SESSION_COOKIE_NAME]


def _get_suggestions(
    client: TestClient,
    ws_id: uuid.UUID,
    cookie: str,
    bt_id: uuid.UUID,
    expect_status: int = 200,
):
    res = client.get(
        f"/v1/workspaces/{ws_id}/bank-transactions/{bt_id}/suggestions",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
    )
    assert res.status_code == expect_status, (
        f"Expected {expect_status}, got {res.status_code}: {res.text}"
    )
    return res


# ===========================================================================
# T2.4 Tests
# ===========================================================================

def test_ambiguous_8000_credit_two_invoices_review_needed(
    client: TestClient, db_session: Session
):
    """One ₹8,000 credit + two ₹8,000 invoices → both candidates,
    review_needed=true, neither invoice changed."""
    ws = _seed_workspace(db_session, "Ambiguous WS")
    user = _seed_user(db_session, "ambig@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Client A")
    cust_b = _seed_customer(db_session, ws, "Client B")
    db_session.commit()
    cookie = _login(client, "ambig@acme.in")

    inv1 = _make_issued_invoice(
        db_session, ws, cust, 800_000, "INV-2026-27-0001",
        due_date=date(2026, 11, 15),
    )
    inv2 = _make_issued_invoice(
        db_session, ws, cust_b, 800_000, "INV-2026-27-0002",
        due_date=date(2026, 11, 18),
    )
    bt = _make_bank_transaction(
        db_session, ws, ba, batch, 800_000,
        reference=None, description="UPI Payment",
    )
    db_session.commit()

    res = _get_suggestions(client, ws.id, cookie, bt.id)
    assert res.status_code == 200
    body = res.json()
    assert body["bank_transaction_id"] == str(bt.id)
    assert body["bank_transaction_version"] == 1
    assert body["direction"] == "credit"
    assert body["amount_minor"] == 800_000
    assert body["available_amount_minor"] == 800_000
    assert body["reconciliation_status"] == "unmatched"
    assert body["review_needed"] is True, body
    assert len(body["candidates"]) == 2, body

    # Neither invoice changed (read-only)
    inv1_check = db_session.get(Invoice, inv1.id)
    inv2_check = db_session.get(Invoice, inv2.id)
    assert inv1_check.payment_status == "unpaid"
    assert inv2_check.payment_status == "unpaid"

    # Both candidates have amount_delta 0
    for c in body["candidates"]:
        assert c["amount_delta_minor"] == 0
        assert c["outstanding_minor"] == 800_000


def test_reference_ranks_above_amount_only(
    client: TestClient, db_session: Session
):
    """A clear invoice reference ranks the matching invoice above an
    amount-only candidate."""
    ws = _seed_workspace(db_session, "RefRank WS")
    user = _seed_user(db_session, "refrank@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Client A")
    db_session.commit()
    cookie = _login(client, "refrank@acme.in")

    # Invoice matching the reference
    inv_match = _make_issued_invoice(
        db_session, ws, cust, 800_000, "UTR-982341120",
        due_date=date(2026, 11, 20),
    )
    # Amount-only invoice (different number, same amount)
    inv_amount = _make_issued_invoice(
        db_session, ws, cust, 800_000, "INV-2026-27-0999",
        due_date=date(2026, 11, 15),
    )
    bt = _make_bank_transaction(
        db_session, ws, ba, batch, 800_000,
        reference="UTR-982341120", description="NEFT Credit",
    )
    db_session.commit()

    res = _get_suggestions(client, ws.id, cookie, bt.id)
    assert res.status_code == 200
    body = res.json()
    assert body["review_needed"] is False  # reference match is decisive
    assert len(body["candidates"]) == 2
    # First candidate should be the reference match
    assert body["candidates"][0]["invoice_id"] == str(inv_match.id)
    assert body["candidates"][0]["reference_match"] is True
    assert body["candidates"][0]["match_reason"] == "Reference match"
    assert body["candidates"][1]["invoice_id"] == str(inv_amount.id)
    assert body["candidates"][1]["reference_match"] is False


def test_larger_credit_than_invoice_outstanding(
    client: TestClient, db_session: Session
):
    """₹15,000 credit vs ₹8,000 invoice → candidate shown with amount delta."""
    ws = _seed_workspace(db_session, "LargeCredit WS")
    user = _seed_user(db_session, "largecr@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Client A")
    db_session.commit()
    cookie = _login(client, "largecr@acme.in")

    inv = _make_issued_invoice(
        db_session, ws, cust, 800_000, "INV-2026-27-0003",
        due_date=date(2026, 11, 15),
    )
    bt = _make_bank_transaction(
        db_session, ws, ba, batch, 1_500_000,  # ₹15,000 credit
        reference=None, description="UPI Payment",
    )
    db_session.commit()

    res = _get_suggestions(client, ws.id, cookie, bt.id)
    assert res.status_code == 200
    body = res.json()
    assert len(body["candidates"]) == 1
    c = body["candidates"][0]
    assert c["invoice_id"] == str(inv.id)
    assert c["outstanding_minor"] == 800_000
    assert c["amount_delta_minor"] == 700_000  # |8000 - 15000|
    assert c["match_reason"] == "Amount proximity"
    assert body["review_needed"] is False  # single candidate


def test_partial_payment_changes_outstanding(
    client: TestClient, db_session: Session
):
    """Existing allocation reduces invoice outstanding in suggestions."""
    ws = _seed_workspace(db_session, "Partial WS")
    user = _seed_user(db_session, "partial@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Client A")
    db_session.commit()
    cookie = _login(client, "partial@acme.in")

    inv = _make_issued_invoice(
        db_session, ws, cust, 2_000_000, "INV-2026-27-0004",
        due_date=date(2026, 11, 15),
    )
    # Allocate ₹12,000 → outstanding ₹8,000
    _allocate_receipt(db_session, ws, cust, inv, 1_200_000)
    bt = _make_bank_transaction(
        db_session, ws, ba, batch, 800_000,
        reference=None, description="UPI Payment",
    )
    db_session.commit()

    res = _get_suggestions(client, ws.id, cookie, bt.id)
    assert res.status_code == 200
    body = res.json()
    assert len(body["candidates"]) == 1
    c = body["candidates"][0]
    assert c["outstanding_minor"] == 800_000  # 2,00,000 - 1,20,000
    assert c["amount_delta_minor"] == 0


def test_credit_note_changes_outstanding(
    client: TestClient, db_session: Session
):
    """Issued credit note reduces invoice outstanding in suggestions."""
    ws = _seed_workspace(db_session, "CreditNote WS")
    user = _seed_user(db_session, "cn@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Client A")
    db_session.commit()
    cookie = _login(client, "cn@acme.in")

    inv = _make_issued_invoice(
        db_session, ws, cust, 1_000_000, "INV-2026-27-0005",
        due_date=date(2026, 11, 15),
    )
    cn = CreditNote(
        workspace_id=ws.id,
        invoice_id=inv.id,
        credit_note_number="CN-2026-27-0001",
        issue_date=date(2026, 11, 10),
        amount_minor=300_000,  # ₹3,000 credit note
        reason="Discount",
        status="issued",
    )
    db_session.add(cn)
    db_session.flush()
    bt = _make_bank_transaction(
        db_session, ws, ba, batch, 700_000,  # ₹7,000 credit
        reference=None, description="UPI Payment",
    )
    db_session.commit()

    res = _get_suggestions(client, ws.id, cookie, bt.id)
    assert res.status_code == 200
    body = res.json()
    assert len(body["candidates"]) == 1
    c = body["candidates"][0]
    # outstanding = 1,00,000 - 30,000 (CN) = 70,000
    assert c["outstanding_minor"] == 700_000
    assert c["amount_delta_minor"] == 0


def test_paid_invoice_disappears(
    client: TestClient, db_session: Session
):
    """Fully paid invoice excluded from suggestions."""
    ws = _seed_workspace(db_session, "Paid WS")
    user = _seed_user(db_session, "paid@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Client A")
    db_session.commit()
    cookie = _login(client, "paid@acme.in")

    inv = _make_issued_invoice(
        db_session, ws, cust, 500_000, "INV-2026-27-0006",
        due_date=date(2026, 11, 15),
        payment_status="paid",
    )
    bt = _make_bank_transaction(
        db_session, ws, ba, batch, 500_000,
        reference=None, description="UPI Payment",
    )
    db_session.commit()

    res = _get_suggestions(client, ws.id, cookie, bt.id)
    assert res.status_code == 200
    body = res.json()
    assert len(body["candidates"]) == 0
    assert body["review_needed"] is False


def test_draft_invoice_excluded(
    client: TestClient, db_session: Session
):
    """Draft invoices excluded from suggestions."""
    ws = _seed_workspace(db_session, "Draft WS")
    user = _seed_user(db_session, "draft@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Client A")
    db_session.commit()
    cookie = _login(client, "draft@acme.in")

    inv = _make_issued_invoice(
        db_session, ws, cust, 500_000, "INV-DRAFT-001",
        due_date=date(2026, 11, 15),
        lifecycle_status="draft",
    )
    bt = _make_bank_transaction(
        db_session, ws, ba, batch, 500_000,
        reference=None, description="UPI Payment",
    )
    db_session.commit()

    res = _get_suggestions(client, ws.id, cookie, bt.id)
    assert res.status_code == 200
    body = res.json()
    assert len(body["candidates"]) == 0


def test_void_invoice_excluded(
    client: TestClient, db_session: Session
):
    """Void invoices excluded from suggestions."""
    ws = _seed_workspace(db_session, "Void WS")
    user = _seed_user(db_session, "void@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Client A")
    db_session.commit()
    cookie = _login(client, "void@acme.in")

    inv = _make_issued_invoice(
        db_session, ws, cust, 500_000, "INV-2026-27-0007",
        due_date=date(2026, 11, 15),
        lifecycle_status="void",
    )
    bt = _make_bank_transaction(
        db_session, ws, ba, batch, 500_000,
        reference=None, description="UPI Payment",
    )
    db_session.commit()

    res = _get_suggestions(client, ws.id, cookie, bt.id)
    assert res.status_code == 200
    body = res.json()
    assert len(body["candidates"]) == 0


def test_debit_transaction_no_suggestions(
    client: TestClient, db_session: Session
):
    """Debit transactions return empty candidate set."""
    ws = _seed_workspace(db_session, "Debit WS")
    user = _seed_user(db_session, "debit@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Client A")
    db_session.commit()
    cookie = _login(client, "debit@acme.in")

    _make_issued_invoice(
        db_session, ws, cust, 500_000, "INV-2026-27-0008",
        due_date=date(2026, 11, 15),
    )
    bt = _make_bank_transaction(
        db_session, ws, ba, batch, 500_000,
        direction="debit", reference=None, description="ATM Withdrawal",
    )
    db_session.commit()

    res = _get_suggestions(client, ws.id, cookie, bt.id)
    assert res.status_code == 200
    body = res.json()
    assert body["candidates"] == []
    assert body["review_needed"] is False


def test_matched_transaction_no_suggestions(
    client: TestClient, db_session: Session
):
    """Already-matched transactions return empty candidate set."""
    ws = _seed_workspace(db_session, "Matched WS")
    user = _seed_user(db_session, "matched@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Client A")
    db_session.commit()
    cookie = _login(client, "matched@acme.in")

    _make_issued_invoice(
        db_session, ws, cust, 500_000, "INV-2026-27-0009",
        due_date=date(2026, 11, 15),
    )
    bt = _make_bank_transaction(
        db_session, ws, ba, batch, 500_000,
        reference=None, description="NEFT Credit",
        reconciliation_status="matched",
    )
    receipt = Receipt(
        workspace_id=ws.id, customer_id=cust.id, source_type="bank_direct",
        receipt_date=bt.txn_date, currency_code="INR", amount_minor=bt.amount_minor,
        bank_transaction_id=bt.id,
    )
    db_session.add(receipt)
    db_session.flush()
    db_session.add(ReconciliationMatch(
        workspace_id=ws.id, bank_transaction_id=bt.id, target_type="receipt",
        target_id=receipt.id, matched_amount_minor=bt.amount_minor,
        confirmed_by=user.id, confirmed_at=datetime.now(timezone.utc),
    ))
    db_session.commit()

    res = _get_suggestions(client, ws.id, cookie, bt.id)
    assert res.status_code == 200
    body = res.json()
    assert body["candidates"] == []
    assert body["available_amount_minor"] == 0


def test_workspace_isolation(
    client: TestClient, db_session: Session
):
    """Cannot see another workspace's bank transaction suggestions."""
    ws_a = _seed_workspace(db_session, "WS A")
    ws_b = _seed_workspace(db_session, "WS B")
    user = _seed_user(db_session, "iso@acme.in")
    _seed_membership(db_session, ws_a, user, "accountant")
    _seed_membership(db_session, ws_b, user, "accountant")
    ba_a = _seed_bank_account(db_session, ws_a, "Account A")
    ba_b = _seed_bank_account(db_session, ws_b, "Account B")
    batch_a = _seed_import_batch(db_session, ws_a, ba_a, user)
    batch_b = _seed_import_batch(db_session, ws_b, ba_b, user)
    cust = _seed_customer(db_session, ws_a, "Client A")
    db_session.commit()
    cookie = _login(client, "iso@acme.in")

    bt_a = _make_bank_transaction(
        db_session, ws_a, ba_a, batch_a, 500_000,
        reference=None, description="NEFT Credit",
    )
    db_session.commit()

    # Request ws_a's transaction from ws_b context → 404
    res = _get_suggestions(client, ws_b.id, cookie, bt_a.id, expect_status=404)
    assert res.status_code == 404


def test_unknown_transaction_404(
    client: TestClient, db_session: Session
):
    """Unknown bank transaction ID → 404."""
    ws = _seed_workspace(db_session, "Unknown WS")
    user = _seed_user(db_session, "unk@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    db_session.commit()
    cookie = _login(client, "unk@acme.in")

    res = _get_suggestions(
        client, ws.id, cookie, uuid.uuid4(), expect_status=404
    )
    assert res.status_code == 404


def test_deterministic_ordering(
    client: TestClient, db_session: Session
):
    """Multiple identical-amount candidates ordered deterministically."""
    ws = _seed_workspace(db_session, "Det WS")
    user = _seed_user(db_session, "det@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Client A")
    db_session.commit()
    cookie = _login(client, "det@acme.in")

    # Three ₹5,000 invoices, no reference
    invs = []
    for i in range(3):
        inv = _make_issued_invoice(
            db_session, ws, cust, 500_000,
            f"INV-2026-27-0{i:03d}",
            due_date=date(2026, 11, 15 + i),
        )
        invs.append(inv)
    bt = _make_bank_transaction(
        db_session, ws, ba, batch, 500_000,
        reference=None, description="UPI Payment",
    )
    db_session.commit()

    res1 = _get_suggestions(client, ws.id, cookie, bt.id)
    res2 = _get_suggestions(client, ws.id, cookie, bt.id)
    assert res1.status_code == 200
    assert res2.status_code == 200
    b1 = res1.json()
    b2 = res2.json()
    # Deterministic: same order across fetches
    ids1 = [c["invoice_id"] for c in b1["candidates"]]
    ids2 = [c["invoice_id"] for c in b2["candidates"]]
    assert ids1 == ids2
    assert len(ids1) == 3
    assert b1["review_needed"] is True  # multiple, no reference match


def test_get_does_not_modify_database(
    client: TestClient, db_session: Session
):
    """GET suggestions leaves all balances, allocations, audit events unchanged."""
    ws = _seed_workspace(db_session, "NoChange WS")
    user = _seed_user(db_session, "nochg@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Client A")
    db_session.commit()
    cookie = _login(client, "nochg@acme.in")

    inv = _make_issued_invoice(
        db_session, ws, cust, 800_000, "INV-2026-27-0010",
        due_date=date(2026, 11, 15),
    )
    bt = _make_bank_transaction(
        db_session, ws, ba, batch, 800_000,
        reference=None, description="UPI Payment",
    )
    db_session.commit()

    # Capture pre-GET state
    inv_before = db_session.get(Invoice, inv.id)
    bt_before = db_session.get(BankTransaction, bt.id)
    audit_before = db_session.scalars(
        select(AuditEvent).where(AuditEvent.workspace_id == ws.id)
    ).all()
    audit_count_before = len(audit_before)

    # Fetch suggestions twice
    _get_suggestions(client, ws.id, cookie, bt.id)
    _get_suggestions(client, ws.id, cookie, bt.id)

    # Capture post-GET state
    inv_after = db_session.get(Invoice, inv.id)
    bt_after = db_session.get(BankTransaction, bt.id)
    audit_after = db_session.scalars(
        select(AuditEvent).where(AuditEvent.workspace_id == ws.id)
    ).all()

    assert inv_after.payment_status == inv_before.payment_status
    assert inv_after.version == inv_before.version
    assert bt_after.reconciliation_status == bt_before.reconciliation_status
    assert bt_after.version == bt_before.version
    assert len(audit_after) == audit_count_before  # no new audit events


def test_customer_name_match_evidence(
    client: TestClient, db_session: Session
):
    """Customer name in narration produces customer_name_match evidence."""
    ws = _seed_workspace(db_session, "Name WS")
    user = _seed_user(db_session, "name@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    batch = _seed_import_batch(db_session, ws, ba, user)
    cust = _seed_customer(db_session, ws, "Acme Design Studio")
    db_session.commit()
    cookie = _login(client, "name@acme.in")

    inv = _make_issued_invoice(
        db_session, ws, cust, 800_000, "INV-2026-27-0011",
        due_date=date(2026, 11, 15),
    )
    bt = _make_bank_transaction(
        db_session, ws, ba, batch, 800_000,
        reference=None, description="UPI/998877665/ACME DESIGN STUDIO",
    )
    db_session.commit()

    res = _get_suggestions(client, ws.id, cookie, bt.id)
    assert res.status_code == 200
    body = res.json()
    assert len(body["candidates"]) == 1
    c = body["candidates"][0]
    assert c["customer_name_match"] is True
    assert any("Acme Design Studio" in e for e in c["evidence"])
