"""T3.10-P: Opening-balance CSV preview, batch detail, and error CSV.

Covers the DEC-06 Option A preview contract (docs/13 §8.6) on the schema at
Alembic head t310a1b2c3d4e:

  - preview persists a draft batch and its rows and creates no invoice,
    receipt, allocation, balance change, or audit event;
  - row-level validation errors are preserved (mapping, customer identity,
    paise amounts, dates);
  - original_due_date after effective_date is accepted;
  - identical file replay returns the existing batch;
  - committed duplicates and changed-payload conflicts are classified;
  - a source-row reference that occurs more than once in one uploaded file
    makes every row in that group a conflict (no row stays eligible);
  - batch detail and the downloadable error CSV;
  - workspace isolation, permissions, and trusted-origin enforcement;
  - Idempotency-Key replay and changed-payload conflict.

Run against the disposable PostgreSQL database:

    DATABASE_URL=postgresql+psycopg2://invoice_app:<pw>@127.0.0.1:55439/invoice_tracker \
        python -m pytest tests/test_t310p_opening_balance_preview.py -v
"""

import json
import sys
import uuid
from datetime import date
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
from app.domain.opening_balance_import import NormalizedRow, canonical_hash
from app.main import app
from app.models.core import (
    AuditEvent,
    Customer,
    Invoice,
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


def _financial_counts(db: Session) -> dict[str, int]:
    return {
        "invoices": db.scalar(select(func.count()).select_from(Invoice)) or 0,
        "receipts": db.scalar(select(func.count()).select_from(Receipt)) or 0,
        "allocations": (
            db.scalar(select(func.count()).select_from(PaymentAllocation)) or 0
        ),
        "audit_events": db.scalar(select(func.count()).select_from(AuditEvent)) or 0,
    }


def _seed_committed_row(
    db: Session,
    workspace: Workspace,
    customer: Customer,
    uploaded_by: User,
    *,
    reference: str = "R-1",
    amount_minor: int = 100000,
    original_invoice_number: str = "INV-9",
    description: str = "Opening receivable",
) -> OpeningBalanceImportRow:
    """Insert a previously committed source row and its synthetic invoice."""
    invoice = Invoice(
        workspace_id=workspace.id,
        customer_id=customer.id,
        invoice_number=f"OB-{uuid.uuid4().hex[:8]}",
        lifecycle_status="issued",
        payment_status="unpaid",
        currency_code="INR",
        subtotal_minor=amount_minor,
        tax_total_minor=0,
        total_minor=amount_minor,
        issue_date=date(2025, 12, 1),
        due_date=date(2026, 3, 1),
        is_opening_balance=True,
        opening_balance_effective_date=date(2026, 1, 1),
        version=1,
    )
    db.add(invoice)
    batch = OpeningBalanceImport(
        workspace_id=workspace.id,
        source=SOURCE,
        filename="committed.csv",
        file_sha256=uuid.uuid4().hex + uuid.uuid4().hex[:32],
        storage_key=f"workspaces/{workspace.id}/opening-balance-imports/committed.csv",
        uploaded_by=uploaded_by.id,
        status="committed",
        total_rows=1,
        eligible_rows=1,
        imported_rows=1,
        duplicate_rows=0,
        conflict_rows=0,
        error_rows=0,
    )
    db.add(batch)
    db.flush()

    reference_row = NormalizedRow(
        row_index=1,
        source=SOURCE,
        source_row_reference=reference,
        row_type="opening_receivable",
        customer_id=customer.id,
        effective_date=date(2026, 1, 1),
        amount_minor=amount_minor,
        original_issue_date=date(2025, 12, 1),
        original_due_date=date(2026, 3, 1),
        original_invoice_number=original_invoice_number,
        description=description,
    )
    row = OpeningBalanceImportRow(
        workspace_id=workspace.id,
        batch_id=batch.id,
        row_index=1,
        source=SOURCE,
        source_row_reference=reference,
        row_type="opening_receivable",
        customer_id=customer.id,
        effective_date=date(2026, 1, 1),
        amount_minor=amount_minor,
        original_issue_date=date(2025, 12, 1),
        original_due_date=date(2026, 3, 1),
        original_invoice_number=original_invoice_number,
        description=description,
        canonical_payload_hash=canonical_hash(reference_row),
        status="committed",
        raw_values={"customer_ref": str(customer.id)},
        invoice_id=invoice.id,
    )
    db.add(row)
    db.flush()
    return row


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

def test_preview_persists_batch_and_rows_without_financial_writes(
    client: TestClient, db_session: Session
):
    db = db_session
    user = _seed_user(db, "owner-t310p@example.com")
    workspace = _seed_workspace(db, "T310P workspace")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace, email="client@example.com")
    cookie = _login(client, "owner-t310p@example.com")

    before = _financial_counts(db)
    response = _preview(
        client,
        workspace.id,
        cookie,
        _csv(
            _receivable_row(customer_ref=str(customer.id)),
            _credit_row(customer_ref="client@example.com"),
        ),
    )
    body = response.json()

    assert body["status"] == "preview"
    assert body["source"] == SOURCE
    assert body["total_rows"] == 2
    assert body["eligible_rows"] == 2
    assert body["error_rows"] == 0
    assert len(body["rows"]) == 2
    assert body["rows"][0]["amount_minor"] == 100000
    assert body["rows"][0]["amount_inr"] == "1000.00"
    assert body["rows"][1]["amount_minor"] == 25050
    assert body["rows"][1]["row_type"] == "opening_credit"

    batch = db.scalar(
        select(OpeningBalanceImport).where(
            OpeningBalanceImport.id == uuid.UUID(body["batch_id"])
        )
    )
    assert batch is not None
    assert batch.status == "preview"
    assert batch.file_sha256 == body["file_sha256"]
    assert batch.source == SOURCE

    stored = db.scalars(
        select(OpeningBalanceImportRow)
        .where(OpeningBalanceImportRow.batch_id == batch.id)
        .order_by(OpeningBalanceImportRow.row_index)
    ).all()
    assert [row.row_index for row in stored] == [1, 2]
    assert all(row.status == "eligible" for row in stored)
    assert stored[0].raw_values["customer_ref"] == str(customer.id)
    assert stored[0].canonical_payload_hash

    assert _financial_counts(db) == before


def test_preview_preserves_row_level_validation_errors(
    client: TestClient, db_session: Session
):
    db = db_session
    user = _seed_user(db, "owner-errors@example.com")
    workspace = _seed_workspace(db, "T310P errors")
    _seed_membership(db, workspace, user, role="accountant")
    customer = _seed_customer(db, workspace, email="client@example.com")
    cookie = _login(client, "owner-errors@example.com")

    response = _preview(
        client,
        workspace.id,
        cookie,
        _csv(
            _receivable_row(
                reference="R-BAD-AMOUNT",
                customer_ref=str(customer.id),
                amount="12.345",
            ),
            _receivable_row(
                reference="R-BAD-DATE",
                customer_ref=str(customer.id),
                effective_date="2026-13-01",
            ),
            _receivable_row(
                reference="R-BAD-ISSUE",
                customer_ref=str(customer.id),
                original_issue_date="2026-02-01",
            ),
            _receivable_row(
                reference="R-BAD-DUE",
                customer_ref=str(customer.id),
                original_issue_date="2026-02-01",
                original_due_date="2026-01-15",
            ),
            _receivable_row(reference="R-NO-CUSTOMER", customer_ref=""),
            _receivable_row(
                reference="R-UNKNOWN-CUSTOMER",
                customer_ref=str(uuid.uuid4()),
            ),
            _receivable_row(
                reference="R-BAD-TYPE",
                customer_ref=str(customer.id),
                row_type="receivable",
            ),
            _receivable_row(
                reference="R-ZERO",
                customer_ref=str(customer.id),
                amount="0",
            ),
        ),
    )
    body = response.json()
    rows = body["rows"]

    assert body["eligible_rows"] == 0
    assert body["error_rows"] == 8
    assert all(row["status"] == "invalid" for row in rows)

    errors = {row["source_row_reference"]: row["errors"] for row in rows}
    assert any("at most two decimal places" in message for message in errors["R-BAD-AMOUNT"])
    assert any("effective_date" in message for message in errors["R-BAD-DATE"])
    assert any(
        "original_issue_date must not be after effective_date" in message
        for message in errors["R-BAD-ISSUE"]
    )
    assert any(
        "original_due_date must not be before original_issue_date" in message
        for message in errors["R-BAD-DUE"]
    )
    assert any("customer_ref is required" in message for message in errors["R-NO-CUSTOMER"])
    assert any(
        "customer not found in workspace" in message
        for message in errors["R-UNKNOWN-CUSTOMER"]
    )
    assert any("row_type must be" in message for message in errors["R-BAD-TYPE"])
    assert any("greater than zero" in message for message in errors["R-ZERO"])

    stored = db.scalars(
        select(OpeningBalanceImportRow).where(
            OpeningBalanceImportRow.batch_id == uuid.UUID(body["batch_id"])
        )
    ).all()
    assert len(stored) == 8
    assert all(row.validation_errors for row in stored)
    invalid_row = next(row for row in stored if row.source_row_reference == "R-ZERO")
    assert invalid_row.amount_minor is None
    assert invalid_row.raw_values["amount"] == "0"


def test_ambiguous_customer_reference_is_invalid(
    client: TestClient, db_session: Session
):
    db = db_session
    user = _seed_user(db, "owner-ambiguous@example.com")
    workspace = _seed_workspace(db, "T310P ambiguous")
    _seed_membership(db, workspace, user, role="owner")
    _seed_customer(db, workspace, name="Client A", email="dup@example.com")
    _seed_customer(db, workspace, name="Client B", email="dup@example.com")
    cookie = _login(client, "owner-ambiguous@example.com")

    response = _preview(
        client,
        workspace.id,
        cookie,
        _csv(_receivable_row(customer_ref="dup@example.com")),
    )
    body = response.json()
    assert body["eligible_rows"] == 0
    assert body["error_rows"] == 1
    assert any(
        "ambiguous" in message for message in body["rows"][0]["errors"]
    )


def test_preview_accepts_original_due_date_after_effective_date(
    client: TestClient, db_session: Session
):
    db = db_session
    user = _seed_user(db, "owner-dates@example.com")
    workspace = _seed_workspace(db, "T310P dates")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-dates@example.com")

    response = _preview(
        client,
        workspace.id,
        cookie,
        _csv(
            _receivable_row(
                customer_ref=str(customer.id),
                effective_date="2026-01-01",
                original_issue_date="2025-12-01",
                original_due_date="2026-06-30",
            )
        ),
    )
    body = response.json()
    assert body["eligible_rows"] == 1
    assert body["rows"][0]["status"] == "eligible"
    assert body["rows"][0]["original_due_date"] == "2026-06-30"


def test_identical_file_replay_returns_existing_batch(
    client: TestClient, db_session: Session
):
    db = db_session
    user = _seed_user(db, "owner-replay@example.com")
    workspace = _seed_workspace(db, "T310P replay")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-replay@example.com")

    csv_content = _csv(_receivable_row(customer_ref=str(customer.id)))
    first = _preview(client, workspace.id, cookie, csv_content)
    second = _preview(client, workspace.id, cookie, csv_content, expect_status=200)

    first_body = first.json()
    second_body = second.json()
    assert second_body["batch_id"] == first_body["batch_id"]
    assert second_body["replayed"] is True
    assert second_body["status"] == "preview"

    batches = db.scalars(
        select(OpeningBalanceImport).where(
            OpeningBalanceImport.workspace_id == workspace.id
        )
    ).all()
    assert len(batches) == 1
    rows = db.scalars(
        select(OpeningBalanceImportRow).where(
            OpeningBalanceImportRow.batch_id == batches[0].id
        )
    ).all()
    assert len(rows) == 1


def test_committed_duplicate_and_changed_payload_conflict(
    client: TestClient, db_session: Session
):
    db = db_session
    user = _seed_user(db, "owner-classify@example.com")
    workspace = _seed_workspace(db, "T310P classify")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-classify@example.com")

    _seed_committed_row(
        db, workspace, customer, user, reference="R-1", amount_minor=100000
    )

    identical = _preview(
        client,
        workspace.id,
        cookie,
        _csv(_receivable_row(reference="R-1", customer_ref=str(customer.id))),
    ).json()
    assert identical["rows"][0]["status"] == "duplicate"
    assert identical["duplicate_rows"] == 1
    assert identical["eligible_rows"] == 0
    assert any("duplicate" in message for message in identical["rows"][0]["errors"])

    changed = _preview(
        client,
        workspace.id,
        cookie,
        _csv(
            _receivable_row(
                reference="R-1", customer_ref=str(customer.id), amount="1500.00"
            )
        ),
    ).json()
    assert changed["rows"][0]["status"] == "conflict"
    assert changed["conflict_rows"] == 1
    assert changed["eligible_rows"] == 0
    assert any("conflict" in message for message in changed["rows"][0]["errors"])


def test_duplicate_references_within_uploaded_file(
    client: TestClient, db_session: Session
):
    db = db_session
    user = _seed_user(db, "owner-intrafile@example.com")
    workspace = _seed_workspace(db, "T310P intra-file")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-intrafile@example.com")

    identical = _preview(
        client,
        workspace.id,
        cookie,
        _csv(
            _receivable_row(reference="R-2", customer_ref=str(customer.id)),
            _receivable_row(reference="R-2", customer_ref=str(customer.id)),
        ),
    ).json()
    assert [row["status"] for row in identical["rows"]] == ["conflict", "conflict"]
    assert identical["eligible_rows"] == 0
    assert identical["conflict_rows"] == 2
    assert identical["duplicate_rows"] == 0
    for row in identical["rows"]:
        assert any(
            "repeated source-row reference within this file" in message
            for message in row["errors"]
        )

    conflicting = _preview(
        client,
        workspace.id,
        cookie,
        _csv(
            _receivable_row(
                reference="R-3", customer_ref=str(customer.id), amount="1000.00"
            ),
            _receivable_row(
                reference="R-3", customer_ref=str(customer.id), amount="1200.00"
            ),
        ),
    ).json()
    assert [row["status"] for row in conflicting["rows"]] == ["conflict", "conflict"]
    assert conflicting["eligible_rows"] == 0
    assert conflicting["conflict_rows"] == 2


def test_repeated_reference_with_invalid_occurrence_is_not_eligible(
    client: TestClient, db_session: Session
):
    db = db_session
    user = _seed_user(db, "owner-intrafile-invalid@example.com")
    workspace = _seed_workspace(db, "T310P intra-file invalid")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-intrafile-invalid@example.com")

    body = _preview(
        client,
        workspace.id,
        cookie,
        _csv(
            _receivable_row(reference="R-4", customer_ref=str(customer.id)),
            _receivable_row(
                reference="R-4", customer_ref=str(customer.id), amount="abc"
            ),
        ),
    ).json()
    assert [row["status"] for row in body["rows"]] == ["conflict", "invalid"]
    assert body["eligible_rows"] == 0
    assert body["conflict_rows"] == 1
    assert body["error_rows"] == 1


def test_repeated_reference_matching_committed_row_is_not_eligible(
    client: TestClient, db_session: Session
):
    db = db_session
    user = _seed_user(db, "owner-intrafile-committed@example.com")
    workspace = _seed_workspace(db, "T310P intra-file committed")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-intrafile-committed@example.com")

    _seed_committed_row(
        db, workspace, customer, user, reference="R-5", amount_minor=100000
    )

    body = _preview(
        client,
        workspace.id,
        cookie,
        _csv(
            _receivable_row(reference="R-5", customer_ref=str(customer.id)),
            _receivable_row(reference="R-5", customer_ref=str(customer.id)),
        ),
    ).json()
    assert [row["status"] for row in body["rows"]] == ["conflict", "conflict"]
    assert body["eligible_rows"] == 0
    assert body["conflict_rows"] == 2
    assert any(
        "already committed" in message for message in body["rows"][0]["errors"]
    )


def test_batch_detail_and_error_csv(client: TestClient, db_session: Session):
    db = db_session
    user = _seed_user(db, "owner-detail@example.com")
    workspace = _seed_workspace(db, "T310P detail")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-detail@example.com")

    preview = _preview(
        client,
        workspace.id,
        cookie,
        _csv(
            _receivable_row(customer_ref=str(customer.id)),
            _receivable_row(
                reference="R-BAD", customer_ref=str(customer.id), amount="abc"
            ),
        ),
    ).json()
    batch_id = preview["batch_id"]

    detail = client.get(
        f"/v1/workspaces/{workspace.id}/opening-balance-imports/{batch_id}",
        cookies={SESSION_COOKIE_NAME: cookie},
    )
    assert detail.status_code == 200, detail.text
    detail_body = detail.json()
    assert detail_body["batch_id"] == batch_id
    assert detail_body["total_rows"] == 2
    assert detail_body["eligible_rows"] == 1
    assert detail_body["error_rows"] == 1
    assert len(detail_body["rows"]) == 2

    csv_response = client.get(
        f"/v1/workspaces/{workspace.id}/opening-balance-imports/{batch_id}/error-csv",
        cookies={SESSION_COOKIE_NAME: cookie},
    )
    assert csv_response.status_code == 200, csv_response.text
    assert csv_response.headers["content-type"].startswith("text/csv")
    assert "attachment" in csv_response.headers["content-disposition"]
    lines = csv_response.text.strip().splitlines()
    assert lines[0].startswith("row_index,status,source")
    assert len(lines) == 2
    assert "R-BAD" in lines[1]
    assert "invalid" in lines[1]
    assert "R-1" not in csv_response.text


def test_cross_workspace_batch_detail_is_not_found(
    client: TestClient, db_session: Session
):
    db = db_session
    owner = _seed_user(db, "owner-ws1@example.com")
    workspace_one = _seed_workspace(db, "T310P ws one")
    _seed_membership(db, workspace_one, owner, role="owner")
    customer = _seed_customer(db, workspace_one)
    cookie_one = _login(client, "owner-ws1@example.com")

    preview = _preview(
        client,
        workspace_one.id,
        cookie_one,
        _csv(_receivable_row(customer_ref=str(customer.id))),
    ).json()

    other = _seed_user(db, "owner-ws2@example.com")
    workspace_two = _seed_workspace(db, "T310P ws two")
    _seed_membership(db, workspace_two, other, role="owner")
    cookie_two = _login(client, "owner-ws2@example.com")

    response = client.get(
        f"/v1/workspaces/{workspace_two.id}/opening-balance-imports/{preview['batch_id']}",
        cookies={SESSION_COOKIE_NAME: cookie_two},
    )
    assert response.status_code == 404, response.text


def test_permission_and_trusted_origin_guards(
    client: TestClient, db_session: Session
):
    db = db_session
    owner = _seed_user(db, "owner-guards@example.com")
    workspace = _seed_workspace(db, "T310P guards")
    _seed_membership(db, workspace, owner, role="owner")
    customer = _seed_customer(db, workspace)
    owner_cookie = _login(client, "owner-guards@example.com")

    csv_content = _csv(_receivable_row(customer_ref=str(customer.id)))

    staff = _seed_user(db, "staff-guards@example.com")
    _seed_membership(db, workspace, staff, role="staff")
    staff_cookie = _login(client, "staff-guards@example.com")
    _preview(
        client,
        workspace.id,
        staff_cookie,
        csv_content,
        expect_status=403,
    )

    auditor = _seed_user(db, "auditor-guards@example.com")
    _seed_membership(db, workspace, auditor, role="auditor")
    auditor_cookie = _login(client, "auditor-guards@example.com")
    _preview(
        client,
        workspace.id,
        auditor_cookie,
        csv_content,
        expect_status=403,
    )

    _preview(
        client,
        workspace.id,
        owner_cookie,
        csv_content,
        headers={"Origin": "http://evil.example.com"},
        expect_status=403,
    )
    _preview(
        client,
        workspace.id,
        owner_cookie,
        csv_content,
        headers={"Origin": ""},
        expect_status=403,
    )


def test_mapping_validation_errors(client: TestClient, db_session: Session):
    db = db_session
    user = _seed_user(db, "owner-mapping@example.com")
    workspace = _seed_workspace(db, "T310P mapping")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-mapping@example.com")

    csv_content = _csv(_receivable_row(customer_ref=str(customer.id)))

    missing = {key: value for key, value in MAPPING.items() if key != "amount"}
    _preview(
        client,
        workspace.id,
        cookie,
        csv_content,
        mapping=missing,
        expect_status=422,
    )

    unknown = {**MAPPING, "unexpected": "description"}
    _preview(
        client,
        workspace.id,
        cookie,
        csv_content,
        mapping=unknown,
        expect_status=422,
    )

    wrong_header = {**MAPPING, "amount": "not_a_column"}
    _preview(
        client,
        workspace.id,
        cookie,
        csv_content,
        mapping=wrong_header,
        expect_status=422,
    )


def test_idempotency_key_replay_and_conflict(
    client: TestClient, db_session: Session
):
    db = db_session
    user = _seed_user(db, "owner-idem@example.com")
    workspace = _seed_workspace(db, "T310P idempotency")
    _seed_membership(db, workspace, user, role="owner")
    customer = _seed_customer(db, workspace)
    cookie = _login(client, "owner-idem@example.com")

    csv_content = _csv(_receivable_row(customer_ref=str(customer.id)))
    first = _preview(
        client,
        workspace.id,
        cookie,
        csv_content,
        headers={"Idempotency-Key": "t310p-key-1"},
    )
    second = _preview(
        client,
        workspace.id,
        cookie,
        csv_content,
        headers={"Idempotency-Key": "t310p-key-1"},
    )
    assert first.json()["batch_id"] == second.json()["batch_id"]

    batches = db.scalars(
        select(OpeningBalanceImport).where(
            OpeningBalanceImport.workspace_id == workspace.id
        )
    ).all()
    assert len(batches) == 1

    changed = _preview(
        client,
        workspace.id,
        cookie,
        _csv(_receivable_row(customer_ref=str(customer.id), amount="2000.00")),
        headers={"Idempotency-Key": "t310p-key-1"},
        expect_status=409,
    )
    assert "Idempotency-Key" in changed.json()["detail"]
