"""FR-14: Backend reporting and CSV export tests.

Run against disposable PostgreSQL port 55432 at Alembic head ``t46a1b2c3d4e``:
    DATABASE_URL=postgresql+psycopg2://invoice_app:<pw>@127.0.0.1:55432/invoice_tracker \
        python -m pytest tests/test_fr14_reports_exports_api.py -v

Covers:
- RBAC (WORKSPACE_READ on JSON; REPORTS_EXPORT on CSV including auditor
  can_export=True vs False) and workspace isolation (403/404);
- Aging CSV export matching live/historical as-of aging JSON, exact paise
  formatting, and spreadsheet formula-injection sanitization;
- Reconciliation JSON/CSV reports reusing shared period/cutoff/refund/chargeback
  rules cleanly;
- Customer statement JSON/CSV reconciling opening + receivable movements == closing
  == customer aging, separated receipts & unapplied funds, single-count
  allocations, receipt allocated in a later period, reversed allocations,
  chargeback/refund date cutoffs, and preservation of frozen DEC-14 snapshots.
"""

from __future__ import annotations

import csv
import io
import sys
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import settings
from app.core.database import get_db
from app.core.security import SESSION_COOKIE_NAME, hash_password
from app.domain.reports import compute_content_hash, format_minor_inr, sanitize_csv_text
from app.main import app
from app.models.core import (
    AuditEvent,
    BankAccount,
    BankTransaction,
    Chargeback,
    ChargebackDebit,
    CreditNote,
    Customer,
    ImportBatch,
    Invoice,
    Membership,
    PaymentAllocation,
    Payout,
    PeriodReportingSnapshot,
    Receipt,
    ReconciliationMatch,
    Refund,
    SandboxPayment,
    User,
    Workspace,
)

TRUSTED_ORIGIN = {"Origin": "http://localhost:3000"}
PASSWORD = "StrongPass!123"
EXPECTED_REVISION = "t46a1b2c3d4e"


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


def _seed_member(
    db: Session,
    workspace_id: uuid.UUID,
    label: str,
    role: str,
    *,
    can_export: bool = False,
) -> User:
    suffix = uuid.uuid4().hex[:8]
    user = User(
        email=f"fr14-{label}-{suffix}@acme.in",
        full_name=f"FR14 {label}",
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
            can_export=can_export,
        )
    )
    db.flush()
    return user


def _seed_workspace(db: Session, label: str) -> tuple[Workspace, User]:
    suffix = uuid.uuid4().hex[:8]
    ws = Workspace(
        name=f"FR14 {label} {suffix}",
        timezone="Asia/Kolkata",
        base_currency="INR",
    )
    db.add(ws)
    db.flush()
    owner = _seed_member(db, ws.id, f"owner-{label}", "owner")
    return ws, owner


def _seed_customer(db: Session, ws_id: uuid.UUID, name: str) -> Customer:
    cust = Customer(
        workspace_id=ws_id,
        name=name,
        email=f"cust-{uuid.uuid4().hex[:8]}@client.in",
    )
    db.add(cust)
    db.flush()
    return cust


def _seed_invoice(
    db: Session,
    *,
    ws_id: uuid.UUID,
    customer_id: uuid.UUID,
    number: str,
    total_minor: int,
    issue_date: date,
    due_date: date,
    is_opening_balance: bool = False,
    opening_effective_date: date | None = None,
) -> Invoice:
    inv = Invoice(
        workspace_id=ws_id,
        customer_id=customer_id,
        invoice_number=number,
        financial_year="2026-27",
        lifecycle_status="issued",
        payment_status="unpaid",
        issue_date=issue_date,
        due_date=due_date,
        currency_code="INR",
        subtotal_minor=total_minor,
        tax_total_minor=0,
        total_minor=total_minor,
        is_opening_balance=is_opening_balance,
        opening_balance_effective_date=opening_effective_date,
    )
    db.add(inv)
    db.flush()
    return inv


def _login(client: TestClient, email: str) -> dict[str, str]:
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


def _parse_csv(text_body: str) -> tuple[list[str], list[dict[str, str]]]:
    reader = csv.DictReader(io.StringIO(text_body))
    return list(reader.fieldnames or []), list(reader)


def _ts_ist(d: date, hour: int = 12, minute: int = 0) -> datetime:
    # IST = UTC+05:30 -> express as UTC so astimezone(Asia/Kolkata) hits `d`.
    return datetime(d.year, d.month, d.day, hour, minute, tzinfo=timezone.utc)


def test_csv_formula_and_paise_helpers():
    assert sanitize_csv_text("=CMD()") == "'=CMD()"
    assert sanitize_csv_text("+1+2") == "'+1+2"
    assert sanitize_csv_text("-SUM(A1)") == "'-SUM(A1)"
    assert sanitize_csv_text("@evil") == "'@evil"
    assert sanitize_csv_text("\tcmd") == "'\tcmd"
    assert sanitize_csv_text("\rcmd") == "'\rcmd"
    assert sanitize_csv_text("Acme Studio") == "Acme Studio"
    assert format_minor_inr(1_000_000) == "10000.00"
    assert format_minor_inr(-300_050) == "-3000.50"
    assert format_minor_inr(5) == "0.05"


def test_fr14_rbac_and_workspace_isolation(client: TestClient, db_session: Session):
    ws1, owner1 = _seed_workspace(db_session, "rbac1")
    ws2, owner2 = _seed_workspace(db_session, "rbac2")
    accountant = _seed_member(db_session, ws1.id, "acct", "accountant")
    staff = _seed_member(db_session, ws1.id, "staff", "staff")
    auditor_no = _seed_member(db_session, ws1.id, "aud-no", "auditor", can_export=False)
    auditor_yes = _seed_member(
        db_session, ws1.id, "aud-yes", "auditor", can_export=True
    )

    cust1 = _seed_customer(db_session, ws1.id, "Alpha Client")
    cust2 = _seed_customer(db_session, ws2.id, "Other Tenant Client")

    owner1_c = _login(client, owner1.email)
    acct_c = _login(client, accountant.email)
    staff_c = _login(client, staff.email)
    aud_no_c = _login(client, auditor_no.email)
    aud_yes_c = _login(client, auditor_yes.email)
    owner2_c = _login(client, owner2.email)

    json_paths = [
        f"/v1/workspaces/{ws1.id}/reports/aging",
        f"/v1/workspaces/{ws1.id}/reports/reconciliation",
        f"/v1/workspaces/{ws1.id}/reports/customer-statements/{cust1.id}",
    ]
    csv_paths = [
        f"/v1/workspaces/{ws1.id}/reports/aging/export.csv",
        f"/v1/workspaces/{ws1.id}/reports/reconciliation/export.csv",
        f"/v1/workspaces/{ws1.id}/reports/customer-statements/{cust1.id}/export.csv",
    ]

    # Unauthenticated -> 401
    for p in json_paths + csv_paths:
        assert client.get(p).status_code == 401

    # Staff & Auditor(no export): JSON 200, CSV 403
    for cookies in (staff_c, aud_no_c):
        for p in json_paths:
            assert client.get(p, cookies=cookies).status_code == 200
        for p in csv_paths:
            assert client.get(p, cookies=cookies).status_code == 403

    # Owner, Accountant, Auditor(can_export=True): CSV 200 + Cache-Control + Content-Disposition
    for cookies in (owner1_c, acct_c, aud_yes_c):
        for p in csv_paths:
            resp = client.get(p, cookies=cookies)
            assert resp.status_code == 200, resp.text
            assert resp.headers["content-type"].startswith("text/csv")
            assert "attachment; filename=" in resp.headers["content-disposition"]
            assert resp.headers["cache-control"] == "no-store"

    # Cross-workspace isolation: ws2 owner on ws1 -> 403; ws1 owner querying cust2 -> 404
    for p in json_paths + csv_paths:
        assert client.get(p, cookies=owner2_c).status_code == 403
    assert (
        client.get(
            f"/v1/workspaces/{ws1.id}/reports/customer-statements/{cust2.id}",
            cookies=owner1_c,
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/v1/workspaces/{ws1.id}/reports/customer-statements/{cust2.id}/export.csv",
            cookies=owner1_c,
        ).status_code
        == 404
    )

    # Invalid date range (from_date > to_date) -> 422
    assert (
        client.get(
            f"/v1/workspaces/{ws1.id}/reports/reconciliation?from_date=2026-12-15&to_date=2026-12-01",
            cookies=owner1_c,
        ).status_code
        == 422
    )
    assert (
        client.get(
            f"/v1/workspaces/{ws1.id}/reports/customer-statements/{cust1.id}/export.csv?from_date=2026-12-15&to_date=2026-12-01",
            cookies=owner1_c,
        ).status_code
        == 422
    )

    # Every export emitted an audit_events row
    export_count = db_session.scalar(
        select(func.count(AuditEvent.id)).where(
            AuditEvent.workspace_id == ws1.id,
            AuditEvent.action == "report.exported",
        )
    )
    assert export_count == 9  # 3 roles * 3 endpoints


def test_aging_csv_export_matches_json_and_cutoffs(
    client: TestClient, db_session: Session
):
    ws, owner = _seed_workspace(db_session, "agingcsv")
    cust_formula = _seed_customer(db_session, ws.id, "=HYPERLINK(\"http://evil\")")
    cust_ob = _seed_customer(db_session, ws.id, "Opening Client")
    cookies = _login(client, owner.email)

    inv1 = _seed_invoice(
        db_session,
        ws_id=ws.id,
        customer_id=cust_formula.id,
        number="INV-AG-1",
        total_minor=1_000_000,
        issue_date=date(2026, 11, 1),
        due_date=date(2026, 11, 15),
    )
    # Full gateway capture on Nov 5
    pay = SandboxPayment(
        workspace_id=ws.id,
        invoice_id=inv1.id,
        status="succeeded",
        amount_minor=1_000_000,
        currency_code="INR",
    )
    db_session.add(pay)
    db_session.flush()
    rcpt = Receipt(
        workspace_id=ws.id,
        customer_id=cust_formula.id,
        source_type="gateway",
        reference=f"sandbox:{pay.id}",
        receipt_date=date(2026, 11, 5),
        currency_code="INR",
        amount_minor=1_000_000,
        status="confirmed",
        gateway_payment_id=str(pay.id),
    )
    db_session.add(rcpt)
    db_session.flush()
    alloc = PaymentAllocation(
        workspace_id=ws.id,
        receipt_id=rcpt.id,
        invoice_id=inv1.id,
        amount_minor=1_000_000,
        status="active",
        allocated_at=_ts_ist(date(2026, 11, 5)),
    )
    db_session.add(alloc)
    db_session.flush()

    # Processed ₹3,000 refund on 2026-12-10
    db_session.add(
        Refund(
            workspace_id=ws.id,
            provider="sandbox",
            provider_refund_id="rfnd-ag-1",
            sandbox_payment_id=pay.id,
            receipt_id=rcpt.id,
            payment_allocation_id=alloc.id,
            invoice_id=inv1.id,
            amount_minor=300_000,
            currency_code="INR",
            refund_date=date(2026, 12, 10),
            status="processed",
            opened_at=_ts_ist(date(2026, 12, 10)),
            processed_at=_ts_ist(date(2026, 12, 10)),
            created_by=owner.id,
        )
    )

    # Opening invoice effective 2026-12-12 (absent before Dec 12)
    _seed_invoice(
        db_session,
        ws_id=ws.id,
        customer_id=cust_ob.id,
        number="OB-AG-1",
        total_minor=500_000,
        issue_date=date(2026, 10, 1),
        due_date=date(2026, 10, 15),
        is_opening_balance=True,
        opening_effective_date=date(2026, 12, 12),
    )
    db_session.flush()

    # As of 2026-12-09 (before refund and opening effective date): 0 items
    csv_before = client.get(
        f"/v1/workspaces/{ws.id}/reports/aging/export.csv?as_of=2026-12-09",
        cookies=cookies,
    )
    assert csv_before.status_code == 200
    _, rows_before = _parse_csv(csv_before.text)
    assert rows_before == []

    # As of 2026-12-15: matches JSON aging 1-to-1 + formula sanitized customer name
    json_on = client.get(
        f"/v1/workspaces/{ws.id}/reports/aging?as_of=2026-12-15", cookies=cookies
    ).json()
    csv_on = client.get(
        f"/v1/workspaces/{ws.id}/reports/aging/export.csv?as_of=2026-12-15",
        cookies=cookies,
    )
    assert csv_on.status_code == 200
    assert 'filename="aging-2026-12-15.csv"' in csv_on.headers["content-disposition"]
    _, rows_on = _parse_csv(csv_on.text)
    assert len(rows_on) == len(json_on["items"]) == 2
    assert sum(int(r["outstanding_minor"]) for r in rows_on) == json_on["total_outstanding_minor"] == 800_000

    by_inv = {r["invoice_number"]: r for r in rows_on}
    assert by_inv["INV-AG-1"]["customer_name"] == "'=HYPERLINK(\"http://evil\")"
    assert by_inv["INV-AG-1"]["total_inr"] == "10000.00"
    assert by_inv["INV-AG-1"]["outstanding_inr"] == "3000.00"
    assert by_inv["OB-AG-1"]["outstanding_inr"] == "5000.00"


def test_reconciliation_report_json_and_csv_cutoffs(
    client: TestClient, db_session: Session
):
    ws, owner = _seed_workspace(db_session, "recon")
    cust = _seed_customer(db_session, ws.id, "Recon Client")
    cookies = _login(client, owner.email)

    inv1 = _seed_invoice(
        db_session,
        ws_id=ws.id,
        customer_id=cust.id,
        number="INV-REC-1",
        total_minor=1_000_000,
        issue_date=date(2026, 12, 2),
        due_date=date(2026, 12, 20),
    )
    pay = SandboxPayment(
        workspace_id=ws.id,
        invoice_id=inv1.id,
        status="succeeded",
        amount_minor=1_000_000,
        currency_code="INR",
    )
    db_session.add(pay)
    db_session.flush()
    rcpt = Receipt(
        workspace_id=ws.id,
        customer_id=cust.id,
        source_type="gateway",
        reference=f"sandbox:{pay.id}",
        receipt_date=date(2026, 12, 2),
        currency_code="INR",
        amount_minor=1_000_000,
        status="confirmed",
        gateway_payment_id=str(pay.id),
    )
    db_session.add(rcpt)
    db_session.flush()
    alloc = PaymentAllocation(
        workspace_id=ws.id,
        receipt_id=rcpt.id,
        invoice_id=inv1.id,
        amount_minor=1_000_000,
        status="active",
        allocated_at=_ts_ist(date(2026, 12, 2)),
    )
    db_session.add(alloc)
    db_session.flush()

    # Processed ₹3,000 refund on Dec 10 (still pending settlement as of Dec 15)
    db_session.add(
        Refund(
            workspace_id=ws.id,
            provider="sandbox",
            provider_refund_id="=RFND-EVIL",
            sandbox_payment_id=pay.id,
            receipt_id=rcpt.id,
            payment_allocation_id=alloc.id,
            invoice_id=inv1.id,
            amount_minor=300_000,
            currency_code="INR",
            refund_date=date(2026, 12, 10),
            status="processed",
            opened_at=_ts_ist(date(2026, 12, 10)),
            processed_at=_ts_ist(date(2026, 12, 10)),
            created_by=owner.id,
        )
    )

    # Bank account + import batch with unmatched credit (formula ref) & future credit (Dec 20)
    acct = BankAccount(
        workspace_id=ws.id,
        account_name="Main",
        bank_name="HDFC",
        masked_account_no="XXXX4321",
        currency_code="INR",
    )
    db_session.add(acct)
    db_session.flush()
    imp = ImportBatch(
        workspace_id=ws.id,
        bank_account_id=acct.id,
        filename="dec.csv",
        file_sha256="c" * 64,
        storage_key="s3://b/dec.csv",
        status="committed",
        uploaded_by=owner.id,
    )
    db_session.add(imp)
    db_session.flush()
    b_unmatched = BankTransaction(
        workspace_id=ws.id,
        bank_account_id=acct.id,
        import_batch_id=imp.id,
        txn_date=date(2026, 12, 8),
        amount_minor=450_000,
        direction="credit",
        external_txn_ref="+UTR123",
        raw_description="@CMD|calc",
        normalized_description="cmd calc",
        dedup_fingerprint=f"fp-{uuid.uuid4().hex}",
        duplicate_review_status="none",
        reconciliation_status="unmatched",
    )
    b_future = BankTransaction(
        workspace_id=ws.id,
        bank_account_id=acct.id,
        import_batch_id=imp.id,
        txn_date=date(2026, 12, 20),
        amount_minor=999_000,
        direction="credit",
        external_txn_ref="UTR-FUT",
        raw_description="Future credit",
        normalized_description="future credit",
        dedup_fingerprint=f"fp-{uuid.uuid4().hex}",
        duplicate_review_status="none",
        reconciliation_status="unmatched",
    )
    db_session.add_all([b_unmatched, b_future])

    # Unmatched settled payout on Dec 12
    payout = Payout(
        workspace_id=ws.id,
        provider="sandbox",
        provider_payout_id="-POUT-UNMATCHED",
        settlement_date=date(2026, 12, 12),
        currency_code="INR",
        gross_minor=500_000,
        fee_minor=10_000,
        tax_on_fee_minor=1_800,
        chargeback_minor=0,
        refund_minor=0,
        net_minor=488_200,
        status="settled",
    )
    db_session.add(payout)
    db_session.flush()

    resp = client.get(
        f"/v1/workspaces/{ws.id}/reports/reconciliation?from_date=2026-12-01&to_date=2026-12-15",
        cookies=cookies,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["collection"]["invoiced_minor"] == 1_000_000
    assert body["collection"]["refund_debits_minor"] == 300_000
    assert body["collection"]["net_applied_minor"] == 700_000
    assert body["reconciliation"]["bank_credits_imported_minor"] == 450_000  # excludes Dec 20
    assert body["reconciliation"]["unmatched_bank_credits_at_cutoff_minor"] == 450_000
    assert body["reconciliation"]["payouts_settled_net_minor"] == 488_200
    assert body["reconciliation"]["payouts_unmatched_at_cutoff_minor"] == 488_200
    assert body["reconciliation"]["pending_refunds_at_cutoff_minor"] == 300_000
    assert len(body["unmatched_bank_credits"]) == 1
    assert len(body["unmatched_payouts"]) == 1
    assert len(body["pending_refunds"]) == 1

    csv_resp = client.get(
        f"/v1/workspaces/{ws.id}/reports/reconciliation/export.csv?from_date=2026-12-01&to_date=2026-12-15",
        cookies=cookies,
    )
    assert csv_resp.status_code == 200
    _, rows = _parse_csv(csv_resp.text)
    unmatched_row = next(r for r in rows if r["section"] == "unmatched_bank_credit")
    assert unmatched_row["reference"] == "'+UTR123"
    assert unmatched_row["description"] == "'@CMD|calc"
    assert unmatched_row["amount_inr"] == "4500.00"
    pout_row = next(r for r in rows if r["section"] == "unmatched_payout")
    assert pout_row["reference"] == "'-POUT-UNMATCHED"
    rfnd_row = next(r for r in rows if r["section"] == "pending_refund")
    assert rfnd_row["reference"] == "'=RFND-EVIL"


def test_customer_statement_ledger_reconciles_with_aging_and_cutoffs(
    client: TestClient, db_session: Session
):
    ws, owner = _seed_workspace(db_session, "stmt")
    cust_a = _seed_customer(db_session, ws.id, "=Malicious Customer")
    cust_b = _seed_customer(db_session, ws.id, "Noise Client B")
    cookies = _login(client, owner.email)

    # Prior month (2026-11):
    # 1) inv1 ₹10,000 (2026-11-05), open at 2026-11-30
    inv1 = _seed_invoice(
        db_session,
        ws_id=ws.id,
        customer_id=cust_a.id,
        number="INV-S-1",
        total_minor=1_000_000,
        issue_date=date(2026, 11, 5),
        due_date=date(2026, 11, 20),
    )
    # 2) rcpt_prior ₹4,000 (2026-11-18) — unapplied at 2026-11-30, allocated later on 2026-12-03!
    rcpt_prior = Receipt(
        workspace_id=ws.id,
        customer_id=cust_a.id,
        source_type="manual",
        reference="RCPT-PRIOR-UNAPPLIED",
        receipt_date=date(2026, 11, 18),
        currency_code="INR",
        amount_minor=400_000,
        status="confirmed",
    )
    # 3) inv_rev ₹6,000 (2026-11-10) paid via rcpt_rev on 2026-11-20, reversed on 2026-12-05!
    inv_rev = _seed_invoice(
        db_session,
        ws_id=ws.id,
        customer_id=cust_a.id,
        number="INV-S-REV",
        total_minor=600_000,
        issue_date=date(2026, 11, 10),
        due_date=date(2026, 11, 25),
    )
    rcpt_rev = Receipt(
        workspace_id=ws.id,
        customer_id=cust_a.id,
        source_type="manual",
        reference="RCPT-PRIOR-REV",
        receipt_date=date(2026, 11, 20),
        currency_code="INR",
        amount_minor=600_000,
        status="confirmed",
    )
    # 4) inv_gw ₹10,000 (2026-11-12) captured via gateway on 2026-11-12 (0 outstanding at Nov 30)
    inv_gw = _seed_invoice(
        db_session,
        ws_id=ws.id,
        customer_id=cust_a.id,
        number="INV-S-GW",
        total_minor=1_000_000,
        issue_date=date(2026, 11, 12),
        due_date=date(2026, 11, 28),
    )
    pay_gw = SandboxPayment(
        workspace_id=ws.id,
        invoice_id=inv_gw.id,
        status="succeeded",
        amount_minor=1_000_000,
        currency_code="INR",
    )
    db_session.add_all([rcpt_prior, rcpt_rev, pay_gw])
    db_session.flush()

    rcpt_gw = Receipt(
        workspace_id=ws.id,
        customer_id=cust_a.id,
        source_type="gateway",
        reference=f"sandbox:{pay_gw.id}",
        receipt_date=date(2026, 11, 12),
        currency_code="INR",
        amount_minor=1_000_000,
        status="confirmed",
        gateway_payment_id=str(pay_gw.id),
    )
    db_session.add(rcpt_gw)
    db_session.flush()

    alloc_rev = PaymentAllocation(
        workspace_id=ws.id,
        receipt_id=rcpt_rev.id,
        invoice_id=inv_rev.id,
        amount_minor=600_000,
        status="reversed",
        allocated_at=_ts_ist(date(2026, 11, 20)),
        reversed_at=_ts_ist(date(2026, 12, 5)),
    )
    alloc_gw = PaymentAllocation(
        workspace_id=ws.id,
        receipt_id=rcpt_gw.id,
        invoice_id=inv_gw.id,
        amount_minor=1_000_000,
        status="active",
        allocated_at=_ts_ist(date(2026, 11, 12)),
    )
    db_session.add_all([alloc_rev, alloc_gw])

    # December activity inside [2026-12-01, 2026-12-20]:
    # - Allocate rcpt_prior (₹4,000) to inv1 on 2026-12-03
    alloc_later = PaymentAllocation(
        workspace_id=ws.id,
        receipt_id=rcpt_prior.id,
        invoice_id=inv1.id,
        amount_minor=400_000,
        status="active",
        allocated_at=_ts_ist(date(2026, 12, 3)),
    )
    # - inv2 ₹5,000 on 2026-12-07 + ₹1,000 credit note on 2026-12-10
    inv2 = _seed_invoice(
        db_session,
        ws_id=ws.id,
        customer_id=cust_a.id,
        number="INV-S-2",
        total_minor=500_000,
        issue_date=date(2026, 12, 7),
        due_date=date(2026, 12, 22),
    )
    cn2 = CreditNote(
        workspace_id=ws.id,
        invoice_id=inv2.id,
        credit_note_number="CN-2026-001",
        issue_date=date(2026, 12, 10),
        amount_minor=100_000,
        reason="-Promo adjustment",
        status="issued",
    )
    # - rcpt_dec ₹3,000 on 2026-12-08, ₹2,000 allocated to inv2 on 2026-12-09 (₹1,000 unapplied)
    rcpt_dec = Receipt(
        workspace_id=ws.id,
        customer_id=cust_a.id,
        source_type="manual",
        reference="RCPT-DEC-NEW",
        receipt_date=date(2026, 12, 8),
        currency_code="INR",
        amount_minor=300_000,
        status="confirmed",
    )
    db_session.add_all([alloc_later, cn2, rcpt_dec])
    db_session.flush()

    alloc_dec = PaymentAllocation(
        workspace_id=ws.id,
        receipt_id=rcpt_dec.id,
        invoice_id=inv2.id,
        amount_minor=200_000,
        status="active",
        allocated_at=_ts_ist(date(2026, 12, 9)),
    )
    db_session.add(alloc_dec)

    # - Chargeback debit ₹2,000 on inv_gw effective 2026-12-12
    cb = Chargeback(
        workspace_id=ws.id,
        provider="sandbox",
        provider_chargeback_id="cb-stmt-1",
        sandbox_payment_id=pay_gw.id,
        receipt_id=rcpt_gw.id,
        payment_allocation_id=alloc_gw.id,
        invoice_id=inv_gw.id,
        amount_minor=200_000,
        currency_code="INR",
        status="lost",
        opened_at=_ts_ist(date(2026, 12, 11)),
        resolved_at=_ts_ist(date(2026, 12, 12)),
    )
    db_session.add(cb)
    db_session.flush()
    db_session.add(
        ChargebackDebit(
            workspace_id=ws.id,
            chargeback_id=cb.id,
            sandbox_payment_id=pay_gw.id,
            receipt_id=rcpt_gw.id,
            payment_allocation_id=alloc_gw.id,
            invoice_id=inv_gw.id,
            amount_minor=200_000,
            currency_code="INR",
            effective_date=date(2026, 12, 12),
            created_by=owner.id,
        )
    )

    # - Processed refund ₹3,000 on inv_gw on 2026-12-15 (plus pending & failed that do NOT affect balances)
    db_session.add_all(
        [
            Refund(
                workspace_id=ws.id,
                provider="sandbox",
                provider_refund_id="rfnd-stmt-proc",
                sandbox_payment_id=pay_gw.id,
                receipt_id=rcpt_gw.id,
                payment_allocation_id=alloc_gw.id,
                invoice_id=inv_gw.id,
                amount_minor=300_000,
                currency_code="INR",
                refund_date=date(2026, 12, 15),
                status="processed",
                opened_at=_ts_ist(date(2026, 12, 15)),
                processed_at=_ts_ist(date(2026, 12, 15)),
                created_by=owner.id,
            ),
            Refund(
                workspace_id=ws.id,
                provider="sandbox",
                provider_refund_id="rfnd-stmt-pend",
                sandbox_payment_id=pay_gw.id,
                receipt_id=rcpt_gw.id,
                payment_allocation_id=alloc_gw.id,
                invoice_id=inv_gw.id,
                amount_minor=100_000,
                currency_code="INR",
                refund_date=date(2026, 12, 15),
                status="pending",
                opened_at=_ts_ist(date(2026, 12, 15)),
                processed_at=None,
                created_by=owner.id,
            ),
            Refund(
                workspace_id=ws.id,
                provider="sandbox",
                provider_refund_id="rfnd-stmt-fail",
                sandbox_payment_id=pay_gw.id,
                receipt_id=rcpt_gw.id,
                payment_allocation_id=alloc_gw.id,
                invoice_id=inv_gw.id,
                amount_minor=50_000,
                currency_code="INR",
                refund_date=date(2026, 12, 15),
                status="failed",
                opened_at=_ts_ist(date(2026, 12, 15)),
                processed_at=None,
                created_by=owner.id,
            ),
        ]
    )

    # Post-cutoff (2026-12-25) invoice + processed refund + Customer B noise -> excluded
    _seed_invoice(
        db_session,
        ws_id=ws.id,
        customer_id=cust_a.id,
        number="INV-S-POST",
        total_minor=900_000,
        issue_date=date(2026, 12, 25),
        due_date=date(2027, 1, 5),
    )
    db_session.add(
        Refund(
            workspace_id=ws.id,
            provider="sandbox",
            provider_refund_id="rfnd-stmt-post",
            sandbox_payment_id=pay_gw.id,
            receipt_id=rcpt_gw.id,
            payment_allocation_id=alloc_gw.id,
            invoice_id=inv_gw.id,
            amount_minor=100_000,
            currency_code="INR",
            refund_date=date(2026, 12, 25),
            status="processed",
            opened_at=_ts_ist(date(2026, 12, 25)),
            processed_at=_ts_ist(date(2026, 12, 25)),
            created_by=owner.id,
        )
    )
    _seed_invoice(
        db_session,
        ws_id=ws.id,
        customer_id=cust_b.id,
        number="INV-NOISE-B",
        total_minor=777_000,
        issue_date=date(2026, 12, 5),
        due_date=date(2026, 12, 20),
    )
    db_session.flush()

    # 1) Mid-month cutoff [2026-12-01..2026-12-13]: includes Dec 12 CB debit, excludes Dec 15 refund
    mid_stmt = client.get(
        f"/v1/workspaces/{ws.id}/reports/customer-statements/{cust_a.id}?from_date=2026-12-01&to_date=2026-12-13",
        cookies=cookies,
    ).json()
    mid_aging = client.get(
        f"/v1/workspaces/{ws.id}/reports/aging?as_of=2026-12-13&customer_id={cust_a.id}",
        cookies=cookies,
    ).json()
    assert mid_stmt["summary"]["opening_balance_minor"] == 1_000_000
    assert mid_stmt["summary"]["chargebacks_minor"] == 200_000
    assert mid_stmt["summary"]["refunds_minor"] == 0
    assert mid_stmt["summary"]["closing_balance_minor"] == mid_aging["total_outstanding_minor"] == 1_600_000
    assert mid_stmt["summary"]["ledger_closing_balance_minor"] == 1_600_000

    # 2) Full cutoff [2026-12-01..2026-12-20]: includes Dec 15 refund (₹3,000), excludes pending/failed/Dec 25
    stmt = client.get(
        f"/v1/workspaces/{ws.id}/reports/customer-statements/{cust_a.id}?from_date=2026-12-01&to_date=2026-12-20",
        cookies=cookies,
    ).json()
    aging = client.get(
        f"/v1/workspaces/{ws.id}/reports/aging?as_of=2026-12-20&customer_id={cust_a.id}",
        cookies=cookies,
    ).json()

    s = stmt["summary"]
    # Opening 1,000k (inv1)
    # +500k (inv2) - 100k (cn2) - 400k (alloc_later) - 200k (alloc_dec)
    # +600k (alloc_rev) + 200k (cb) + 300k (rfnd proc) = 1,900k
    assert s["opening_balance_minor"] == 1_000_000
    assert s["invoiced_minor"] == 500_000
    assert s["credit_notes_minor"] == 100_000
    assert s["payments_applied_minor"] == 600_000  # 400k + 200k, each counted ONCE
    assert s["allocations_reversed_minor"] == 600_000
    assert s["chargebacks_minor"] == 200_000
    assert s["refunds_minor"] == 300_000
    assert s["closing_balance_minor"] == 1_900_000
    assert s["aging_closing_balance_minor"] == aging["total_outstanding_minor"] == 1_900_000
    assert s["ledger_closing_balance_minor"] == 1_900_000

    # Verify each application counted exactly once & no noise from cust_b or pending/failed/post refunds
    entry_ids = [m["entry_id"] for m in stmt["receivable_movements"]]
    assert len(entry_ids) == len(set(entry_ids))
    assert f"alloc-{alloc_later.id}" in entry_ids
    assert f"alloc-rev-{alloc_rev.id}" in entry_ids
    assert all("INV-NOISE-B" != m["invoice_number"] for m in stmt["receivable_movements"])
    assert stmt["receivable_movements"][-1]["running_balance_minor"] == 1_900_000

    # Receipts & unapplied funds separated cleanly:
    rs = stmt["receipts_summary"]
    # At Nov 30: rcpt_prior (400k) unapplied, rcpt_rev (600k) applied -> 400k opening unapplied
    assert rs["unapplied_opening_minor"] == 400_000
    # Receipts collected inside Dec: rcpt_dec (300k) ONLY (excludes rcpt_prior dated Nov 18!)
    assert rs["receipts_collected_in_period_minor"] == 300_000
    # Closing unapplied: rcpt_prior (0) + rcpt_rev (600k restored by reversal) + rcpt_dec (100k) = 700k
    assert rs["unapplied_closing_minor"] == 700_000

    # CSV export includes separated sections + sanitized cells + exact paise
    csv_resp = client.get(
        f"/v1/workspaces/{ws.id}/reports/customer-statements/{cust_a.id}/export.csv?from_date=2026-12-01&to_date=2026-12-20",
        cookies=cookies,
    )
    assert csv_resp.status_code == 200
    _, csv_rows = _parse_csv(csv_resp.text)
    opening_row = next(r for r in csv_rows if r["section"] == "summary_opening")
    closing_row = next(r for r in csv_rows if r["section"] == "summary_closing")
    unapplied_row = next(r for r in csv_rows if r["section"] == "summary_unapplied")
    cn_row = next(r for r in csv_rows if r["entry_type"] == "credit_note_issued")
    assert opening_row["reference"] == "'=Malicious Customer"
    assert closing_row["amount_inr"] == "19000.00"
    assert unapplied_row["amount_inr"] == "7000.00"
    assert cn_row["description"] == "'-Promo adjustment"
    assert cn_row["signed_impact_inr"] == "-1000.00"


def test_frozen_snapshots_preserved_after_fr14(
    client: TestClient, db_session: Session
):
    ws, owner = _seed_workspace(db_session, "snap")
    cust = _seed_customer(db_session, ws.id, "Snap Client")
    cookies = _login(client, owner.email)

    _seed_invoice(
        db_session,
        ws_id=ws.id,
        customer_id=cust.id,
        number="INV-SN-1",
        total_minor=1_200_000,
        issue_date=date(2026, 11, 10),
        due_date=date(2026, 11, 25),
    )

    close_resp = client.post(
        f"/v1/workspaces/{ws.id}/periods/2026-11/close",
        cookies=cookies,
        headers={**TRUSTED_ORIGIN, "Idempotency-Key": f"fr14-close-{uuid.uuid4().hex[:6]}"},
    )
    assert close_resp.status_code in (200, 201), close_resp.text

    snap_before = db_session.scalar(
        select(PeriodReportingSnapshot).where(
            PeriodReportingSnapshot.workspace_id == ws.id,
            PeriodReportingSnapshot.period_ym == "2026-11",
        )
    )
    assert snap_before is not None
    hash_before = snap_before.content_hash
    payload_before = dict(snap_before.payload_json)
    assert compute_content_hash(payload_before) == hash_before

    # Seed December activity and call all FR-14 endpoints
    _seed_invoice(
        db_session,
        ws_id=ws.id,
        customer_id=cust.id,
        number="INV-SN-2",
        total_minor=500_000,
        issue_date=date(2026, 12, 5),
        due_date=date(2026, 12, 20),
    )
    assert (
        client.get(
            f"/v1/workspaces/{ws.id}/reports/aging/export.csv?as_of=2026-12-10",
            cookies=cookies,
        ).status_code
        == 200
    )
    assert (
        client.get(
            f"/v1/workspaces/{ws.id}/reports/reconciliation/export.csv?from_date=2026-12-01&to_date=2026-12-10",
            cookies=cookies,
        ).status_code
        == 200
    )
    assert (
        client.get(
            f"/v1/workspaces/{ws.id}/reports/customer-statements/{cust.id}/export.csv?from_date=2026-12-01&to_date=2026-12-10",
            cookies=cookies,
        ).status_code
        == 200
    )

    db_session.expire_all()
    snap_after = db_session.get(PeriodReportingSnapshot, snap_before.id)
    assert snap_after is not None
    assert snap_after.content_hash == hash_before
    assert snap_after.payload_json == payload_before
