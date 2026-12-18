"""T3.10-R: opening-balance reporting and balance rules (DEC-06).

Covers the reporting/balance semantics of `docs/13` §8.6 on schema head
`t310a1b2c3d4e`:

  - an opening receivable is absent from outstanding and aging before its
    effective date and present from that date onward, bucketed on its
    preserved **original** due date;
  - an opening credit contributes to available funds only from its effective
    date onward;
  - opening invoices are excluded from new invoiced/revenue KPIs while
    remaining visible in outstanding and aging;
  - opening credits are never a current cash collection: they have no bank
    cash behind them and cannot be linked to a bank transaction;
  - allocating an opening credit after its effective date reduces available
    funds and outstanding without creating a cash collection;
  - ordinary invoices and cash receipts keep their previous behaviour.

Run against the disposable PostgreSQL database:

    DATABASE_URL=postgresql+psycopg2://invoice_app:<pw>@127.0.0.1:55439/invoice_tracker \
        python -m pytest tests/test_t310r_opening_balance_reporting.py -v
"""

import sys
import uuid
from datetime import date, datetime, timedelta, timezone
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
from app.domain.billing import workspace_today
from app.domain.payments import receipt_availability_minor
from app.main import app
from app.models.core import (
    BankAccount,
    BankTransaction,
    Customer,
    Invoice,
    ImportBatch,
    Membership,
    PaymentAllocation,
    Receipt,
    ReconciliationMatch,
    User,
    Workspace,
)

TRUSTED_ORIGIN = {"Origin": "http://localhost:3000"}
WORKSPACE_TZ = "Asia/Kolkata"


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

def _today() -> date:
    """Workspace-local today (the workspace timezone is Asia/Kolkata)."""
    return workspace_today(WORKSPACE_TZ)


def _seed_user(db: Session, email: str) -> User:
    user = User(
        email=email,
        full_name=email.split("@")[0],
        password_hash=hash_password("StrongPass!123"),
        is_active=True,
    )
    db.add(user)
    db.flush()
    return user


def _seed_workspace(db: Session, name: str) -> Workspace:
    workspace = Workspace(name=name, timezone=WORKSPACE_TZ)
    db.add(workspace)
    db.flush()
    return workspace


def _seed_membership(
    db: Session, workspace: Workspace, user: User, role: str = "owner"
) -> Membership:
    membership = Membership(
        workspace_id=workspace.id,
        user_id=user.id,
        role=role,
        status="active",
    )
    db.add(membership)
    db.flush()
    return membership


def _seed_customer(db: Session, workspace: Workspace, name: str = "Client A") -> Customer:
    customer = Customer(workspace_id=workspace.id, name=name)
    db.add(customer)
    db.flush()
    return customer


def _login(client: TestClient, email: str) -> str:
    response = client.post(
        "/v1/auth/login",
        json={"email": email, "password": "StrongPass!123"},
        headers=TRUSTED_ORIGIN,
    )
    assert response.status_code == 200, response.text
    return response.cookies[SESSION_COOKIE_NAME]


def _seed_invoice(
    db: Session,
    workspace: Workspace,
    customer: Customer,
    amount_minor: int,
    *,
    issue_date: date,
    due_date: date,
    invoice_number: str,
    opening: bool = False,
    effective_date: date | None = None,
    lifecycle_status: str = "issued",
) -> Invoice:
    invoice = Invoice(
        workspace_id=workspace.id,
        customer_id=customer.id,
        invoice_number=invoice_number,
        financial_year="2025-26",
        lifecycle_status=lifecycle_status,
        payment_status="unpaid",
        issue_date=issue_date,
        due_date=due_date,
        currency_code="INR",
        subtotal_minor=amount_minor,
        tax_total_minor=0,
        total_minor=amount_minor,
        is_opening_balance=opening,
        opening_balance_effective_date=effective_date if opening else None,
        version=1,
    )
    db.add(invoice)
    db.flush()
    return invoice


def _seed_receipt(
    db: Session,
    workspace: Workspace,
    customer: Customer,
    amount_minor: int,
    *,
    receipt_date: date,
    source_type: str = "manual",
    reference: str | None = None,
) -> Receipt:
    receipt = Receipt(
        workspace_id=workspace.id,
        customer_id=customer.id,
        source_type=source_type,
        receipt_date=receipt_date,
        currency_code="INR",
        amount_minor=amount_minor,
        reference=reference,
        status="confirmed",
        version=1,
    )
    db.add(receipt)
    db.flush()
    return receipt


def _seed_bank_credit(
    db: Session,
    workspace: Workspace,
    user: User,
    amount_minor: int,
    *,
    txn_date: date,
) -> BankTransaction:
    account = BankAccount(
        workspace_id=workspace.id,
        account_name="Main",
        bank_name="Test Bank",
        masked_account_no="XXXX1234",
        currency_code="INR",
    )
    db.add(account)
    db.flush()
    batch = ImportBatch(
        workspace_id=workspace.id,
        bank_account_id=account.id,
        uploaded_by=user.id,
        filename="stmt.csv",
        file_sha256="b" * 64,
        storage_key="s3://bucket/key.csv",
        status="committed",
    )
    db.add(batch)
    db.flush()
    txn = BankTransaction(
        workspace_id=workspace.id,
        bank_account_id=account.id,
        import_batch_id=batch.id,
        txn_date=txn_date,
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


def _aging(
    client: TestClient, workspace_id: uuid.UUID, cookie: str, as_of: date
) -> dict:
    response = client.get(
        f"/v1/workspaces/{workspace_id}/reports/aging",
        params={"as_of": as_of.isoformat()},
        cookies={SESSION_COOKIE_NAME: cookie},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _invoice_list(client: TestClient, workspace_id: uuid.UUID, cookie: str) -> list[dict]:
    response = client.get(
        f"/v1/workspaces/{workspace_id}/invoices",
        cookies={SESSION_COOKIE_NAME: cookie},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _receipt_list(client: TestClient, workspace_id: uuid.UUID, cookie: str) -> list[dict]:
    response = client.get(
        f"/v1/workspaces/{workspace_id}/receipts",
        cookies={SESSION_COOKIE_NAME: cookie},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _receipt_detail(
    client: TestClient, workspace_id: uuid.UUID, cookie: str, receipt_id: uuid.UUID
) -> dict:
    response = client.get(
        f"/v1/workspaces/{workspace_id}/receipts/{receipt_id}",
        cookies={SESSION_COOKIE_NAME: cookie},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _allocate(
    client: TestClient,
    workspace_id: uuid.UUID,
    cookie: str,
    receipt_id: uuid.UUID,
    allocations: list[dict],
    *,
    expect_status: int = 201,
):
    response = client.post(
        f"/v1/workspaces/{workspace_id}/receipts/{receipt_id}/allocations",
        json={"allocations": allocations},
        headers=TRUSTED_ORIGIN,
        cookies={SESSION_COOKIE_NAME: cookie},
    )
    assert response.status_code == expect_status, (
        f"Expected {expect_status}, got {response.status_code}: {response.text}"
    )
    return response


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_opening_receivable_enters_outstanding_and_aging_on_its_effective_date(
    client: TestClient, db_session: Session
):
    """Day before the effective date: absent. Day of: present, original due date."""
    db = db_session
    user = _seed_user(db, "owner-t310r-aging@example.com")
    workspace = _seed_workspace(db, "T310R aging")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-t310r-aging@example.com")

    effective = date(2026, 3, 1)
    control = _seed_invoice(
        db,
        workspace,
        customer,
        100_000,
        issue_date=date(2026, 1, 1),
        due_date=date(2026, 2, 1),
        invoice_number="INV-CTRL-1",
    )
    opening = _seed_invoice(
        db,
        workspace,
        customer,
        250_000,
        issue_date=date(2025, 12, 1),   # original issue date (historical)
        due_date=date(2026, 1, 15),     # original due date (historical)
        invoice_number="OB-CTRL-0001",
        opening=True,
        effective_date=effective,
    )

    # --- Day before the effective date ---------------------------------
    day_before = _aging(client, workspace.id, cookie, effective - timedelta(days=1))
    assert day_before["as_of"] == "2026-02-28"
    expected_before = 100_000  # control only
    assert day_before["total_outstanding_minor"] == expected_before
    assert [item["invoice_id"] for item in day_before["items"]] == [str(control.id)]
    assert all(item["invoice_id"] != str(opening.id) for item in day_before["items"])

    # --- Day of the effective date --------------------------------------
    day_of = _aging(client, workspace.id, cookie, effective)
    assert day_of["as_of"] == "2026-03-01"
    expected_of = 100_000 + 250_000
    assert day_of["total_outstanding_minor"] == expected_of
    opening_item = next(i for i in day_of["items"] if i["invoice_id"] == str(opening.id))
    # Original dates drive the bucket, not the effective date.
    assert opening_item["issue_date"] == "2025-12-01"
    assert opening_item["due_date"] == "2026-01-15"
    assert opening_item["days_past_due"] == 45
    assert opening_item["bucket"] == "days_31_60"
    assert opening_item["outstanding_minor"] == 250_000
    assert day_of["buckets"]["days_31_60"] >= 250_000
    control_item = next(i for i in day_of["items"] if i["invoice_id"] == str(control.id))
    assert control_item["bucket"] == "days_1_30"


def test_opening_receivable_overdue_status_uses_original_due_date(
    client: TestClient, db_session: Session
):
    """A visible opening receivable is overdue on its original due date."""
    db = db_session
    user = _seed_user(db, "owner-t310r-overdue@example.com")
    workspace = _seed_workspace(db, "T310R overdue")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-t310r-overdue@example.com")

    today = _today()
    effective = today - timedelta(days=5)          # already visible
    opening = _seed_invoice(
        db,
        workspace,
        customer,
        250_000,
        issue_date=today - timedelta(days=120),    # original issue date
        due_date=today - timedelta(days=90),       # original due date
        invoice_number="OB-CTRL-0002",
        opening=True,
        effective_date=effective,
    )

    invoices = {row["id"]: row for row in _invoice_list(client, workspace.id, cookie)}
    row = invoices[str(opening.id)]
    assert row["is_opening_balance"] is True
    assert row["opening_balance_effective_date"] == effective.isoformat()
    assert row["overdue_status"] == "overdue"
    assert row["outstanding_minor"] == 250_000

    report = _aging(client, workspace.id, cookie, today)
    item = next(i for i in report["items"] if i["invoice_id"] == str(opening.id))
    assert item["bucket"] == "days_61_90"
    assert item["days_past_due"] == 90
    assert report["total_outstanding_minor"] == 250_000


def test_opening_receivable_is_not_outstanding_before_its_effective_date(
    client: TestClient, db_session: Session
):
    """A future-effective opening receivable contributes nothing yet."""
    db = db_session
    user = _seed_user(db, "owner-t310r-future@example.com")
    workspace = _seed_workspace(db, "T310R future")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-t310r-future@example.com")

    today = _today()
    effective = today + timedelta(days=1)
    opening = _seed_invoice(
        db,
        workspace,
        customer,
        250_000,
        issue_date=today - timedelta(days=60),
        due_date=today - timedelta(days=30),
        invoice_number="OB-CTRL-0003",
        opening=True,
        effective_date=effective,
    )

    # Invoice list (as-of = workspace today): no outstanding, not overdue.
    row = next(
        r for r in _invoice_list(client, workspace.id, cookie) if r["id"] == str(opening.id)
    )
    assert row["outstanding_minor"] == 0
    assert row["overdue_status"] == "not_applicable"

    # Aging report: absent today, present tomorrow.
    report = _aging(client, workspace.id, cookie, today)
    assert report["total_outstanding_minor"] == 0
    assert report["items"] == []

    report_next = _aging(client, workspace.id, cookie, effective)
    assert report_next["total_outstanding_minor"] == 250_000
    assert len(report_next["items"]) == 1

    # It is not a receivable yet, so it cannot receive an allocation.
    ordinary_receipt = _seed_receipt(
        db, workspace, customer, 250_000, receipt_date=today
    )
    response = _allocate(
        client,
        workspace.id,
        cookie,
        ordinary_receipt.id,
        [{"invoice_id": str(opening.id), "amount_minor": 250_000}],
        expect_status=409,
    )
    assert "exceeds outstanding 0 paise" in response.text
    assert (
        db.scalar(
            select(func.count())
            .select_from(PaymentAllocation)
            .where(PaymentAllocation.invoice_id == opening.id)
        )
        == 0
    )


def test_opening_credit_is_available_funds_only_from_its_effective_date(
    client: TestClient, db_session: Session
):
    """Available funds respect the effective date; ordinary receipts do not."""
    db = db_session
    user = _seed_user(db, "owner-t310r-credit@example.com")
    workspace = _seed_workspace(db, "T310R credit")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-t310r-credit@example.com")

    today = _today()
    tomorrow = today + timedelta(days=1)

    future_credit = _seed_receipt(
        db,
        workspace,
        customer,
        50_000,
        receipt_date=tomorrow,
        source_type="opening_balance",
        reference="C-FUTURE",
    )
    current_credit = _seed_receipt(
        db,
        workspace,
        customer,
        60_000,
        receipt_date=today,
        source_type="opening_balance",
        reference="C-TODAY",
    )
    ordinary_receipt = _seed_receipt(
        db,
        workspace,
        customer,
        70_000,
        receipt_date=today,
        source_type="manual",
        reference="R-MANUAL",
    )

    receipts = {row["id"]: row for row in _receipt_list(client, workspace.id, cookie)}

    # Before the effective date: no available funds, and no bank cash.
    future_row = receipts[str(future_credit.id)]
    assert future_row["payment_available_minor"] == 0
    assert future_row["bank_coverage_remaining_minor"] == 0

    # On the effective date: the credit is available funds.
    current_row = receipts[str(current_credit.id)]
    assert current_row["payment_available_minor"] == 60_000
    # Pre-system funds never carry bank cash coverage.
    assert current_row["bank_coverage_remaining_minor"] == 0

    # Control: an ordinary cash receipt is unchanged.
    ordinary_row = receipts[str(ordinary_receipt.id)]
    assert ordinary_row["payment_available_minor"] == 70_000
    assert ordinary_row["bank_coverage_remaining_minor"] == 70_000

    # Domain-level as-of behaviour (day before vs day of).
    assert (
        receipt_availability_minor(
            db,
            workspace_id=workspace.id,
            receipt_id=current_credit.id,
            balance_date=today - timedelta(days=1),
        )
        == 0
    )
    assert (
        receipt_availability_minor(
            db,
            workspace_id=workspace.id,
            receipt_id=current_credit.id,
            balance_date=today,
        )
        == 60_000
    )


def test_opening_credit_cannot_be_allocated_before_its_effective_date(
    client: TestClient, db_session: Session
):
    """Funds that are not yet effective cannot be allocated."""
    db = db_session
    user = _seed_user(db, "owner-t310r-early@example.com")
    workspace = _seed_workspace(db, "T310R early")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-t310r-early@example.com")

    today = _today()
    invoice = _seed_invoice(
        db,
        workspace,
        customer,
        100_000,
        issue_date=today - timedelta(days=10),
        due_date=today + timedelta(days=20),
        invoice_number="INV-CTRL-2",
    )
    future_credit = _seed_receipt(
        db,
        workspace,
        customer,
        50_000,
        receipt_date=today + timedelta(days=1),
        source_type="opening_balance",
    )

    response = _allocate(
        client,
        workspace.id,
        cookie,
        future_credit.id,
        [{"invoice_id": str(invoice.id), "amount_minor": 50_000}],
        expect_status=409,
    )
    assert "availability 0 paise" in response.text
    assert (
        db.scalar(
            select(func.count())
            .select_from(PaymentAllocation)
            .where(PaymentAllocation.receipt_id == future_credit.id)
        )
        == 0
    )


def test_allocating_opening_credit_reduces_availability_and_outstanding_without_cash_collection(
    client: TestClient, db_session: Session
):
    """Allocation after the effective date reduces both balances, no cash."""
    db = db_session
    user = _seed_user(db, "owner-t310r-alloc@example.com")
    workspace = _seed_workspace(db, "T310R allocation")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-t310r-alloc@example.com")

    today = _today()
    invoice = _seed_invoice(
        db,
        workspace,
        customer,
        100_000,
        issue_date=today - timedelta(days=10),
        due_date=today + timedelta(days=20),
        invoice_number="INV-CTRL-3",
    )
    credit = _seed_receipt(
        db,
        workspace,
        customer,
        50_000,
        receipt_date=today - timedelta(days=1),
        source_type="opening_balance",
        reference="C-ALLOC",
    )

    before = _receipt_detail(client, workspace.id, cookie, credit.id)
    assert before["payment_available_minor"] == 50_000
    assert before["bank_coverage_remaining_minor"] == 0

    report_before = _aging(client, workspace.id, cookie, today)
    assert report_before["total_outstanding_minor"] == 100_000

    response = _allocate(
        client,
        workspace.id,
        cookie,
        credit.id,
        [{"invoice_id": str(invoice.id), "amount_minor": 50_000}],
    )
    body = response.json()
    assert body["receipt_available_minor"] == 0
    assert body["updated_invoices"][0]["outstanding_minor"] == 50_000
    assert body["updated_invoices"][0]["payment_status"] == "partial"

    after = _receipt_detail(client, workspace.id, cookie, credit.id)
    assert after["payment_available_minor"] == 0
    assert after["bank_coverage_remaining_minor"] == 0

    report_after = _aging(client, workspace.id, cookie, today)
    assert report_after["total_outstanding_minor"] == 50_000

    # No cash collection: no bank match, no bank transaction, no cash receipt.
    allocation = db.scalar(
        select(PaymentAllocation).where(PaymentAllocation.receipt_id == credit.id)
    )
    assert allocation is not None
    assert allocation.reconciliation_match_id is None
    assert (
        db.scalar(
            select(func.count())
            .select_from(ReconciliationMatch)
            .where(ReconciliationMatch.workspace_id == workspace.id)
        )
        == 0
    )
    assert (
        db.scalar(
            select(func.count())
            .select_from(BankTransaction)
            .where(BankTransaction.workspace_id == workspace.id)
        )
        == 0
    )
    db.refresh(credit)
    assert credit.bank_transaction_id is None
    assert credit.source_type == "opening_balance"


def test_opening_credit_cannot_be_linked_to_a_bank_transaction(
    client: TestClient, db_session: Session
):
    """An opening credit is pre-system funds: it can never become a cash collection."""
    db = db_session
    user = _seed_user(db, "owner-t310r-bank@example.com")
    workspace = _seed_workspace(db, "T310R bank")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-t310r-bank@example.com")

    today = _today()
    credit = _seed_receipt(
        db,
        workspace,
        customer,
        50_000,
        receipt_date=today - timedelta(days=1),
        source_type="opening_balance",
    )
    txn = _seed_bank_credit(db, workspace, user, 50_000, txn_date=today)

    response = client.post(
        f"/v1/workspaces/{workspace.id}/reconciliations",
        json={
            "bank_transaction_id": str(txn.id),
            "mode": "direct_invoice",
            "allocations": [],
            "expected_bank_txn_version": txn.version,
            "existing_receipt_id": str(credit.id),
            "expected_receipt_version": credit.version,
            "matched_amount_minor": 50_000,
        },
        headers=TRUSTED_ORIGIN,
        cookies={SESSION_COOKIE_NAME: cookie},
    )
    assert response.status_code == 409, response.text
    assert "CONFLICT_RECEIPT_INELIGIBLE" in response.text

    assert (
        db.scalar(
            select(func.count())
            .select_from(ReconciliationMatch)
            .where(ReconciliationMatch.workspace_id == workspace.id)
        )
        == 0
    )
    db.refresh(txn)
    assert txn.reconciliation_status == "unmatched"


def test_ordinary_invoice_and_cash_receipt_behaviour_is_unchanged(
    client: TestClient, db_session: Session
):
    """Control: ordinary invoices and manual cash receipts behave as before."""
    db = db_session
    user = _seed_user(db, "owner-t310r-control@example.com")
    workspace = _seed_workspace(db, "T310R control")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-t310r-control@example.com")

    today = _today()
    issue = today - timedelta(days=10)
    due = today + timedelta(days=20)
    invoice = _seed_invoice(
        db,
        workspace,
        customer,
        100_000,
        issue_date=issue,
        due_date=due,
        invoice_number="INV-CTRL-4",
    )
    receipt = _seed_receipt(
        db, workspace, customer, 40_000, receipt_date=today, source_type="manual"
    )

    # Aging visibility still follows the issue date.
    assert _aging(client, workspace.id, cookie, issue - timedelta(days=1))[
        "total_outstanding_minor"
    ] == 0
    assert _aging(client, workspace.id, cookie, issue)["total_outstanding_minor"] == 100_000

    row = next(
        r for r in _invoice_list(client, workspace.id, cookie) if r["id"] == str(invoice.id)
    )
    assert row["is_opening_balance"] is False
    assert row["opening_balance_effective_date"] is None
    assert row["overdue_status"] == "not_overdue"
    assert row["outstanding_minor"] == 100_000

    detail = _receipt_detail(client, workspace.id, cookie, receipt.id)
    assert detail["payment_available_minor"] == 40_000
    assert detail["bank_coverage_remaining_minor"] == 40_000

    body = _allocate(
        client,
        workspace.id,
        cookie,
        receipt.id,
        [{"invoice_id": str(invoice.id), "amount_minor": 40_000}],
    ).json()
    assert body["receipt_available_minor"] == 0
    assert body["updated_invoices"][0]["outstanding_minor"] == 60_000
    assert (
        _aging(client, workspace.id, cookie, today)["total_outstanding_minor"] == 60_000
    )


def test_dashboard_kpi_inputs_exclude_opening_invoices_from_invoiced_revenue(
    client: TestClient, db_session: Session
):
    """The dashboard's two KPI sources carry the corrected numbers."""
    db = db_session
    user = _seed_user(db, "owner-t310r-dashboard@example.com")
    workspace = _seed_workspace(db, "T310R dashboard")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-t310r-dashboard@example.com")

    today = _today()
    ordinary = _seed_invoice(
        db,
        workspace,
        customer,
        100_000,
        issue_date=today - timedelta(days=5),
        due_date=today + timedelta(days=25),
        invoice_number="INV-CTRL-5",
    )
    opening = _seed_invoice(
        db,
        workspace,
        customer,
        250_000,
        issue_date=today - timedelta(days=120),
        due_date=today - timedelta(days=90),
        invoice_number="OB-CTRL-0004",
        opening=True,
        effective_date=today - timedelta(days=5),
    )

    invoices = _invoice_list(client, workspace.id, cookie)
    issued = [row for row in invoices if row["lifecycle_status"] == "issued"]

    # Dashboard "Invoiced (Issued)" tile: opening invoices are excluded.
    invoiced_total = sum(
        row["total_minor"] for row in issued if not row["is_opening_balance"]
    )
    assert invoiced_total == 100_000
    assert sum(row["total_minor"] for row in issued) == 350_000  # pre-exclusion total

    # Dashboard "Overdue" tile keeps opening receivables (aging semantics).
    overdue_total = sum(
        row["outstanding_minor"]
        for row in issued
        if row["overdue_status"] == "overdue"
    )
    assert overdue_total == 250_000

    # Dashboard "Outstanding" tile comes from the aging report.
    report = _aging(client, workspace.id, cookie, today)
    assert report["total_outstanding_minor"] == 350_000
    assert {str(ordinary.id), str(opening.id)} == {
        item["invoice_id"] for item in report["items"]
    }


def test_dashboard_source_applies_the_opening_balance_exclusion():
    """Guard the dashboard KPI arithmetic (no JS test runner in this repo)."""
    dashboard = (
        BACKEND_DIR.parent / "frontend" / "src" / "app" / "page.tsx"
    ).read_text(encoding="utf-8")
    assert "!i.is_opening_balance" in dashboard
    assert "revenueInvs.reduce" in dashboard
    assert "invoicedTotal" in dashboard
    # Outstanding / Overdue keep opening receivables.
    assert "aging?.total_outstanding_minor" in dashboard
    assert 'i.overdue_status === "overdue"' in dashboard
