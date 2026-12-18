"""T4.5: DEC-14 frozen month-end reporting snapshots - focused API tests.

Run against disposable PostgreSQL port 55432 at head ``t45a1b2c3d4e``:
    DATABASE_URL=postgresql+psycopg2://invoice_app:<pw>@127.0.0.1:55432/invoice_tracker \
        python -m pytest tests/test_t45_period_reporting_snapshots_api.py -v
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
from app.core.security import SESSION_COOKIE_NAME, hash_password
from app.domain.reports import compute_content_hash
from app.main import app
from app.models.base import utc_now
from app.models.core import (
    AuditEvent,
    BankAccount,
    BankTransaction,
    Chargeback,
    ChargebackDebit,
    ClosedPeriod,
    CreditNote,
    Customer,
    ImportBatch,
    Invoice,
    Membership,
    PaymentAllocation,
    Payout,
    PayoutItem,
    PeriodCloseEvent,
    PeriodReportingSnapshot,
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
    """Fail-closed guard: disposable DB identity and T4.5 Alembic head."""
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
    """Real-commit session factory for atomicity/concurrency/cascade tests."""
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
        email=f"t45-{label}-{suffix}@acme.in",
        full_name=f"T4.5 {label}",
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


def _seed_workspace_owner(db: Session, label: str) -> tuple[Workspace, User, Customer]:
    suffix = uuid.uuid4().hex[:8]
    ws = Workspace(
        name=f"T4.5 {label} {suffix}", timezone="Asia/Kolkata", base_currency="INR"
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


def _login(client: TestClient, email: str) -> str:
    res = client.post(
        "/v1/auth/login",
        json={"email": email, "password": PASSWORD},
        headers=TRUSTED_ORIGIN,
    )
    assert res.status_code == 200, res.text
    cookie = res.cookies.get(SESSION_COOKIE_NAME)
    assert cookie
    client.cookies.clear()
    return cookie


def _use_cookie(client: TestClient, cookie: str) -> None:
    client.cookies.clear()
    client.cookies.set(SESSION_COOKIE_NAME, cookie)


def _headers(key: str | None = None, *, origin: dict | None = None) -> dict:
    headers = dict(origin if origin is not None else TRUSTED_ORIGIN)
    if key is not None:
        headers["Idempotency-Key"] = key
    return headers


def _count(db: Session, model, *conditions) -> int:
    return int(
        db.scalar(select(func.count()).select_from(model).where(*conditions)) or 0
    )


def _close(
    client: TestClient,
    ws_id: uuid.UUID,
    ym: str,
    *,
    key: str | None = None,
    origin: dict | None = None,
):
    return client.post(
        f"/v1/workspaces/{ws_id}/periods/{ym}/close",
        headers=_headers(key=key, origin=origin),
    )


def _reopen(client: TestClient, ws_id: uuid.UUID, ym: str, reason: str):
    return client.post(
        f"/v1/workspaces/{ws_id}/periods/{ym}/reopen",
        json={"reason": reason},
        headers=_headers(),
    )


def _seed_november_ledger(db: Session, ws: Workspace, owner: User, customer: Customer) -> dict:
    """Seed a deterministic November 2026 + December 2026 ledger for cutoff checks."""
    # 1. Ordinary Nov invoice (₹10,000), due 2026-11-15 -> 15 days overdue at 2026-11-30.
    inv1 = Invoice(
        workspace_id=ws.id,
        customer_id=customer.id,
        invoice_number=f"INV-NOV-1-{uuid.uuid4().hex[:6]}",
        financial_year="2026-27",
        lifecycle_status="issued",
        payment_status="partial",
        issue_date=date(2026, 11, 5),
        due_date=date(2026, 11, 15),
        currency_code="INR",
        subtotal_minor=1_000_000,
        tax_total_minor=0,
        total_minor=1_000_000,
        version=2,
    )
    db.add(inv1)
    db.flush()
    # Credit note ₹1,000 issued 2026-11-10.
    db.add(
        CreditNote(
            workspace_id=ws.id,
            invoice_id=inv1.id,
            credit_note_number=f"CN-NOV-{uuid.uuid4().hex[:6]}",
            issue_date=date(2026, 11, 10),
            amount_minor=100_000,
            reason="Nov allowance",
            status="issued",
        )
    )
    # Manual receipt ₹5,000 on 2026-11-12; ₹4,000 allocated on 2026-11-12 (₹1,000 unapplied).
    rcpt1 = Receipt(
        workspace_id=ws.id,
        customer_id=customer.id,
        source_type="manual",
        receipt_date=date(2026, 11, 12),
        currency_code="INR",
        amount_minor=500_000,
        reference="MANUAL-NOV-1",
        status="confirmed",
        version=2,
    )
    db.add(rcpt1)
    db.flush()
    db.add(
        PaymentAllocation(
            workspace_id=ws.id,
            receipt_id=rcpt1.id,
            invoice_id=inv1.id,
            amount_minor=400_000,
            allocated_at=datetime(2026, 11, 12, 10, 0, tzinfo=timezone.utc),
            status="active",
            version=1,
        )
    )
    # inv1 open at 2026-11-30 = 1,000,000 - 100,000 - 400,000 = 500,000 (days_1_30).

    # 2. Gateway capture ₹8,000 in Nov with ₹2,000 lost chargeback on 2026-11-25 (unsettled at 11-30).
    inv2 = Invoice(
        workspace_id=ws.id,
        customer_id=customer.id,
        invoice_number=f"INV-NOV-2-{uuid.uuid4().hex[:6]}",
        financial_year="2026-27",
        lifecycle_status="issued",
        payment_status="partial",
        issue_date=date(2026, 11, 20),
        due_date=date(2026, 12, 10),
        currency_code="INR",
        subtotal_minor=800_000,
        tax_total_minor=0,
        total_minor=800_000,
        version=2,
    )
    db.add(inv2)
    db.flush()
    pay2 = SandboxPayment(
        workspace_id=ws.id,
        invoice_id=inv2.id,
        amount_minor=800_000,
        currency_code="INR",
        status="succeeded",
        estimated_fee_minor=16_000,
        estimated_tax_minor=0,
        estimated_net_minor=784_000,
    )
    db.add(pay2)
    db.flush()
    rcpt2 = Receipt(
        workspace_id=ws.id,
        customer_id=customer.id,
        source_type="gateway",
        receipt_date=date(2026, 11, 20),
        currency_code="INR",
        amount_minor=800_000,
        reference=f"sandbox:{pay2.id}",
        gateway_payment_id=str(pay2.id),
        status="confirmed",
        version=1,
    )
    db.add(rcpt2)
    db.flush()
    alloc2 = PaymentAllocation(
        workspace_id=ws.id,
        receipt_id=rcpt2.id,
        invoice_id=inv2.id,
        amount_minor=800_000,
        allocated_at=datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc),
        status="active",
        version=1,
    )
    db.add(alloc2)
    db.flush()
    cb2 = Chargeback(
        workspace_id=ws.id,
        provider="sandbox",
        provider_chargeback_id=f"cb-nov-{uuid.uuid4().hex[:8]}",
        sandbox_payment_id=pay2.id,
        receipt_id=rcpt2.id,
        payment_allocation_id=alloc2.id,
        invoice_id=inv2.id,
        amount_minor=200_000,
        currency_code="INR",
        status="lost",
        opened_at=datetime(2026, 11, 24, 9, 0, tzinfo=timezone.utc),
        resolved_at=datetime(2026, 11, 25, 9, 0, tzinfo=timezone.utc),
        version=2,
    )
    db.add(cb2)
    db.flush()
    db.add(
        ChargebackDebit(
            workspace_id=ws.id,
            chargeback_id=cb2.id,
            sandbox_payment_id=pay2.id,
            receipt_id=rcpt2.id,
            payment_allocation_id=alloc2.id,
            invoice_id=inv2.id,
            amount_minor=200_000,
            currency_code="INR",
            effective_date=date(2026, 11, 25),
            created_by=owner.id,
        )
    )
    # inv2 open at 2026-11-30 = 200,000 (current, due 2026-12-10).

    # 3. Opening-balance receivable effective 2026-11-01 (₹3,000, due 2026-10-01 -> days_31_60)
    #    and opening-balance credit effective 2026-11-01 (₹1,500 unapplied).
    inv_ob = Invoice(
        workspace_id=ws.id,
        customer_id=customer.id,
        invoice_number=f"OB-1-{uuid.uuid4().hex[:6]}",
        financial_year="2026-27",
        lifecycle_status="issued",
        payment_status="unpaid",
        issue_date=date(2026, 9, 15),
        due_date=date(2026, 10, 1),
        currency_code="INR",
        subtotal_minor=300_000,
        tax_total_minor=0,
        total_minor=300_000,
        is_opening_balance=True,
        opening_balance_effective_date=date(2026, 11, 1),
        version=1,
    )
    db.add(inv_ob)
    rcpt_ob = Receipt(
        workspace_id=ws.id,
        customer_id=customer.id,
        source_type="opening_balance",
        receipt_date=date(2026, 11, 1),
        currency_code="INR",
        amount_minor=150_000,
        reference="OB-CREDIT-1",
        status="confirmed",
        version=1,
    )
    db.add(rcpt_ob)

    # 4. Bank import in Nov: ₹6,000 matched to payout, ₹2,500 unmatched, plus Dec credit ₹4,000.
    acc = BankAccount(
        workspace_id=ws.id,
        account_name="Nov Main",
        bank_name="Test Bank",
        masked_account_no="XXXX0001",
        currency_code="INR",
    )
    db.add(acc)
    db.flush()
    batch = ImportBatch(
        workspace_id=ws.id,
        bank_account_id=acc.id,
        uploaded_by=owner.id,
        filename="nov_dec.csv",
        file_sha256="b" * 64,
        storage_key="s3://b/nov_dec.csv",
        status="committed",
    )
    db.add(batch)
    db.flush()
    bank_matched = BankTransaction(
        workspace_id=ws.id,
        bank_account_id=acc.id,
        import_batch_id=batch.id,
        txn_date=date(2026, 11, 22),
        direction="credit",
        amount_minor=600_000,
        running_balance_minor=600_000,
        external_txn_ref="UTR-NOV-PAYOUT",
        raw_description="Sandbox payout",
        normalized_description="sandbox payout",
        dedup_fingerprint="fp-nov-1-" + uuid.uuid4().hex,
        duplicate_review_status="none",
        reconciliation_status="matched",
        version=2,
    )
    bank_unmatched = BankTransaction(
        workspace_id=ws.id,
        bank_account_id=acc.id,
        import_batch_id=batch.id,
        txn_date=date(2026, 11, 28),
        direction="credit",
        amount_minor=250_000,
        running_balance_minor=850_000,
        external_txn_ref="UTR-NOV-OPEN",
        raw_description="Open receipt",
        normalized_description="open receipt",
        dedup_fingerprint="fp-nov-2-" + uuid.uuid4().hex,
        duplicate_review_status="none",
        reconciliation_status="unmatched",
        version=1,
    )
    bank_dec = BankTransaction(
        workspace_id=ws.id,
        bank_account_id=acc.id,
        import_batch_id=batch.id,
        txn_date=date(2026, 12, 2),
        direction="credit",
        amount_minor=400_000,
        running_balance_minor=1_250_000,
        external_txn_ref="UTR-DEC-1",
        raw_description="Dec receipt",
        normalized_description="dec receipt",
        dedup_fingerprint="fp-dec-1-" + uuid.uuid4().hex,
        duplicate_review_status="none",
        reconciliation_status="unmatched",
        version=1,
    )
    db.add_all([bank_matched, bank_unmatched, bank_dec])
    db.flush()

    payout_nov = Payout(
        workspace_id=ws.id,
        provider="sandbox",
        provider_payout_id=f"p-nov-{uuid.uuid4().hex[:8]}",
        settlement_date=date(2026, 11, 22),
        currency_code="INR",
        gross_minor=612_000,
        fee_minor=12_000,
        tax_on_fee_minor=0,
        chargeback_minor=0,
        net_minor=600_000,
        status="reconciled",
        version=2,
    )
    db.add(payout_nov)
    db.flush()
    db.add(
        ReconciliationMatch(
            workspace_id=ws.id,
            bank_transaction_id=bank_matched.id,
            target_type="payout",
            target_id=payout_nov.id,
            matched_amount_minor=600_000,
            receipt_provenance="created",
            match_mode="manual",
            status="active",
            confirmed_by=owner.id,
            confirmed_at=datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc),
            version=1,
        )
    )

    # 5. Post-cutoff December 2026 invoice + December lost chargeback debit on inv2.
    inv_dec = Invoice(
        workspace_id=ws.id,
        customer_id=customer.id,
        invoice_number=f"INV-DEC-1-{uuid.uuid4().hex[:6]}",
        financial_year="2026-27",
        lifecycle_status="issued",
        payment_status="unpaid",
        issue_date=date(2026, 12, 1),
        due_date=date(2026, 12, 15),
        currency_code="INR",
        subtotal_minor=500_000,
        tax_total_minor=0,
        total_minor=500_000,
        version=1,
    )
    db.add(inv_dec)
    cb_dec = Chargeback(
        workspace_id=ws.id,
        provider="sandbox",
        provider_chargeback_id=f"cb-dec-{uuid.uuid4().hex[:8]}",
        sandbox_payment_id=pay2.id,
        receipt_id=rcpt2.id,
        payment_allocation_id=alloc2.id,
        invoice_id=inv2.id,
        amount_minor=100_000,
        currency_code="INR",
        status="lost",
        opened_at=datetime(2026, 12, 3, 9, 0, tzinfo=timezone.utc),
        resolved_at=datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc),
        version=2,
    )
    db.add(cb_dec)
    db.flush()
    db.add(
        ChargebackDebit(
            workspace_id=ws.id,
            chargeback_id=cb_dec.id,
            sandbox_payment_id=pay2.id,
            receipt_id=rcpt2.id,
            payment_allocation_id=alloc2.id,
            invoice_id=inv2.id,
            amount_minor=100_000,
            currency_code="INR",
            effective_date=date(2026, 12, 5),
            created_by=owner.id,
        )
    )
    db.flush()
    return {
        "inv1": inv1,
        "inv2": inv2,
        "inv_ob": inv_ob,
        "inv_dec": inv_dec,
        "rcpt1": rcpt1,
        "rcpt_ob": rcpt_ob,
        "payout_nov": payout_nov,
    }


def test_snapshot_schema_immutability_user_delete_and_workspace_cascade(
    client: TestClient, db_session: Session, real_factory
):
    inspector = inspect(db_session.get_bind())
    tables = set(inspector.get_table_names())
    assert {"period_reporting_snapshots", "period_close_events"} <= tables

    assert "uq_closed_periods_ws_id" in {
        uc["name"] for uc in inspector.get_unique_constraints("closed_periods")
    }
    assert {
        "uq_period_reporting_snapshots_ws_id",
        "uq_period_reporting_snapshots_ws_period_ver",
    } <= {
        uc["name"]
        for uc in inspector.get_unique_constraints("period_reporting_snapshots")
    }
    assert {
        "uq_period_close_events_ws_id",
        "uq_period_close_events_ws_key",
    } <= {
        uc["name"] for uc in inspector.get_unique_constraints("period_close_events")
    }

    trig_count = db_session.scalar(
        text(
            "SELECT count(*) FROM pg_trigger "
            "WHERE tgname = 'trg_period_reporting_snapshots_immutable' "
            "AND NOT tgisinternal"
        )
    )
    assert int(trig_count or 0) == 1

    # Use real committed workspace to verify trigger behavior across:
    # 1) direct UPDATE rejection, 2) direct DELETE rejection,
    # 3) DELETE FROM users setting created_by = NULL,
    # 4) DELETE FROM workspaces cascading cleanly.
    with real_factory() as db:
        ws, owner, _ = _seed_workspace_owner(db, "trig")
        actor = _seed_member(db, ws.id, "actor", "accountant")
        ws_id = ws.id
        owner_id = owner.id
        actor_id = actor.id
        actor_email = actor.email
        db.commit()

    _install_real_db_override(real_factory)
    try:
        with TestClient(app, headers=TRUSTED_ORIGIN) as tc:
            _use_cookie(tc, _login(tc, actor_email))
            res = _close(tc, ws_id, "2026-11", key=f"k-trig-{uuid.uuid4().hex[:8]}")
            assert res.status_code == 200, res.text
            snap_id = uuid.UUID(res.json()["snapshot_id"])

        with real_factory() as db:
            # Direct UPDATE on content column rejected.
            with pytest.raises(DBAPIError) as upd_exc:
                db.execute(
                    text(
                        "UPDATE period_reporting_snapshots "
                        "SET total_outstanding_minor = 999 WHERE id = :id"
                    ),
                    {"id": snap_id},
                )
            assert "period_reporting_snapshots rows are immutable" in str(upd_exc.value)
            db.rollback()

            # Direct UPDATE clearing created_by while user STILL exists is also rejected.
            with pytest.raises(DBAPIError) as upd_actor_exc:
                db.execute(
                    text(
                        "UPDATE period_reporting_snapshots "
                        "SET created_by = NULL WHERE id = :id"
                    ),
                    {"id": snap_id},
                )
            assert "period_reporting_snapshots rows are immutable" in str(
                upd_actor_exc.value
            )
            db.rollback()

            # Direct DELETE while workspace exists is rejected.
            with pytest.raises(DBAPIError) as del_exc:
                db.execute(
                    text("DELETE FROM period_reporting_snapshots WHERE id = :id"),
                    {"id": snap_id},
                )
            assert "period_reporting_snapshots rows are immutable" in str(del_exc.value)
            db.rollback()

            # Deleting actor User succeeds via ON DELETE SET NULL without violating trigger.
            db.execute(delete(User).where(User.id == actor_id))
            db.commit()

            snap_after_user_del = db.get(PeriodReportingSnapshot, snap_id)
            assert snap_after_user_del is not None
            assert snap_after_user_del.created_by is None

            # Workspace cascade teardown deletes period_close_events, snapshots, and closed_periods.
            db.execute(delete(Workspace).where(Workspace.id == ws_id))
            db.commit()
            assert (
                _count(
                    db,
                    PeriodReportingSnapshot,
                    PeriodReportingSnapshot.workspace_id == ws_id,
                )
                == 0
            )
            assert (
                _count(db, PeriodCloseEvent, PeriodCloseEvent.workspace_id == ws_id) == 0
            )
            assert _count(db, ClosedPeriod, ClosedPeriod.workspace_id == ws_id) == 0
    finally:
        app.dependency_overrides.clear()
        _cleanup_real_workspace(real_factory, [ws_id], [owner_id, actor_id])


def test_close_atomically_persists_aging_and_summary_snapshot_at_month_end_cutoff(
    client: TestClient, db_session: Session
):
    ws, owner, customer = _seed_workspace_owner(db_session, "cutoff")
    _seed_november_ledger(db_session, ws, owner, customer)
    _use_cookie(client, _login(client, owner.email))

    live_nov = client.get(
        f"/v1/workspaces/{ws.id}/reports/aging?as_of=2026-11-30",
        headers=_headers(),
    )
    assert live_nov.status_code == 200, live_nov.text

    close_res = _close(
        client, ws.id, "2026-11", key=f"k-nov-{uuid.uuid4().hex[:8]}"
    )
    assert close_res.status_code == 200, close_res.text
    close_body = close_res.json()
    assert close_body["status"] == "closed"
    assert close_body["snapshot_version"] == 1
    assert close_body["snapshot_as_of_date"] == "2026-11-30"
    assert len(close_body["snapshot_content_hash"]) == 64

    snap_res = client.get(
        f"/v1/workspaces/{ws.id}/periods/2026-11/snapshots/latest",
        headers=_headers(),
    )
    assert snap_res.status_code == 200, snap_res.text
    assert snap_res.headers.get("cache-control") == "no-store"
    snap = snap_res.json()
    assert snap["snapshot_version"] == 1
    assert snap["as_of_date"] == "2026-11-30"
    payload = snap["payload_json"]

    # Aging matches live GET /reports/aging?as_of=2026-11-30 identically (excludes Dec debit & Dec invoice).
    assert payload["aging"] == live_nov.json()
    assert payload["aging"]["total_outstanding_minor"] == 1_000_000  # 500k + 200k + 300k
    assert payload["aging"]["buckets"] == {
        "current": 200_000,
        "days_1_30": 500_000,
        "days_31_60": 300_000,
        "days_61_90": 0,
        "days_90_plus": 0,
    }

    # Collection summary at Nov 2026 cutoff:
    col = payload["summary"]["collection"]
    assert col == {
        "invoiced_minor": 1_800_000,  # inv1 (1,000k) + inv2 (800k); excludes inv_ob & inv_dec
        "invoiced_count": 2,
        "credit_notes_issued_minor": 100_000,
        "cash_collected_minor": 1_300_000,  # rcpt1 (500k) + rcpt2 (800k); excludes rcpt_ob
        "gross_allocated_minor": 1_200_000,  # 400k + 800k
        "chargeback_debits_minor": 200_000,  # Nov debit only; excludes Dec 100k debit
        "net_applied_minor": 1_000_000,
        "month_end_outstanding_minor": 1_000_000,
        "month_end_overdue_minor": 800_000,  # 500k + 300k
        "unapplied_receipt_funds_minor": 250_000,  # rcpt1 rem 100k + rcpt_ob 150k
    }

    # Reconciliation summary at Nov 2026 cutoff:
    rec = payload["summary"]["reconciliation"]
    assert rec == {
        "bank_credits_imported_minor": 850_000,  # 600k + 250k; excludes Dec 400k
        "bank_credits_imported_count": 2,
        "matched_in_period_minor": 600_000,
        "direct_receipt_matched_minor": 0,
        "payout_matched_minor": 600_000,
        "unmatched_bank_credits_at_cutoff_minor": 250_000,
        "unmatched_bank_credits_at_cutoff_count": 1,
        "payouts_settled_gross_minor": 612_000,
        "payouts_settled_fee_minor": 12_000,
        "payouts_settled_tax_minor": 0,
        "payouts_settled_chargeback_minor": 0,
        "payouts_settled_net_minor": 600_000,
        "payouts_unmatched_at_cutoff_minor": 0,
        "payouts_unmatched_at_cutoff_count": 0,
        "pending_chargeback_debits_at_cutoff_minor": 200_000,
    }

    # Audit events written atomically in the same transaction.
    actions = list(
        db_session.scalars(
            select(AuditEvent.action).where(AuditEvent.workspace_id == ws.id)
        ).all()
    )
    assert "period.closed" in actions
    assert "period.snapshot_created" in actions

    # Leap-year February cutoff: 2024-02 -> 2024-02-29.
    leap = _close(client, ws.id, "2024-02")
    assert leap.status_code == 200, leap.text
    assert leap.json()["snapshot_as_of_date"] == "2024-02-29"


def test_snapshot_hash_determinism_by_reserializing_persisted_payload(
    client: TestClient, db_session: Session
):
    ws1, owner1, cust1 = _seed_workspace_owner(db_session, "hash1")
    _seed_november_ledger(db_session, ws1, owner1, cust1)
    _use_cookie(client, _login(client, owner1.email))
    res1 = _close(client, ws1.id, "2026-11", key=f"k-h1-{uuid.uuid4().hex[:8]}")
    assert res1.status_code == 200, res1.text

    db_session.expire_all()
    row1 = db_session.scalar(
        select(PeriodReportingSnapshot).where(
            PeriodReportingSnapshot.id == uuid.UUID(res1.json()["snapshot_id"])
        )
    )
    assert row1 is not None
    # Reserializing the persisted JSONB payload produces the exact stored hash.
    assert compute_content_hash(row1.payload_json) == row1.content_hash

    # Distinct workspace has its own workspace_id/invoice_ids in payload_json -> distinct valid hash.
    ws2, owner2, cust2 = _seed_workspace_owner(db_session, "hash2")
    _seed_november_ledger(db_session, ws2, owner2, cust2)
    _use_cookie(client, _login(client, owner2.email))
    res2 = _close(client, ws2.id, "2026-11", key=f"k-h2-{uuid.uuid4().hex[:8]}")
    assert res2.status_code == 200, res2.text
    row2 = db_session.scalar(
        select(PeriodReportingSnapshot).where(
            PeriodReportingSnapshot.id == uuid.UUID(res2.json()["snapshot_id"])
        )
    )
    assert row2 is not None
    assert compute_content_hash(row2.payload_json) == row2.content_hash
    assert row2.content_hash != row1.content_hash


def test_durable_close_replay_across_24h_expiry_and_reopen_reclose(
    client: TestClient, db_session: Session
):
    ws, owner, customer = _seed_workspace_owner(db_session, "replay")
    seeded = _seed_november_ledger(db_session, ws, owner, customer)
    _use_cookie(client, _login(client, owner.email))

    key_v1 = f"k-v1-{uuid.uuid4().hex[:8]}"
    first = _close(client, ws.id, "2026-11", key=key_v1)
    assert first.status_code == 200, first.text
    v1_body = first.json()
    assert v1_body["snapshot_version"] == 1

    # Simulate >24h elapsed on PeriodCloseEvent created_at (durable replay has no TTL expiry).
    ev1 = db_session.scalar(
        select(PeriodCloseEvent).where(
            PeriodCloseEvent.workspace_id == ws.id,
            PeriodCloseEvent.idempotency_key == key_v1,
        )
    )
    assert ev1 is not None
    db_session.execute(
        text(
            "UPDATE period_close_events SET created_at = :old_ts WHERE id = :id"
        ),
        {"old_ts": datetime.now(timezone.utc) - timedelta(days=30), "id": ev1.id},
    )
    db_session.flush()

    replay_after_expiry = _close(client, ws.id, "2026-11", key=key_v1)
    assert replay_after_expiry.status_code == 200
    assert replay_after_expiry.json() == v1_body

    # Reopen 2026-11 and post a backdated credit note in Nov (changes live aging, v1 stays frozen).
    reopen = _reopen(client, ws.id, "2026-11", "Book missed Nov credit note")
    assert reopen.status_code == 200, reopen.text

    # Replaying old key while reopened STILL replays original v1 response without creating v2.
    replay_while_reopened = _close(client, ws.id, "2026-11", key=key_v1)
    assert replay_while_reopened.status_code == 200
    assert replay_while_reopened.json() == v1_body
    assert (
        _count(
            db_session,
            PeriodReportingSnapshot,
            PeriodReportingSnapshot.workspace_id == ws.id,
        )
        == 1
    )

    cn_res = client.post(
        f"/v1/workspaces/{ws.id}/invoices/{seeded['inv1'].id}/credit-notes",
        json={
            "issue_date": "2026-11-29",
            "amount_minor": 200_000,
            "reason": "Backdated Nov adjustment",
        },
        headers=_headers(),
    )
    assert cn_res.status_code == 201, cn_res.text

    # Live DEC-13 aging changed to 800,000 while frozen v1 remains 1,000,000.
    live_after_cn = client.get(
        f"/v1/workspaces/{ws.id}/reports/aging?as_of=2026-11-30",
        headers=_headers(),
    ).json()
    assert live_after_cn["total_outstanding_minor"] == 800_000
    v1_read = client.get(
        f"/v1/workspaces/{ws.id}/periods/2026-11/snapshots/1",
        headers=_headers(),
    ).json()
    assert v1_read["total_outstanding_minor"] == 1_000_000

    # New Idempotency-Key after reopen creates v2.
    key_v2 = f"k-v2-{uuid.uuid4().hex[:8]}"
    second = _close(client, ws.id, "2026-11", key=key_v2)
    assert second.status_code == 200, second.text
    v2_body = second.json()
    assert v2_body["snapshot_version"] == 2
    assert v2_body["snapshot_content_hash"] != v1_body["snapshot_content_hash"]

    # Replaying old key AFTER re-close STILL returns original v1 response verbatim!
    replay_v1_after_v2 = _close(client, ws.id, "2026-11", key=key_v1)
    assert replay_v1_after_v2.status_code == 200
    assert replay_v1_after_v2.json() == v1_body

    replay_v2 = _close(client, ws.id, "2026-11", key=key_v2)
    assert replay_v2.status_code == 200
    assert replay_v2.json() == v2_body

    listing = client.get(
        f"/v1/workspaces/{ws.id}/periods/2026-11/snapshots",
        headers=_headers(),
    ).json()
    assert [s["snapshot_version"] for s in listing] == [1, 2]
    assert [s["total_outstanding_minor"] for s in listing] == [1_000_000, 800_000]
    latest = client.get(
        f"/v1/workspaces/{ws.id}/periods/2026-11/snapshots/latest",
        headers=_headers(),
    ).json()
    assert latest["snapshot_version"] == 2
    assert latest["total_outstanding_minor"] == 800_000


def test_cross_month_idempotency_key_reuse_returns_409_and_duplicate_close_rejects(
    client: TestClient, db_session: Session
):
    ws1, owner1, _ = _seed_workspace_owner(db_session, "cross1")
    ws2, owner2, _ = _seed_workspace_owner(db_session, "cross2")
    shared_key = f"k-shared-{uuid.uuid4().hex[:8]}"

    _use_cookie(client, _login(client, owner1.email))
    ok = _close(client, ws1.id, "2026-11", key=shared_key)
    assert ok.status_code == 200, ok.text

    # Reusing the same key for a different month in ws1 -> 409 with zero writes.
    snaps_before = _count(
        db_session, PeriodReportingSnapshot, PeriodReportingSnapshot.workspace_id == ws1.id
    )
    events_before = _count(
        db_session, PeriodCloseEvent, PeriodCloseEvent.workspace_id == ws1.id
    )
    cross_month = _close(client, ws1.id, "2026-12", key=shared_key)
    assert cross_month.status_code == 409, cross_month.text
    assert cross_month.json()["detail"]["code"] == "IDEMPOTENCY_KEY_CONFLICT"
    assert (
        _count(
            db_session,
            PeriodReportingSnapshot,
            PeriodReportingSnapshot.workspace_id == ws1.id,
        )
        == snaps_before
    )
    assert (
        _count(db_session, PeriodCloseEvent, PeriodCloseEvent.workspace_id == ws1.id)
        == events_before
    )

    # New key or no key on already-closed 2026-11 -> 409 with zero writes.
    dup_new_key = _close(client, ws1.id, "2026-11", key=f"k-new-{uuid.uuid4().hex[:8]}")
    assert dup_new_key.status_code == 409
    dup_no_key = _close(client, ws1.id, "2026-11")
    assert dup_no_key.status_code == 409
    assert (
        _count(
            db_session,
            PeriodReportingSnapshot,
            PeriodReportingSnapshot.workspace_id == ws1.id,
        )
        == snaps_before
    )

    # Same key string in a different workspace is independent and succeeds.
    _use_cookie(client, _login(client, owner2.email))
    ok_ws2 = _close(client, ws2.id, "2026-12", key=shared_key)
    assert ok_ws2.status_code == 200, ok_ws2.text


def test_close_atomic_rollback_on_mid_transaction_failure(real_factory, monkeypatch):
    import app.api.periods as periods_api

    with real_factory() as db:
        ws, owner, _ = _seed_workspace_owner(db, "rollback")
        ws_id = ws.id
        owner_id = owner.id
        email = owner.email
        db.commit()

    real_record_audit = periods_api.record_audit_event

    def _boom_on_snapshot(*args, **kwargs):
        if kwargs.get("action") == "period.snapshot_created":
            raise RuntimeError("forced snapshot audit failure")
        return real_record_audit(*args, **kwargs)

    _install_real_db_override(real_factory)
    try:
        with monkeypatch.context() as mp:
            mp.setattr(periods_api, "record_audit_event", _boom_on_snapshot)
            with TestClient(
                app, headers=TRUSTED_ORIGIN, raise_server_exceptions=False
            ) as tc:
                cookie = _login(tc, email)
                _use_cookie(tc, cookie)
                res = _close(
                    tc, ws_id, "2026-11", key=f"k-rb-{uuid.uuid4().hex[:8]}"
                )
                assert res.status_code == 500, res.text

        with real_factory() as read_db:
            assert _count(read_db, ClosedPeriod, ClosedPeriod.workspace_id == ws_id) == 0
            assert (
                _count(
                    read_db,
                    PeriodReportingSnapshot,
                    PeriodReportingSnapshot.workspace_id == ws_id,
                )
                == 0
            )
            assert (
                _count(read_db, PeriodCloseEvent, PeriodCloseEvent.workspace_id == ws_id)
                == 0
            )
            assert _count(read_db, AuditEvent, AuditEvent.workspace_id == ws_id) == 0

        # Period remains open and cleanly closeable afterward.
        with TestClient(app, headers=TRUSTED_ORIGIN) as tc:
            _use_cookie(tc, _login(tc, email))
            ok = _close(tc, ws_id, "2026-11", key=f"k-rb-{uuid.uuid4().hex[:8]}")
            assert ok.status_code == 200, ok.text
            assert ok.json()["snapshot_version"] == 1
    finally:
        app.dependency_overrides.clear()
        _cleanup_real_workspace(real_factory, [ws_id], [owner_id])


def test_concurrent_close_requests_produce_single_snapshot_version(real_factory):
    # Case A: concurrent close with same Idempotency-Key -> both 200, identical body, 1 snapshot.
    with real_factory() as db:
        ws_a, owner_a, _ = _seed_workspace_owner(db, "conc-same")
        ws_a_id, owner_a_id, email_a = ws_a.id, owner_a.id, owner_a.email
        db.commit()

    _install_real_db_override(real_factory)
    try:
        with TestClient(app, headers=TRUSTED_ORIGIN) as tc:
            cookie_a = _login(tc, email_a)
        same_key = f"k-cs-{uuid.uuid4().hex[:8]}"
        barrier = threading.Barrier(2)
        results: list[tuple[int, dict]] = []
        errors: list[BaseException] = []

        def worker_a():
            try:
                with TestClient(app, headers=TRUSTED_ORIGIN) as tc:
                    _use_cookie(tc, cookie_a)
                    barrier.wait(timeout=30)
                    res = _close(tc, ws_a_id, "2026-11", key=same_key)
                    results.append((res.status_code, res.json()))
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker_a) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert not errors, f"worker errors: {errors!r}"
        assert [s for s, _ in results] == [200, 200]
        assert results[0][1] == results[1][1]
        with real_factory() as read_db:
            assert (
                _count(
                    read_db,
                    PeriodReportingSnapshot,
                    PeriodReportingSnapshot.workspace_id == ws_a_id,
                )
                == 1
            )
            assert (
                _count(
                    read_db, PeriodCloseEvent, PeriodCloseEvent.workspace_id == ws_a_id
                )
                == 1
            )
    finally:
        app.dependency_overrides.clear()
        _cleanup_real_workspace(real_factory, [ws_a_id], [owner_a_id])

    # Case B: concurrent close with distinct keys -> one 200, one 409, 1 snapshot.
    with real_factory() as db:
        ws_b, owner_b, _ = _seed_workspace_owner(db, "conc-diff")
        ws_b_id, owner_b_id, email_b = ws_b.id, owner_b.id, owner_b.email
        db.commit()

    _install_real_db_override(real_factory)
    try:
        with TestClient(app, headers=TRUSTED_ORIGIN) as tc:
            cookie_b = _login(tc, email_b)
        barrier_b = threading.Barrier(2)
        results_b: list[tuple[int, dict]] = []
        errors_b: list[BaseException] = []

        def worker_b(key: str):
            try:
                with TestClient(app, headers=TRUSTED_ORIGIN) as tc:
                    _use_cookie(tc, cookie_b)
                    barrier_b.wait(timeout=30)
                    res = _close(tc, ws_b_id, "2026-11", key=key)
                    results_b.append((res.status_code, res.json()))
            except BaseException as exc:  # noqa: BLE001
                errors_b.append(exc)

        threads_b = [
            threading.Thread(target=worker_b, args=(f"k-cb-{i}-{uuid.uuid4().hex[:6]}",))
            for i in range(2)
        ]
        for t in threads_b:
            t.start()
        for t in threads_b:
            t.join(timeout=60)
        assert not errors_b, f"worker errors: {errors_b!r}"
        assert sorted(s for s, _ in results_b) == [200, 409]
        with real_factory() as read_db:
            assert (
                _count(
                    read_db,
                    PeriodReportingSnapshot,
                    PeriodReportingSnapshot.workspace_id == ws_b_id,
                )
                == 1
            )
    finally:
        app.dependency_overrides.clear()
        _cleanup_real_workspace(real_factory, [ws_b_id], [owner_b_id])


def test_snapshot_read_permissions_and_live_report_permission_preservation(
    client: TestClient, db_session: Session
):
    ws, owner, _ = _seed_workspace_owner(db_session, "perms")
    accountant = _seed_member(db_session, ws.id, "acct", "accountant")
    auditor = _seed_member(db_session, ws.id, "aud", "auditor")
    staff = _seed_member(db_session, ws.id, "staff", "staff")
    _, foreign_owner, _ = _seed_workspace_owner(db_session, "foreign")

    # Staff/auditor cannot close; untrusted origin rejected.
    _use_cookie(client, _login(client, staff.email))
    assert _close(client, ws.id, "2026-11").status_code == 403
    _use_cookie(client, _login(client, auditor.email))
    assert _close(client, ws.id, "2026-11").status_code == 403
    _use_cookie(client, _login(client, owner.email))
    assert _close(client, ws.id, "2026-11", origin=UNTRUSTED_ORIGIN).status_code == 403

    assert _close(client, ws.id, "2026-11").status_code == 200

    snapshot_routes = [
        f"/v1/workspaces/{ws.id}/periods/2026-11/snapshots",
        f"/v1/workspaces/{ws.id}/periods/2026-11/snapshots/latest",
        f"/v1/workspaces/{ws.id}/periods/2026-11/snapshots/1",
    ]

    # Unauthenticated -> 401.
    client.cookies.clear()
    for url in snapshot_routes:
        assert client.get(url).status_code == 401

    # Owner, Accountant, and Auditor -> 200 with Cache-Control: no-store.
    for allowed_user in (owner, accountant, auditor):
        _use_cookie(client, _login(client, allowed_user.email))
        for url in snapshot_routes:
            res = client.get(url, headers=_headers())
            assert res.status_code == 200, res.text
            assert res.headers.get("cache-control") == "no-store"

    # Staff -> 403 on all snapshot endpoints, but 200 on live reports/aging and period status!
    _use_cookie(client, _login(client, staff.email))
    for url in snapshot_routes:
        assert client.get(url, headers=_headers()).status_code == 403
    live_aging = client.get(
        f"/v1/workspaces/{ws.id}/reports/aging?as_of=2026-11-30",
        headers=_headers(),
    )
    assert live_aging.status_code == 200
    period_read = client.get(
        f"/v1/workspaces/{ws.id}/periods/2026-11",
        headers=_headers(),
    )
    assert period_read.status_code == 200
    assert period_read.json()["snapshot_id"] is None
    assert period_read.json()["snapshot_version"] is None

    # Foreign user -> 403; missing snapshot version -> 404.
    _use_cookie(client, _login(client, foreign_owner.email))
    for url in snapshot_routes:
        assert client.get(url, headers=_headers()).status_code == 403
    _use_cookie(client, _login(client, owner.email))
    assert (
        client.get(
            f"/v1/workspaces/{ws.id}/periods/2026-11/snapshots/99", headers=_headers()
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/v1/workspaces/{ws.id}/periods/2026-12/snapshots/latest",
            headers=_headers(),
        ).status_code
        == 404
    )
