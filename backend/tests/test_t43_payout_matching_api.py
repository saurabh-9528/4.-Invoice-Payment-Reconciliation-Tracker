"""T4.3: sandbox payout-to-bank matching and reversal - focused API tests.

Run once against disposable PostgreSQL port 55432 at head t42a1b2c3d4e:
    DATABASE_URL=postgresql+psycopg2://invoice_app:<pw>@127.0.0.1:55432/invoice_tracker \
        python -m pytest tests/test_t43_payout_matching_api.py -v

Covers:
- exact Rs 9,800 payout net matched to a same-workspace INR bank credit;
- Rs 9,775 fee-adjusted payout matched by actual net (DEC-07 adjustment does
  not block matching);
- rejection of a Rs 9,800 (estimate) bank credit for the Rs 9,775 payout;
- conditional receipt provenance (payout matches expose None, no receipt or
  allocations are created);
- duplicate, concurrent, stale, ineligible, closed-period, authorization and
  workspace-isolation guards with zero writes on failure;
- reversal restoring bank coverage/status and payout status while preserving
  match rows and audit history;
- invoice balances and payment allocations unchanged across matching and
  reversal;
- direct_invoice confirmation branch remains intact.
"""

import sys
import threading
import uuid
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, func, select, text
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
    BankAccount,
    BankTransaction,
    ClosedPeriod,
    Customer,
    ImportBatch,
    Invoice,
    Membership,
    PaymentAllocation,
    Payout,
    PayoutItem,
    Receipt,
    ReconciliationMatch,
    SandboxPayment,
    User,
    Workspace,
)

TRUSTED_ORIGIN = {"Origin": "http://localhost:3000"}
UNTRUSTED_ORIGIN = {"Origin": "https://evil.example"}
PASSWORD = "StrongPass!123"
EXPECTED_REVISION = "t46a1b2c3d4e"


@pytest.fixture(scope="module")
def db_engine():
    """Fail-closed guard: disposable DB identity and Alembic head."""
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
    """Real-commit session factory for concurrency tests."""
    return sessionmaker(bind=db_engine, autocommit=False, autoflush=False)


def _install_real_db_override(factory) -> None:
    def _override_get_db():
        db = factory()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override_get_db


def _cleanup_real_workspace(factory, workspace_id, user_id) -> None:
    with factory() as cleanup_db:
        cleanup_db.execute(delete(Workspace).where(Workspace.id == workspace_id))
        if user_id:
            cleanup_db.execute(delete(User).where(User.id == user_id))
        cleanup_db.commit()


# ---------------------------------------------------------------------------
# Seed helpers
# ---------------------------------------------------------------------------


def _seed_member(db: Session, workspace_id: uuid.UUID, label: str, role: str) -> User:
    suffix = uuid.uuid4().hex[:8]
    user = User(
        email=f"t43-{label}-{suffix}@acme.in",
        full_name=f"T4.3 {label}",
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
        name=f"T4.3 {label} {suffix}",
        timezone="Asia/Kolkata",
        base_currency="INR",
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
    total_minor: int,
    payment_status: str = "unpaid",
) -> Invoice:
    inv = Invoice(
        workspace_id=workspace_id,
        customer_id=customer_id,
        invoice_number=f"INV-T43-{uuid.uuid4().hex[:8].upper()}",
        financial_year="2026-27",
        lifecycle_status="issued",
        payment_status=payment_status,
        issue_date=date(2026, 12, 1),
        due_date=date(2026, 12, 15),
        currency_code="INR",
        subtotal_minor=total_minor,
        tax_total_minor=0,
        total_minor=total_minor,
        version=1,
    )
    db.add(inv)
    db.flush()
    return inv


def _seed_bank_account(
    db: Session, workspace_id: uuid.UUID, label: str, currency_code: str = "INR"
) -> BankAccount:
    account = BankAccount(
        workspace_id=workspace_id,
        account_name=f"Main {label}",
        bank_name="Test Bank",
        masked_account_no="XXXX1234",
        currency_code=currency_code,
    )
    db.add(account)
    db.flush()
    return account


def _seed_import_batch(
    db: Session,
    workspace_id: uuid.UUID,
    bank_account_id: uuid.UUID,
    uploaded_by: uuid.UUID,
) -> ImportBatch:
    batch = ImportBatch(
        workspace_id=workspace_id,
        bank_account_id=bank_account_id,
        uploaded_by=uploaded_by,
        filename="stmt.csv",
        file_sha256="a" * 64,
        storage_key="s3://bucket/key.csv",
        status="committed",
    )
    db.add(batch)
    db.flush()
    return batch


def _seed_bank_txn(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    bank_account_id: uuid.UUID,
    import_batch_id: uuid.UUID,
    amount_minor: int,
    direction: str = "credit",
    duplicate_review_status: str = "none",
) -> BankTransaction:
    txn = BankTransaction(
        workspace_id=workspace_id,
        bank_account_id=bank_account_id,
        import_batch_id=import_batch_id,
        txn_date=date(2026, 12, 16),
        direction=direction,
        amount_minor=amount_minor,
        running_balance_minor=50_000_000,
        external_txn_ref="UTR-" + uuid.uuid4().hex[:12],
        raw_description="Razorpay settlement credit",
        normalized_description="razorpay settlement credit",
        dedup_fingerprint="fp-" + uuid.uuid4().hex,
        duplicate_review_status=duplicate_review_status,
        reconciliation_status="unmatched",
        version=1,
    )
    db.add(txn)
    db.flush()
    return txn


def _seed_settled_payout_setup(
    db: Session,
    label: str,
    *,
    gross_minor: int = 1_000_000,
    fee_minor: int = 20_000,
    tax_minor: int = 0,
    net_minor: int = 980_000,
    estimated_fee_minor: int | None = 20_000,
    estimated_tax_minor: int | None = 0,
    estimated_net_minor: int | None = 980_000,
    items: list[tuple[str, int]] | None = None,
    bank_amount_minor: int | None = None,
    bank_direction: str = "credit",
    bank_dup_status: str = "none",
    bank_currency: str = "INR",
    payout_status: str = "settled",
) -> dict:
    """Seed a T4.2-shaped settled payout plus linked receipt/allocation and credit."""
    ws, owner, customer = _seed_workspace_owner(db, label)
    inv = _seed_invoice(
        db,
        workspace_id=ws.id,
        customer_id=customer.id,
        total_minor=gross_minor,
        payment_status="paid",
    )
    payment = SandboxPayment(
        workspace_id=ws.id,
        invoice_id=inv.id,
        amount_minor=gross_minor,
        currency_code="INR",
        status="succeeded",
        estimated_fee_minor=estimated_fee_minor,
        estimated_tax_minor=estimated_tax_minor,
        estimated_net_minor=estimated_net_minor,
    )
    db.add(payment)
    db.flush()

    payout = Payout(
        workspace_id=ws.id,
        provider="sandbox",
        provider_payout_id=f"sandbox-t43-{label}-{uuid.uuid4().hex[:8]}",
        settlement_date=date(2026, 12, 16),
        currency_code="INR",
        gross_minor=gross_minor,
        fee_minor=fee_minor,
        tax_on_fee_minor=tax_minor,
        net_minor=net_minor,
        status=payout_status,
        version=1,
    )
    db.add(payout)
    db.flush()

    if items is None:
        item_specs: list[tuple[str, int]] = [("capture", gross_minor)]
        if estimated_fee_minor:
            item_specs.append(("fee", -estimated_fee_minor))
        if estimated_tax_minor:
            item_specs.append(("tax", -estimated_tax_minor))
        fee_variance = fee_minor - (estimated_fee_minor or 0)
        if fee_variance:
            item_specs.append(("adjustment", -fee_variance))
        tax_variance = tax_minor - (estimated_tax_minor or 0)
        if tax_variance:
            item_specs.append(("adjustment", -tax_variance))
    else:
        item_specs = list(items)
    assert sum(amount for _, amount in item_specs) == net_minor
    created_items = []
    for idx, (item_type, amount_minor) in enumerate(item_specs):
        item = PayoutItem(
            workspace_id=ws.id,
            payout_id=payout.id,
            item_type=item_type,
            provider_ref_id=f"{payout.provider_payout_id}:{item_type}:{idx}",
            amount_minor=amount_minor,
        )
        db.add(item)
        created_items.append(item)
    db.flush()

    receipt = Receipt(
        workspace_id=ws.id,
        customer_id=customer.id,
        source_type="gateway",
        receipt_date=date(2026, 12, 15),
        currency_code="INR",
        amount_minor=gross_minor,
        reference=f"sandbox:{payment.id}",
        gateway_payment_id=str(payment.id),
        payout_id=payout.id,
        status="confirmed",
        version=1,
    )
    db.add(receipt)
    db.flush()
    allocation = PaymentAllocation(
        workspace_id=ws.id,
        receipt_id=receipt.id,
        invoice_id=inv.id,
        amount_minor=gross_minor,
        allocated_at=utc_now(),
        status="active",
        version=1,
    )
    db.add(allocation)
    db.flush()

    account = _seed_bank_account(db, ws.id, label, currency_code=bank_currency)
    batch = _seed_import_batch(db, ws.id, account.id, owner.id)
    bank = _seed_bank_txn(
        db,
        workspace_id=ws.id,
        bank_account_id=account.id,
        import_batch_id=batch.id,
        amount_minor=bank_amount_minor if bank_amount_minor is not None else net_minor,
        direction=bank_direction,
        duplicate_review_status=bank_dup_status,
    )
    return {
        "workspace": ws,
        "owner": owner,
        "customer": customer,
        "invoice": inv,
        "payment": payment,
        "payout": payout,
        "items": created_items,
        "receipt": receipt,
        "allocation": allocation,
        "bank_account": account,
        "import_batch": batch,
        "bank_txn": bank,
    }


def _seed_direct_invoice_setup(db: Session, label: str) -> dict:
    ws, owner, customer = _seed_workspace_owner(db, label)
    inv = _seed_invoice(
        db,
        workspace_id=ws.id,
        customer_id=customer.id,
        total_minor=100_000,
        payment_status="unpaid",
    )
    account = _seed_bank_account(db, ws.id, label)
    batch = _seed_import_batch(db, ws.id, account.id, owner.id)
    bank = _seed_bank_txn(
        db,
        workspace_id=ws.id,
        bank_account_id=account.id,
        import_batch_id=batch.id,
        amount_minor=100_000,
    )
    return {
        "workspace": ws,
        "owner": owner,
        "customer": customer,
        "invoice": inv,
        "bank_txn": bank,
    }


# ---------------------------------------------------------------------------
# API / snapshot helpers
# ---------------------------------------------------------------------------


def _login(client: TestClient, email: str) -> str:
    res = client.post(
        "/v1/auth/login",
        json={"email": email, "password": PASSWORD},
        headers=TRUSTED_ORIGIN,
    )
    assert res.status_code == 200, res.text
    cookie = res.cookies.get(SESSION_COOKIE_NAME)
    assert cookie, "login did not return a session cookie"
    client.cookies.clear()
    return cookie


def _headers(
    cookie: str | None = None,
    *,
    key: str | None = None,
    origin: dict | None = None,
) -> dict:
    headers = dict(origin if origin is not None else TRUSTED_ORIGIN)
    if cookie is not None:
        headers["Cookie"] = f"{SESSION_COOKIE_NAME}={cookie}"
    if key is not None:
        headers["Idempotency-Key"] = key
    return headers


def _confirm_payout(
    client: TestClient,
    workspace_id: uuid.UUID,
    cookie: str | None,
    body: dict,
    *,
    key: str | None = None,
    origin: dict | None = None,
):
    return client.post(
        f"/v1/workspaces/{workspace_id}/reconciliations",
        json=body,
        headers=_headers(cookie, key=key, origin=origin),
    )


def _reverse_payout(
    client: TestClient,
    workspace_id: uuid.UUID,
    match_id: str,
    cookie: str,
    key: str = "t43-reverse",
    **body,
):
    payload = {"reason": "Matched wrong bank credit", "expected_version": 1, **body}
    return client.post(
        f"/v1/workspaces/{workspace_id}/reconciliations/{match_id}/reverse",
        json=payload,
        headers=_headers(cookie, key=key),
    )


def _count(db: Session, model, *conditions) -> int:
    return int(
        db.scalar(select(func.count()).select_from(model).where(*conditions)) or 0
    )


def _audit_actions(db: Session, workspace_id: uuid.UUID) -> list[str]:
    return [
        event.action
        for event in db.scalars(
            select(AuditEvent)
            .where(AuditEvent.workspace_id == workspace_id)
            .order_by(AuditEvent.created_at, AuditEvent.id)
        ).all()
    ]


def _snapshot_business_state(db: Session, setup: dict) -> dict:
    """Capture invoice, receipt, and allocation state that payout matching must not touch."""
    db.expire_all()
    ws_id = setup["workspace"].id
    inv_id = setup["invoice"].id
    receipt_id = setup["receipt"].id
    inv = db.get(Invoice, inv_id)
    receipt = db.get(Receipt, receipt_id)
    assert inv is not None and receipt is not None
    outstanding = compute_invoice_outstanding_minor(
        db, workspace_id=ws_id, invoice_id=inv_id
    )
    allocations = [
        {
            "id": str(row.id),
            "receipt_id": str(row.receipt_id),
            "invoice_id": str(row.invoice_id),
            "amount_minor": row.amount_minor,
            "status": row.status,
            "version": row.version,
            "reconciliation_match_id": (
                str(row.reconciliation_match_id)
                if row.reconciliation_match_id
                else None
            ),
        }
        for row in db.scalars(
            select(PaymentAllocation)
            .where(
                PaymentAllocation.workspace_id == ws_id,
                PaymentAllocation.invoice_id == inv_id,
            )
            .order_by(PaymentAllocation.id)
        ).all()
    ]
    return {
        "invoice": {
            "lifecycle_status": inv.lifecycle_status,
            "payment_status": inv.payment_status,
            "version": inv.version,
            "total_minor": inv.total_minor,
            "outstanding_minor": outstanding,
        },
        "receipt": {
            "status": receipt.status,
            "version": receipt.version,
            "amount_minor": receipt.amount_minor,
            "payout_id": str(receipt.payout_id) if receipt.payout_id else None,
        },
        "allocations": allocations,
    }


def _payout_match_body(
    bank_id: uuid.UUID,
    payout_id: uuid.UUID,
    *,
    bank_version: int = 1,
    payout_version: int | None = 1,
) -> dict:
    body = {
        "bank_transaction_id": str(bank_id),
        "mode": "payout",
        "payout_id": str(payout_id),
        "expected_bank_txn_version": bank_version,
    }
    if payout_version is not None:
        body["expected_payout_version"] = payout_version
    return body


# ---------------------------------------------------------------------------
# Acceptance matching and DEC-07 adjustment coverage
# ---------------------------------------------------------------------------


def test_payout_match_exact_r9800_preserves_invoice_and_allocations(
    client: TestClient, db_session: Session
):
    setup = _seed_settled_payout_setup(db_session, "baseline")
    ws = setup["workspace"]
    owner = setup["owner"]
    payout = setup["payout"]
    bank = setup["bank_txn"]
    cookie = _login(client, owner.email)
    before = _snapshot_business_state(db_session, setup)

    body = _payout_match_body(bank.id, payout.id)
    res = _confirm_payout(client, ws.id, cookie, body, key="t43-baseline")
    assert res.status_code == 201, res.text
    data = res.json()

    assert data["match_status"] == "active"
    assert data["match_mode"] == "manual"
    assert data["target_type"] == "payout"
    assert data["receipt_provenance"] is None
    assert data["matched_amount_minor"] == 980_000
    assert data["allocated_amount_minor"] == 0
    assert data["bank_transaction_id"] == str(bank.id)
    assert data["bank_transaction_status"] == "matched"
    assert data["bank_transaction_version"] == 2
    assert data["bank_transaction_amount_minor"] == 980_000
    assert data["bank_transaction_matched_minor"] == 980_000
    assert data["bank_transaction_remaining_minor"] == 0
    assert data["payout_id"] == str(payout.id)
    assert data["payout_status"] == "reconciled"
    assert data["payout_version"] == 2
    assert data["payout_provider"] == "sandbox"
    assert data["payout_provider_payout_id"] == payout.provider_payout_id
    assert data["payout_currency_code"] == "INR"
    assert data["payout_gross_minor"] == 1_000_000
    assert data["payout_fee_minor"] == 20_000
    assert data["payout_tax_on_fee_minor"] == 0
    assert data["payout_net_minor"] == 980_000
    assert data["payout_settlement_date"] == "2026-12-16"
    assert data["match_version"] == 1
    assert data["receipt_id"] is None
    assert data["allocations"] == []
    assert data["updated_invoices"] == []

    db_session.expire_all()
    payout_db = db_session.get(Payout, payout.id)
    assert payout_db is not None
    assert payout_db.status == "reconciled" and payout_db.version == 2
    bank_db = db_session.get(BankTransaction, bank.id)
    assert bank_db is not None
    assert bank_db.reconciliation_status == "matched" and bank_db.version == 2
    match = db_session.scalar(
        select(ReconciliationMatch).where(
            ReconciliationMatch.id == uuid.UUID(data["match_id"])
        )
    )
    assert match is not None
    assert match.workspace_id == ws.id
    assert match.bank_transaction_id == bank.id
    assert match.target_type == "payout"
    assert match.target_id == payout.id
    assert match.matched_amount_minor == 980_000
    assert match.status == "active"
    assert match.match_mode == "manual"
    # Schema requires a valid token; payout matches must never surface it.
    assert match.receipt_provenance in {"created", "linked"}
    assert match.confirmed_by == owner.id
    assert match.version == 1

    read = client.get(
        f"/v1/workspaces/{ws.id}/reconciliations/{data['match_id']}",
        headers=_headers(cookie),
    )
    assert read.status_code == 200, read.text
    read_body = read.json()
    assert read_body["target_type"] == "payout"
    assert read_body["target_id"] == str(payout.id)
    assert read_body["receipt_provenance"] is None
    assert read_body["allocations"] == []
    assert read_body["status"] == "active"
    assert read_body["matched_amount_minor"] == 980_000

    actions = _audit_actions(db_session, ws.id)
    assert actions.count("reconciliation.match_confirmed") == 1
    assert actions.count("bank_transaction.matched") == 1
    assert actions.count("payout.reconciled") == 1
    assert _snapshot_business_state(db_session, setup) == before

    replay = _confirm_payout(client, ws.id, cookie, body, key="t43-baseline")
    assert replay.status_code == 201, replay.text
    assert replay.json() == data
    assert (
        _count(
            db_session,
            ReconciliationMatch,
            ReconciliationMatch.workspace_id == ws.id,
        )
        == 1
    )
    replay_actions = _audit_actions(db_session, ws.id)
    assert replay_actions.count("reconciliation.match_confirmed") == 1
    assert replay_actions.count("payout.reconciled") == 1
    assert _snapshot_business_state(db_session, setup) == before


def test_fee_adjusted_payout_matches_actual_net_9775_with_adjustment(
    client: TestClient, db_session: Session
):
    setup = _seed_settled_payout_setup(
        db_session,
        "adjusted",
        fee_minor=22_500,
        net_minor=977_500,
        items=[
            ("capture", 1_000_000),
            ("fee", -20_000),
            ("adjustment", -2_500),
        ],
        bank_amount_minor=977_500,
    )
    ws = setup["workspace"]
    owner = setup["owner"]
    payout = setup["payout"]
    bank = setup["bank_txn"]
    customer = setup["customer"]
    invoice = setup["invoice"]
    cookie = _login(client, owner.email)
    before = _snapshot_business_state(db_session, setup)

    res = _confirm_payout(
        client,
        ws.id,
        cookie,
        _payout_match_body(bank.id, payout.id),
        key="t43-adjusted",
    )
    assert res.status_code == 201, res.text
    data = res.json()
    assert data["matched_amount_minor"] == 977_500
    assert data["payout_net_minor"] == 977_500
    assert data["payout_fee_minor"] == 22_500
    assert data["payout_status"] == "reconciled"
    assert data["payout_version"] == 2
    assert data["bank_transaction_amount_minor"] == 977_500
    assert data["bank_transaction_matched_minor"] == 977_500
    assert data["bank_transaction_remaining_minor"] == 0
    assert data["bank_transaction_status"] == "matched"
    assert data["receipt_provenance"] is None
    assert data["allocations"] == []
    assert data["updated_invoices"] == []

    db_session.expire_all()
    payment_db = db_session.get(SandboxPayment, setup["payment"].id)
    assert payment_db is not None
    assert payment_db.estimated_fee_minor == 20_000
    assert payment_db.estimated_tax_minor == 0
    assert payment_db.estimated_net_minor == 980_000
    payout_db = db_session.get(Payout, payout.id)
    assert payout_db is not None
    assert payout_db.status == "reconciled"
    assert payout_db.net_minor == 977_500
    items = list(
        db_session.scalars(
            select(PayoutItem).where(PayoutItem.payout_id == payout.id)
        ).all()
    )
    assert sum(item.amount_minor for item in items) == 977_500
    assert sum(item.item_type == "adjustment" for item in items) == 1

    payout_read = client.get(
        f"/v1/workspaces/{ws.id}/payouts/{payout.id}",
        headers=_headers(cookie),
    )
    assert payout_read.status_code == 200, payout_read.text
    payout_body = payout_read.json()
    assert payout_body["status"] == "reconciled"
    assert payout_body["net_minor"] == 977_500
    assert payout_body["estimated_net_minor"] == 980_000
    assert payout_body["net_variance_minor"] == -2_500
    assert payout_body["items_sum_minor"] == 977_500
    assert payout_body["receipt_id"] == str(setup["receipt"].id)
    assert payout_body["invoice_id"] == str(invoice.id)
    assert payout_body["payment_id"] == str(setup["payment"].id)
    assert _snapshot_business_state(db_session, setup) == before
    # Customer remains linked to the original paid invoice state only.
    assert customer.id == invoice.customer_id


def test_r9800_estimate_credit_rejected_for_adjusted_payout(
    client: TestClient, db_session: Session
):
    setup = _seed_settled_payout_setup(
        db_session,
        "adjusted-reject",
        fee_minor=22_500,
        net_minor=977_500,
        items=[
            ("capture", 1_000_000),
            ("fee", -20_000),
            ("adjustment", -2_500),
        ],
        bank_amount_minor=980_000,
    )
    ws = setup["workspace"]
    owner = setup["owner"]
    payout = setup["payout"]
    bank = setup["bank_txn"]
    cookie = _login(client, owner.email)
    before = _snapshot_business_state(db_session, setup)

    res = _confirm_payout(
        client,
        ws.id,
        cookie,
        _payout_match_body(bank.id, payout.id),
        key="t43-estimate-reject",
    )
    assert res.status_code == 409, res.text
    detail = res.json()["detail"]
    assert detail.startswith("CONFLICT_PAYOUT_AMOUNT_MISMATCH:")
    assert "980000" in detail and "977500" in detail

    db_session.expire_all()
    assert (
        _count(
            db_session,
            ReconciliationMatch,
            ReconciliationMatch.workspace_id == ws.id,
        )
        == 0
    )
    payout_db = db_session.get(Payout, payout.id)
    bank_db = db_session.get(BankTransaction, bank.id)
    assert payout_db is not None and payout_db.status == "settled"
    assert payout_db.version == 1
    assert bank_db is not None and bank_db.reconciliation_status == "unmatched"
    assert bank_db.version == 1
    actions = _audit_actions(db_session, ws.id)
    assert "reconciliation.match_confirmed" not in actions
    assert "payout.reconciled" not in actions
    assert _snapshot_business_state(db_session, setup) == before


# ---------------------------------------------------------------------------
# Duplicate and concurrent matching
# ---------------------------------------------------------------------------


def test_duplicate_payout_match_rejected_without_extra_writes(
    client: TestClient, db_session: Session
):
    setup = _seed_settled_payout_setup(db_session, "duplicate")
    ws = setup["workspace"]
    owner = setup["owner"]
    payout = setup["payout"]
    bank = setup["bank_txn"]
    cookie = _login(client, owner.email)
    before = _snapshot_business_state(db_session, setup)

    first = _confirm_payout(
        client,
        ws.id,
        cookie,
        _payout_match_body(bank.id, payout.id),
        key="t43-dup-first",
    )
    assert first.status_code == 201, first.text

    second = _confirm_payout(
        client,
        ws.id,
        cookie,
        _payout_match_body(bank.id, payout.id, bank_version=2, payout_version=2),
        key="t43-dup-second",
    )
    assert second.status_code == 409, second.text
    assert second.json()["detail"].startswith("CONFLICT_DUPLICATE_MATCH:")

    # Reusing the reconciled payout with a different bank credit is also blocked.
    other_bank = _seed_bank_txn(
        db_session,
        workspace_id=ws.id,
        bank_account_id=setup["bank_account"].id,
        import_batch_id=setup["import_batch"].id,
        amount_minor=980_000,
    )
    other = _confirm_payout(
        client,
        ws.id,
        cookie,
        _payout_match_body(other_bank.id, payout.id, bank_version=1, payout_version=2),
        key="t43-dup-other-bank",
    )
    assert other.status_code == 409, other.text
    assert other.json()["detail"].startswith("CONFLICT_DUPLICATE_MATCH:")

    db_session.expire_all()
    assert (
        _count(
            db_session,
            ReconciliationMatch,
            ReconciliationMatch.workspace_id == ws.id,
        )
        == 1
    )
    payout_db = db_session.get(Payout, payout.id)
    bank_db = db_session.get(BankTransaction, bank.id)
    other_bank_db = db_session.get(BankTransaction, other_bank.id)
    assert payout_db is not None and payout_db.status == "reconciled"
    assert payout_db.version == 2
    assert bank_db is not None and bank_db.reconciliation_status == "matched"
    assert bank_db.version == 2
    assert other_bank_db is not None
    assert other_bank_db.reconciliation_status == "unmatched"
    assert other_bank_db.version == 1
    actions = _audit_actions(db_session, ws.id)
    assert actions.count("reconciliation.match_confirmed") == 1
    assert actions.count("payout.reconciled") == 1
    assert _snapshot_business_state(db_session, setup) == before


def _seed_real_payout_setup(factory, label: str, *, extra_payout: bool) -> dict:
    with factory() as db:
        setup = _seed_settled_payout_setup(db, label)
        extra_payout_id = None
        if extra_payout:
            extra = Payout(
                workspace_id=setup["workspace"].id,
                provider="sandbox",
                provider_payout_id=f"sandbox-t43-extra-{uuid.uuid4().hex[:8]}",
                settlement_date=date(2026, 12, 16),
                currency_code="INR",
                gross_minor=1_000_000,
                fee_minor=20_000,
                tax_on_fee_minor=0,
                net_minor=980_000,
                status="settled",
                version=1,
            )
            db.add(extra)
            db.flush()
            extra_payout_id = extra.id
        result = {
            "workspace_id": setup["workspace"].id,
            "user_id": setup["owner"].id,
            "email": setup["owner"].email,
            "invoice_id": setup["invoice"].id,
            "receipt_id": setup["receipt"].id,
            "allocation_id": setup["allocation"].id,
            "payout_id": setup["payout"].id,
            "extra_payout_id": extra_payout_id,
            "bank_id": setup["bank_txn"].id,
        }
        db.commit()
    return result


def _run_concurrent_payout_match(real_factory, *, extra_payout: bool):
    seed = _seed_real_payout_setup(
        real_factory,
        f"conc-{uuid.uuid4().hex[:6]}",
        extra_payout=extra_payout,
    )
    ws_id = seed["workspace_id"]
    user_id = seed["user_id"]
    payout_ids = (
        [seed["payout_id"], seed["extra_payout_id"]]
        if extra_payout
        else [seed["payout_id"], seed["payout_id"]]
    )

    _install_real_db_override(real_factory)
    try:
        with TestClient(app, headers=TRUSTED_ORIGIN) as main_tc:
            cookie = _login(main_tc, seed["email"])

        results: list[tuple[int, dict]] = []
        errors: list[BaseException] = []
        barrier = threading.Barrier(len(payout_ids))

        def worker(index: int, payout_id: uuid.UUID):
            try:
                with TestClient(app, headers=TRUSTED_ORIGIN) as tc:
                    barrier.wait(timeout=30)
                    body = _payout_match_body(seed["bank_id"], payout_id)
                    res = _confirm_payout(
                        tc,
                        ws_id,
                        cookie,
                        body,
                        key=f"t43-conc-{index}-{uuid.uuid4().hex[:6]}",
                    )
                    results.append((res.status_code, res.json()))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [
            threading.Thread(target=worker, args=(idx, pid))
            for idx, pid in enumerate(payout_ids)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        assert all(not thread.is_alive() for thread in threads), (
            "concurrent payout matching workers did not finish (possible deadlock)"
        )
        assert not errors, f"worker errors: {errors!r}"
        assert len(results) == len(payout_ids)

        with real_factory() as read_db:
            matches = list(
                read_db.scalars(
                    select(ReconciliationMatch).where(
                        ReconciliationMatch.workspace_id == ws_id
                    )
                ).all()
            )
            payouts = list(
                read_db.scalars(
                    select(Payout).where(Payout.workspace_id == ws_id)
                ).all()
            )
            bank = read_db.get(BankTransaction, seed["bank_id"])
            inv = read_db.get(Invoice, seed["invoice_id"])
            alloc = read_db.get(PaymentAllocation, seed["allocation_id"])
            audit_events = list(
                read_db.scalars(
                    select(AuditEvent).where(AuditEvent.workspace_id == ws_id)
                ).all()
            )
            snapshot = {
                "match_count": len(matches),
                "match_ids": [str(m.id) for m in matches],
                "match_targets": [
                    (m.target_type, str(m.target_id), m.status) for m in matches
                ],
                "payout_states": sorted(
                    (str(p.id), p.status, p.version) for p in payouts
                ),
                "bank_status": bank.reconciliation_status if bank else None,
                "bank_version": bank.version if bank else None,
                "invoice_status": inv.payment_status if inv else None,
                "invoice_version": inv.version if inv else None,
                "allocation_status": alloc.status if alloc else None,
                "allocation_version": alloc.version if alloc else None,
                "allocation_match_id": (
                    str(alloc.reconciliation_match_id)
                    if alloc and alloc.reconciliation_match_id
                    else None
                ),
                "audit_actions": [event.action for event in audit_events],
            }
        return results, snapshot
    finally:
        app.dependency_overrides.clear()
        _cleanup_real_workspace(real_factory, ws_id, user_id)


def test_concurrent_matching_same_payout_creates_one_match(real_factory):
    results, snapshot = _run_concurrent_payout_match(
        real_factory, extra_payout=False
    )
    assert sorted(status for status, _ in results) == [201, 409]
    winner = next(body for status, body in results if status == 201)
    loser = next(body for status, body in results if status == 409)
    assert loser["detail"].startswith("CONFLICT_")
    assert snapshot["match_count"] == 1
    assert snapshot["match_targets"] == [
        ("payout", str(winner["payout_id"]), "active")
    ]
    assert snapshot["match_ids"] == [winner["match_id"]]
    assert snapshot["payout_states"] == [(str(winner["payout_id"]), "reconciled", 2)]
    assert snapshot["bank_status"] == "matched"
    assert snapshot["bank_version"] == 2
    assert snapshot["invoice_status"] == "paid"
    assert snapshot["invoice_version"] == 1
    assert snapshot["allocation_status"] == "active"
    assert snapshot["allocation_version"] == 1
    assert snapshot["allocation_match_id"] is None
    assert snapshot["audit_actions"].count("reconciliation.match_confirmed") == 1
    assert snapshot["audit_actions"].count("bank_transaction.matched") == 1
    assert snapshot["audit_actions"].count("payout.reconciled") == 1


def test_concurrent_matching_distinct_payouts_only_one_wins(real_factory):
    results, snapshot = _run_concurrent_payout_match(
        real_factory, extra_payout=True
    )
    assert sorted(status for status, _ in results) == [201, 409]
    winner = next(body for status, body in results if status == 201)
    loser = next(body for status, body in results if status == 409)
    assert loser["detail"].startswith("CONFLICT_")
    assert snapshot["match_count"] == 1
    assert snapshot["match_targets"] == [
        ("payout", str(winner["payout_id"]), "active")
    ]
    assert snapshot["match_ids"] == [winner["match_id"]]
    states = dict((pid, (status, version)) for pid, status, version in snapshot["payout_states"])
    assert len(states) == 2
    assert states[str(winner["payout_id"])] == ("reconciled", 2)
    loser_id = next(
        pid for pid in states if pid != str(winner["payout_id"])
    )
    assert states[loser_id] == ("settled", 1)
    assert snapshot["bank_status"] == "matched"
    assert snapshot["bank_version"] == 2
    assert snapshot["invoice_status"] == "paid"
    assert snapshot["invoice_version"] == 1
    assert snapshot["allocation_status"] == "active"
    assert snapshot["allocation_version"] == 1
    assert snapshot["allocation_match_id"] is None
    assert snapshot["audit_actions"].count("reconciliation.match_confirmed") == 1
    assert snapshot["audit_actions"].count("payout.reconciled") == 1


# ---------------------------------------------------------------------------
# Reversal
# ---------------------------------------------------------------------------


def test_payout_match_reversal_restores_bank_and_payout_and_preserves_history(
    client: TestClient, db_session: Session
):
    setup = _seed_settled_payout_setup(db_session, "reversal")
    ws = setup["workspace"]
    owner = setup["owner"]
    payout = setup["payout"]
    bank = setup["bank_txn"]
    cookie = _login(client, owner.email)
    before = _snapshot_business_state(db_session, setup)

    confirmed = _confirm_payout(
        client,
        ws.id,
        cookie,
        _payout_match_body(bank.id, payout.id),
        key="t43-reversal-confirm",
    )
    assert confirmed.status_code == 201, confirmed.text
    confirmed_body = confirmed.json()
    match_id = confirmed_body["match_id"]

    reversed_res = _reverse_payout(
        client,
        ws.id,
        match_id,
        cookie,
        key="t43-reversal",
        expected_bank_txn_version=2,
        expected_payout_version=2,
    )
    assert reversed_res.status_code == 200, reversed_res.text
    body = reversed_res.json()
    assert body["match_id"] == match_id
    assert body["status"] == "reversed"
    assert body["version"] == 2
    assert body["target_type"] == "payout"
    assert body["receipt_provenance"] is None
    assert body["reversed_by"] == str(owner.id)
    assert body["reversal_reason"] == "Matched wrong bank credit"
    assert body["bank_transaction_id"] == str(bank.id)
    assert body["bank_transaction_status"] == "unmatched"
    assert body["bank_transaction_version"] == 3
    assert body["bank_transaction_matched_minor"] == 0
    assert body["bank_transaction_remaining_minor"] == 980_000
    assert body["payout_id"] == str(payout.id)
    assert body["payout_status"] == "settled"
    assert body["payout_version"] == 3
    assert body["receipt_id"] is None
    assert body["receipt_status"] is None
    assert body["reversed_allocation_ids"] == []
    assert body["updated_invoices"] == []

    db_session.expire_all()
    match = db_session.get(ReconciliationMatch, uuid.UUID(match_id))
    payout_db = db_session.get(Payout, payout.id)
    bank_db = db_session.get(BankTransaction, bank.id)
    assert match is not None and match.status == "reversed"
    assert match.reversed_by == owner.id
    assert match.reversal_reason == "Matched wrong bank credit"
    assert match.reversed_at is not None
    assert match.version == 2
    assert payout_db is not None and payout_db.status == "settled"
    assert payout_db.version == 3
    assert bank_db is not None and bank_db.reconciliation_status == "unmatched"
    assert bank_db.version == 3
    assert _snapshot_business_state(db_session, setup) == before

    actions = _audit_actions(db_session, ws.id)
    assert actions.count("reconciliation.match_confirmed") == 1
    assert actions.count("payout.reconciled") == 1
    assert actions.count("match.reversed") == 1
    assert actions.count("bank_transaction.match_reversed") == 1
    assert actions.count("payout.match_reversed") == 1
    reversal_event = db_session.scalar(
        select(AuditEvent).where(
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "match.reversed",
        )
    )
    assert reversal_event is not None
    assert reversal_event.payload["target_type"] == "payout"
    assert reversal_event.payload["payout_id"] == str(payout.id)
    assert "receipt_provenance" not in reversal_event.payload

    read = client.get(
        f"/v1/workspaces/{ws.id}/reconciliations/{match_id}",
        headers=_headers(cookie),
    )
    assert read.status_code == 200, read.text
    read_body = read.json()
    assert read_body["status"] == "reversed"
    assert read_body["version"] == 2
    assert read_body["receipt_provenance"] is None
    assert read_body["allocations"] == []

    replay = _reverse_payout(
        client,
        ws.id,
        match_id,
        cookie,
        key="t43-reversal",
        expected_bank_txn_version=2,
        expected_payout_version=2,
    )
    assert replay.status_code == 200, replay.text
    assert replay.json() == body
    repeat = _reverse_payout(
        client,
        ws.id,
        match_id,
        cookie,
        key="t43-reversal-new-key",
        expected_bank_txn_version=2,
        expected_payout_version=2,
    )
    assert repeat.status_code == 409, repeat.text
    assert repeat.json()["detail"]["code"] == "MATCH_ALREADY_REVERSED"

    # Re-matching after reversal proves both dimensions were restored.
    rematch = _confirm_payout(
        client,
        ws.id,
        cookie,
        _payout_match_body(bank.id, payout.id, bank_version=3, payout_version=3),
        key="t43-rematch",
    )
    assert rematch.status_code == 201, rematch.text
    rematch_body = rematch.json()
    assert rematch_body["match_id"] != match_id
    assert rematch_body["payout_status"] == "reconciled"
    assert rematch_body["payout_version"] == 4
    assert rematch_body["bank_transaction_status"] == "matched"
    assert rematch_body["bank_transaction_version"] == 4
    assert _snapshot_business_state(db_session, setup) == before
    assert (
        _count(
            db_session,
            ReconciliationMatch,
            ReconciliationMatch.workspace_id == ws.id,
        )
        == 2
    )
    final_actions = _audit_actions(db_session, ws.id)
    assert final_actions.count("match.reversed") == 1
    assert final_actions.count("reconciliation.match_confirmed") == 2
    assert final_actions.count("payout.reconciled") == 2


def test_payout_reversal_blocked_in_closed_period_without_writes(
    client: TestClient, db_session: Session
):
    setup = _seed_settled_payout_setup(db_session, "reversal-closed")
    ws = setup["workspace"]
    owner = setup["owner"]
    payout = setup["payout"]
    bank = setup["bank_txn"]
    cookie = _login(client, owner.email)
    before = _snapshot_business_state(db_session, setup)

    confirmed = _confirm_payout(
        client,
        ws.id,
        cookie,
        _payout_match_body(bank.id, payout.id),
        key="t43-rev-closed-confirm",
    )
    assert confirmed.status_code == 201, confirmed.text
    match_id = confirmed.json()["match_id"]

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

    blocked = _reverse_payout(
        client,
        ws.id,
        match_id,
        cookie,
        key="t43-rev-closed",
        expected_bank_txn_version=2,
        expected_payout_version=2,
    )
    assert blocked.status_code == 422, blocked.text
    assert blocked.json()["detail"]["code"] == "PERIOD_CLOSED"

    db_session.expire_all()
    match = db_session.get(ReconciliationMatch, uuid.UUID(match_id))
    payout_db = db_session.get(Payout, payout.id)
    bank_db = db_session.get(BankTransaction, bank.id)
    assert match is not None and match.status == "active" and match.version == 1
    assert payout_db is not None
    assert payout_db.status == "reconciled" and payout_db.version == 2
    assert bank_db is not None
    assert bank_db.reconciliation_status == "matched" and bank_db.version == 2
    actions = _audit_actions(db_session, ws.id)
    assert "match.reversed" not in actions
    assert _snapshot_business_state(db_session, setup) == before


# ---------------------------------------------------------------------------
# Guards, validation, authorization, and direct_invoice regression
# ---------------------------------------------------------------------------


def test_payout_match_closed_period_blocks_without_writes(
    client: TestClient, db_session: Session
):
    setup = _seed_settled_payout_setup(db_session, "confirm-closed")
    ws = setup["workspace"]
    owner = setup["owner"]
    payout = setup["payout"]
    bank = setup["bank_txn"]
    cookie = _login(client, owner.email)
    before = _snapshot_business_state(db_session, setup)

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

    res = _confirm_payout(
        client,
        ws.id,
        cookie,
        _payout_match_body(bank.id, payout.id),
        key="t43-confirm-closed",
    )
    assert res.status_code == 422, res.text
    assert res.json()["detail"]["code"] == "PERIOD_CLOSED"

    db_session.expire_all()
    assert (
        _count(
            db_session,
            ReconciliationMatch,
            ReconciliationMatch.workspace_id == ws.id,
        )
        == 0
    )
    payout_db = db_session.get(Payout, payout.id)
    bank_db = db_session.get(BankTransaction, bank.id)
    assert payout_db is not None and payout_db.status == "settled"
    assert payout_db.version == 1
    assert bank_db is not None and bank_db.reconciliation_status == "unmatched"
    assert bank_db.version == 1
    actions = _audit_actions(db_session, ws.id)
    assert "reconciliation.match_confirmed" not in actions
    assert "payout.reconciled" not in actions
    assert _snapshot_business_state(db_session, setup) == before


def test_payout_match_rejects_ineligible_and_stale_records_without_writes(
    client: TestClient, db_session: Session
):
    setup = _seed_settled_payout_setup(db_session, "ineligible")
    ws = setup["workspace"]
    owner = setup["owner"]
    payout = setup["payout"]
    bank = setup["bank_txn"]
    account = setup["bank_account"]
    payout_id = payout.id
    bank_id = bank.id
    cookie = _login(client, owner.email)
    before = _snapshot_business_state(db_session, setup)
    base = _payout_match_body(bank.id, payout.id)

    bank.version = 2
    db_session.flush()
    res = _confirm_payout(client, ws.id, cookie, base)
    assert res.status_code == 409, res.text
    assert res.json()["detail"].startswith("CONFLICT_STALE_BALANCE:")
    bank.version = 1
    db_session.flush()

    payout.version = 2
    db_session.flush()
    res = _confirm_payout(client, ws.id, cookie, base)
    assert res.status_code == 409, res.text
    assert res.json()["detail"].startswith("CONFLICT_STALE_BALANCE:")
    payout.version = 1
    db_session.flush()

    bank.direction = "debit"
    db_session.flush()
    res = _confirm_payout(client, ws.id, cookie, base)
    assert res.status_code == 409, res.text
    assert res.json()["detail"].startswith("CONFLICT_INELIGIBLE_BANK_TRANSACTION:")
    bank.direction = "credit"
    db_session.flush()

    bank.duplicate_review_status = "confirmed_duplicate"
    db_session.flush()
    res = _confirm_payout(client, ws.id, cookie, base)
    assert res.status_code == 409, res.text
    assert res.json()["detail"].startswith("CONFLICT_INELIGIBLE_BANK_TRANSACTION:")
    bank.duplicate_review_status = "none"
    db_session.flush()

    account.currency_code = "USD"
    db_session.flush()
    res = _confirm_payout(client, ws.id, cookie, base)
    assert res.status_code == 409, res.text
    assert res.json()["detail"].startswith("CONFLICT_CURRENCY_MISMATCH:")
    account.currency_code = "INR"
    db_session.flush()

    payout.status = "pending"
    db_session.flush()
    res = _confirm_payout(client, ws.id, cookie, base)
    assert res.status_code == 409, res.text
    assert res.json()["detail"].startswith("CONFLICT_INELIGIBLE_PAYOUT:")
    payout.status = "settled"
    db_session.flush()

    bank.amount_minor = 977_500
    db_session.flush()
    res = _confirm_payout(client, ws.id, cookie, base)
    assert res.status_code == 409, res.text
    assert res.json()["detail"].startswith("CONFLICT_PAYOUT_AMOUNT_MISMATCH:")
    bank.amount_minor = 980_000
    db_session.flush()

    db_session.expire_all()
    assert (
        _count(
            db_session,
            ReconciliationMatch,
            ReconciliationMatch.workspace_id == ws.id,
        )
        == 0
    )
    payout_db = db_session.get(Payout, payout_id)
    bank_db = db_session.get(BankTransaction, bank_id)
    assert payout_db is not None and payout_db.status == "settled"
    assert payout_db.version == 1
    assert bank_db is not None and bank_db.reconciliation_status == "unmatched"
    assert bank_db.version == 1
    actions = _audit_actions(db_session, ws.id)
    assert "reconciliation.match_confirmed" not in actions
    assert "payout.reconciled" not in actions
    assert _snapshot_business_state(db_session, setup) == before


def test_payout_mode_validation_and_direct_mode_boundaries(
    client: TestClient, db_session: Session
):
    setup = _seed_settled_payout_setup(db_session, "validation")
    ws = setup["workspace"]
    owner = setup["owner"]
    payout = setup["payout"]
    bank = setup["bank_txn"]
    invoice = setup["invoice"]
    receipt = setup["receipt"]
    cookie = _login(client, owner.email)
    base = _payout_match_body(bank.id, payout.id)

    missing_payout = {
        "bank_transaction_id": str(bank.id),
        "mode": "payout",
        "expected_bank_txn_version": 1,
    }
    assert _confirm_payout(client, ws.id, cookie, missing_payout).status_code == 422
    for extra in (
        {"allocations": [{"invoice_id": str(invoice.id), "amount_minor": 1}]},
        {"existing_receipt_id": str(receipt.id)},
        {"matched_amount_minor": 980_000},
        {"expected_receipt_version": 1},
    ):
        res = _confirm_payout(client, ws.id, cookie, {**base, **extra})
        assert res.status_code == 422, (extra, res.text)

    direct_with_payout = {
        "bank_transaction_id": str(bank.id),
        "mode": "direct_invoice",
        "allocations": [],
        "payout_id": str(payout.id),
        "expected_bank_txn_version": 1,
    }
    res = _confirm_payout(client, ws.id, cookie, direct_with_payout)
    assert res.status_code == 422, res.text

    db_session.expire_all()
    assert (
        _count(
            db_session,
            ReconciliationMatch,
            ReconciliationMatch.workspace_id == ws.id,
        )
        == 0
    )
    assert db_session.get(Payout, payout.id).status == "settled"
    assert db_session.get(BankTransaction, bank.id).reconciliation_status == "unmatched"


def test_payout_match_authorization_origin_and_workspace_isolation(
    client: TestClient, db_session: Session
):
    setup = _seed_settled_payout_setup(db_session, "auth")
    ws = setup["workspace"]
    owner = setup["owner"]
    payout = setup["payout"]
    bank = setup["bank_txn"]
    body = _payout_match_body(bank.id, payout.id)

    assert (
        _confirm_payout(client, ws.id, None, body, key="t43-auth-none").status_code
        == 401
    )

    cookie = _login(client, owner.email)
    untrusted = _confirm_payout(
        client,
        ws.id,
        cookie,
        body,
        key="t43-auth-origin",
        origin=UNTRUSTED_ORIGIN,
    )
    assert untrusted.status_code == 403, untrusted.text

    auditor = _seed_member(db_session, ws.id, "auditor", "auditor")
    auditor_cookie = _login(client, auditor.email)
    denied_role = _confirm_payout(
        client, ws.id, auditor_cookie, body, key="t43-auth-auditor"
    )
    assert denied_role.status_code == 403, denied_role.text

    other_ws, other_owner, _ = _seed_workspace_owner(db_session, "auth-other")
    other_cookie = _login(client, other_owner.email)
    denied_ws = _confirm_payout(
        client, ws.id, other_cookie, body, key="t43-auth-other"
    )
    assert denied_ws.status_code == 403, denied_ws.text

    foreign = _seed_settled_payout_setup(db_session, "auth-foreign")
    cross_payout = _confirm_payout(
        client,
        ws.id,
        cookie,
        _payout_match_body(bank.id, foreign["payout"].id),
        key="t43-auth-cross-payout",
    )
    assert cross_payout.status_code == 404, cross_payout.text
    cross_bank = _confirm_payout(
        client,
        ws.id,
        cookie,
        _payout_match_body(foreign["bank_txn"].id, payout.id),
        key="t43-auth-cross-bank",
    )
    assert cross_bank.status_code == 404, cross_bank.text
    missing_payout = _confirm_payout(
        client,
        ws.id,
        cookie,
        _payout_match_body(bank.id, uuid.uuid4()),
        key="t43-auth-missing-payout",
    )
    assert missing_payout.status_code == 404, missing_payout.text

    db_session.expire_all()
    assert (
        _count(
            db_session,
            ReconciliationMatch,
            ReconciliationMatch.workspace_id == ws.id,
        )
        == 0
    )
    assert (
        _count(
            db_session,
            ReconciliationMatch,
            ReconciliationMatch.workspace_id == foreign["workspace"].id,
        )
        == 0
    )
    assert db_session.get(Payout, payout.id).status == "settled"
    assert db_session.get(BankTransaction, bank.id).reconciliation_status == "unmatched"
    assert (
        _count(
            db_session,
            AuditEvent,
            AuditEvent.workspace_id == ws.id,
            AuditEvent.action == "reconciliation.match_confirmed",
        )
        == 0
    )
    assert other_ws.id != ws.id


def test_direct_invoice_confirmation_branch_remains_intact(
    client: TestClient, db_session: Session
):
    setup = _seed_direct_invoice_setup(db_session, "direct")
    ws = setup["workspace"]
    owner = setup["owner"]
    invoice = setup["invoice"]
    bank = setup["bank_txn"]
    cookie = _login(client, owner.email)

    res = _confirm_payout(
        client,
        ws.id,
        cookie,
        {
            "bank_transaction_id": str(bank.id),
            "mode": "direct_invoice",
            "allocations": [
                {
                    "invoice_id": str(invoice.id),
                    "amount_minor": 100_000,
                    "expected_invoice_version": 1,
                }
            ],
            "expected_bank_txn_version": 1,
        },
        key="t43-direct-smoke",
    )
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["receipt_provenance"] == "created"
    assert body["receipt_source_type"] == "bank_direct"
    assert body["bank_transaction_status"] == "matched"
    assert body["matched_amount_minor"] == 100_000
    assert body["allocated_amount_minor"] == 100_000
    assert body["updated_invoices"][0]["payment_status"] == "paid"
    assert body["updated_invoices"][0]["outstanding_minor"] == 0
    assert body["allocations"][0]["reconciliation_match_id"] == body["match_id"]
