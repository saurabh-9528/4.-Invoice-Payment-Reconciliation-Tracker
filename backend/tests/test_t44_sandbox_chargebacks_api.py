"""T4.4: in-house sandbox chargeback lifecycle - focused API tests.

Run once against disposable PostgreSQL port 55432 at head ``t44a1b2c3d4e``:
    DATABASE_URL=postgresql+psycopg2://invoice_app:<pw>@127.0.0.1:55432/invoice_tracker \
        python -m pytest tests/test_t44_sandbox_chargebacks_api.py -v

Covers the approved DEC-08 slice (docs/14):
- schema, constraints, partial unique payout-item link, debit immutability trigger
  with controlled workspace-cascade teardown;
- provisional/lost/won lifecycle, cumulative capture cap, refund-cap arithmetic
  helper (no refunds schema);
- replay-before-state/period rechecks, generic event-id conflicts, closed-period
  rejection and retry after reopen;
- authorization/origin/sandbox gate/workspace isolation;
- eligibility and invalid state transitions with zero writes;
- lost debit claimed exactly once by the next sufficient same-workspace/currency
  settlement, preserving original payouts/items/matches/bank rows and never
  re-adjusting the invoice;
- real-commit concurrency/atomic rollback for chargebacks and settlement;
- shared net-applied balance across invoices, portal, aging, credit notes,
  allocation caps, captures, suggestions, and existing direct/payout paths.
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
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session, sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import settings
from app.core.database import get_db
from app.core.portal_tokens import hash_portal_token
from app.core.security import SESSION_COOKIE_NAME, hash_password
from app.domain.payments import (
    compute_chargeback_capacity_minor,
    compute_chargeback_exceeds_capture,
    compute_invoice_outstanding_minor,
    compute_net_applied_minor,
)
from app.domain.periods import workspace_day
from app.domain.sandbox_payments import compute_sandbox_capture_estimate
from app.main import app
from app.models.base import utc_now
from app.models.core import (
    AuditEvent,
    BankAccount,
    BankTransaction,
    Chargeback,
    ChargebackDebit,
    ChargebackEvent,
    ClosedPeriod,
    CreditNote,
    Customer,
    ImportBatch,
    Invoice,
    Membership,
    PaymentAllocation,
    Payout,
    PayoutItem,
    ReconciliationMatch,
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
FIXED_ALLOCATION_AT = datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc)

CB_BODY_KEYS = {
    "chargeback_id",
    "provider_chargeback_id",
    "payment_id",
    "receipt_id",
    "invoice_id",
    "event_id",
    "outcome",
    "status",
    "amount_minor",
    "currency_code",
    "debit_id",
    "payout_item_status",
    "invoice_payment_status",
    "invoice_outstanding_minor",
    "invoice_version",
}


# ---------------------------------------------------------------------------
# Fixtures: fail-closed disposable DB guard, rolled-back session, real factory
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def db_engine():
    """Fail-closed guard: disposable DB identity and T4.4 Alembic head."""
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
            cleanup_db.execute(
                delete(PayoutItem).where(PayoutItem.workspace_id == ws_id)
            )
            cleanup_db.execute(
                delete(ChargebackEvent).where(ChargebackEvent.workspace_id == ws_id)
            )
            cleanup_db.execute(delete(Workspace).where(Workspace.id == ws_id))
        if user_ids:
            cleanup_db.execute(delete(User).where(User.id.in_(user_ids)))
        cleanup_db.commit()


# ---------------------------------------------------------------------------
# Seed helpers
# ---------------------------------------------------------------------------


def _seed_member(db: Session, workspace_id: uuid.UUID, label: str, role: str) -> User:
    suffix = uuid.uuid4().hex[:8]
    user = User(
        email=f"t44-{label}-{suffix}@acme.in",
        full_name=f"T4.4 {label}",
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
        name=f"T4.4 {label} {suffix}", timezone="Asia/Kolkata", base_currency="INR"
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
    payment_status: str = "paid",
    lifecycle_status: str = "issued",
    version: int = 1,
    is_opening_balance: bool = False,
    portal_token: str | None = None,
    portal_token_expires_at: datetime | None = None,
    portal_token_ttl_hours: int = 2,
    issue_date: date = date(2026, 12, 1),
    due_date: date = date(2026, 12, 15),
) -> Invoice:
    issued = lifecycle_status != "draft"
    inv = Invoice(
        workspace_id=workspace_id,
        customer_id=customer_id,
        invoice_number=(
            f"INV-T44-{uuid.uuid4().hex[:8].upper()}" if issued else None
        ),
        financial_year="2026-27" if issued else None,
        lifecycle_status=lifecycle_status,
        payment_status=payment_status,
        issue_date=issue_date if issued else None,
        due_date=due_date if issued else None,
        currency_code="INR",
        subtotal_minor=total_minor,
        tax_total_minor=0,
        total_minor=total_minor,
        version=version,
        is_opening_balance=is_opening_balance,
        opening_balance_effective_date=issue_date if is_opening_balance else None,
        void_reason="Voided for T4.4 test" if lifecycle_status == "void" else None,
        voided_at=utc_now() if lifecycle_status == "void" else None,
        portal_token_hash=(
            hash_portal_token(portal_token) if portal_token else None
        ),
        portal_token_expires_at=(
            portal_token_expires_at
            if portal_token_expires_at is not None
            else (utc_now() + timedelta(hours=portal_token_ttl_hours))
            if portal_token
            else None
        ),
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
    status: str = "succeeded",
    estimates_known: bool = True,
) -> SandboxPayment:
    if estimates_known:
        est_fee, est_tax, est_net = compute_sandbox_capture_estimate(amount_minor)
    else:
        est_fee = est_tax = est_net = None
    payment = SandboxPayment(
        workspace_id=workspace_id,
        invoice_id=invoice_id,
        amount_minor=amount_minor,
        currency_code="INR",
        status=status,
        estimated_fee_minor=est_fee,
        estimated_tax_minor=est_tax,
        estimated_net_minor=est_net,
    )
    db.add(payment)
    db.flush()
    return payment


def _seed_gateway_receipt_and_allocation(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    customer_id: uuid.UUID,
    invoice_id: uuid.UUID,
    payment: SandboxPayment,
    receipt_status: str = "confirmed",
    receipt_source_type: str = "gateway",
    receipt_amount_minor: int | None = None,
    receipt_customer_id: uuid.UUID | None = None,
    create_receipt: bool = True,
    create_allocation: bool = True,
    allocation_status: str = "active",
    allocation_amount_minor: int | None = None,
    allocation_invoice_id: uuid.UUID | None = None,
    allocation_allocated_at: datetime | None = None,
) -> tuple[Receipt | None, PaymentAllocation | None]:
    if not create_receipt:
        return None, None
    receipt = Receipt(
        workspace_id=workspace_id,
        customer_id=receipt_customer_id or customer_id,
        source_type=receipt_source_type,
        receipt_date=date(2026, 12, 10),
        currency_code="INR",
        amount_minor=(
            receipt_amount_minor
            if receipt_amount_minor is not None
            else payment.amount_minor
        ),
        reference=(
            f"sandbox:{payment.id}"
            if receipt_source_type == "gateway"
            else f"manual:{payment.id}"
        ),
        gateway_payment_id=str(payment.id),
        status=receipt_status,
        version=1,
    )
    db.add(receipt)
    db.flush()
    if not create_allocation:
        return receipt, None
    allocation = PaymentAllocation(
        workspace_id=workspace_id,
        receipt_id=receipt.id,
        invoice_id=allocation_invoice_id or invoice_id,
        amount_minor=(
            allocation_amount_minor
            if allocation_amount_minor is not None
            else receipt.amount_minor
        ),
        allocated_at=allocation_allocated_at or utc_now(),
        status=allocation_status,
        version=1,
    )
    db.add(allocation)
    db.flush()
    return receipt, allocation


def _seed_capture(
    db: Session,
    label: str,
    *,
    gross_minor: int = 1_000_000,
    invoice_total_minor: int | None = None,
    invoice_payment_status: str = "paid",
    invoice_lifecycle_status: str = "issued",
    invoice_version: int = 1,
    is_opening_balance: bool = False,
    payment_status: str = "succeeded",
    estimates_known: bool = True,
    receipt_status: str = "confirmed",
    receipt_source_type: str = "gateway",
    receipt_amount_minor: int | None = None,
    receipt_customer_id: uuid.UUID | None = None,
    create_receipt: bool = True,
    create_allocation: bool = True,
    allocation_status: str = "active",
    allocation_amount_minor: int | None = None,
    allocation_invoice_id: uuid.UUID | None = None,
    allocation_allocated_at: datetime | None = None,
    portal_token: str | None = None,
) -> dict:
    ws, owner, customer = _seed_workspace_owner(db, label)
    inv = _seed_invoice(
        db,
        workspace_id=ws.id,
        customer_id=customer.id,
        total_minor=(
            invoice_total_minor if invoice_total_minor is not None else gross_minor
        ),
        payment_status=invoice_payment_status,
        lifecycle_status=invoice_lifecycle_status,
        version=invoice_version,
        is_opening_balance=is_opening_balance,
        portal_token=portal_token,
    )
    payment = _seed_payment(
        db,
        workspace_id=ws.id,
        invoice_id=inv.id,
        amount_minor=gross_minor,
        status=payment_status,
        estimates_known=estimates_known,
    )
    receipt, allocation = _seed_gateway_receipt_and_allocation(
        db,
        workspace_id=ws.id,
        customer_id=customer.id,
        invoice_id=inv.id,
        payment=payment,
        receipt_status=receipt_status,
        receipt_source_type=receipt_source_type,
        receipt_amount_minor=receipt_amount_minor,
        receipt_customer_id=receipt_customer_id,
        create_receipt=create_receipt,
        create_allocation=create_allocation,
        allocation_status=allocation_status,
        allocation_amount_minor=allocation_amount_minor,
        allocation_invoice_id=allocation_invoice_id,
        allocation_allocated_at=allocation_allocated_at,
    )
    return {
        "workspace": ws,
        "owner": owner,
        "customer": customer,
        "invoice": inv,
        "payment": payment,
        "receipt": receipt,
        "allocation": allocation,
    }


def _seed_bank_credit(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    uploaded_by: uuid.UUID,
    label: str,
    amount_minor: int,
    txn_date: date = date(2026, 12, 16),
) -> tuple[BankAccount, ImportBatch, BankTransaction]:
    account = BankAccount(
        workspace_id=workspace_id,
        account_name=f"Main {label}",
        bank_name="Test Bank",
        masked_account_no="XXXX1234",
        currency_code="INR",
    )
    db.add(account)
    db.flush()
    batch = ImportBatch(
        workspace_id=workspace_id,
        bank_account_id=account.id,
        uploaded_by=uploaded_by,
        filename="stmt.csv",
        file_sha256="a" * 64,
        storage_key="s3://bucket/key.csv",
        status="committed",
    )
    db.add(batch)
    db.flush()
    txn = BankTransaction(
        workspace_id=workspace_id,
        bank_account_id=account.id,
        import_batch_id=batch.id,
        txn_date=txn_date,
        direction="credit",
        amount_minor=amount_minor,
        running_balance_minor=50_000_000,
        external_txn_ref="UTR-" + uuid.uuid4().hex[:12],
        raw_description="Razorpay settlement credit",
        normalized_description="razorpay settlement credit",
        dedup_fingerprint="fp-" + uuid.uuid4().hex,
        duplicate_review_status="none",
        reconciliation_status="unmatched",
        version=1,
    )
    db.add(txn)
    db.flush()
    return account, batch, txn


def _seed_extra_bank_txn(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    bank_account_id: uuid.UUID,
    import_batch_id: uuid.UUID,
    amount_minor: int,
    txn_date: date = date(2026, 12, 16),
) -> BankTransaction:
    txn = BankTransaction(
        workspace_id=workspace_id,
        bank_account_id=bank_account_id,
        import_batch_id=import_batch_id,
        txn_date=txn_date,
        direction="credit",
        amount_minor=amount_minor,
        running_balance_minor=50_000_000,
        external_txn_ref="UTR-" + uuid.uuid4().hex[:12],
        raw_description="Razorpay settlement credit",
        normalized_description="razorpay settlement credit",
        dedup_fingerprint="fp-" + uuid.uuid4().hex,
        duplicate_review_status="none",
        reconciliation_status="unmatched",
        version=1,
    )
    db.add(txn)
    db.flush()
    return txn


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


def _use_cookie(client: TestClient, cookie: str) -> None:
    client.cookies.clear()
    client.cookies.set(SESSION_COOKIE_NAME, cookie)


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


def _chargeback_payload(
    event_id: str,
    provider_chargeback_id: str,
    outcome: str,
    amount_minor: int,
    reason: str | None = None,
) -> dict:
    payload = {
        "event_id": event_id,
        "provider_chargeback_id": provider_chargeback_id,
        "outcome": outcome,
        "amount_minor": amount_minor,
    }
    if reason is not None:
        payload["reason"] = reason
    return payload


def _chargeback(
    client: TestClient,
    workspace_id: uuid.UUID,
    payment_id: uuid.UUID,
    payload: dict,
    *,
    origin: dict | None = None,
):
    return client.post(
        f"/v1/workspaces/{workspace_id}/sandbox-payments/{payment_id}/chargebacks/simulate",
        json=payload,
        headers=origin or TRUSTED_ORIGIN,
    )


def _settle_payload(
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


def _match_payout(
    client: TestClient,
    workspace_id: uuid.UUID,
    cookie: str,
    bank_id: uuid.UUID,
    payout_id: uuid.UUID,
    *,
    key: str | None = None,
    bank_version: int = 1,
    payout_version: int = 1,
    origin: dict | None = None,
):
    return client.post(
        f"/v1/workspaces/{workspace_id}/reconciliations",
        json={
            "bank_transaction_id": str(bank_id),
            "mode": "payout",
            "payout_id": str(payout_id),
            "expected_bank_txn_version": bank_version,
            "expected_payout_version": payout_version,
        },
        headers=_headers(
            cookie, key=key or f"t44-match-{uuid.uuid4().hex[:8]}", origin=origin
        ),
    )


def _create_manual_receipt(
    client: TestClient,
    workspace_id: uuid.UUID,
    customer_id: uuid.UUID,
    amount_minor: int,
    *,
    receipt_date: str = "2026-12-10",
) -> dict:
    res = client.post(
        f"/v1/workspaces/{workspace_id}/receipts",
        json={
            "customer_id": str(customer_id),
            "receipt_date": receipt_date,
            "amount_minor": amount_minor,
            "reference": f"manual-{uuid.uuid4().hex[:8]}",
        },
        headers=_headers(key=f"t44-receipt-{uuid.uuid4().hex[:8]}"),
    )
    assert res.status_code == 201, res.text
    return res.json()


def _allocate_receipt(
    client: TestClient,
    workspace_id: uuid.UUID,
    receipt_id: uuid.UUID,
    invoice_id: uuid.UUID,
    amount_minor: int,
):
    return client.post(
        f"/v1/workspaces/{workspace_id}/receipts/{receipt_id}/allocations",
        json={
            "allocations": [
                {"invoice_id": str(invoice_id), "amount_minor": amount_minor}
            ]
        },
        headers=_headers(key=f"t44-alloc-{uuid.uuid4().hex[:8]}"),
    )


def _count(db: Session, model, *conditions) -> int:
    return int(
        db.scalar(select(func.count()).select_from(model).where(*conditions)) or 0
    )


def _row_dict(obj) -> dict:
    mapper = inspect(obj).mapper
    return {attr.key: getattr(obj, attr.key) for attr in mapper.column_attrs}


def _ws_rows_snapshot(db: Session, model, workspace_id: uuid.UUID) -> list[dict]:
    db.expire_all()
    rows = list(
        db.scalars(select(model).where(model.workspace_id == workspace_id)).all()
    )
    rows.sort(key=lambda row: str(row.id))
    return [_row_dict(row) for row in rows]


def _invoice_state(db: Session, invoice_id: uuid.UUID) -> dict:
    db.expire_all()
    inv = db.get(Invoice, invoice_id)
    assert inv is not None
    return {
        "lifecycle_status": inv.lifecycle_status,
        "payment_status": inv.payment_status,
        "version": inv.version,
        "total_minor": inv.total_minor,
        "subtotal_minor": inv.subtotal_minor,
        "is_opening_balance": bool(inv.is_opening_balance),
        "outstanding_minor": compute_invoice_outstanding_minor(
            db, workspace_id=inv.workspace_id, invoice_id=inv.id
        ),
    }


def _receipt_state(db: Session, receipt_id: uuid.UUID) -> dict:
    db.expire_all()
    row = db.get(Receipt, receipt_id)
    assert row is not None
    return _row_dict(row)


def _allocation_state(db: Session, allocation_id: uuid.UUID) -> dict:
    db.expire_all()
    row = db.get(PaymentAllocation, allocation_id)
    assert row is not None
    return _row_dict(row)


def _payout_state(db: Session, payout_id: uuid.UUID) -> dict:
    db.expire_all()
    payout = db.get(Payout, payout_id)
    assert payout is not None
    items = list(
        db.scalars(
            select(PayoutItem).where(PayoutItem.payout_id == payout_id)
        ).all()
    )
    items.sort(key=lambda row: str(row.id))
    return {
        "payout": _row_dict(payout),
        "items": [_row_dict(item) for item in items],
    }


def _match_state(db: Session, match_id: uuid.UUID) -> dict:
    db.expire_all()
    match = db.get(ReconciliationMatch, match_id)
    assert match is not None
    return _row_dict(match)


def _bank_state(db: Session, bank_id: uuid.UUID) -> dict:
    db.expire_all()
    txn = db.get(BankTransaction, bank_id)
    assert txn is not None
    return _row_dict(txn)


def _audit_actions(db: Session, workspace_id: uuid.UUID) -> list[str]:
    db.expire_all()
    return [
        event.action
        for event in db.scalars(
            select(AuditEvent)
            .where(AuditEvent.workspace_id == workspace_id)
            .order_by(AuditEvent.created_at, AuditEvent.id)
        ).all()
    ]


def _full_chargeback_snapshot(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    invoice_id: uuid.UUID,
    payment_id: uuid.UUID,
    receipt_id: uuid.UUID | None = None,
    allocation_id: uuid.UUID | None = None,
) -> dict:
    db.expire_all()
    snap = {
        "chargebacks": _ws_rows_snapshot(db, Chargeback, workspace_id),
        "debits": _ws_rows_snapshot(db, ChargebackDebit, workspace_id),
        "events": _ws_rows_snapshot(db, ChargebackEvent, workspace_id),
        "audits": _ws_rows_snapshot(db, AuditEvent, workspace_id),
        "invoice": _invoice_state(db, invoice_id),
        "payment": _row_dict(db.get(SandboxPayment, payment_id)),
    }
    if receipt_id is not None:
        receipt = db.get(Receipt, receipt_id)
        snap["receipt"] = _row_dict(receipt) if receipt is not None else None
    if allocation_id is not None:
        allocation = db.get(PaymentAllocation, allocation_id)
        snap["allocation"] = (
            _row_dict(allocation) if allocation is not None else None
        )
    return snap


def _reject_chargeback_no_writes(
    client: TestClient,
    db: Session,
    setup: dict,
    payload: dict,
    *,
    expected_status: int,
    expected_code: str,
    origin: dict | None = None,
):
    ws = setup["workspace"]
    inv = setup["invoice"]
    payment = setup["payment"]
    receipt = setup.get("receipt")
    allocation = setup.get("allocation")
    before = _full_chargeback_snapshot(
        db,
        workspace_id=ws.id,
        invoice_id=inv.id,
        payment_id=payment.id,
        receipt_id=receipt.id if receipt is not None else None,
        allocation_id=allocation.id if allocation is not None else None,
    )
    res = _chargeback(
        client, ws.id, payment.id, payload, origin=origin
    )
    assert res.status_code == expected_status, res.text
    detail = res.json()["detail"]
    assert detail["code"] == expected_code
    db.expire_all()
    after = _full_chargeback_snapshot(
        db,
        workspace_id=ws.id,
        invoice_id=inv.id,
        payment_id=payment.id,
        receipt_id=receipt.id if receipt is not None else None,
        allocation_id=allocation.id if allocation is not None else None,
    )
    assert after == before
    return res


def _provisional_and_lost(
    client: TestClient,
    setup: dict,
    *,
    provider_chargeback_id: str,
    amount_minor: int,
    reason: str | None = None,
) -> tuple[dict, dict]:
    ws = setup["workspace"]
    payment = setup["payment"]
    prov = _chargeback(
        client,
        ws.id,
        payment.id,
        _chargeback_payload(
            f"evt-prov-{uuid.uuid4().hex[:10]}",
            provider_chargeback_id,
            "provisional",
            amount_minor,
            reason,
        ),
    )
    assert prov.status_code == 200, prov.text
    lost = _chargeback(
        client,
        ws.id,
        payment.id,
        _chargeback_payload(
            f"evt-lost-{uuid.uuid4().hex[:10]}",
            provider_chargeback_id,
            "lost",
            amount_minor,
        ),
    )
    assert lost.status_code == 200, lost.text
    return prov.json(), lost.json()


# ---------------------------------------------------------------------------
# 1. Schema, constraints, trigger, partial unique link
# ---------------------------------------------------------------------------


def test_chargeback_schema_and_debit_immutability(
    client: TestClient, db_session: Session
):
    inspector = inspect(db_session.get_bind())
    tables = set(inspector.get_table_names())
    assert {"chargebacks", "chargeback_debits", "chargeback_events"} <= tables

    assert {
        "uq_chargebacks_ws_id",
        "uq_chargebacks_ws_provider_ref",
    } <= {
        uc["name"] for uc in inspector.get_unique_constraints("chargebacks")
    }
    assert {
        "uq_chargeback_debits_ws_id",
        "uq_chargeback_debits_ws_chargeback",
    } <= {
        uc["name"]
        for uc in inspector.get_unique_constraints("chargeback_debits")
    }
    assert {
        "uq_chargeback_events_ws_id",
        "uq_chargeback_events_provider_event",
    } <= {
        uc["name"]
        for uc in inspector.get_unique_constraints("chargeback_events")
    }

    cb_fks = {fk["name"] for fk in inspector.get_foreign_keys("chargebacks")}
    assert {
        "fk_chargebacks_ws_payment",
        "fk_chargebacks_ws_receipt",
        "fk_chargebacks_ws_allocation",
        "fk_chargebacks_ws_invoice",
    } <= cb_fks
    debit_fks = {
        fk["name"] for fk in inspector.get_foreign_keys("chargeback_debits")
    }
    assert {
        "fk_chargeback_debits_ws_chargeback",
        "fk_chargeback_debits_ws_payment",
        "fk_chargeback_debits_ws_receipt",
        "fk_chargeback_debits_ws_allocation",
        "fk_chargeback_debits_ws_invoice",
    } <= debit_fks
    event_fks = {
        fk["name"] for fk in inspector.get_foreign_keys("chargeback_events")
    }
    assert {
        "fk_chargeback_events_ws_payment",
        "fk_chargeback_events_ws_chargeback",
    } <= event_fks
    item_fks = {fk["name"] for fk in inspector.get_foreign_keys("payout_items")}
    assert "fk_payout_items_ws_chargeback_debit" in item_fks

    cb_checks = {
        c["name"] for c in inspector.get_check_constraints("chargebacks")
    }
    assert {
        "ck_chargebacks_provider_sandbox",
        "ck_chargebacks_amount_pos",
        "ck_chargebacks_status",
        "ck_chargebacks_resolution_consistency",
    } <= cb_checks
    debit_checks = {
        c["name"] for c in inspector.get_check_constraints("chargeback_debits")
    }
    assert "ck_chargeback_debits_amount_pos" in debit_checks
    event_checks = {
        c["name"] for c in inspector.get_check_constraints("chargeback_events")
    }
    assert {
        "ck_chargeback_events_provider",
        "ck_chargeback_events_outcome",
        "ck_chargeback_events_amount_pos",
    } <= event_checks
    payout_checks = {
        c["name"] for c in inspector.get_check_constraints("payouts")
    }
    assert "ck_payouts_chargeback_nonneg" in payout_checks
    assert "ck_payouts_net_equation" in payout_checks
    item_checks = {
        c["name"] for c in inspector.get_check_constraints("payout_items")
    }
    assert {
        "ck_payout_items_chargeback_link",
        "ck_payout_items_type",
    } <= item_checks

    net_def = db_session.scalar(
        text(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conname = 'ck_payouts_net_equation'"
        )
    )
    assert net_def and "chargeback_minor" in net_def

    payout_cols = {c["name"]: c for c in inspector.get_columns("payouts")}
    assert payout_cols["chargeback_minor"]["nullable"] is False
    item_cols = {c["name"]: c for c in inspector.get_columns("payout_items")}
    assert item_cols["chargeback_debit_id"]["nullable"] is True
    item_indexes = {i["name"]: i for i in inspector.get_indexes("payout_items")}
    assert item_indexes["uq_payout_items_ws_chargeback_debit"]["unique"] is True
    # Partial unique index only applies to non-null links.
    where_clause = (
        item_indexes["uq_payout_items_ws_chargeback_debit"]
        .get("dialect_options", {})
        .get("postgresql_where")
    )
    assert where_clause and "chargeback_debit_id IS NOT NULL" in str(where_clause)

    trigger_count = db_session.scalar(
        text(
            "SELECT count(*) FROM pg_trigger "
            "WHERE tgname = 'trg_chargeback_debits_immutable' AND NOT tgisinternal"
        )
    )
    assert int(trigger_count or 0) == 1

    # Legacy payout/item defaults stay safe for existing rows.
    setup = _seed_capture(db_session, "schema")
    ws = setup["workspace"]
    owner = setup["owner"]
    legacy_payout = Payout(
        workspace_id=ws.id,
        provider="sandbox",
        provider_payout_id=f"legacy-payout-{uuid.uuid4().hex[:8]}",
        settlement_date=date(2026, 12, 16),
        currency_code="INR",
        gross_minor=100_000,
        fee_minor=1_000,
        tax_on_fee_minor=0,
        net_minor=99_000,
        status="settled",
        version=1,
    )
    db_session.add(legacy_payout)
    db_session.flush()
    db_session.refresh(legacy_payout)
    assert legacy_payout.chargeback_minor == 0
    legacy_item = PayoutItem(
        workspace_id=ws.id,
        payout_id=legacy_payout.id,
        item_type="fee",
        provider_ref_id="legacy-fee",
        amount_minor=-1_000,
    )
    db_session.add(legacy_item)
    db_session.flush()
    db_session.refresh(legacy_item)
    assert legacy_item.chargeback_debit_id is None

    _use_cookie(client, _login(client, owner.email))
    cb_ref = f"cb-schema-{uuid.uuid4().hex[:8]}"
    _, lost_body = _provisional_and_lost(
        client,
        setup,
        provider_chargeback_id=cb_ref,
        amount_minor=300_000,
        reason="Schema lifecycle",
    )
    debit_id = uuid.UUID(lost_body["debit_id"])
    db_session.expire_all()
    debit = db_session.get(ChargebackDebit, debit_id)
    assert debit is not None

    # One debit per chargeback is enforced even against direct ORM inserts.
    with pytest.raises(IntegrityError):
        with db_session.begin_nested():
            db_session.add(
                ChargebackDebit(
                    workspace_id=debit.workspace_id,
                    chargeback_id=debit.chargeback_id,
                    sandbox_payment_id=debit.sandbox_payment_id,
                    receipt_id=debit.receipt_id,
                    payment_allocation_id=debit.payment_allocation_id,
                    invoice_id=debit.invoice_id,
                    amount_minor=debit.amount_minor,
                    currency_code=debit.currency_code,
                    effective_date=debit.effective_date,
                    created_by=debit.created_by,
                )
            )
            db_session.flush()

    # Application UPDATE/DELETE against the immutable debit is rejected.
    with pytest.raises(DBAPIError) as update_exc:
        with db_session.begin_nested():
            db_session.execute(
                text(
                    "UPDATE chargeback_debits SET amount_minor = amount_minor + 1 "
                    "WHERE id = :id"
                ),
                {"id": debit_id},
            )
    assert "chargeback_debits rows are immutable" in str(update_exc.value)

    with pytest.raises(DBAPIError) as delete_exc:
        with db_session.begin_nested():
            db_session.execute(
                text("DELETE FROM chargeback_debits WHERE id = :id"),
                {"id": debit_id},
            )
    assert "chargeback_debits rows are immutable" in str(delete_exc.value)

    db_session.expire_all()
    unchanged = db_session.get(ChargebackDebit, debit_id)
    assert unchanged is not None and unchanged.amount_minor == 300_000

    # A second payout item linked to the same debit violates the partial
    # unique index (first link is permitted).
    link_p1 = Payout(
        workspace_id=ws.id,
        provider="sandbox",
        provider_payout_id=f"link-p1-{uuid.uuid4().hex[:8]}",
        settlement_date=date(2026, 12, 16),
        currency_code="INR",
        gross_minor=300_000,
        fee_minor=0,
        tax_on_fee_minor=0,
        chargeback_minor=0,
        net_minor=300_000,
        status="settled",
        version=1,
    )
    link_p2 = Payout(
        workspace_id=ws.id,
        provider="sandbox",
        provider_payout_id=f"link-p2-{uuid.uuid4().hex[:8]}",
        settlement_date=date(2026, 12, 16),
        currency_code="INR",
        gross_minor=300_000,
        fee_minor=0,
        tax_on_fee_minor=0,
        chargeback_minor=0,
        net_minor=300_000,
        status="settled",
        version=1,
    )
    db_session.add_all([link_p1, link_p2])
    db_session.flush()
    first_link = PayoutItem(
        workspace_id=ws.id,
        payout_id=link_p1.id,
        item_type="chargeback",
        provider_ref_id=cb_ref,
        amount_minor=-300_000,
        chargeback_debit_id=debit_id,
    )
    db_session.add(first_link)
    db_session.flush()
    with pytest.raises(IntegrityError):
        with db_session.begin_nested():
            db_session.add(
                PayoutItem(
                    workspace_id=ws.id,
                    payout_id=link_p2.id,
                    item_type="chargeback",
                    provider_ref_id=cb_ref,
                    amount_minor=-300_000,
                    chargeback_debit_id=debit_id,
                )
            )
            db_session.flush()
    assert (
        _count(
            db_session,
            PayoutItem,
            PayoutItem.workspace_id == ws.id,
            PayoutItem.chargeback_debit_id == debit_id,
        )
        == 1
    )

    # Controlled workspace-cascade teardown still succeeds for a separate
    # workspace (trigger allows deletes once the workspace row is gone).
    setup2 = _seed_capture(db_session, "schema-cascade")
    _use_cookie(client, _login(client, setup2["owner"].email))
    _provisional_and_lost(
        client,
        setup2,
        provider_chargeback_id=f"cb-cascade-{uuid.uuid4().hex[:8]}",
        amount_minor=100_000,
    )
    ws2_id = setup2["workspace"].id
    db_session.expire_all()
    assert _count(db_session, ChargebackDebit, ChargebackDebit.workspace_id == ws2_id) == 1
    db_session.execute(delete(Workspace).where(Workspace.id == ws2_id))
    db_session.flush()
    db_session.expire_all()
    assert _count(db_session, ChargebackDebit, ChargebackDebit.workspace_id == ws2_id) == 0
    assert _count(db_session, Chargeback, Chargeback.workspace_id == ws2_id) == 0
    assert _count(db_session, ChargebackEvent, ChargebackEvent.workspace_id == ws2_id) == 0


# ---------------------------------------------------------------------------
# 2-4. Partial/full lifecycle and invoice balance effects
# ---------------------------------------------------------------------------


def test_partial_lost_chargeback_reopens_exact_r3000_without_mutating_receipt_or_allocation(
    client: TestClient, db_session: Session
):
    setup = _seed_capture(db_session, "partial-lost")
    ws = setup["workspace"]
    owner = setup["owner"]
    inv = setup["invoice"]
    payment = setup["payment"]
    receipt = setup["receipt"]
    allocation = setup["allocation"]
    _use_cookie(client, _login(client, owner.email))

    before_invoice = _invoice_state(db_session, inv.id)
    before_receipt = _receipt_state(db_session, receipt.id)
    before_allocation = _allocation_state(db_session, allocation.id)
    assert before_invoice["payment_status"] == "paid"
    assert before_invoice["outstanding_minor"] == 0

    cb_ref = f"cb-partial-{uuid.uuid4().hex[:8]}"
    prov_res = _chargeback(
        client,
        ws.id,
        payment.id,
        _chargeback_payload(
            f"evt-prov-{uuid.uuid4().hex[:8]}",
            cb_ref,
            "provisional",
            300_000,
            "Customer dispute",
        ),
    )
    assert prov_res.status_code == 200, prov_res.text
    assert prov_res.headers.get("cache-control") == "no-store"
    prov = prov_res.json()
    assert set(prov) == CB_BODY_KEYS
    assert prov["outcome"] == "provisional"
    assert prov["status"] == "provisional"
    assert prov["amount_minor"] == 300_000
    assert prov["provider_chargeback_id"] == cb_ref
    assert prov["payment_id"] == str(payment.id)
    assert prov["receipt_id"] == str(receipt.id)
    assert prov["invoice_id"] == str(inv.id)
    assert prov["currency_code"] == "INR"
    assert prov["debit_id"] is None
    assert prov["payout_item_status"] is None
    assert prov["invoice_payment_status"] == "paid"
    assert prov["invoice_outstanding_minor"] == 0
    assert prov["invoice_version"] == before_invoice["version"]

    assert _invoice_state(db_session, inv.id) == before_invoice
    assert (
        _count(
            db_session,
            ChargebackDebit,
            ChargebackDebit.workspace_id == ws.id,
        )
        == 0
    )
    db_session.expire_all()
    cb_row = db_session.get(Chargeback, uuid.UUID(prov["chargeback_id"]))
    assert cb_row is not None
    assert cb_row.status == "provisional"
    assert cb_row.amount_minor == 300_000
    assert cb_row.reason == "Customer dispute"
    assert cb_row.resolved_at is None
    assert cb_row.version == 1

    lost_res = _chargeback(
        client,
        ws.id,
        payment.id,
        _chargeback_payload(
            f"evt-lost-{uuid.uuid4().hex[:8]}",
            cb_ref,
            "lost",
            300_000,
        ),
    )
    assert lost_res.status_code == 200, lost_res.text
    assert lost_res.headers.get("cache-control") == "no-store"
    lost = lost_res.json()
    assert set(lost) == CB_BODY_KEYS
    assert lost["chargeback_id"] == prov["chargeback_id"]
    assert lost["outcome"] == "lost"
    assert lost["status"] == "lost"
    assert lost["amount_minor"] == 300_000
    assert lost["debit_id"] is not None
    assert lost["payout_item_status"] == "pending"
    assert lost["invoice_payment_status"] == "partial"
    assert lost["invoice_outstanding_minor"] == 300_000
    assert lost["invoice_version"] == before_invoice["version"] + 1

    after_invoice = _invoice_state(db_session, inv.id)
    assert after_invoice["payment_status"] == "partial"
    assert after_invoice["outstanding_minor"] == 300_000
    assert after_invoice["version"] == before_invoice["version"] + 1
    assert after_invoice["lifecycle_status"] == "issued"
    assert after_invoice["total_minor"] == 1_000_000
    assert _receipt_state(db_session, receipt.id) == before_receipt
    assert _allocation_state(db_session, allocation.id) == before_allocation

    db_session.expire_all()
    cb_row = db_session.get(Chargeback, uuid.UUID(prov["chargeback_id"]))
    assert cb_row is not None
    assert cb_row.status == "lost"
    assert cb_row.version == 2
    assert cb_row.resolved_at is not None
    debit = db_session.get(ChargebackDebit, uuid.UUID(lost["debit_id"]))
    assert debit is not None
    ws_row = db_session.get(Workspace, ws.id)
    assert debit.workspace_id == ws.id
    assert debit.chargeback_id == cb_row.id
    assert debit.sandbox_payment_id == payment.id
    assert debit.receipt_id == receipt.id
    assert debit.payment_allocation_id == allocation.id
    assert debit.invoice_id == inv.id
    assert debit.amount_minor == 300_000
    assert debit.currency_code == "INR"
    assert debit.created_by == owner.id
    assert debit.effective_date == workspace_day(cb_row.resolved_at, ws_row)

    actions = _audit_actions(db_session, ws.id)
    assert actions.count("chargeback.provisional_opened") == 1
    assert actions.count("chargeback.lost") == 1
    assert actions.count("chargeback_debit.created") == 1


def test_provisional_and_won_chargebacks_leave_outstanding_and_version_unchanged(
    client: TestClient, db_session: Session
):
    setup = _seed_capture(db_session, "prov-won")
    ws = setup["workspace"]
    owner = setup["owner"]
    inv = setup["invoice"]
    payment = setup["payment"]
    receipt = setup["receipt"]
    allocation = setup["allocation"]
    cookie = _login(client, owner.email)
    _use_cookie(client, cookie)

    settle = _settle(
        client,
        ws.id,
        payment.id,
        _settle_payload(f"payout-prov-won-{uuid.uuid4().hex[:8]}"),
    )
    assert settle.status_code == 201, settle.text
    assert settle.json()["chargeback_minor"] == 0
    payout_id = uuid.UUID(settle.json()["payout_id"])
    account, batch, bank = _seed_bank_credit(
        db_session,
        workspace_id=ws.id,
        uploaded_by=owner.id,
        label="prov-won",
        amount_minor=980_000,
    )
    match = _match_payout(client, ws.id, cookie, bank.id, payout_id)
    assert match.status_code == 201, match.text
    match_id = uuid.UUID(match.json()["match_id"])

    before = {
        "invoice": _invoice_state(db_session, inv.id),
        "receipt": _receipt_state(db_session, receipt.id),
        "allocation": _allocation_state(db_session, allocation.id),
        "payout": _payout_state(db_session, payout_id),
        "match": _match_state(db_session, match_id),
        "bank": _bank_state(db_session, bank.id),
    }
    assert before["invoice"]["payment_status"] == "paid"
    assert before["invoice"]["outstanding_minor"] == 0
    assert before["payout"]["payout"]["status"] == "reconciled"

    cb_ref = f"cb-prov-won-{uuid.uuid4().hex[:8]}"
    prov_res = _chargeback(
        client,
        ws.id,
        payment.id,
        _chargeback_payload(
            f"evt-prov-{uuid.uuid4().hex[:8]}",
            cb_ref,
            "provisional",
            300_000,
        ),
    )
    assert prov_res.status_code == 200, prov_res.text
    prov = prov_res.json()
    assert prov["invoice_payment_status"] == "paid"
    assert prov["invoice_outstanding_minor"] == 0
    assert prov["invoice_version"] == before["invoice"]["version"]
    assert prov["debit_id"] is None

    after_prov = {
        "invoice": _invoice_state(db_session, inv.id),
        "receipt": _receipt_state(db_session, receipt.id),
        "allocation": _allocation_state(db_session, allocation.id),
        "payout": _payout_state(db_session, payout_id),
        "match": _match_state(db_session, match_id),
        "bank": _bank_state(db_session, bank.id),
    }
    assert after_prov == before
    assert _count(db_session, ChargebackDebit, ChargebackDebit.workspace_id == ws.id) == 0

    won_res = _chargeback(
        client,
        ws.id,
        payment.id,
        _chargeback_payload(
            f"evt-won-{uuid.uuid4().hex[:8]}",
            cb_ref,
            "won",
            300_000,
        ),
    )
    assert won_res.status_code == 200, won_res.text
    won = won_res.json()
    assert won["status"] == "won"
    assert won["outcome"] == "won"
    assert won["debit_id"] is None
    assert won["payout_item_status"] is None
    assert won["invoice_payment_status"] == "paid"
    assert won["invoice_outstanding_minor"] == 0
    assert won["invoice_version"] == before["invoice"]["version"]

    after_won = {
        "invoice": _invoice_state(db_session, inv.id),
        "receipt": _receipt_state(db_session, receipt.id),
        "allocation": _allocation_state(db_session, allocation.id),
        "payout": _payout_state(db_session, payout_id),
        "match": _match_state(db_session, match_id),
        "bank": _bank_state(db_session, bank.id),
    }
    assert after_won == before
    assert _count(db_session, ChargebackDebit, ChargebackDebit.workspace_id == ws.id) == 0
    db_session.expire_all()
    cb_row = db_session.get(Chargeback, uuid.UUID(won["chargeback_id"]))
    assert cb_row is not None
    assert cb_row.status == "won" and cb_row.version == 2 and cb_row.resolved_at is not None
    actions = _audit_actions(db_session, ws.id)
    assert actions.count("chargeback.provisional_opened") == 1
    assert actions.count("chargeback.won") == 1
    assert "chargeback.lost" not in actions
    assert "chargeback_debit.created" not in actions


def test_full_lost_chargeback_reopens_full_outstanding_unpaid(
    client: TestClient, db_session: Session
):
    setup = _seed_capture(db_session, "full-lost")
    ws = setup["workspace"]
    owner = setup["owner"]
    customer = setup["customer"]
    inv = setup["invoice"]
    payment = setup["payment"]
    _use_cookie(client, _login(client, owner.email))

    _, lost = _provisional_and_lost(
        client,
        setup,
        provider_chargeback_id=f"cb-full-{uuid.uuid4().hex[:8]}",
        amount_minor=1_000_000,
    )
    assert lost["invoice_payment_status"] == "unpaid"
    assert lost["invoice_outstanding_minor"] == 1_000_000
    state = _invoice_state(db_session, inv.id)
    assert state["payment_status"] == "unpaid"
    assert state["outstanding_minor"] == 1_000_000
    assert state["version"] == 2
    debit = db_session.get(ChargebackDebit, uuid.UUID(lost["debit_id"]))
    assert debit is not None and debit.amount_minor == 1_000_000

    # New collections flow through the central formula over the reopened total.
    receipt1 = _create_manual_receipt(client, ws.id, customer.id, 400_000)
    alloc1 = _allocate_receipt(
        client, ws.id, uuid.UUID(receipt1["id"]), inv.id, 400_000
    )
    assert alloc1.status_code == 201, alloc1.text
    updated1 = alloc1.json()["updated_invoices"][0]
    assert updated1["payment_status"] == "partial"
    assert updated1["outstanding_minor"] == 600_000
    state1 = _invoice_state(db_session, inv.id)
    assert state1["payment_status"] == "partial"
    assert state1["outstanding_minor"] == 600_000

    receipt2 = _create_manual_receipt(client, ws.id, customer.id, 600_000)
    alloc2 = _allocate_receipt(
        client, ws.id, uuid.UUID(receipt2["id"]), inv.id, 600_000
    )
    assert alloc2.status_code == 201, alloc2.text
    updated2 = alloc2.json()["updated_invoices"][0]
    assert updated2["payment_status"] == "paid"
    assert updated2["outstanding_minor"] == 0
    state2 = _invoice_state(db_session, inv.id)
    assert state2["payment_status"] == "paid"
    assert state2["outstanding_minor"] == 0


# ---------------------------------------------------------------------------
# 5-6. Cumulative cap and refund-term helper arithmetic
# ---------------------------------------------------------------------------


def test_cumulative_chargebacks_and_cap_rejects_over_capture_without_writes(
    client: TestClient, db_session: Session
):
    setup = _seed_capture(db_session, "cumulative")
    ws = setup["workspace"]
    owner = setup["owner"]
    inv = setup["invoice"]
    payment = setup["payment"]
    receipt = setup["receipt"]
    allocation = setup["allocation"]
    _use_cookie(client, _login(client, owner.email))

    _provisional_and_lost(
        client,
        setup,
        provider_chargeback_id=f"cb-a-{uuid.uuid4().hex[:8]}",
        amount_minor=300_000,
    )
    _provisional_and_lost(
        client,
        setup,
        provider_chargeback_id=f"cb-b-{uuid.uuid4().hex[:8]}",
        amount_minor=200_000,
    )
    state = _invoice_state(db_session, inv.id)
    assert state["payment_status"] == "partial"
    assert state["outstanding_minor"] == 500_000
    assert state["version"] == 3
    db_session.expire_all()
    debits = list(
        db_session.scalars(
            select(ChargebackDebit).where(ChargebackDebit.workspace_id == ws.id)
        ).all()
    )
    assert sorted(d.amount_minor for d in debits) == [200_000, 300_000]

    # Over-cap provisional rejected with zero writes.
    cb_c = f"cb-c-{uuid.uuid4().hex[:8]}"
    _reject_chargeback_no_writes(
        client,
        db_session,
        setup,
        _chargeback_payload(
            f"evt-over-{uuid.uuid4().hex[:8]}",
            cb_c,
            "provisional",
            500_001,
        ),
        expected_status=409,
        expected_code="CHARGEBACK_EXCEEDS_CAPTURE",
    )

    # Exact remaining capacity is accepted provisionally without changing AR.
    boundary_res = _chargeback(
        client,
        ws.id,
        payment.id,
        _chargeback_payload(
            f"evt-boundary-{uuid.uuid4().hex[:8]}",
            cb_c,
            "provisional",
            500_000,
        ),
    )
    assert boundary_res.status_code == 200, boundary_res.text
    boundary = boundary_res.json()
    assert boundary["status"] == "provisional"
    assert boundary["debit_id"] is None
    assert boundary["invoice_payment_status"] == "partial"
    assert boundary["invoice_outstanding_minor"] == 500_000
    assert _invoice_state(db_session, inv.id)["outstanding_minor"] == 500_000
    assert _count(db_session, ChargebackDebit, ChargebackDebit.workspace_id == ws.id) == 2

    # Defensive cap re-assertion at lost: seed an over-committed extra
    # provisional directly so resolving the boundary chargeback would exceed R.
    db_session.expire_all()
    db_session.add(
        Chargeback(
            workspace_id=ws.id,
            provider="sandbox",
            provider_chargeback_id=f"cb-blocker-{uuid.uuid4().hex[:8]}",
            sandbox_payment_id=payment.id,
            receipt_id=receipt.id,
            payment_allocation_id=allocation.id,
            invoice_id=inv.id,
            amount_minor=1_000,
            currency_code="INR",
            status="provisional",
            reason="Directly seeded over-committed blocker",
            opened_at=utc_now(),
            resolved_at=None,
            version=1,
        )
    )
    db_session.flush()
    _reject_chargeback_no_writes(
        client,
        db_session,
        setup,
        _chargeback_payload(
            f"evt-lost-over-{uuid.uuid4().hex[:8]}",
            cb_c,
            "lost",
            500_000,
        ),
        expected_status=409,
        expected_code="CHARGEBACK_EXCEEDS_CAPTURE",
    )
    db_session.expire_all()
    cb_boundary = db_session.get(Chargeback, uuid.UUID(boundary["chargeback_id"]))
    assert cb_boundary is not None
    assert cb_boundary.status == "provisional"
    assert cb_boundary.version == 1
    assert (
        _count(
            db_session,
            ChargebackDebit,
            ChargebackDebit.chargeback_id == cb_boundary.id,
        )
        == 0
    )


def test_chargeback_cap_helper_with_refund_term_arithmetic():
    # R = 10,000; F = 2,000 => at most 8,000 of non-won chargebacks.
    capacity = compute_chargeback_capacity_minor(
        capture_amount_minor=1_000_000, refunded_minor=200_000
    )
    assert capacity == 800_000
    assert not compute_chargeback_exceeds_capture(
        capture_amount_minor=1_000_000,
        amount_minor=800_000,
        refunded_minor=200_000,
    )
    assert compute_chargeback_exceeds_capture(
        capture_amount_minor=1_000_000,
        amount_minor=800_001,
        refunded_minor=200_000,
    )

    # Provisional and lost are both cumulative deductions against the cap.
    assert (
        compute_chargeback_capacity_minor(
            capture_amount_minor=1_000_000,
            provisional_minor=100_000,
            lost_minor=200_000,
            refunded_minor=200_000,
        )
        == 500_000
    )
    assert not compute_chargeback_exceeds_capture(
        capture_amount_minor=1_000_000,
        amount_minor=500_000,
        provisional_minor=100_000,
        lost_minor=200_000,
        refunded_minor=200_000,
    )
    assert compute_chargeback_exceeds_capture(
        capture_amount_minor=1_000_000,
        amount_minor=500_001,
        provisional_minor=100_000,
        lost_minor=200_000,
        refunded_minor=200_000,
    )

    # A won provisional is not passed as provisional/lost: capacity is released.
    assert (
        compute_chargeback_capacity_minor(
            capture_amount_minor=1_000_000,
            provisional_minor=0,
            lost_minor=0,
            refunded_minor=200_000,
        )
        == 800_000
    )
    assert compute_chargeback_exceeds_capture(
        capture_amount_minor=1_000_000,
        amount_minor=0,
        refunded_minor=200_000,
    )
    assert compute_chargeback_exceeds_capture(
        capture_amount_minor=1_000_000,
        amount_minor=-1,
        refunded_minor=200_000,
    )

    # Shared net-applied helper includes the refund term independently.
    assert (
        compute_net_applied_minor(
            allocated_minor=1_000_000,
            chargeback_debits_minor=300_000,
            refund_debits_minor=200_000,
        )
        == 500_000
    )
    assert compute_net_applied_minor(allocated_minor=1_000_000) == 1_000_000


# ---------------------------------------------------------------------------
# 7-8. Replay precedence and identity conflicts
# ---------------------------------------------------------------------------


def test_chargeback_event_replay_returns_stored_result_before_state_and_period_rechecks(
    client: TestClient, db_session: Session
):
    setup = _seed_capture(db_session, "replay")
    ws = setup["workspace"]
    owner = setup["owner"]
    inv = setup["invoice"]
    payment = setup["payment"]
    receipt = setup["receipt"]
    _use_cookie(client, _login(client, owner.email))

    cb_ref = f"cb-replay-{uuid.uuid4().hex[:8]}"
    prov_event = f"evt-replay-prov-{uuid.uuid4().hex[:8]}"
    lost_event = f"evt-replay-lost-{uuid.uuid4().hex[:8]}"
    prov_res = _chargeback(
        client,
        ws.id,
        payment.id,
        _chargeback_payload(prov_event, cb_ref, "provisional", 300_000),
    )
    assert prov_res.status_code == 200, prov_res.text
    prov_body = prov_res.json()
    lost_res = _chargeback(
        client,
        ws.id,
        payment.id,
        _chargeback_payload(lost_event, cb_ref, "lost", 300_000),
    )
    assert lost_res.status_code == 200, lost_res.text
    lost_body = lost_res.json()
    assert lost_body["payout_item_status"] == "pending"
    assert lost_body["invoice_outstanding_minor"] == 300_000
    debit_id = uuid.UUID(lost_body["debit_id"])

    # Later settlement records the chargeback item once.
    settle = _settle(
        client,
        ws.id,
        payment.id,
        _settle_payload(
            f"payout-replay-{uuid.uuid4().hex[:8]}",
            fee_minor=10_000,
            tax_on_fee_minor=1_800,
            net_minor=988_200,
        ),
    )
    assert settle.status_code == 201, settle.text
    settle_body = settle.json()
    assert settle_body["chargeback_minor"] == 300_000
    assert settle_body["net_minor"] == 688_200
    assert settle_body["pending_chargeback_debits_remaining"] == 0
    payout_id = uuid.UUID(settle_body["payout_id"])

    # Close the effective period and mutate previously eligible state. Replays
    # must still return stored bodies verbatim before any of these checks.
    db_session.expire_all()
    debit = db_session.get(ChargebackDebit, debit_id)
    assert debit is not None
    effective = debit.effective_date
    period_ym = f"{effective.year:04d}-{effective.month:02d}"
    db_session.add(
        ClosedPeriod(
            workspace_id=ws.id,
            period_ym=period_ym,
            status="closed",
            closed_by=owner.id,
            closed_at=utc_now(),
        )
    )
    inv_db = db_session.get(Invoice, inv.id)
    inv_db.lifecycle_status = "void"
    inv_db.void_reason = "Mutated after chargeback for replay"
    inv_db.voided_at = utc_now()
    inv_db.payment_status = "paid"
    inv_db.version = 99
    receipt_db = db_session.get(Receipt, receipt.id)
    receipt_db.status = "reversed"
    db_session.flush()

    db_session.expire_all()
    before = {
        "chargebacks": _ws_rows_snapshot(db_session, Chargeback, ws.id),
        "debits": _ws_rows_snapshot(db_session, ChargebackDebit, ws.id),
        "events": _ws_rows_snapshot(db_session, ChargebackEvent, ws.id),
        "audits": _ws_rows_snapshot(db_session, AuditEvent, ws.id),
        "periods": _ws_rows_snapshot(db_session, ClosedPeriod, ws.id),
        "payouts": _ws_rows_snapshot(db_session, Payout, ws.id),
        "items": _ws_rows_snapshot(db_session, PayoutItem, ws.id),
    }

    replay_lost = _chargeback(
        client,
        ws.id,
        payment.id,
        _chargeback_payload(lost_event, cb_ref, "lost", 300_000),
    )
    assert replay_lost.status_code == 200, replay_lost.text
    assert replay_lost.headers.get("cache-control") == "no-store"
    assert replay_lost.json() == lost_body
    assert replay_lost.json()["payout_item_status"] == "pending"

    replay_prov = _chargeback(
        client,
        ws.id,
        payment.id,
        _chargeback_payload(prov_event, cb_ref, "provisional", 300_000),
    )
    assert replay_prov.status_code == 200, replay_prov.text
    assert replay_prov.headers.get("cache-control") == "no-store"
    assert replay_prov.json() == prov_body
    assert replay_prov.json()["status"] == "provisional"

    db_session.expire_all()
    after = {
        "chargebacks": _ws_rows_snapshot(db_session, Chargeback, ws.id),
        "debits": _ws_rows_snapshot(db_session, ChargebackDebit, ws.id),
        "events": _ws_rows_snapshot(db_session, ChargebackEvent, ws.id),
        "audits": _ws_rows_snapshot(db_session, AuditEvent, ws.id),
        "periods": _ws_rows_snapshot(db_session, ClosedPeriod, ws.id),
        "payouts": _ws_rows_snapshot(db_session, Payout, ws.id),
        "items": _ws_rows_snapshot(db_session, PayoutItem, ws.id),
    }
    assert after == before
    stored_events = list(
        db_session.scalars(
            select(ChargebackEvent).where(ChargebackEvent.workspace_id == ws.id)
        ).all()
    )
    by_event = {event.provider_event_id: event for event in stored_events}
    assert by_event[prov_event].result_body == prov_body
    assert by_event[lost_event].result_body == lost_body

    # Payout read shows the recorded current disposition while the stored lost
    # body preserves its processing-time "pending" status.
    read = client.get(
        f"/v1/workspaces/{ws.id}/payouts/{payout_id}",
        headers=_headers(),
    )
    assert read.status_code == 200, read.text
    payout_body = read.json()
    assert payout_body["chargeback_minor"] == 300_000
    assert payout_body["net_minor"] == 688_200
    assert payout_body["pending_chargeback_debits_remaining"] == 0
    assert payout_body["chargeback_items"] == [
        {
            "chargeback_debit_id": str(debit_id),
            "provider_chargeback_id": cb_ref,
            "amount_minor": -300_000,
        }
    ]
    assert lost_body["payout_item_status"] == "pending"


def test_conflicting_chargeback_event_id_returns_generic_409_without_writes(
    client: TestClient, db_session: Session
):
    setup1 = _seed_capture(db_session, "conflict1")
    ws1 = setup1["workspace"]
    owner1 = setup1["owner"]
    inv1 = setup1["invoice"]
    payment1 = setup1["payment"]
    receipt1 = setup1["receipt"]
    allocation1 = setup1["allocation"]

    # Second eligible capture in same workspace.
    inv1b = _seed_invoice(
        db_session,
        workspace_id=ws1.id,
        customer_id=setup1["customer"].id,
        total_minor=500_000,
    )
    payment1b = _seed_payment(
        db_session, workspace_id=ws1.id, invoice_id=inv1b.id, amount_minor=500_000
    )
    receipt1b, alloc1b = _seed_gateway_receipt_and_allocation(
        db_session,
        workspace_id=ws1.id,
        customer_id=setup1["customer"].id,
        invoice_id=inv1b.id,
        payment=payment1b,
    )

    setup2 = _seed_capture(db_session, "conflict2")
    ws2 = setup2["workspace"]
    owner2 = setup2["owner"]
    inv2 = setup2["invoice"]
    payment2 = setup2["payment"]

    cookie1 = _login(client, owner1.email)
    _use_cookie(client, cookie1)
    event_id = f"evt-shared-{uuid.uuid4().hex[:8]}"
    cb_ref = f"cb-shared-{uuid.uuid4().hex[:8]}"
    original = _chargeback(
        client,
        ws1.id,
        payment1.id,
        _chargeback_payload(event_id, cb_ref, "provisional", 300_000),
    )
    assert original.status_code == 200, original.text
    stored = original.json()
    cb_id = stored["chargeback_id"]

    before_ws1 = {
        "chargebacks": _ws_rows_snapshot(db_session, Chargeback, ws1.id),
        "debits": _ws_rows_snapshot(db_session, ChargebackDebit, ws1.id),
        "events": _ws_rows_snapshot(db_session, ChargebackEvent, ws1.id),
        "audits": _ws_rows_snapshot(db_session, AuditEvent, ws1.id),
        "invoice1": _invoice_state(db_session, inv1.id),
        "invoice1b": _invoice_state(db_session, inv1b.id),
        "payment1": _row_dict(db_session.get(SandboxPayment, payment1.id)),
        "payment1b": _row_dict(db_session.get(SandboxPayment, payment1b.id)),
        "receipt1": _receipt_state(db_session, receipt1.id),
        "allocation1": _allocation_state(db_session, allocation1.id),
    }
    before_ws2 = {
        "chargebacks": _ws_rows_snapshot(db_session, Chargeback, ws2.id),
        "debits": _ws_rows_snapshot(db_session, ChargebackDebit, ws2.id),
        "events": _ws_rows_snapshot(db_session, ChargebackEvent, ws2.id),
        "audits": _ws_rows_snapshot(db_session, AuditEvent, ws2.id),
        "invoice2": _invoice_state(db_session, inv2.id),
    }

    conflict_cases = [
        # Same event id, same payment: different amount.
        (
            ws1.id,
            payment1.id,
            _chargeback_payload(event_id, cb_ref, "provisional", 400_000),
            cookie1,
        ),
        # Same event id, same payment: different provider chargeback id.
        (
            ws1.id,
            payment1.id,
            _chargeback_payload(event_id, f"cb-other-{uuid.uuid4().hex[:8]}", "provisional", 300_000),
            cookie1,
        ),
        # Same event id, same payment: different outcome.
        (
            ws1.id,
            payment1.id,
            _chargeback_payload(event_id, cb_ref, "won", 300_000),
            cookie1,
        ),
        # Same event id in same workspace but a different payment.
        (
            ws1.id,
            payment1b.id,
            _chargeback_payload(event_id, cb_ref, "provisional", 300_000),
            cookie1,
        ),
    ]
    for case_ws, case_pay, case_payload, case_cookie in conflict_cases:
        _use_cookie(client, case_cookie)
        res = _chargeback(client, case_ws, case_pay, case_payload)
        assert res.status_code == 409, res.text
        detail = res.json()["detail"]
        assert set(detail) == {"code", "message"}
        assert detail["code"] == "CHARGEBACK_EVENT_ID_CONFLICT"
        assert detail["message"] == "Chargeback event ID conflicts with an existing event."
        assert cb_id not in res.text

    # Different workspace/payment with same event id is also a generic conflict.
    cookie2 = _login(client, owner2.email)
    _use_cookie(client, cookie2)
    res_other_ws = _chargeback(
        client,
        ws2.id,
        payment2.id,
        _chargeback_payload(event_id, cb_ref, "provisional", 300_000),
    )
    assert res_other_ws.status_code == 409, res_other_ws.text
    detail = res_other_ws.json()["detail"]
    assert set(detail) == {"code", "message"}
    assert detail["code"] == "CHARGEBACK_EVENT_ID_CONFLICT"
    assert cb_id not in res_other_ws.text

    db_session.expire_all()
    after_ws1 = {
        "chargebacks": _ws_rows_snapshot(db_session, Chargeback, ws1.id),
        "debits": _ws_rows_snapshot(db_session, ChargebackDebit, ws1.id),
        "events": _ws_rows_snapshot(db_session, ChargebackEvent, ws1.id),
        "audits": _ws_rows_snapshot(db_session, AuditEvent, ws1.id),
        "invoice1": _invoice_state(db_session, inv1.id),
        "invoice1b": _invoice_state(db_session, inv1b.id),
        "payment1": _row_dict(db_session.get(SandboxPayment, payment1.id)),
        "payment1b": _row_dict(db_session.get(SandboxPayment, payment1b.id)),
        "receipt1": _receipt_state(db_session, receipt1.id),
        "allocation1": _allocation_state(db_session, allocation1.id),
    }
    after_ws2 = {
        "chargebacks": _ws_rows_snapshot(db_session, Chargeback, ws2.id),
        "debits": _ws_rows_snapshot(db_session, ChargebackDebit, ws2.id),
        "events": _ws_rows_snapshot(db_session, ChargebackEvent, ws2.id),
        "audits": _ws_rows_snapshot(db_session, AuditEvent, ws2.id),
        "invoice2": _invoice_state(db_session, inv2.id),
    }
    assert after_ws1 == before_ws1
    assert after_ws2 == before_ws2
    assert receipt1b is not None and alloc1b is not None
    assert _count(db_session, ChargebackEvent, ChargebackEvent.workspace_id == ws1.id) == 1
    assert _count(db_session, ChargebackEvent, ChargebackEvent.workspace_id == ws2.id) == 0


# ---------------------------------------------------------------------------
# 9. Period close guard & reopen retry
# ---------------------------------------------------------------------------


def test_lost_chargeback_blocked_in_closed_period_without_writes_and_retry_after_reopen(
    client: TestClient, db_session: Session
):
    setup = _seed_capture(
        db_session,
        "period-guard",
        allocation_allocated_at=FIXED_ALLOCATION_AT,
    )
    ws = setup["workspace"]
    owner = setup["owner"]
    inv = setup["invoice"]
    payment = setup["payment"]
    _use_cookie(client, _login(client, owner.email))

    cb_ref = f"cb-period-{uuid.uuid4().hex[:8]}"
    prov_res = _chargeback(
        client,
        ws.id,
        payment.id,
        _chargeback_payload(
            f"evt-period-prov-{uuid.uuid4().hex[:8]}",
            cb_ref,
            "provisional",
            300_000,
        ),
    )
    assert prov_res.status_code == 200, prov_res.text

    effective_day = workspace_day(utc_now(), ws)
    period_ym = f"{effective_day.year:04d}-{effective_day.month:02d}"
    close_res = client.post(
        f"/v1/workspaces/{ws.id}/periods/{period_ym}/close",
        headers=_headers(),
    )
    assert close_res.status_code == 200, close_res.text

    # Before lost: aging as-of prior day (and today) shows zero outstanding.
    prior_day = effective_day - timedelta(days=1)
    aging_prior_before = client.get(
        f"/v1/workspaces/{ws.id}/reports/aging?as_of={prior_day.isoformat()}",
        headers=_headers(),
    )
    assert aging_prior_before.status_code == 200
    assert aging_prior_before.json()["total_outstanding_minor"] == 0

    blocked_event = f"evt-period-lost-blocked-{uuid.uuid4().hex[:8]}"
    _reject_chargeback_no_writes(
        client,
        db_session,
        setup,
        _chargeback_payload(blocked_event, cb_ref, "lost", 300_000),
        expected_status=422,
        expected_code="PERIOD_CLOSED",
    )
    db_session.expire_all()
    cb_row = db_session.get(Chargeback, uuid.UUID(prov_res.json()["chargeback_id"]))
    assert cb_row is not None
    assert cb_row.status == "provisional"
    assert cb_row.version == 1
    assert cb_row.resolved_at is None
    assert _invoice_state(db_session, inv.id)["outstanding_minor"] == 0

    # Reopen the period and retry with a fresh event_id -> succeeds.
    reopen_res = client.post(
        f"/v1/workspaces/{ws.id}/periods/{period_ym}/reopen",
        json={"reason": "Record post-close sandbox chargeback"},
        headers=_headers(),
    )
    assert reopen_res.status_code == 200, reopen_res.text

    retry_event = f"evt-period-lost-retry-{uuid.uuid4().hex[:8]}"
    retry_res = _chargeback(
        client,
        ws.id,
        payment.id,
        _chargeback_payload(retry_event, cb_ref, "lost", 300_000),
    )
    assert retry_res.status_code == 200, retry_res.text
    retry_body = retry_res.json()
    assert retry_body["status"] == "lost"
    assert retry_body["debit_id"] is not None
    assert retry_body["invoice_payment_status"] == "partial"
    assert retry_body["invoice_outstanding_minor"] == 300_000

    # Prior closed-period history remains unaffected; effective_day reflects debit.
    aging_prior_after = client.get(
        f"/v1/workspaces/{ws.id}/reports/aging?as_of={prior_day.isoformat()}",
        headers=_headers(),
    )
    assert aging_prior_after.status_code == 200
    assert aging_prior_after.json()["total_outstanding_minor"] == 0

    aging_effective = client.get(
        f"/v1/workspaces/{ws.id}/reports/aging?as_of={effective_day.isoformat()}",
        headers=_headers(),
    )
    assert aging_effective.status_code == 200
    assert aging_effective.json()["total_outstanding_minor"] == 300_000


# ---------------------------------------------------------------------------
# 10. Auth, origin, sandbox gate, workspace isolation before event lookup
# ---------------------------------------------------------------------------


def test_chargeback_authorization_origin_sandbox_gate_and_workspace_isolation(
    client: TestClient, db_session: Session, monkeypatch
):
    setup1 = _seed_capture(db_session, "auth1")
    ws1 = setup1["workspace"]
    owner1 = setup1["owner"]
    payment1 = setup1["payment"]
    auditor1 = _seed_member(db_session, ws1.id, "auditor", "auditor")
    staff1 = _seed_member(db_session, ws1.id, "staff", "staff")

    setup2 = _seed_capture(db_session, "auth2")
    ws2 = setup2["workspace"]
    owner2 = setup2["owner"]
    payment2 = setup2["payment"]

    # Seed an existing event in ws1 to verify auth/origin/sandbox/workspace
    # checks run BEFORE event lookup (no replay or conflict leak).
    _use_cookie(client, _login(client, owner1.email))
    existing_event_id = f"evt-auth-existing-{uuid.uuid4().hex[:8]}"
    existing_cb_ref = f"cb-auth-existing-{uuid.uuid4().hex[:8]}"
    seed_res = _chargeback(
        client,
        ws1.id,
        payment1.id,
        _chargeback_payload(existing_event_id, existing_cb_ref, "provisional", 200_000),
    )
    assert seed_res.status_code == 200, seed_res.text

    replay_probe = _chargeback_payload(
        existing_event_id, existing_cb_ref, "provisional", 200_000
    )

    # 1. Unauthenticated -> 401 before event lookup.
    client.cookies.clear()
    unauth = _chargeback(client, ws1.id, payment1.id, replay_probe)
    assert unauth.status_code == 401, unauth.text

    # 2. Missing RECONCILIATION_WRITE permission -> 403 before event lookup.
    for denied_user in (auditor1, staff1):
        _use_cookie(client, _login(client, denied_user.email))
        res = _chargeback(client, ws1.id, payment1.id, replay_probe)
        assert res.status_code == 403, res.text

    # 3. Foreign workspace member on ws1 -> 403 before event lookup.
    _use_cookie(client, _login(client, owner2.email))
    foreign_ws = _chargeback(client, ws1.id, payment1.id, replay_probe)
    assert foreign_ws.status_code == 403, foreign_ws.text

    # 4. Cross-workspace payment lookup on ws2 -> 404 before event lookup.
    cross_pay = _chargeback(client, ws2.id, payment1.id, replay_probe)
    assert cross_pay.status_code == 404, cross_pay.text

    # 5. Unknown payment in ws1 -> 404 before event lookup.
    _use_cookie(client, _login(client, owner1.email))
    unknown_pay = _chargeback(client, ws1.id, uuid.uuid4(), replay_probe)
    assert unknown_pay.status_code == 404, unknown_pay.text

    # 6. Untrusted origin -> 403 before event lookup.
    bad_origin = _chargeback(
        client, ws1.id, payment1.id, replay_probe, origin=UNTRUSTED_ORIGIN
    )
    assert bad_origin.status_code == 403, bad_origin.text

    # 7. Sandbox disabled gate -> 403 SANDBOX_DISABLED before event lookup.
    with monkeypatch.context() as mp:
        mp.setattr(settings, "payment_provider", "razorpay")
        disabled = _chargeback(client, ws1.id, payment1.id, replay_probe)
        assert disabled.status_code == 403, disabled.text
        assert disabled.json()["detail"]["code"] == "SANDBOX_DISABLED"

    # Confirm zero extra events or chargebacks were created on ws1 or ws2.
    assert _count(db_session, ChargebackEvent, ChargebackEvent.workspace_id == ws1.id) == 1
    assert _count(db_session, ChargebackEvent, ChargebackEvent.workspace_id == ws2.id) == 0
    assert _count(db_session, Chargeback, Chargeback.workspace_id == ws2.id) == 0
    assert payment2.id is not None


# ---------------------------------------------------------------------------
# 11. Ineligible capture and invalid state transitions with zero writes
# ---------------------------------------------------------------------------


def test_chargeback_rejects_ineligible_capture_and_invalid_state_transitions_without_writes(
    client: TestClient, db_session: Session
):
    # Ineligible capture variants: every rejection must commit zero rows.
    ineligible_variants = [
        ("pending", {"payment_status": "pending", "create_receipt": False, "create_allocation": False}),
        ("failed", {"payment_status": "failed", "create_receipt": False, "create_allocation": False}),
        ("superseded", {"payment_status": "superseded", "create_receipt": False, "create_allocation": False}),
        ("no-receipt", {"create_receipt": False, "create_allocation": False}),
        ("reversed-receipt", {"receipt_status": "reversed"}),
        ("manual-receipt", {"receipt_source_type": "manual"}),
        ("receipt-mismatch", {"receipt_amount_minor": 500_000, "allocation_amount_minor": 500_000}),
        ("no-allocation", {"create_allocation": False}),
        ("reversed-allocation", {"allocation_status": "reversed"}),
        ("partial-allocation", {"allocation_amount_minor": 500_000}),
        ("opening-invoice", {"is_opening_balance": True}),
        ("void-invoice", {"invoice_lifecycle_status": "void"}),
    ]
    for label, kwargs in ineligible_variants:
        setup = _seed_capture(db_session, f"inelig-{label}", **kwargs)
        _use_cookie(client, _login(client, setup["owner"].email))
        _reject_chargeback_no_writes(
            client,
            db_session,
            setup,
            _chargeback_payload(
                f"evt-inelig-{label}-{uuid.uuid4().hex[:6]}",
                f"cb-inelig-{label}",
                "provisional",
                100_000,
            ),
            expected_status=409,
            expected_code="CHARGEBACK_INELIGIBLE",
        )

    # State transition and amount-mismatch rejections on an eligible capture.
    setup = _seed_capture(db_session, "transitions")
    ws = setup["workspace"]
    owner = setup["owner"]
    payment = setup["payment"]
    _use_cookie(client, _login(client, owner.email))

    # Unknown chargeback for lost/won -> 409 CHARGEBACK_STATE_CONFLICT.
    for bad_outcome in ("lost", "won"):
        _reject_chargeback_no_writes(
            client,
            db_session,
            setup,
            _chargeback_payload(
                f"evt-unknown-{bad_outcome}-{uuid.uuid4().hex[:6]}",
                "cb-nonexistent",
                bad_outcome,
                100_000,
            ),
            expected_status=409,
            expected_code="CHARGEBACK_STATE_CONFLICT",
        )

    # Open provisional cb1 for 300_000; same-amount provisional with new event_id is idempotent.
    cb1_ref = f"cb-trans-1-{uuid.uuid4().hex[:8]}"
    prov1 = _chargeback(
        client,
        ws.id,
        payment.id,
        _chargeback_payload(f"evt-p1a-{uuid.uuid4().hex[:6]}", cb1_ref, "provisional", 300_000),
    )
    assert prov1.status_code == 200, prov1.text
    prov1_dup = _chargeback(
        client,
        ws.id,
        payment.id,
        _chargeback_payload(f"evt-p1b-{uuid.uuid4().hex[:6]}", cb1_ref, "provisional", 300_000),
    )
    assert prov1_dup.status_code == 200, prov1_dup.text
    assert _count(db_session, Chargeback, Chargeback.workspace_id == ws.id) == 1

    # Mismatched amount on existing provisional / lost / won -> 409 CHARGEBACK_STATE_CONFLICT.
    for outcome in ("provisional", "lost", "won"):
        _reject_chargeback_no_writes(
            client,
            db_session,
            setup,
            _chargeback_payload(
                f"evt-mismatch-{outcome}-{uuid.uuid4().hex[:6]}",
                cb1_ref,
                outcome,
                250_000,
            ),
            expected_status=409,
            expected_code="CHARGEBACK_STATE_CONFLICT",
        )

    # Transition cb1 to lost, then verify terminal re-transitions fail with zero writes.
    lost1 = _chargeback(
        client,
        ws.id,
        payment.id,
        _chargeback_payload(f"evt-l1-{uuid.uuid4().hex[:6]}", cb1_ref, "lost", 300_000),
    )
    assert lost1.status_code == 200, lost1.text
    for next_outcome in ("provisional", "lost", "won"):
        _reject_chargeback_no_writes(
            client,
            db_session,
            setup,
            _chargeback_payload(
                f"evt-term-lost-{next_outcome}-{uuid.uuid4().hex[:6]}",
                cb1_ref,
                next_outcome,
                300_000,
            ),
            expected_status=409,
            expected_code="CHARGEBACK_STATE_CONFLICT",
        )

    # Open cb2 and transition to won, then verify terminal re-transitions fail.
    cb2_ref = f"cb-trans-2-{uuid.uuid4().hex[:8]}"
    assert (
        _chargeback(
            client,
            ws.id,
            payment.id,
            _chargeback_payload(f"evt-p2-{uuid.uuid4().hex[:6]}", cb2_ref, "provisional", 200_000),
        ).status_code
        == 200
    )
    assert (
        _chargeback(
            client,
            ws.id,
            payment.id,
            _chargeback_payload(f"evt-w2-{uuid.uuid4().hex[:6]}", cb2_ref, "won", 200_000),
        ).status_code
        == 200
    )
    for next_outcome in ("provisional", "lost", "won"):
        _reject_chargeback_no_writes(
            client,
            db_session,
            setup,
            _chargeback_payload(
                f"evt-term-won-{next_outcome}-{uuid.uuid4().hex[:6]}",
                cb2_ref,
                next_outcome,
                200_000,
            ),
            expected_status=409,
            expected_code="CHARGEBACK_STATE_CONFLICT",
        )

    # Reusing cb1_ref on a different payment in the same workspace -> 409 CHARGEBACK_STATE_CONFLICT.
    inv_b = _seed_invoice(
        db_session, workspace_id=ws.id, customer_id=setup["customer"].id, total_minor=500_000
    )
    pay_b = _seed_payment(db_session, workspace_id=ws.id, invoice_id=inv_b.id, amount_minor=500_000)
    _seed_gateway_receipt_and_allocation(
        db_session,
        workspace_id=ws.id,
        customer_id=setup["customer"].id,
        invoice_id=inv_b.id,
        payment=pay_b,
    )
    res_reuse = _chargeback(
        client,
        ws.id,
        pay_b.id,
        _chargeback_payload(f"evt-reuse-{uuid.uuid4().hex[:6]}", cb1_ref, "provisional", 100_000),
    )
    assert res_reuse.status_code == 409, res_reuse.text
    assert res_reuse.json()["detail"]["code"] == "CHARGEBACK_STATE_CONFLICT"


# ---------------------------------------------------------------------------
# 12-15. Settlement recognition (unsettled, reconciled, settled, net check)
# ---------------------------------------------------------------------------


def test_lost_chargeback_before_settlement_recorded_once_on_later_settlement(
    client: TestClient, db_session: Session
):
    setup = _seed_capture(db_session, "unsettled-loss", gross_minor=1_000_000)
    ws = setup["workspace"]
    owner = setup["owner"]
    inv = setup["invoice"]
    payment = setup["payment"]
    receipt = setup["receipt"]
    allocation = setup["allocation"]
    _use_cookie(client, _login(client, owner.email))

    cb_ref = f"cb-unset-{uuid.uuid4().hex[:8]}"
    _, lost_body = _provisional_and_lost(
        client, setup, provider_chargeback_id=cb_ref, amount_minor=300_000
    )
    debit_id = uuid.UUID(lost_body["debit_id"])
    assert lost_body["payout_item_status"] == "pending"
    assert lost_body["invoice_outstanding_minor"] == 300_000
    assert lost_body["invoice_payment_status"] == "partial"
    assert _count(db_session, Payout, Payout.workspace_id == ws.id) == 0

    inv_before_settle = _invoice_state(db_session, inv.id)
    receipt_before_settle = _receipt_state(db_session, receipt.id)
    alloc_before_settle = _allocation_state(db_session, allocation.id)

    # Settle the ₹10,000 capture: fee ₹100, tax ₹18, capture net ₹9,882 -> net after ₹3,000 CB = ₹6,882.
    payout_ref = f"payout-unset-{uuid.uuid4().hex[:8]}"
    settle_req = _settle_payload(
        payout_ref, fee_minor=10_000, tax_on_fee_minor=1_800, net_minor=988_200
    )
    settle = _settle(client, ws.id, payment.id, settle_req)
    assert settle.status_code == 201, settle.text
    body = settle.json()
    assert body["gross_minor"] == 1_000_000
    assert body["fee_minor"] == 10_000
    assert body["tax_on_fee_minor"] == 1_800
    assert body["chargeback_minor"] == 300_000
    assert body["net_minor"] == 688_200
    assert body["items_sum_minor"] == 688_200
    assert body["pending_chargeback_debits_remaining"] == 0
    assert body["net_variance_minor"] == 988_200 - 980_000
    assert body["chargeback_items"] == [
        {
            "chargeback_debit_id": str(debit_id),
            "provider_chargeback_id": cb_ref,
            "amount_minor": -300_000,
        }
    ]

    db_session.expire_all()
    payout_items = list(
        db_session.scalars(
            select(PayoutItem).where(
                PayoutItem.workspace_id == ws.id,
                PayoutItem.payout_id == uuid.UUID(body["payout_id"]),
            )
        ).all()
    )
    cb_items = [i for i in payout_items if i.item_type == "chargeback"]
    assert len(cb_items) == 1
    assert cb_items[0].amount_minor == -300_000
    assert cb_items[0].chargeback_debit_id == debit_id
    assert cb_items[0].provider_ref_id == cb_ref
    assert sum(i.amount_minor for i in payout_items) == 688_200

    # Settlement must NOT re-open or alter the invoice or receipt/allocation amounts.
    assert _invoice_state(db_session, inv.id) == inv_before_settle
    assert _allocation_state(db_session, allocation.id) == alloc_before_settle
    receipt_after_settle = _receipt_state(db_session, receipt.id)
    assert receipt_after_settle["payout_id"] == uuid.UUID(body["payout_id"])
    assert receipt_after_settle["amount_minor"] == receipt_before_settle["amount_minor"]
    assert receipt_after_settle["status"] == receipt_before_settle["status"]
    assert receipt_after_settle["version"] == receipt_before_settle["version"]

    # Replay returns stored payout without inserting a duplicate chargeback item.
    replay = _settle(client, ws.id, payment.id, settle_req)
    assert replay.status_code == 200, replay.text
    assert replay.json() == body
    assert (
        _count(
            db_session,
            PayoutItem,
            PayoutItem.workspace_id == ws.id,
            PayoutItem.chargeback_debit_id == debit_id,
        )
        == 1
    )

    # Another capture in the same workspace settles without claiming the debit again.
    inv2 = _seed_invoice(
        db_session, workspace_id=ws.id, customer_id=setup["customer"].id, total_minor=400_000
    )
    pay2 = _seed_payment(db_session, workspace_id=ws.id, invoice_id=inv2.id, amount_minor=400_000)
    _seed_gateway_receipt_and_allocation(
        db_session,
        workspace_id=ws.id,
        customer_id=setup["customer"].id,
        invoice_id=inv2.id,
        payment=pay2,
    )
    settle2 = _settle(
        client,
        ws.id,
        pay2.id,
        _settle_payload(
            f"payout-unset-2-{uuid.uuid4().hex[:8]}",
            fee_minor=8_000,
            tax_on_fee_minor=0,
            net_minor=392_000,
        ),
    )
    assert settle2.status_code == 201, settle2.text
    assert settle2.json()["chargeback_minor"] == 0
    assert settle2.json()["net_minor"] == 392_000
    assert settle2.json()["chargeback_items"] == []


def test_partial_lost_chargeback_after_payout_reconciliation_preserves_original_and_records_once_on_next_settlement(
    client: TestClient, db_session: Session
):
    setup = _seed_capture(db_session, "reconciled-loss", gross_minor=1_000_000)
    ws = setup["workspace"]
    owner = setup["owner"]
    inv1 = setup["invoice"]
    pay1 = setup["payment"]
    receipt1 = setup["receipt"]
    alloc1 = setup["allocation"]
    cookie = _login(client, owner.email)
    _use_cookie(client, cookie)

    # 1. Settle capture 1: gross 1,000,000, fee 10,000, tax 1,800, net 988,200.
    s1 = _settle(
        client,
        ws.id,
        pay1.id,
        _settle_payload(
            f"payout-rec-1-{uuid.uuid4().hex[:8]}",
            fee_minor=10_000,
            tax_on_fee_minor=1_800,
            net_minor=988_200,
        ),
    )
    assert s1.status_code == 201, s1.text
    p1_id = uuid.UUID(s1.json()["payout_id"])

    # 2. Match payout 1 to ₹9,882 bank credit (reconciled).
    account, batch, bank1 = _seed_bank_credit(
        db_session, workspace_id=ws.id, uploaded_by=owner.id, label="rec1", amount_minor=988_200
    )
    m1 = _match_payout(client, ws.id, cookie, bank1.id, p1_id)
    assert m1.status_code == 201, m1.text
    m1_id = uuid.UUID(m1.json()["match_id"])

    orig_payout_snap = _payout_state(db_session, p1_id)
    orig_match_snap = _match_state(db_session, m1_id)
    orig_bank_snap = _bank_state(db_session, bank1.id)
    orig_receipt_snap = _receipt_state(db_session, receipt1.id)
    orig_alloc_snap = _allocation_state(db_session, alloc1.id)
    assert orig_payout_snap["payout"]["status"] == "reconciled"
    assert orig_payout_snap["payout"]["chargeback_minor"] == 0

    # 3. Provisional & lost ₹3,000 chargeback on capture 1.
    cb_ref = f"cb-rec-lost-{uuid.uuid4().hex[:8]}"
    _, lost_body = _provisional_and_lost(
        client, setup, provider_chargeback_id=cb_ref, amount_minor=300_000
    )
    debit_id = uuid.UUID(lost_body["debit_id"])
    assert lost_body["payout_item_status"] == "pending"
    assert lost_body["invoice_outstanding_minor"] == 300_000
    assert lost_body["invoice_payment_status"] == "partial"

    # Original payout, items, match, bank txn, receipt, and allocation are untouched.
    assert _payout_state(db_session, p1_id) == orig_payout_snap
    assert _match_state(db_session, m1_id) == orig_match_snap
    assert _bank_state(db_session, bank1.id) == orig_bank_snap
    assert _receipt_state(db_session, receipt1.id) == orig_receipt_snap
    assert _allocation_state(db_session, alloc1.id) == orig_alloc_snap

    # 4. Later ₹5,000 capture settles into a NEW payout: fee ₹50, tax ₹9, capture net ₹4,941.
    inv2 = _seed_invoice(
        db_session, workspace_id=ws.id, customer_id=setup["customer"].id, total_minor=500_000
    )
    pay2 = _seed_payment(db_session, workspace_id=ws.id, invoice_id=inv2.id, amount_minor=500_000)
    _seed_gateway_receipt_and_allocation(
        db_session,
        workspace_id=ws.id,
        customer_id=setup["customer"].id,
        invoice_id=inv2.id,
        payment=pay2,
    )
    p2_req = _settle_payload(
        f"payout-rec-2-{uuid.uuid4().hex[:8]}",
        fee_minor=5_000,
        tax_on_fee_minor=900,
        net_minor=494_100,
    )
    s2 = _settle(client, ws.id, pay2.id, p2_req)
    assert s2.status_code == 201, s2.text
    s2_body = s2.json()
    p2_id = uuid.UUID(s2_body["payout_id"])
    assert p2_id != p1_id
    assert s2_body["gross_minor"] == 500_000
    assert s2_body["fee_minor"] == 5_000
    assert s2_body["tax_on_fee_minor"] == 900
    assert s2_body["chargeback_minor"] == 300_000
    assert s2_body["net_minor"] == 194_100
    assert s2_body["items_sum_minor"] == 194_100
    assert s2_body["pending_chargeback_debits_remaining"] == 0
    assert s2_body["chargeback_items"] == [
        {
            "chargeback_debit_id": str(debit_id),
            "provider_chargeback_id": cb_ref,
            "amount_minor": -300_000,
        }
    ]

    # Original payout & match STILL untouched; invoice 1 STILL ₹3,000 partial.
    assert _payout_state(db_session, p1_id) == orig_payout_snap
    assert _match_state(db_session, m1_id) == orig_match_snap
    assert _bank_state(db_session, bank1.id) == orig_bank_snap
    inv1_state = _invoice_state(db_session, inv1.id)
    assert inv1_state["outstanding_minor"] == 300_000
    assert inv1_state["payment_status"] == "partial"

    # New T4.3 payout match uses the new actual net ₹1,941 (194,100 paise).
    bank2 = _seed_extra_bank_txn(
        db_session,
        workspace_id=ws.id,
        bank_account_id=account.id,
        import_batch_id=batch.id,
        amount_minor=194_100,
    )
    m2 = _match_payout(client, ws.id, cookie, bank2.id, p2_id)
    assert m2.status_code == 201, m2.text
    assert m2.json()["matched_amount_minor"] == 194_100
    assert m2.json()["payout_status"] == "reconciled"

    # Replay and third settlement record no duplicate.
    assert _settle(client, ws.id, pay2.id, p2_req).status_code == 200
    assert (
        _count(
            db_session,
            PayoutItem,
            PayoutItem.workspace_id == ws.id,
            PayoutItem.chargeback_debit_id == debit_id,
        )
        == 1
    )
    inv3 = _seed_invoice(
        db_session, workspace_id=ws.id, customer_id=setup["customer"].id, total_minor=200_000
    )
    pay3 = _seed_payment(db_session, workspace_id=ws.id, invoice_id=inv3.id, amount_minor=200_000)
    _seed_gateway_receipt_and_allocation(
        db_session,
        workspace_id=ws.id,
        customer_id=setup["customer"].id,
        invoice_id=inv3.id,
        payment=pay3,
    )
    s3 = _settle(
        client,
        ws.id,
        pay3.id,
        _settle_payload(
            f"payout-rec-3-{uuid.uuid4().hex[:8]}",
            fee_minor=4_000,
            tax_on_fee_minor=0,
            net_minor=196_000,
        ),
    )
    assert s3.status_code == 201, s3.text
    assert s3.json()["chargeback_minor"] == 0
    assert _invoice_state(db_session, inv1.id)["outstanding_minor"] == 300_000


def test_lost_chargeback_after_payout_settled_before_reconciliation_preserves_payout(
    client: TestClient, db_session: Session
):
    setup = _seed_capture(db_session, "settled-unmatched", gross_minor=1_000_000)
    ws = setup["workspace"]
    owner = setup["owner"]
    pay1 = setup["payment"]
    cookie = _login(client, owner.email)
    _use_cookie(client, cookie)

    s1 = _settle(
        client,
        ws.id,
        pay1.id,
        _settle_payload(
            f"payout-settled-{uuid.uuid4().hex[:8]}",
            fee_minor=10_000,
            tax_on_fee_minor=1_800,
            net_minor=988_200,
        ),
    )
    assert s1.status_code == 201, s1.text
    p1_id = uuid.UUID(s1.json()["payout_id"])
    orig_payout_snap = _payout_state(db_session, p1_id)
    assert orig_payout_snap["payout"]["status"] == "settled"

    # Lost ₹3,000 chargeback does not mutate the settled payout or its expected bank net.
    cb_ref = f"cb-settled-{uuid.uuid4().hex[:8]}"
    _, lost_body = _provisional_and_lost(
        client, setup, provider_chargeback_id=cb_ref, amount_minor=300_000
    )
    debit_id = uuid.UUID(lost_body["debit_id"])
    assert _payout_state(db_session, p1_id) == orig_payout_snap

    # Original settled payout still matches its original ₹9,882 bank credit.
    _, _, bank1 = _seed_bank_credit(
        db_session, workspace_id=ws.id, uploaded_by=owner.id, label="set1", amount_minor=988_200
    )
    m1 = _match_payout(client, ws.id, cookie, bank1.id, p1_id)
    assert m1.status_code == 201, m1.text
    assert m1.json()["matched_amount_minor"] == 988_200

    # Later ₹5,000 capture settlement absorbs the pending debit once.
    inv2 = _seed_invoice(
        db_session, workspace_id=ws.id, customer_id=setup["customer"].id, total_minor=500_000
    )
    pay2 = _seed_payment(db_session, workspace_id=ws.id, invoice_id=inv2.id, amount_minor=500_000)
    _seed_gateway_receipt_and_allocation(
        db_session,
        workspace_id=ws.id,
        customer_id=setup["customer"].id,
        invoice_id=inv2.id,
        payment=pay2,
    )
    s2 = _settle(
        client,
        ws.id,
        pay2.id,
        _settle_payload(
            f"payout-settled-2-{uuid.uuid4().hex[:8]}",
            fee_minor=5_000,
            tax_on_fee_minor=900,
            net_minor=494_100,
        ),
    )
    assert s2.status_code == 201, s2.text
    assert s2.json()["chargeback_minor"] == 300_000
    assert s2.json()["net_minor"] == 194_100
    assert (
        _count(
            db_session,
            PayoutItem,
            PayoutItem.workspace_id == ws.id,
            PayoutItem.chargeback_debit_id == debit_id,
        )
        == 1
    )


def test_settlement_rejects_when_pending_chargebacks_exceed_net_without_writes(
    client: TestClient, db_session: Session
):
    setup = _seed_capture(db_session, "net-insuff", gross_minor=1_000_000)
    ws = setup["workspace"]
    owner = setup["owner"]
    pay1 = setup["payment"]
    _use_cookie(client, _login(client, owner.email))

    # Settle capture 1 cleanly first, then lose two debits totaling ₹3,000 (₹2,000 + ₹1,000).
    s1 = _settle(
        client,
        ws.id,
        pay1.id,
        _settle_payload(
            f"payout-insuff-1-{uuid.uuid4().hex[:8]}",
            fee_minor=20_000,
            tax_on_fee_minor=0,
            net_minor=980_000,
        ),
    )
    assert s1.status_code == 201, s1.text
    _, l1 = _provisional_and_lost(
        client, setup, provider_chargeback_id="cb-insuff-1", amount_minor=200_000
    )
    _, l2 = _provisional_and_lost(
        client, setup, provider_chargeback_id="cb-insuff-2", amount_minor=100_000
    )

    # Small ₹2,500 capture (net 245,000) cannot absorb 300,000 total pending debits (no partial split).
    inv2 = _seed_invoice(
        db_session, workspace_id=ws.id, customer_id=setup["customer"].id, total_minor=250_000
    )
    pay2 = _seed_payment(db_session, workspace_id=ws.id, invoice_id=inv2.id, amount_minor=250_000)
    r2, _ = _seed_gateway_receipt_and_allocation(
        db_session,
        workspace_id=ws.id,
        customer_id=setup["customer"].id,
        invoice_id=inv2.id,
        payment=pay2,
    )

    payouts_before = _ws_rows_snapshot(db_session, Payout, ws.id)
    items_before = _ws_rows_snapshot(db_session, PayoutItem, ws.id)
    audits_before = _ws_rows_snapshot(db_session, AuditEvent, ws.id)

    rejected = _settle(
        client,
        ws.id,
        pay2.id,
        _settle_payload(
            f"payout-insuff-2-{uuid.uuid4().hex[:8]}",
            fee_minor=5_000,
            tax_on_fee_minor=0,
            net_minor=245_000,
        ),
    )
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["detail"]["code"] == "PAYOUT_CHARGEBACK_EXCEEDS_NET"

    assert _ws_rows_snapshot(db_session, Payout, ws.id) == payouts_before
    assert _ws_rows_snapshot(db_session, PayoutItem, ws.id) == items_before
    assert _ws_rows_snapshot(db_session, AuditEvent, ws.id) == audits_before
    assert _receipt_state(db_session, r2.id)["payout_id"] is None

    # A sufficient ₹5,000 capture settles and claims both pending debits in deterministic order.
    inv3 = _seed_invoice(
        db_session, workspace_id=ws.id, customer_id=setup["customer"].id, total_minor=500_000
    )
    pay3 = _seed_payment(db_session, workspace_id=ws.id, invoice_id=inv3.id, amount_minor=500_000)
    _seed_gateway_receipt_and_allocation(
        db_session,
        workspace_id=ws.id,
        customer_id=setup["customer"].id,
        invoice_id=inv3.id,
        payment=pay3,
    )
    s3 = _settle(
        client,
        ws.id,
        pay3.id,
        _settle_payload(
            f"payout-insuff-3-{uuid.uuid4().hex[:8]}",
            fee_minor=10_000,
            tax_on_fee_minor=0,
            net_minor=490_000,
        ),
    )
    assert s3.status_code == 201, s3.text
    s3_body = s3.json()
    assert s3_body["chargeback_minor"] == 300_000
    assert s3_body["net_minor"] == 190_000
    assert s3_body["pending_chargeback_debits_remaining"] == 0
    assert {item["chargeback_debit_id"] for item in s3_body["chargeback_items"]} == {
        l1["debit_id"],
        l2["debit_id"],
    }


# ---------------------------------------------------------------------------
# 16-18. Real-commit concurrency and atomic rollback
# ---------------------------------------------------------------------------


def _seed_real_capture(
    real_factory, label: str, *, gross_minor: int = 1_000_000
) -> dict:
    with real_factory() as db:
        setup = _seed_capture(db, label, gross_minor=gross_minor)
        ws_id = setup["workspace"].id
        user_id = setup["owner"].id
        email = setup["owner"].email
        cust_id = setup["customer"].id
        inv_id = setup["invoice"].id
        pay_id = setup["payment"].id
        rec_id = setup["receipt"].id
        alloc_id = setup["allocation"].id
        db.commit()
    return {
        "workspace_id": ws_id,
        "user_id": user_id,
        "email": email,
        "customer_id": cust_id,
        "invoice_id": inv_id,
        "payment_id": pay_id,
        "receipt_id": rec_id,
        "allocation_id": alloc_id,
    }


def _run_concurrent_chargeback_calls(
    real_factory,
    setup: dict,
    calls: list[tuple[str, dict]],
) -> list[tuple[int, dict]]:
    ws_id = setup["workspace_id"]
    pay_id = setup["payment_id"]
    email = setup["email"]

    with TestClient(app, headers=TRUSTED_ORIGIN) as main_tc:
        cookie = _login(main_tc, email)

    results: list[tuple[int, dict]] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(len(calls))

    def worker(kind: str, payload: dict):
        try:
            with TestClient(app, headers=TRUSTED_ORIGIN) as tc:
                _use_cookie(tc, cookie)
                barrier.wait(timeout=30)
                if kind == "chargeback":
                    res = _chargeback(tc, ws_id, pay_id, payload)
                else:
                    res = _settle(tc, ws_id, pay_id, payload)
                results.append((res.status_code, res.json()))
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=call) for call in calls]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert all(not thread.is_alive() for thread in threads), (
        "concurrent workers did not finish (possible deadlock)"
    )
    assert not errors, f"worker errors: {errors!r}"
    assert len(results) == len(calls)
    return results


def test_concurrent_lost_chargeback_events_create_one_debit_and_one_reopen(
    real_factory,
):
    # Case A: concurrent identical lost event IDs replay with one debit and one reopen.
    setup_a = _seed_real_capture(real_factory, f"conc-same-{uuid.uuid4().hex[:6]}")
    _install_real_db_override(real_factory)
    try:
        ws_a = setup_a["workspace_id"]
        pay_a = setup_a["payment_id"]
        inv_a = setup_a["invoice_id"]
        rec_a = setup_a["receipt_id"]
        alloc_a = setup_a["allocation_id"]
        cb_ref_a = f"cb-conc-same-{uuid.uuid4().hex[:6]}"
        with TestClient(app, headers=TRUSTED_ORIGIN) as tc:
            _use_cookie(tc, _login(tc, setup_a["email"]))
            prov_res = _chargeback(
                tc,
                ws_a,
                pay_a,
                _chargeback_payload(
                    f"evt-cs-prov-{uuid.uuid4().hex[:6]}",
                    cb_ref_a,
                    "provisional",
                    300_000,
                ),
            )
            assert prov_res.status_code == 200, prov_res.text

        lost_payload = _chargeback_payload(
            f"evt-cs-lost-{uuid.uuid4().hex[:6]}", cb_ref_a, "lost", 300_000
        )
        results_a = _run_concurrent_chargeback_calls(
            real_factory,
            setup_a,
            [("chargeback", lost_payload), ("chargeback", lost_payload)],
        )
        assert [s for s, _ in results_a] == [200, 200]
        assert results_a[0][1] == results_a[1][1]
        assert results_a[0][1]["invoice_outstanding_minor"] == 300_000
        assert results_a[0][1]["invoice_version"] == 2

        with real_factory() as read_db:
            assert _count(read_db, ChargebackDebit, ChargebackDebit.workspace_id == ws_a) == 1
            assert (
                _count(
                    read_db,
                    AuditEvent,
                    AuditEvent.workspace_id == ws_a,
                    AuditEvent.action == "chargeback.lost",
                )
                == 1
            )
            inv_state = _invoice_state(read_db, inv_a)
            assert inv_state["outstanding_minor"] == 300_000
            assert inv_state["version"] == 2
            assert _receipt_state(read_db, rec_a)["version"] == 1
            assert _allocation_state(read_db, alloc_a)["version"] == 1
    finally:
        app.dependency_overrides.clear()
        _cleanup_real_workspace(
            real_factory, [setup_a["workspace_id"]], [setup_a["user_id"]]
        )

    # Case B: concurrent distinct lost event IDs for the same provisional chargeback.
    setup_b = _seed_real_capture(real_factory, f"conc-diff-{uuid.uuid4().hex[:6]}")
    _install_real_db_override(real_factory)
    try:
        ws_b = setup_b["workspace_id"]
        pay_b = setup_b["payment_id"]
        inv_b = setup_b["invoice_id"]
        cb_ref_b = f"cb-conc-diff-{uuid.uuid4().hex[:6]}"
        with TestClient(app, headers=TRUSTED_ORIGIN) as tc:
            _use_cookie(tc, _login(tc, setup_b["email"]))
            prov_res = _chargeback(
                tc,
                ws_b,
                pay_b,
                _chargeback_payload(
                    f"evt-cd-prov-{uuid.uuid4().hex[:6]}",
                    cb_ref_b,
                    "provisional",
                    300_000,
                ),
            )
            assert prov_res.status_code == 200, prov_res.text

        results_b = _run_concurrent_chargeback_calls(
            real_factory,
            setup_b,
            [
                (
                    "chargeback",
                    _chargeback_payload(
                        f"evt-cd-lost-1-{uuid.uuid4().hex[:6]}",
                        cb_ref_b,
                        "lost",
                        300_000,
                    ),
                ),
                (
                    "chargeback",
                    _chargeback_payload(
                        f"evt-cd-lost-2-{uuid.uuid4().hex[:6]}",
                        cb_ref_b,
                        "lost",
                        300_000,
                    ),
                ),
            ],
        )
        assert sorted(s for s, _ in results_b) == [200, 409]
        loser = next(body for s, body in results_b if s == 409)
        assert loser["detail"]["code"] == "CHARGEBACK_STATE_CONFLICT"
        with real_factory() as read_db:
            assert _count(read_db, ChargebackDebit, ChargebackDebit.workspace_id == ws_b) == 1
            assert _invoice_state(read_db, inv_b)["version"] == 2
            assert _invoice_state(read_db, inv_b)["outstanding_minor"] == 300_000
    finally:
        app.dependency_overrides.clear()
        _cleanup_real_workspace(
            real_factory, [setup_b["workspace_id"]], [setup_b["user_id"]]
        )


def test_concurrent_distinct_chargebacks_respect_cumulative_cap_and_invoice_lock(
    real_factory,
):
    # Competing provisional chargebacks of ₹6,000 each on a ₹10,000 capture.
    setup = _seed_real_capture(real_factory, f"conc-cap-{uuid.uuid4().hex[:6]}")
    _install_real_db_override(real_factory)
    try:
        ws_id = setup["workspace_id"]
        results = _run_concurrent_chargeback_calls(
            real_factory,
            setup,
            [
                (
                    "chargeback",
                    _chargeback_payload(
                        f"evt-cap-1-{uuid.uuid4().hex[:6]}",
                        f"cb-cap-1-{uuid.uuid4().hex[:6]}",
                        "provisional",
                        600_000,
                    ),
                ),
                (
                    "chargeback",
                    _chargeback_payload(
                        f"evt-cap-2-{uuid.uuid4().hex[:6]}",
                        f"cb-cap-2-{uuid.uuid4().hex[:6]}",
                        "provisional",
                        600_000,
                    ),
                ),
            ],
        )
        assert sorted(s for s, _ in results) == [200, 409]
        loser = next(body for s, body in results if s == 409)
        assert loser["detail"]["code"] == "CHARGEBACK_EXCEEDS_CAPTURE"
        with real_factory() as read_db:
            cbs = list(
                read_db.scalars(
                    select(Chargeback).where(Chargeback.workspace_id == ws_id)
                ).all()
            )
            assert len(cbs) == 1
            assert sum(cb.amount_minor for cb in cbs) == 600_000
    finally:
        app.dependency_overrides.clear()
        _cleanup_real_workspace(
            real_factory, [setup["workspace_id"]], [setup["user_id"]]
        )

    # Concurrent lost chargeback vs settlement on an unsettled capture:
    # debit is either claimed by that settlement or left pending, never both/lost.
    setup_race = _seed_real_capture(real_factory, f"conc-settle-{uuid.uuid4().hex[:6]}")
    _install_real_db_override(real_factory)
    try:
        ws_r = setup_race["workspace_id"]
        pay_r = setup_race["payment_id"]
        cb_ref_r = f"cb-race-{uuid.uuid4().hex[:6]}"
        with TestClient(app, headers=TRUSTED_ORIGIN) as tc:
            _use_cookie(tc, _login(tc, setup_race["email"]))
            assert (
                _chargeback(
                    tc,
                    ws_r,
                    pay_r,
                    _chargeback_payload(
                        f"evt-race-prov-{uuid.uuid4().hex[:6]}",
                        cb_ref_r,
                        "provisional",
                        300_000,
                    ),
                ).status_code
                == 200
            )

        race_results = _run_concurrent_chargeback_calls(
            real_factory,
            setup_race,
            [
                (
                    "chargeback",
                    _chargeback_payload(
                        f"evt-race-lost-{uuid.uuid4().hex[:6]}",
                        cb_ref_r,
                        "lost",
                        300_000,
                    ),
                ),
                (
                    "settle",
                    _settle_payload(
                        f"payout-race-{uuid.uuid4().hex[:6]}",
                        fee_minor=10_000,
                        tax_on_fee_minor=1_800,
                        net_minor=988_200,
                    ),
                ),
            ],
        )
        assert sorted(s for s, _ in race_results) == [200, 201]
        settle_body = next(b for s, b in race_results if s == 201)
        assert settle_body["chargeback_minor"] in (0, 300_000)
        with real_factory() as read_db:
            debits = list(
                read_db.scalars(
                    select(ChargebackDebit).where(ChargebackDebit.workspace_id == ws_r)
                ).all()
            )
            assert len(debits) == 1
            linked_count = _count(
                read_db,
                PayoutItem,
                PayoutItem.workspace_id == ws_r,
                PayoutItem.chargeback_debit_id == debits[0].id,
            )
            if settle_body["chargeback_minor"] == 300_000:
                assert linked_count == 1
            else:
                assert linked_count == 0
    finally:
        app.dependency_overrides.clear()
        _cleanup_real_workspace(
            real_factory, [setup_race["workspace_id"]], [setup_race["user_id"]]
        )


def test_chargeback_atomic_rollback_on_mid_transaction_failure(
    real_factory, monkeypatch
):
    import app.domain.chargebacks as chargebacks_domain
    import app.domain.settlement as settlement_domain

    setup = _seed_real_capture(real_factory, f"rollback-{uuid.uuid4().hex[:6]}")
    ws_id = setup["workspace_id"]
    user_id = setup["user_id"]
    inv_id = setup["invoice_id"]
    pay_id = setup["payment_id"]
    rec_id = setup["receipt_id"]
    _install_real_db_override(real_factory)
    try:
        cb_ref = f"cb-rb-{uuid.uuid4().hex[:6]}"
        with TestClient(app, headers=TRUSTED_ORIGIN) as tc:
            cookie = _login(tc, setup["email"])
            _use_cookie(tc, cookie)
            prov = _chargeback(
                tc,
                ws_id,
                pay_id,
                _chargeback_payload(
                    f"evt-rb-prov-{uuid.uuid4().hex[:6]}",
                    cb_ref,
                    "provisional",
                    300_000,
                ),
            )
            assert prov.status_code == 200, prov.text

        # 1. Force mid-transaction failure during lost transition -> atomic rollback.
        def _boom_cb(*args, **kwargs):
            raise RuntimeError("forced chargeback audit failure")

        with monkeypatch.context() as mp:
            mp.setattr(chargebacks_domain, "record_audit_event", _boom_cb)
            with TestClient(
                app, headers=TRUSTED_ORIGIN, raise_server_exceptions=False
            ) as tc:
                _use_cookie(tc, cookie)
                res = _chargeback(
                    tc,
                    ws_id,
                    pay_id,
                    _chargeback_payload(
                        f"evt-rb-lost-{uuid.uuid4().hex[:6]}",
                        cb_ref,
                        "lost",
                        300_000,
                    ),
                )
                assert res.status_code == 500, res.text

        with real_factory() as read_db:
            assert _count(read_db, ChargebackDebit, ChargebackDebit.workspace_id == ws_id) == 0
            assert _count(read_db, ChargebackEvent, ChargebackEvent.workspace_id == ws_id) == 1
            cb_row = read_db.scalar(
                select(Chargeback).where(Chargeback.workspace_id == ws_id)
            )
            assert cb_row is not None
            assert cb_row.status == "provisional"
            assert cb_row.version == 1
            inv_state = _invoice_state(read_db, inv_id)
            assert inv_state["payment_status"] == "paid"
            assert inv_state["outstanding_minor"] == 0
            assert inv_state["version"] == 1

        # Complete lost normally, then force mid-transaction failure during settlement.
        with TestClient(app, headers=TRUSTED_ORIGIN) as tc:
            _use_cookie(tc, cookie)
            lost_ok = _chargeback(
                tc,
                ws_id,
                pay_id,
                _chargeback_payload(
                    f"evt-rb-lost-ok-{uuid.uuid4().hex[:6]}",
                    cb_ref,
                    "lost",
                    300_000,
                ),
            )
            assert lost_ok.status_code == 200, lost_ok.text

        def _boom_settle(*args, **kwargs):
            raise RuntimeError("forced settlement audit failure")

        with monkeypatch.context() as mp:
            mp.setattr(settlement_domain, "record_audit_event", _boom_settle)
            with TestClient(
                app, headers=TRUSTED_ORIGIN, raise_server_exceptions=False
            ) as tc:
                _use_cookie(tc, cookie)
                res_s = _settle(
                    tc,
                    ws_id,
                    pay_id,
                    _settle_payload(
                        f"payout-rb-{uuid.uuid4().hex[:6]}",
                        fee_minor=10_000,
                        tax_on_fee_minor=1_800,
                        net_minor=988_200,
                    ),
                )
                assert res_s.status_code == 500, res_s.text

        with real_factory() as read_db:
            assert _count(read_db, Payout, Payout.workspace_id == ws_id) == 0
            assert _count(read_db, PayoutItem, PayoutItem.workspace_id == ws_id) == 0
            assert _receipt_state(read_db, rec_id)["payout_id"] is None
            assert _count(read_db, ChargebackDebit, ChargebackDebit.workspace_id == ws_id) == 1
    finally:
        app.dependency_overrides.clear()
        _cleanup_real_workspace(real_factory, [ws_id], [user_id])


# ---------------------------------------------------------------------------
# 19-21. Shared net-applied paths and regressions
# ---------------------------------------------------------------------------


def test_invoice_portal_and_aging_use_same_net_applied_after_lost_chargeback(
    client: TestClient, db_session: Session
):
    portal_token = f"portal-t44-{uuid.uuid4().hex}"
    setup = _seed_capture(
        db_session,
        "portal-aging",
        gross_minor=1_000_000,
        portal_token=portal_token,
        allocation_allocated_at=FIXED_ALLOCATION_AT,
    )
    ws = setup["workspace"]
    owner = setup["owner"]
    inv = setup["invoice"]
    _use_cookie(client, _login(client, owner.email))

    # While paid, portal receipt download is available.
    rec_paid = client.get(f"/v1/portal/invoices/{portal_token}/receipt")
    assert rec_paid.status_code == 200, rec_paid.text

    cb_ref = f"cb-portal-{uuid.uuid4().hex[:8]}"
    _, lost_body = _provisional_and_lost(
        client, setup, provider_chargeback_id=cb_ref, amount_minor=300_000
    )
    debit = db_session.get(ChargebackDebit, uuid.UUID(lost_body["debit_id"]))
    assert debit is not None
    effective = debit.effective_date

    # Invoice list & detail use net-applied outstanding (300_000) while keeping active_allocated_minor raw (1_000_000).
    inv_list = client.get(f"/v1/workspaces/{ws.id}/invoices", headers=_headers())
    assert inv_list.status_code == 200
    list_row = next(r for r in inv_list.json() if r["id"] == str(inv.id))
    assert list_row["outstanding_minor"] == 300_000
    assert list_row["payment_status"] == "partial"
    assert list_row["active_allocated_minor"] == 1_000_000

    inv_detail = client.get(
        f"/v1/workspaces/{ws.id}/invoices/{inv.id}", headers=_headers()
    )
    assert inv_detail.status_code == 200
    assert inv_detail.json()["outstanding_minor"] == 300_000
    assert inv_detail.json()["payment_status"] == "partial"
    assert inv_detail.json()["active_allocated_minor"] == 1_000_000

    # Portal GET shows reopened ₹3,000 / partial without disclosing chargeback fields.
    portal_get = client.get(f"/v1/portal/invoices/{portal_token}")
    assert portal_get.status_code == 200, portal_get.text
    portal_body = portal_get.json()
    assert portal_body["outstanding_minor"] == 300_000
    assert portal_body["payment_status"] == "partial"
    assert "chargeback" not in str(portal_body).lower()

    # Paid-receipt gate closes once partial.
    rec_reopened = client.get(f"/v1/portal/invoices/{portal_token}/receipt")
    assert rec_reopened.status_code == 404

    # Portal pay initiates a pending payment for the reopened ₹3,000 (300_000).
    portal_pay = client.post(f"/v1/portal/invoices/{portal_token}/pay")
    assert portal_pay.status_code == 201, portal_pay.text
    assert portal_pay.json()["amount_minor"] == 300_000

    # Aging report includes the lost debit only from its effective_date onward.
    ag_before = client.get(
        f"/v1/workspaces/{ws.id}/reports/aging?as_of={(effective - timedelta(days=1)).isoformat()}",
        headers=_headers(),
    )
    assert ag_before.status_code == 200
    assert ag_before.json()["total_outstanding_minor"] == 0
    assert ag_before.json()["items"] == []

    ag_on = client.get(
        f"/v1/workspaces/{ws.id}/reports/aging?as_of={effective.isoformat()}",
        headers=_headers(),
    )
    assert ag_on.status_code == 200
    assert ag_on.json()["total_outstanding_minor"] == 300_000
    assert len(ag_on.json()["items"]) == 1
    assert ag_on.json()["items"][0]["outstanding_minor"] == 300_000

    ag_after = client.get(
        f"/v1/workspaces/{ws.id}/reports/aging?as_of={(effective + timedelta(days=1)).isoformat()}",
        headers=_headers(),
    )
    assert ag_after.status_code == 200
    assert ag_after.json()["total_outstanding_minor"] == 300_000

    # Credit-note issuance recalculates payment_status via the shared helper.
    cn_partial = client.post(
        f"/v1/workspaces/{ws.id}/invoices/{inv.id}/credit-notes",
        json={
            "issue_date": effective.isoformat(),
            "amount_minor": 100_000,
            "reason": "Partial adjustment after CB",
        },
        headers=_headers(),
    )
    assert cn_partial.status_code == 201, cn_partial.text
    detail_after_cn1 = client.get(
        f"/v1/workspaces/{ws.id}/invoices/{inv.id}", headers=_headers()
    ).json()
    assert detail_after_cn1["outstanding_minor"] == 200_000
    assert detail_after_cn1["payment_status"] == "partial"

    cn_rest = client.post(
        f"/v1/workspaces/{ws.id}/invoices/{inv.id}/credit-notes",
        json={
            "issue_date": effective.isoformat(),
            "amount_minor": 200_000,
            "reason": "Settle remainder",
        },
        headers=_headers(),
    )
    assert cn_rest.status_code == 201, cn_rest.text
    detail_after_cn2 = client.get(
        f"/v1/workspaces/{ws.id}/invoices/{inv.id}", headers=_headers()
    ).json()
    assert detail_after_cn2["outstanding_minor"] == 0
    assert detail_after_cn2["payment_status"] == "paid"

    # Void guard still blocks even on a full lost chargeback (status='unpaid', active allocation exists).
    setup_full = _seed_capture(db_session, "void-guard", gross_minor=500_000)
    _use_cookie(client, _login(client, setup_full["owner"].email))
    _provisional_and_lost(
        client,
        setup_full,
        provider_chargeback_id=f"cb-void-{uuid.uuid4().hex[:8]}",
        amount_minor=500_000,
    )
    void_res = client.post(
        f"/v1/workspaces/{setup_full['workspace'].id}/invoices/{setup_full['invoice'].id}/void",
        json={"reason": "Attempt void after full lost CB"},
        headers=_headers(),
    )
    assert void_res.status_code == 409, void_res.text


def test_allocation_capture_and_reconciliation_suggestions_use_same_net_applied(
    client: TestClient, db_session: Session
):
    portal_token = f"portal-t44-cap-{uuid.uuid4().hex}"
    setup = _seed_capture(
        db_session,
        "shared-paths",
        gross_minor=1_000_000,
        portal_token=portal_token,
    )
    ws = setup["workspace"]
    owner = setup["owner"]
    cust = setup["customer"]
    inv = setup["invoice"]
    _use_cookie(client, _login(client, owner.email))

    # Lose ₹3,000 -> outstanding becomes ₹3,000 (300_000).
    _provisional_and_lost(
        client, setup, provider_chargeback_id="cb-paths-1", amount_minor=300_000
    )

    # 1. Manual receipt allocation cap uses net-applied outstanding (300_000).
    manual_rcpt = _create_manual_receipt(client, ws.id, cust.id, 500_000)
    over_alloc = _allocate_receipt(
        client, ws.id, uuid.UUID(manual_rcpt["id"]), inv.id, 400_000
    )
    assert over_alloc.status_code == 409, over_alloc.text

    # 2. Bank transaction suggestions include the reopened invoice with 300_000 open balance.
    _, _, bank_txn = _seed_bank_credit(
        db_session, workspace_id=ws.id, uploaded_by=owner.id, label="sugg", amount_minor=300_000
    )
    sugg_res = client.get(
        f"/v1/workspaces/{ws.id}/bank-transactions/{bank_txn.id}/suggestions",
        headers=_headers(),
    )
    assert sugg_res.status_code == 200, sugg_res.text
    candidates = sugg_res.json()["candidates"]
    assert len(candidates) == 1
    assert candidates[0]["invoice_id"] == str(inv.id)
    assert candidates[0]["outstanding_minor"] == 300_000
    assert candidates[0]["amount_delta_minor"] == 0
    assert any("Open balance: ₹3000.00" in e for e in candidates[0]["evidence"])

    # 3. Portal pay -> second lost CB (₹2,000) makes pending ₹3,000 payment stale;
    #    re-pay captures ₹5,000 and brings outstanding back to 0 / paid.
    pay_3k = client.post(f"/v1/portal/invoices/{portal_token}/pay")
    assert pay_3k.status_code == 201, pay_3k.text
    pay_3k_id = uuid.UUID(pay_3k.json()["payment_id"])

    _provisional_and_lost(
        client, setup, provider_chargeback_id="cb-paths-2", amount_minor=200_000
    )
    stale_sim = _simulate(
        client,
        ws.id,
        pay_3k_id,
        {"event_id": f"evt-stale-{uuid.uuid4().hex[:8]}", "outcome": "success"},
    )
    assert stale_sim.status_code == 409, stale_sim.text
    assert stale_sim.json()["detail"]["code"] == "CONFLICT_STALE_BALANCE"
    assert stale_sim.json()["detail"]["outstanding_minor"] == 500_000

    pay_5k = client.post(f"/v1/portal/invoices/{portal_token}/pay")
    assert pay_5k.status_code == 201, pay_5k.text
    pay_5k_id = uuid.UUID(pay_5k.json()["payment_id"])
    assert pay_5k.json()["amount_minor"] == 500_000

    recap = _simulate(
        client,
        ws.id,
        pay_5k_id,
        {"event_id": f"evt-recap-{uuid.uuid4().hex[:8]}", "outcome": "success"},
    )
    assert recap.status_code == 200, recap.text
    assert recap.json()["invoice_payment_status"] == "paid"
    assert _invoice_state(db_session, inv.id)["outstanding_minor"] == 0

    # Also verify exact-cap manual allocation on another reopened invoice.
    setup2 = _seed_capture(db_session, "alloc-exact", gross_minor=1_000_000)
    _use_cookie(client, _login(client, setup2["owner"].email))
    _provisional_and_lost(
        client, setup2, provider_chargeback_id="cb-paths-3", amount_minor=300_000
    )
    rcpt2 = _create_manual_receipt(
        client, setup2["workspace"].id, setup2["customer"].id, 300_000
    )
    ok_alloc = _allocate_receipt(
        client,
        setup2["workspace"].id,
        uuid.UUID(rcpt2["id"]),
        setup2["invoice"].id,
        300_000,
    )
    assert ok_alloc.status_code == 201, ok_alloc.text
    assert ok_alloc.json()["updated_invoices"][0]["outstanding_minor"] == 0
    assert ok_alloc.json()["updated_invoices"][0]["payment_status"] == "paid"


def test_direct_invoice_and_payout_paths_remain_intact(
    client: TestClient, db_session: Session
):
    # 1. Direct invoice bank confirmation works on a reopened invoice.
    setup = _seed_capture(db_session, "direct-intact", gross_minor=1_000_000)
    ws = setup["workspace"]
    owner = setup["owner"]
    inv = setup["invoice"]
    pay1 = setup["payment"]
    cookie = _login(client, owner.email)
    _use_cookie(client, cookie)

    # Settle capture 1 cleanly with zero chargebacks (T4.2 zero-CB path).
    s1 = _settle(
        client,
        ws.id,
        pay1.id,
        _settle_payload(
            f"payout-direct-0-{uuid.uuid4().hex[:8]}",
            fee_minor=20_000,
            tax_on_fee_minor=0,
            net_minor=980_000,
        ),
    )
    assert s1.status_code == 201, s1.text
    assert s1.json()["chargeback_minor"] == 0
    p1_id = uuid.UUID(s1.json()["payout_id"])

    # Match payout 1 to bank credit (T4.3 zero-CB payout match).
    account, batch, bank1 = _seed_bank_credit(
        db_session, workspace_id=ws.id, uploaded_by=owner.id, label="direct", amount_minor=980_000
    )
    m1 = _match_payout(client, ws.id, cookie, bank1.id, p1_id)
    assert m1.status_code == 201, m1.text
    assert m1.json()["payout_status"] == "reconciled"

    # Reopen ₹3,000 via lost CB, then confirm a direct bank match for ₹3,000 against inv.
    _provisional_and_lost(
        client, setup, provider_chargeback_id="cb-direct-1", amount_minor=300_000
    )
    bank_direct = _seed_extra_bank_txn(
        db_session,
        workspace_id=ws.id,
        bank_account_id=account.id,
        import_batch_id=batch.id,
        amount_minor=300_000,
    )
    inv_ver = _invoice_state(db_session, inv.id)["version"]
    direct_res = client.post(
        f"/v1/workspaces/{ws.id}/reconciliations",
        json={
            "bank_transaction_id": str(bank_direct.id),
            "mode": "direct_invoice",
            "expected_bank_txn_version": bank_direct.version,
            "allocations": [
                {
                    "invoice_id": str(inv.id),
                    "amount_minor": 300_000,
                    "expected_invoice_version": inv_ver,
                }
            ],
        },
        headers=_headers(cookie, key=f"t44-direct-{uuid.uuid4().hex[:8]}"),
    )
    assert direct_res.status_code == 201, direct_res.text
    direct_body = direct_res.json()
    assert direct_body["updated_invoices"][0]["outstanding_minor"] == 0
    assert direct_body["updated_invoices"][0]["payment_status"] == "paid"

    # Capture + settle a second ₹5,000 invoice through portal pay -> simulate -> settle -> payout match.
    portal_token = f"portal-t44-full-{uuid.uuid4().hex}"
    inv2 = _seed_invoice(
        db_session,
        workspace_id=ws.id,
        customer_id=setup["customer"].id,
        total_minor=500_000,
        payment_status="unpaid",
        portal_token=portal_token,
    )
    pay2_init = client.post(f"/v1/portal/invoices/{portal_token}/pay")
    assert pay2_init.status_code == 201, pay2_init.text
    pay2_id = uuid.UUID(pay2_init.json()["payment_id"])
    sim2 = _simulate(
        client,
        ws.id,
        pay2_id,
        {"event_id": f"evt-intact-{uuid.uuid4().hex[:8]}", "outcome": "success"},
    )
    assert sim2.status_code == 200, sim2.text
    assert sim2.json()["invoice_payment_status"] == "paid"

    s2 = _settle(
        client,
        ws.id,
        pay2_id,
        _settle_payload(
            f"payout-direct-2-{uuid.uuid4().hex[:8]}",
            fee_minor=5_000,
            tax_on_fee_minor=900,
            net_minor=494_100,
        ),
    )
    assert s2.status_code == 201, s2.text
    assert s2.json()["chargeback_minor"] == 300_000
    assert s2.json()["net_minor"] == 194_100
    p2_id = uuid.UUID(s2.json()["payout_id"])

    bank2 = _seed_extra_bank_txn(
        db_session,
        workspace_id=ws.id,
        bank_account_id=account.id,
        import_batch_id=batch.id,
        amount_minor=194_100,
    )
    m2 = _match_payout(client, ws.id, cookie, bank2.id, p2_id)
    assert m2.status_code == 201, m2.text
    assert m2.json()["matched_amount_minor"] == 194_100
    assert m2.json()["payout_status"] == "reconciled"
