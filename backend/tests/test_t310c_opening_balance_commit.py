"""T3.10-C: Opening-balance CSV commit API.

Covers the DEC-06 Option A commit contract (`docs/13` §8.6) on schema head
`t310a1b2c3d4e`:

  - an eligible receivable becomes an issued synthetic opening invoice that
    keeps the original invoice dates, carries a separate `OB-...` identifier
    and never advances the regular invoice sequence;
  - an eligible credit becomes an unapplied `opening_balance` receipt dated
    on the row's effective date;
  - records, row links, batch counts, one financial audit event per committed
    record and the idempotency result are persisted atomically;
  - commit-time rechecks: source-row identity against an earlier committed
    import, customer eligibility, and the closed-period status of the
    effective date;
  - replay (identical file / repeated commit), overlapping batches and a
    genuine concurrent race never create a duplicate financial record;
  - a forced failure rolls every financial write back and leaves the draft
    batch retryable;
  - opening invoices are unavailable for portal-link creation and client PDF
    rendering.

Run against the disposable PostgreSQL database:

    DATABASE_URL=postgresql+psycopg2://invoice_app:<pw>@127.0.0.1:55439/invoice_tracker \
        python -m pytest tests/test_t310c_opening_balance_commit.py -v
"""

import json
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session, sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.api import opening_balance_imports
from app.core.config import settings
from app.core.database import get_db
from app.core.security import SESSION_COOKIE_NAME, hash_password
from app.main import app
from app.models.core import (
    AuditEvent,
    ClosedPeriod,
    Customer,
    IdempotencyKey,
    Invoice,
    InvoiceLine,
    Membership,
    PaymentAllocation,
    Receipt,
    User,
    Workspace,
)
from app.models.opening_balance_import_rows import OpeningBalanceImportRow
from app.models.opening_balance_imports import OpeningBalanceImport

TRUSTED_ORIGIN = {"Origin": "http://localhost:3000"}
SOURCE = "legacy_erp"

MAPPING = {
    "source": "source",
    "source_row_reference": "source_row_reference",
    "row_type": "row_type",
    "customer_ref": "customer_ref",
    "effective_date": "effective_date",
    "amount": "amount",
    "original_issue_date": "original_issue_date",
    "original_due_date": "original_due_date",
    "original_invoice_number": "original_invoice_number",
    "description": "description",
}

HEADER = ",".join(MAPPING.values())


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
    user = User(
        email=email,
        full_name=email.split("@")[0],
        password_hash=hash_password(password),
        is_active=True,
    )
    db.add(user)
    db.flush()
    return user


def _seed_workspace(db: Session, name: str) -> Workspace:
    workspace = Workspace(name=name)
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


def _seed_customer(
    db: Session, workspace: Workspace, name: str = "Client A", email: str | None = None
) -> Customer:
    customer = Customer(
        workspace_id=workspace.id,
        name=name,
        email=email,
    )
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


def _receivable_row(
    *,
    reference: str = "R-1",
    customer_ref: str = "",
    effective_date: str = "2026-01-01",
    amount: str = "1000.00",
    original_issue_date: str = "2025-12-01",
    original_due_date: str = "2026-03-01",
    original_invoice_number: str = "INV-9",
    description: str = "Opening receivable",
    row_type: str = "opening_receivable",
) -> str:
    return ",".join(
        [
            SOURCE,
            reference,
            row_type,
            customer_ref,
            effective_date,
            amount,
            original_issue_date,
            original_due_date,
            original_invoice_number,
            description,
        ]
    )


def _credit_row(
    *,
    reference: str = "C-1",
    customer_ref: str = "",
    effective_date: str = "2026-01-01",
    amount: str = "250.50",
    description: str = "Opening credit",
) -> str:
    return ",".join(
        [
            SOURCE,
            reference,
            "opening_credit",
            customer_ref,
            effective_date,
            amount,
            "",
            "",
            "",
            description,
        ]
    )


def _csv(*rows: str) -> str:
    return "\n".join([HEADER, *rows]) + "\n"


def _preview(
    client: TestClient,
    workspace_id: uuid.UUID,
    cookie: str,
    csv_content: str,
    *,
    mapping: dict | None = None,
    headers: dict | None = None,
    expect_status: int = 201,
):
    request_headers = dict(TRUSTED_ORIGIN)
    request_headers.update(headers or {})
    response = client.post(
        f"/v1/workspaces/{workspace_id}/opening-balance-imports",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=request_headers,
        files={"file": ("opening.csv", csv_content.encode("utf-8"), "text/csv")},
        data={"column_mapping": json.dumps(mapping or MAPPING)},
    )
    assert response.status_code == expect_status, (
        f"Expected {expect_status}, got {response.status_code}: {response.text}"
    )
    return response


def _commit(
    client: TestClient,
    workspace_id: uuid.UUID,
    cookie: str,
    batch_id: str,
    *,
    headers: dict | None = None,
    expect_status: int = 201,
):
    request_headers = dict(TRUSTED_ORIGIN)
    request_headers.update(headers or {})
    response = client.post(
        f"/v1/workspaces/{workspace_id}/opening-balance-imports/{batch_id}/commit",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=request_headers,
    )
    assert response.status_code == expect_status, (
        f"Expected {expect_status}, got {response.status_code}: {response.text}"
    )
    return response


def _financial_counts(db: Session) -> dict[str, int]:
    return {
        "invoices": db.scalar(select(func.count()).select_from(Invoice)) or 0,
        "receipts": db.scalar(select(func.count()).select_from(Receipt)) or 0,
        "allocations": (
            db.scalar(select(func.count()).select_from(PaymentAllocation)) or 0
        ),
        "audit_events": db.scalar(select(func.count()).select_from(AuditEvent)) or 0,
    }


def _batch(db: Session, batch_id: str) -> OpeningBalanceImport:
    batch = db.scalar(
        select(OpeningBalanceImport).where(
            OpeningBalanceImport.id == uuid.UUID(batch_id)
        )
    )
    assert batch is not None
    return batch


def _batch_rows(db: Session, batch_id: str) -> list[OpeningBalanceImportRow]:
    return list(
        db.scalars(
            select(OpeningBalanceImportRow)
            .where(OpeningBalanceImportRow.batch_id == uuid.UUID(batch_id))
            .order_by(OpeningBalanceImportRow.row_index)
        ).all()
    )


def _cleanup_committed(db: Session, workspace_id: uuid.UUID, user_id: uuid.UUID) -> None:
    for stmt in (
        "DELETE FROM opening_balance_import_rows WHERE workspace_id = :id",
        "DELETE FROM opening_balance_imports WHERE workspace_id = :id",
        "DELETE FROM payment_allocations WHERE workspace_id = :id",
        "DELETE FROM invoice_lines WHERE workspace_id = :id",
        "DELETE FROM invoices WHERE workspace_id = :id",
        "DELETE FROM receipts WHERE workspace_id = :id",
        "DELETE FROM audit_events WHERE workspace_id = :id",
        "DELETE FROM idempotency_keys WHERE workspace_id = :id",
        "DELETE FROM customers WHERE workspace_id = :id",
        "DELETE FROM memberships WHERE workspace_id = :id",
        "DELETE FROM sessions WHERE user_id = :uid",
        "DELETE FROM workspaces WHERE id = :id",
        "DELETE FROM users WHERE id = :uid",
    ):
        db.execute(text(stmt), {"id": workspace_id, "uid": user_id})
    db.commit()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_commit_creates_opening_invoice_and_unapplied_receipt(
    client: TestClient, db_session: Session
):
    db = db_session
    user = _seed_user(db, "owner-t310c@example.com")
    workspace = _seed_workspace(db, "T310C workspace")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace, email="client@example.com")
    cookie = _login(client, "owner-t310c@example.com")

    before = _financial_counts(db)
    sequence_before = workspace.next_invoice_seq

    preview = _preview(
        client,
        workspace.id,
        cookie,
        _csv(
            _receivable_row(reference="R-1", customer_ref=str(customer.id)),
            _credit_row(reference="C-1", customer_ref="client@example.com"),
        ),
    ).json()
    assert preview["eligible_rows"] == 2

    response = _commit(client, workspace.id, cookie, preview["batch_id"])
    body = response.json()

    assert response.status_code == 201
    assert body["status"] == "committed"
    assert body["committed_rows"] == 2
    assert body["duplicate_rows"] == 0
    assert body["conflict_rows"] == 0
    assert body["error_rows"] == 0
    assert len(body["invoice_ids"]) == 1
    assert len(body["receipt_ids"]) == 1

    # --- opening invoice -------------------------------------------------
    invoice = db.scalar(select(Invoice).where(Invoice.id == body["invoice_ids"][0]))
    assert invoice is not None
    assert invoice.is_opening_balance is True
    assert invoice.opening_balance_effective_date == date(2026, 1, 1)
    assert invoice.issue_date == date(2025, 12, 1)
    assert invoice.due_date == date(2026, 3, 1)
    assert invoice.total_minor == 100000
    assert invoice.subtotal_minor == 100000
    assert invoice.tax_total_minor == 0
    assert invoice.lifecycle_status == "issued"
    assert invoice.payment_status == "unpaid"
    assert invoice.currency_code == "INR"
    assert invoice.customer_id == customer.id
    assert invoice.invoice_number.startswith("OB-")
    assert invoice.financial_year == "2025-26"
    assert invoice.portal_token_hash is None
    assert invoice.pdf_storage_key is None

    lines = db.scalars(
        select(InvoiceLine).where(InvoiceLine.invoice_id == invoice.id)
    ).all()
    assert len(lines) == 1
    assert lines[0].line_total_minor == 100000
    assert lines[0].quantity_milli == 1000
    assert lines[0].unit_price_minor == 100000

    # --- opening receipt -------------------------------------------------
    receipt = db.scalar(select(Receipt).where(Receipt.id == body["receipt_ids"][0]))
    assert receipt is not None
    assert receipt.source_type == "opening_balance"
    assert receipt.receipt_date == date(2026, 1, 1)
    assert receipt.amount_minor == 25050
    assert receipt.status == "confirmed"
    assert receipt.customer_id == customer.id
    assert receipt.reference == "C-1"
    assert receipt.bank_transaction_id is None

    # The opening credit stays unapplied.
    assert (
        db.scalar(
            select(func.count())
            .select_from(PaymentAllocation)
            .where(PaymentAllocation.receipt_id == receipt.id)
        )
        == 0
    )

    # --- row links -------------------------------------------------------
    rows = _batch_rows(db, preview["batch_id"])
    assert [row.status for row in rows] == ["committed", "committed"]
    assert rows[0].invoice_id == invoice.id
    assert rows[0].receipt_id is None
    assert rows[1].receipt_id == receipt.id
    assert rows[1].invoice_id is None
    assert rows[0].effective_date == date(2026, 1, 1)
    assert rows[0].original_issue_date == date(2025, 12, 1)
    assert rows[0].original_due_date == date(2026, 3, 1)
    assert rows[0].amount_minor == 100000
    assert rows[0].source == SOURCE
    assert rows[0].source_row_reference == "R-1"

    # --- batch counts ----------------------------------------------------
    batch = _batch(db, preview["batch_id"])
    assert batch.status == "committed"
    assert batch.imported_rows == 2
    assert batch.eligible_rows == 0
    assert batch.duplicate_rows == 0
    assert batch.conflict_rows == 0
    assert batch.error_rows == 0
    assert batch.total_rows == 2

    # The regular invoice sequence is untouched by an opening-balance commit.
    assert workspace.next_invoice_seq == sequence_before

    # --- audit events ----------------------------------------------------
    events = db.scalars(
        select(AuditEvent).where(AuditEvent.workspace_id == workspace.id)
    ).all()
    assert len(events) == 2
    assert sorted(event.action for event in events) == [
        "opening_balance.invoice_committed",
        "opening_balance.receipt_committed",
    ]
    invoice_event = next(
        event for event in events if event.action == "opening_balance.invoice_committed"
    )
    payload = invoice_event.payload
    assert payload["batch_id"] == preview["batch_id"]
    assert payload["row_id"] == str(rows[0].id)
    assert payload["source"] == SOURCE
    assert payload["source_row_reference"] == "R-1"
    assert payload["effective_date"] == "2026-01-01"
    assert payload["amount_minor"] == 100000
    assert payload["target_record_id"] == str(invoice.id)

    after = _financial_counts(db)
    assert after["invoices"] == before["invoices"] + 1
    assert after["receipts"] == before["receipts"] + 1
    assert after["allocations"] == 0
    assert after["audit_events"] == before["audit_events"] + 2


def test_commit_replay_creates_no_additional_records(
    client: TestClient, db_session: Session
):
    db = db_session
    user = _seed_user(db, "owner-replay-t310c@example.com")
    workspace = _seed_workspace(db, "T310C replay")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-replay-t310c@example.com")

    preview = _preview(
        client,
        workspace.id,
        cookie,
        _csv(_receivable_row(customer_ref=str(customer.id))),
    ).json()

    first = _commit(client, workspace.id, cookie, preview["batch_id"])
    assert first.status_code == 201
    counts = _financial_counts(db)

    second = _commit(client, workspace.id, cookie, preview["batch_id"], expect_status=200)
    body = second.json()
    assert body["replayed"] is True
    assert body["committed_rows"] == 1
    assert body["invoice_ids"] == first.json()["invoice_ids"]
    assert _financial_counts(db) == counts

    # The same idempotency key returns the cached first response.
    keyed_first = _preview(
        client,
        workspace.id,
        cookie,
        _csv(_receivable_row(reference="R-2", customer_ref=str(customer.id))),
    ).json()
    keyed = _commit(
        client,
        workspace.id,
        cookie,
        keyed_first["batch_id"],
        headers={"Idempotency-Key": "t310c-key-1"},
    )
    assert keyed.status_code == 201
    counts = _financial_counts(db)
    keyed_replay = _commit(
        client,
        workspace.id,
        cookie,
        keyed_first["batch_id"],
        headers={"Idempotency-Key": "t310c-key-1"},
    )
    assert keyed_replay.status_code == 201
    assert keyed_replay.json() == keyed.json()
    assert _financial_counts(db) == counts


def test_overlapping_batch_becomes_duplicate_or_conflict(
    client: TestClient, db_session: Session
):
    db = db_session
    user = _seed_user(db, "owner-overlap-t310c@example.com")
    workspace = _seed_workspace(db, "T310C overlap")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-overlap-t310c@example.com")

    # Three different files that all carry the same source-row reference.
    first = _preview(
        client,
        workspace.id,
        cookie,
        _csv(
            _receivable_row(
                reference="R-1", customer_ref=str(customer.id), amount="1000.00"
            )
        ),
    ).json()
    identical = _preview(
        client,
        workspace.id,
        cookie,
        _csv(
            _receivable_row(
                reference="R-1", customer_ref=str(customer.id), amount="1000"
            )
        ),
    ).json()
    changed = _preview(
        client,
        workspace.id,
        cookie,
        _csv(
            _receivable_row(
                reference="R-1", customer_ref=str(customer.id), amount="1200.00"
            )
        ),
    ).json()
    assert len({first["batch_id"], identical["batch_id"], changed["batch_id"]}) == 3
    assert identical["eligible_rows"] == 1
    assert changed["eligible_rows"] == 1

    _commit(client, workspace.id, cookie, first["batch_id"])
    counts = _financial_counts(db)

    # The identical overlapping row is skipped as a duplicate.
    duplicate_body = _commit(
        client, workspace.id, cookie, identical["batch_id"]
    ).json()
    assert duplicate_body["committed_rows"] == 0
    assert duplicate_body["duplicate_rows"] == 1
    assert duplicate_body["conflict_rows"] == 0
    assert duplicate_body["invoice_ids"] == []
    assert _financial_counts(db) == counts
    duplicate_rows = _batch_rows(db, identical["batch_id"])
    assert duplicate_rows[0].status == "duplicate"

    # The changed overlapping row is rejected as a conflict.
    conflict_body = _commit(client, workspace.id, cookie, changed["batch_id"]).json()
    assert conflict_body["committed_rows"] == 0
    assert conflict_body["conflict_rows"] == 1
    assert conflict_body["duplicate_rows"] == 0
    assert conflict_body["invoice_ids"] == []
    assert _financial_counts(db) == counts
    conflict_rows = _batch_rows(db, changed["batch_id"])
    assert conflict_rows[0].status == "conflict"


def test_closed_period_rejects_commit_with_zero_writes(
    client: TestClient, db_session: Session
):
    db = db_session
    user = _seed_user(db, "owner-period-t310c@example.com")
    workspace = _seed_workspace(db, "T310C period")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-period-t310c@example.com")

    preview = _preview(
        client,
        workspace.id,
        cookie,
        _csv(
            _receivable_row(customer_ref=str(customer.id), effective_date="2026-01-01"),
            _credit_row(customer_ref=str(customer.id), effective_date="2026-01-01"),
        ),
    ).json()

    db.add(
        ClosedPeriod(
            workspace_id=workspace.id,
            period_ym="2026-01",
            status="closed",
            closed_at=datetime.now(timezone.utc),
            closed_by=user.id,
        )
    )
    db.flush()

    before = _financial_counts(db)
    response = _commit(
        client, workspace.id, cookie, preview["batch_id"], expect_status=422
    )
    detail = response.json()["detail"]
    assert detail["code"] == "PERIOD_CLOSED"
    assert "2026-01" in detail["periods"]

    assert _financial_counts(db) == before
    batch = _batch(db, preview["batch_id"])
    assert batch.status == "preview"
    assert batch.imported_rows == 0
    rows = _batch_rows(db, preview["batch_id"])
    assert [row.status for row in rows] == ["eligible", "eligible"]
    assert all(row.invoice_id is None and row.receipt_id is None for row in rows)


def test_forced_rollback_leaves_no_financial_records(
    client: TestClient, db_session: Session, monkeypatch
):
    db = db_session
    user = _seed_user(db, "owner-rollback-t310c@example.com")
    workspace = _seed_workspace(db, "T310C rollback")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-rollback-t310c@example.com")

    preview = _preview(
        client,
        workspace.id,
        cookie,
        _csv(
            _receivable_row(reference="R-1", customer_ref=str(customer.id)),
            _credit_row(reference="C-1", customer_ref=str(customer.id)),
        ),
    ).json()

    before = _financial_counts(db)
    real_audit = opening_balance_imports.record_audit_event
    calls = {"count": 0}

    def _explode(*args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 2:
            raise RuntimeError("forced rollback")
        return real_audit(*args, **kwargs)

    monkeypatch.setattr(opening_balance_imports, "record_audit_event", _explode)

    savepoint = db.begin_nested()
    with pytest.raises(RuntimeError):
        _commit(client, workspace.id, cookie, preview["batch_id"])
    savepoint.rollback()
    db.expire_all()

    assert calls["count"] == 2
    assert _financial_counts(db) == before
    batch = _batch(db, preview["batch_id"])
    assert batch.status == "preview"
    assert batch.imported_rows == 0
    rows = _batch_rows(db, preview["batch_id"])
    assert [row.status for row in rows] == ["eligible", "eligible"]
    assert all(row.invoice_id is None and row.receipt_id is None for row in rows)

    # The draft batch stays retryable once the failure is removed.
    monkeypatch.setattr(opening_balance_imports, "record_audit_event", real_audit)
    recovered = _commit(client, workspace.id, cookie, preview["batch_id"])
    assert recovered.status_code == 201
    assert recovered.json()["committed_rows"] == 2


def test_archived_customer_blocks_commit(
    client: TestClient, db_session: Session
):
    db = db_session
    user = _seed_user(db, "owner-archived-t310c@example.com")
    workspace = _seed_workspace(db, "T310C archived")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-archived-t310c@example.com")

    preview = _preview(
        client,
        workspace.id,
        cookie,
        _csv(_receivable_row(customer_ref=str(customer.id))),
    ).json()

    customer.is_archived = True
    db.flush()

    before = _financial_counts(db)
    response = _commit(
        client, workspace.id, cookie, preview["batch_id"], expect_status=422
    )
    detail = response.json()["detail"]
    assert detail["code"] == "CUSTOMER_NOT_ELIGIBLE"
    assert detail["rows"] == [1]
    assert _financial_counts(db) == before
    assert _batch(db, preview["batch_id"]).status == "preview"


def test_commit_guards_permission_origin_and_workspace(
    client: TestClient, db_session: Session
):
    db = db_session
    owner = _seed_user(db, "owner-guards-t310c@example.com")
    workspace = _seed_workspace(db, "T310C guards")
    _seed_membership(db, workspace, owner, role="owner")
    customer = _seed_customer(db, workspace)
    owner_cookie = _login(client, "owner-guards-t310c@example.com")

    preview = _preview(
        client,
        workspace.id,
        owner_cookie,
        _csv(_receivable_row(customer_ref=str(customer.id))),
    ).json()
    batch_id = preview["batch_id"]

    staff = _seed_user(db, "staff-guards-t310c@example.com")
    _seed_membership(db, workspace, staff, role="staff")
    staff_cookie = _login(client, "staff-guards-t310c@example.com")
    _commit(
        client, workspace.id, staff_cookie, batch_id, expect_status=403
    )

    auditor = _seed_user(db, "auditor-guards-t310c@example.com")
    _seed_membership(db, workspace, auditor, role="auditor")
    auditor_cookie = _login(client, "auditor-guards-t310c@example.com")
    _commit(
        client, workspace.id, auditor_cookie, batch_id, expect_status=403
    )

    _commit(
        client,
        workspace.id,
        owner_cookie,
        batch_id,
        headers={"Origin": "http://evil.example.com"},
        expect_status=403,
    )
    _commit(
        client,
        workspace.id,
        owner_cookie,
        batch_id,
        headers={"Origin": ""},
        expect_status=403,
    )

    # A batch of another workspace is not visible.
    other = _seed_user(db, "owner-other-t310c@example.com")
    other_workspace = _seed_workspace(db, "T310C other workspace")
    _seed_membership(db, other_workspace, other, role="owner")
    other_cookie = _login(client, "owner-other-t310c@example.com")
    _commit(
        client, other_workspace.id, other_cookie, batch_id, expect_status=404
    )

    # The guards above created no financial record.
    assert _financial_counts(db)["invoices"] == 0
    assert _financial_counts(db)["receipts"] == 0
    assert _financial_counts(db)["audit_events"] == 0
    assert _batch(db, batch_id).status == "preview"


def test_opening_invoice_has_no_portal_link_or_client_pdf(
    client: TestClient, db_session: Session
):
    db = db_session
    user = _seed_user(db, "owner-surfaces-t310c@example.com")
    workspace = _seed_workspace(db, "T310C surfaces")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-surfaces-t310c@example.com")

    preview = _preview(
        client,
        workspace.id,
        cookie,
        _csv(_receivable_row(customer_ref=str(customer.id))),
    ).json()
    body = _commit(client, workspace.id, cookie, preview["batch_id"]).json()
    invoice_id = body["invoice_ids"][0]

    link = client.post(
        f"/v1/workspaces/{workspace.id}/invoices/{invoice_id}/portal-link",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
    )
    assert link.status_code == 409, link.text
    assert "portal" in link.json()["detail"].lower()

    pdf = client.get(
        f"/v1/workspaces/{workspace.id}/invoices/{invoice_id}/pdf",
        cookies={SESSION_COOKIE_NAME: cookie},
    )
    assert pdf.status_code == 409, pdf.text
    assert "pdf" in pdf.json()["detail"].lower()

    invoice = db.scalar(select(Invoice).where(Invoice.id == invoice_id))
    assert invoice.portal_token_hash is None


def test_commit_idempotency_key_rejects_changed_payload(
    client: TestClient, db_session: Session
):
    db = db_session
    user = _seed_user(db, "owner-idem-t310c@example.com")
    workspace = _seed_workspace(db, "T310C idempotency")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-idem-t310c@example.com")

    first = _preview(
        client,
        workspace.id,
        cookie,
        _csv(_receivable_row(reference="R-1", customer_ref=str(customer.id))),
    ).json()
    second = _preview(
        client,
        workspace.id,
        cookie,
        _csv(_receivable_row(reference="R-2", customer_ref=str(customer.id))),
    ).json()

    _commit(
        client,
        workspace.id,
        cookie,
        first["batch_id"],
        headers={"Idempotency-Key": "t310c-shared-key"},
    )
    changed = _commit(
        client,
        workspace.id,
        cookie,
        second["batch_id"],
        headers={"Idempotency-Key": "t310c-shared-key"},
        expect_status=409,
    )
    assert "Idempotency-Key" in changed.json()["detail"]


def test_expired_idempotency_key_is_refreshed_instead_of_failing(
    client: TestClient, db_session: Session
):
    db = db_session
    user = _seed_user(db, "owner-expired-t310c@example.com")
    workspace = _seed_workspace(db, "T310C expired key")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-expired-t310c@example.com")

    first = _preview(
        client,
        workspace.id,
        cookie,
        _csv(_receivable_row(reference="R-1", customer_ref=str(customer.id))),
    ).json()
    _commit(
        client,
        workspace.id,
        cookie,
        first["batch_id"],
        headers={"Idempotency-Key": "t310c-expired-key"},
    )

    idem_row = db.scalar(
        select(IdempotencyKey).where(
            IdempotencyKey.workspace_id == workspace.id,
            IdempotencyKey.key == "t310c-expired-key",
        )
    )
    assert idem_row is not None
    idem_row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    db.flush()

    # The expired record is refreshed, not duplicated, and the new batch is
    # committed exactly once.
    second = _preview(
        client,
        workspace.id,
        cookie,
        _csv(_receivable_row(reference="R-2", customer_ref=str(customer.id))),
    ).json()
    response = _commit(
        client,
        workspace.id,
        cookie,
        second["batch_id"],
        headers={"Idempotency-Key": "t310c-expired-key"},
    )
    assert response.status_code == 201
    assert response.json()["committed_rows"] == 1

    idem_rows = db.scalars(
        select(IdempotencyKey).where(
            IdempotencyKey.workspace_id == workspace.id,
            IdempotencyKey.key == "t310c-expired-key",
        )
    ).all()
    assert len(idem_rows) == 1
    assert idem_rows[0].expires_at > datetime.now(timezone.utc)


def test_concurrent_commits_of_overlapping_batches_create_one_record():
    """Two batches carrying the same source-row reference are committed at
    the same time: the workspace lock serializes them and exactly one
    financial record is created."""
    engine = create_engine(settings.database_url, pool_pre_ping=True)
    ids = None
    try:
        with Session(engine) as db:
            assert tuple(
                db.execute(text("SELECT current_database(), current_user")).one()
            ) == ("invoice_tracker", "invoice_app")
            user = _seed_user(db, "owner-race-t310c@example.com")
            workspace = _seed_workspace(db, "T310C race")
            _seed_membership(db, workspace, user, role="owner")
            customer = _seed_customer(db, workspace)
            ids = (workspace.id, user.id)
            workspace_id = workspace.id
            customer_id = customer.id
            email = user.email
            db.commit()

        with TestClient(app) as browser:
            cookie = _login(browser, email)
            first = _preview(
                browser,
                workspace_id,
                cookie,
                _csv(
                    _receivable_row(
                        reference="R-1",
                        customer_ref=str(customer_id),
                        amount="1000.00",
                    )
                ),
            ).json()
            second = _preview(
                browser,
                workspace_id,
                cookie,
                _csv(
                    _receivable_row(
                        reference="R-1",
                        customer_ref=str(customer_id),
                        amount="1000",
                    )
                ),
            ).json()

        def _commit_batch(batch_id: str):
            with TestClient(app) as browser:
                cookie = _login(browser, email)
                return browser.post(
                    f"/v1/workspaces/{workspace_id}/opening-balance-imports/"
                    f"{batch_id}/commit",
                    cookies={SESSION_COOKIE_NAME: cookie},
                    headers=TRUSTED_ORIGIN,
                )

        with ThreadPoolExecutor(max_workers=2) as pool:
            one = pool.submit(_commit_batch, first["batch_id"])
            two = pool.submit(_commit_batch, second["batch_id"])
            responses = [one.result(), two.result()]

        assert all(response.status_code in (200, 201) for response in responses), [
            response.text for response in responses
        ]

        with Session(engine) as db:
            invoices = db.scalars(
                select(Invoice).where(Invoice.workspace_id == workspace_id)
            ).all()
            assert len(invoices) == 1
            assert invoices[0].is_opening_balance is True
            events = db.scalars(
                select(AuditEvent).where(
                    AuditEvent.workspace_id == workspace_id,
                    AuditEvent.action == "opening_balance.invoice_committed",
                )
            ).all()
            assert len(events) == 1
            committed_batches = db.scalars(
                select(OpeningBalanceImport).where(
                    OpeningBalanceImport.workspace_id == workspace_id,
                    OpeningBalanceImport.status == "committed",
                )
            ).all()
            # Both batches were processed; only one of them created a record.
            assert len(committed_batches) == 2
            assert sum(batch.imported_rows for batch in committed_batches) == 1
            assert sum(batch.duplicate_rows for batch in committed_batches) == 1
            assert sum(batch.conflict_rows for batch in committed_batches) == 0
    finally:
        if ids:
            with Session(engine) as db:
                _cleanup_committed(db, ids[0], ids[1])
        engine.dispose()
