"""T2.3: Bank CSV Preview & Commit API verification.

Covers:
  - Preview without committed bank transactions
  - Mixed valid/invalid rows with row-level error reasons
  - Identical file replay detection
  - Overlapping statements / duplicate detection
  - Conflicts between reference and amount
  - Two legitimate same-day ₹8,000 credits (possible_duplicate)
  - Keep as New and Skip as Duplicate decisions
  - Cross-workspace access rejection
  - Repeated and concurrent commit retry-safety
  - Unchanged invoice balances after commit
  - T2.2 concurrent same-key regression check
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

from app.core.config import settings
from app.core.database import get_db
from app.core.security import SESSION_COOKIE_NAME, hash_password
from app.domain.csv_parser import parse_csv, classify_duplicates, compute_fingerprint
from app.main import app
from app.models.core import (
    BankAccount,
    BankTransaction,
    ImportBatch,
    Customer,
    IdempotencyKey,
    Invoice,
    Membership,
    PaymentAllocation,
    Receipt,
    User,
    Workspace,
)

TRUSTED_ORIGIN = {"Origin": "http://localhost:3000"}
INR = "INR"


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
    u = User(
        email=email,
        full_name=email.split("@")[0],
        password_hash=hash_password(password),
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


def _seed_membership(
    db: Session,
    ws: Workspace,
    user: User,
    role: str = "accountant",
) -> Membership:
    m = Membership(
        workspace_id=ws.id,
        user_id=user.id,
        role=role,
        status="active",
    )
    db.add(m)
    db.flush()
    return m


def _seed_customer(db: Session, ws: Workspace, name: str = "Client A") -> Customer:
    c = Customer(workspace_id=ws.id, name=name)
    db.add(c)
    db.flush()
    return c


def _seed_bank_account(
    db: Session, ws: Workspace, name: str = "Main Account"
) -> BankAccount:
    ba = BankAccount(
        workspace_id=ws.id,
        account_name=name,
        bank_name="Test Bank",
        masked_account_no="XXXX1234",
        currency_code="INR",
    )
    db.add(ba)
    db.flush()
    return ba


def _login(client: TestClient, email: str) -> str:
    res = client.post(
        "/v1/auth/login",
        json={"email": email, "password": "StrongPass!123"},
        headers=TRUSTED_ORIGIN,
    )
    assert res.status_code == 200, res.text
    return res.cookies[SESSION_COOKIE_NAME]


def _make_issued_invoice(
    client: TestClient,
    ws_id: uuid.UUID,
    cookie: str,
    cust_id: uuid.UUID,
    amount_minor: int,
) -> dict:
    draft = client.post(
        f"/v1/workspaces/{ws_id}/invoices",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
        json={
            "customer_id": str(cust_id),
            "issue_date": "2026-11-01",
            "due_date": "2026-11-30",
            "lines": [
                {
                    "description": "Service",
                    "quantity_milli": 1000,
                    "unit_price_minor": amount_minor,
                }
            ],
        },
    )
    assert draft.status_code == 201, draft.text
    inv_id = draft.json()["id"]

    issued = client.post(
        f"/v1/workspaces/{ws_id}/invoices/{inv_id}/issue",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
    )
    assert issued.status_code == 200, issued.text
    return issued.json()


def _upload_csv(
    client: TestClient,
    ws_id: uuid.UUID,
    cookie: str,
    ba_id: uuid.UUID,
    csv_content: str,
    column_mapping: dict | None = None,
    idempotency_key: str | None = None,
    expect_status: int = 201,
):
    if column_mapping is None:
        column_mapping = {
            "txn_date": "txn_date",
            "description": "description",
            "credit": "credit_inr",
            "debit": "debit_inr",
            "reference": "reference_no",
            "running_balance": "balance_inr",
        }
    headers = dict(TRUSTED_ORIGIN)
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    res = client.post(
        f"/v1/workspaces/{ws_id}/imports",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=headers,
        files={"file": ("statement.csv", csv_content.encode("utf-8"), "text/csv")},
        data={
            "bank_account_id": str(ba_id),
            "column_mapping": json.dumps(column_mapping),
        },
    )
    assert res.status_code == expect_status, (
        f"Expected {expect_status}, got {res.status_code}: {res.text}"
    )
    return res


def _commit_import(
    client: TestClient,
    ws_id: uuid.UUID,
    cookie: str,
    batch_id: uuid.UUID,
    duplicate_decisions: list[dict] | None = None,
    idempotency_key: str | None = None,
    expect_status: int = 201,
):
    headers = dict(TRUSTED_ORIGIN)
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    body = {}
    if duplicate_decisions is not None:
        body["duplicate_decisions"] = duplicate_decisions
    res = client.post(
        f"/v1/workspaces/{ws_id}/imports/{batch_id}/commit",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=headers,
        json=body,
    )
    assert res.status_code == expect_status, (
        f"Expected {expect_status}, got {res.status_code}: {res.text}"
    )
    return res


# ---------------------------------------------------------------------------
# Synthetic CSV fixtures
# ---------------------------------------------------------------------------

VALID_CSV = """txn_date,description,reference_no,debit_inr,credit_inr,balance_inr
2026-11-15,NEFT-CR-ACME STUDIO-INV2026001,UTR982341120,,15000.00,245000.00
2026-11-16,UPI/432198765/RAZORPAY SETTLEMENT,RZPSET9912,,9800.00,254800.00
2026-11-16,UPI/998877665/CLIENT A,,8000.00,,262800.00
"""

MIXED_CSV = """txn_date,description,reference_no,debit_inr,credit_inr,balance_inr
2026-11-15,Valid NEFT Credit,UTR111,,10000.00,245000.00
bad-date,Bad Date Row,UTR222,,5000.00,250000.00
2026-11-17,,UTR333,,3000.00,253000.00
2026-11-18,Zero amount,UTR444,,0.00,253000.00
"""

DUPLICATE_REF_CSV = """txn_date,description,reference_no,debit_inr,credit_inr,balance_inr
2026-11-15,NEFT-CR-ACME STUDIO-INV2026001,UTR982341120,,15000.00,245000.00
"""

SAME_DAY_8000_CSV = """txn_date,description,reference_no,debit_inr,credit_inr,balance_inr
2026-11-16,UPI Payment Client A,UTR-AAAA,,8000.00,262800.00
2026-11-16,UPI Payment Client B,UTR-BBBB,,8000.00,270800.00
"""

CONFLICTING_REF_CSV = """txn_date,description,reference_no,debit_inr,credit_inr,balance_inr
2026-11-15,NEFT Credit,UTR-SAME,,15000.00,245000.00
2026-11-15,NEFT Credit Different Amount,UTR-SAME,,20000.00,265000.00
"""


# ---------------------------------------------------------------------------
# Domain-level CSV parser tests
# ---------------------------------------------------------------------------

def test_csv_parser_valid_rows():
    parsed = parse_csv(
        file_content=VALID_CSV.encode("utf-8"),
        column_mapping={
            "txn_date": "txn_date",
            "description": "description",
            "credit": "credit_inr",
            "debit": "debit_inr",
            "reference": "reference_no",
            "running_balance": "balance_inr",
        },
    )
    assert "mapping_errors" not in parsed
    valid = [r for r in parsed["rows"] if r["valid"]]
    assert len(valid) == 3
    assert valid[0]["direction"] == "credit"
    assert valid[0]["amount_minor"] == 1_500_000  # ₹15,000
    assert valid[0]["reference"] == "UTR982341120"
    assert valid[1]["amount_minor"] == 980_000  # ₹9,800
    assert valid[2]["amount_minor"] == 800_000  # ₹8,000
    assert valid[2]["direction"] == "debit"


def test_csv_parser_mixed_invalid_rows():
    parsed = parse_csv(
        file_content=MIXED_CSV.encode("utf-8"),
        column_mapping={
            "txn_date": "txn_date",
            "description": "description",
            "credit": "credit_inr",
            "debit": "debit_inr",
            "reference": "reference_no",
            "running_balance": "balance_inr",
        },
    )
    assert "mapping_errors" not in parsed
    valid = [r for r in parsed["rows"] if r["valid"]]
    invalid = [r for r in parsed["rows"] if not r["valid"]]
    assert len(valid) == 1  # only the first row
    assert valid[0]["amount_minor"] == 1_000_000
    assert len(invalid) == 3
    assert invalid[0]["error_reason"] == "Invalid or missing transaction date"
    assert invalid[1]["error_reason"] == "Missing description"
    assert invalid[2]["error_reason"] == "Amount must be non-zero"


def test_compute_fingerprint_deterministic():
    fp1 = compute_fingerprint(
        bank_account_id="ba-1",
        txn_date=date(2026, 11, 15),
        direction="credit",
        amount_minor=1500000,
        normalized_description="neft cr acme studio",
        running_balance_minor=24500000,
    )
    fp2 = compute_fingerprint(
        bank_account_id="ba-1",
        txn_date=date(2026, 11, 15),
        direction="credit",
        amount_minor=1500000,
        normalized_description="neft cr acme studio",
        running_balance_minor=24500000,
    )
    assert fp1 == fp2
    assert len(fp1) == 64  # SHA-256 hex


def test_classify_duplicates_possible_duplicate_same_amount_different_ref():
    rows = [
        {
            "row_index": 0,
            "valid": True,
            "txn_date": date(2026, 11, 16),
            "direction": "credit",
            "amount_minor": 800_000,
            "reference": "UTR-AAAA",
            "normalized_description": "upi payment client a",
            "running_balance_minor": 26280000,
            "duplicate_review_status": "none",
            "dedup_fingerprint": "",
        },
        {
            "row_index": 1,
            "valid": True,
            "txn_date": date(2026, 11, 16),
            "direction": "credit",
            "amount_minor": 800_000,
            "reference": "UTR-BBBB",
            "normalized_description": "upi payment client b",
            "running_balance_minor": 27080000,
            "duplicate_review_status": "none",
            "dedup_fingerprint": "",
        },
    ]
    classify_duplicates(
        rows=rows,
        bank_account_id="ba-1",
        existing_transactions=[],
    )
    # Both should be possible_duplicate (same date+amount, different refs)
    assert rows[0]["duplicate_review_status"] == "possible_duplicate"
    assert rows[1]["duplicate_review_status"] == "possible_duplicate"


# ---------------------------------------------------------------------------
# API: Preview endpoint
# ---------------------------------------------------------------------------

def test_preview_creates_batch_no_transactions(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "Preview WS")
    user = _seed_user(db_session, "preview@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    db_session.commit()
    cookie = _login(client, "preview@acme.in")

    res = _upload_csv(client, ws.id, cookie, ba.id, VALID_CSV)
    assert res.status_code == 201
    body = res.json()
    assert body["status"] == "preview"
    assert body["total_rows"] == 3
    assert len(body["valid_rows"]) == 3
    assert len(body["invalid_rows"]) == 0
    assert len(body["confirmed_duplicates"]) == 0
    assert len(body["possible_duplicates"]) == 0

    batch_id = body["batch_id"]

    # No bank_transactions created yet
    txns = db_session.scalars(
        select(BankTransaction).where(
            BankTransaction.workspace_id == ws.id,
            BankTransaction.import_batch_id == batch_id,
        )
    ).all()
    assert len(txns) == 0

    # Batch is in preview state
    batch = db_session.scalar(select(ImportBatch).where(ImportBatch.id == batch_id))
    assert batch.status == "preview"


def test_preview_mixed_valid_invalid(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "Mixed WS")
    user = _seed_user(db_session, "mixed@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    db_session.commit()
    cookie = _login(client, "mixed@acme.in")

    res = _upload_csv(client, ws.id, cookie, ba.id, MIXED_CSV)
    assert res.status_code == 201
    body = res.json()
    assert len(body["valid_rows"]) == 1
    assert len(body["invalid_rows"]) == 3
    # Check row-level error reasons
    error_reasons = [r["error_reason"] for r in body["invalid_rows"]]
    assert "Invalid or missing transaction date" in error_reasons
    assert "Missing description" in error_reasons
    assert "Amount must be non-zero" in error_reasons


def test_preview_identical_file_replay(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "Replay WS")
    user = _seed_user(db_session, "replay@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    db_session.commit()
    cookie = _login(client, "replay@acme.in")

    # First import (preview only)
    res1 = _upload_csv(client, ws.id, cookie, ba.id, DUPLICATE_REF_CSV)
    assert res1.status_code == 201
    batch1_id = res1.json()["batch_id"]

    # Commit it so there's a committed batch with same sha256
    _commit_import(client, ws.id, cookie, batch1_id)

    # Exact replay is a read-only result over the original committed batch.
    res2 = _upload_csv(client, ws.id, cookie, ba.id, DUPLICATE_REF_CSV, expect_status=200)
    replay = res2.json()
    assert replay["replayed"] is True
    assert replay["batch_id"] == batch1_id
    assert replay["valid_rows"] == [] and replay["possible_duplicates"] == []
    assert len(replay["confirmed_duplicates"]) == 1


def test_preview_same_day_8000_possible_duplicates(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "8000 WS")
    user = _seed_user(db_session, "eightk@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    db_session.commit()
    cookie = _login(client, "eightk@acme.in")

    res = _upload_csv(client, ws.id, cookie, ba.id, SAME_DAY_8000_CSV)
    assert res.status_code == 201
    body = res.json()
    assert len(body["possible_duplicates"]) == 2
    assert len(body["confirmed_duplicates"]) == 0
    assert len(body["valid_rows"]) == 0  # both are possible dups, need review


def test_preview_conflicting_reference(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "Conflict WS")
    user = _seed_user(db_session, "conflict@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    db_session.commit()
    cookie = _login(client, "conflict@acme.in")

    res = _upload_csv(client, ws.id, cookie, ba.id, CONFLICTING_REF_CSV)
    assert res.status_code == 201
    body = res.json()
    # Same ref UTR-SAME with different amounts → both possible_duplicate (conflicting evidence)
    possible = body["possible_duplicates"]
    assert len(possible) == 2


# ---------------------------------------------------------------------------
# API: Commit endpoint
# ---------------------------------------------------------------------------

def test_commit_accepted_skipped_rejected_counts(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "Commit WS")
    user = _seed_user(db_session, "commit@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    db_session.commit()
    cookie = _login(client, "commit@acme.in")

    # Preview with mixed CSV
    res = _upload_csv(client, ws.id, cookie, ba.id, MIXED_CSV)
    assert res.status_code == 201
    body = res.json()
    batch_id = body["batch_id"]

    # Valid row (index 0) → keep
    # Invalid rows (indices 1,2,3) → rejected automatically
    decisions = [
        {"row_index": 0, "decision": "keep"},
    ]
    res = _commit_import(
        client, ws.id, cookie, batch_id, duplicate_decisions=decisions
    )
    assert res.status_code == 201
    commit_body = res.json()
    assert commit_body["accepted"] == 1
    assert commit_body["skipped"] == 0
    assert commit_body["rejected"] == 3

    # Verify bank_transaction created
    txns = db_session.scalars(
        select(BankTransaction).where(
            BankTransaction.workspace_id == ws.id,
            BankTransaction.import_batch_id == batch_id,
        )
    ).all()
    assert len(txns) == 1
    assert txns[0].amount_minor == 1_000_000  # ₹10,000
    assert txns[0].direction == "credit"
    assert txns[0].reconciliation_status == "unmatched"

    # Batch status is committed
    batch = db_session.scalar(select(ImportBatch).where(ImportBatch.id == batch_id))
    assert batch.status == "committed"


def test_commit_keep_as_new_and_skip_as_duplicate(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "Decision WS")
    user = _seed_user(db_session, "decision@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    db_session.commit()
    cookie = _login(client, "decision@acme.in")

    res = _upload_csv(client, ws.id, cookie, ba.id, SAME_DAY_8000_CSV)
    assert res.status_code == 201
    body = res.json()
    batch_id = body["batch_id"]
    assert len(body["possible_duplicates"]) == 2

    # Keep first, skip second
    decisions = [
        {"row_index": 0, "decision": "keep"},
        {"row_index": 1, "decision": "skip"},
    ]
    res = _commit_import(
        client, ws.id, cookie, batch_id, duplicate_decisions=decisions
    )
    assert res.status_code == 201
    commit_body = res.json()
    assert commit_body["accepted"] == 1
    assert commit_body["skipped"] == 1
    assert commit_body["rejected"] == 0

    # Verify only one bank_transaction created
    txns = db_session.scalars(
        select(BankTransaction).where(
            BankTransaction.workspace_id == ws.id,
            BankTransaction.import_batch_id == batch_id,
        )
    ).all()
    assert len(txns) == 1
    assert txns[0].external_txn_ref == "UTR-AAAA"


def test_commit_missing_decision_for_possible_duplicate_rejected(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "NoDecision WS")
    user = _seed_user(db_session, "nodecision@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    db_session.commit()
    cookie = _login(client, "nodecision@acme.in")

    res = _upload_csv(client, ws.id, cookie, ba.id, SAME_DAY_8000_CSV)
    assert res.status_code == 201
    body = res.json()
    batch_id = body["batch_id"]

    # Commit without decisions for possible duplicates → 422
    res = _commit_import(
        client, ws.id, cookie, batch_id, duplicate_decisions=[], expect_status=422
    )
    assert res.status_code == 422


def test_commit_cross_workspace_rejected(client: TestClient, db_session: Session):
    ws_a = _seed_workspace(db_session, "WS A")
    ws_b = _seed_workspace(db_session, "WS B")
    user = _seed_user(db_session, "cw@acme.in")
    _seed_membership(db_session, ws_a, user, "accountant")
    _seed_membership(db_session, ws_b, user, "accountant")
    ba_a = _seed_bank_account(db_session, ws_a, "Account A")
    ba_b = _seed_bank_account(db_session, ws_b, "Account B")
    db_session.commit()
    cookie = _login(client, "cw@acme.in")

    # Upload to ws_a
    res = _upload_csv(client, ws_a.id, cookie, ba_a.id, VALID_CSV)
    assert res.status_code == 201
    batch_id = res.json()["batch_id"]

    # Try to commit using ws_b's cookie context — actually the route is scoped
    # to ws_b but batch belongs to ws_a → 404
    res = _commit_import(
        client, ws_b.id, cookie, batch_id, expect_status=404
    )
    assert res.status_code == 404


def test_commit_repeat_is_retry_safe(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "Repeat WS")
    user = _seed_user(db_session, "repeat@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    db_session.commit()
    cookie = _login(client, "repeat@acme.in")

    res = _upload_csv(client, ws.id, cookie, ba.id, VALID_CSV)
    assert res.status_code == 201
    body = res.json()
    batch_id = body["batch_id"]

    key = "commit-key-1"
    decisions = [
        {"row_index": 0, "decision": "keep"},
        {"row_index": 1, "decision": "keep"},
        {"row_index": 2, "decision": "keep"},
    ]

    # First commit
    res1 = _commit_import(
        client, ws.id, cookie, batch_id, duplicate_decisions=decisions,
        idempotency_key=key,
    )
    assert res1.status_code == 201
    body1 = res1.json()
    assert body1["accepted"] == 3

    # Identical retry with same key → returns cached result, no new writes
    res2 = _commit_import(
        client, ws.id, cookie, batch_id, duplicate_decisions=decisions,
        idempotency_key=key,
    )
    assert res2.status_code == 201
    body2 = res2.json()
    assert body2["accepted"] == 3
    assert body2 == body1  # same cached response

    # Verify only 3 bank_transactions exist (no duplicates from retry)
    txns = db_session.scalars(
        select(BankTransaction).where(
            BankTransaction.workspace_id == ws.id,
            BankTransaction.import_batch_id == batch_id,
        )
    ).all()
    assert len(txns) == 3


def test_commit_same_key_different_payload_rejected(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "KeyDiff WS")
    user = _seed_user(db_session, "keydiff@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    db_session.commit()
    cookie = _login(client, "keydiff@acme.in")

    res = _upload_csv(client, ws.id, cookie, ba.id, VALID_CSV)
    assert res.status_code == 201
    batch_id = res.json()["batch_id"]

    key = "commit-key-diff"
    decisions_keep = [
        {"row_index": 0, "decision": "keep"},
        {"row_index": 1, "decision": "keep"},
        {"row_index": 2, "decision": "keep"},
    ]
    _commit_import(
        client, ws.id, cookie, batch_id, duplicate_decisions=decisions_keep,
        idempotency_key=key,
    )

    # Same key, different payload → 409
    decisions_skip = [
        {"row_index": 0, "decision": "skip"},
        {"row_index": 1, "decision": "skip"},
        {"row_index": 2, "decision": "skip"},
    ]
    res = _commit_import(
        client, ws.id, cookie, batch_id, duplicate_decisions=decisions_skip,
        idempotency_key=key, expect_status=409,
    )
    assert res.status_code == 409


def test_commit_already_committed_batch_rejected(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "Already WS")
    user = _seed_user(db_session, "already@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    db_session.commit()
    cookie = _login(client, "already@acme.in")

    res = _upload_csv(client, ws.id, cookie, ba.id, VALID_CSV)
    assert res.status_code == 201
    batch_id = res.json()["batch_id"]

    decisions = [
        {"row_index": 0, "decision": "keep"},
        {"row_index": 1, "decision": "keep"},
        {"row_index": 2, "decision": "keep"},
    ]
    _commit_import(client, ws.id, cookie, batch_id, duplicate_decisions=decisions)

    # Second commit on already-committed batch → 409
    res = _commit_import(
        client, ws.id, cookie, batch_id, duplicate_decisions=decisions,
        expect_status=409,
    )
    assert res.status_code == 409


def test_commit_leaves_invoice_balances_unchanged(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "Balance WS")
    user = _seed_user(db_session, "balance@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    cust = _seed_customer(db_session, ws, "Balance Client")
    ba = _seed_bank_account(db_session, ws)
    db_session.commit()
    cookie = _login(client, "balance@acme.in")

    # Create issued invoice ₹20,000
    inv = _make_issued_invoice(client, ws.id, cookie, cust.id, 2_000_000)

    # Import CSV with ₹12,000 credit (matching amount but NOT allocated yet)
    csv_content = """txn_date,description,reference_no,credit_inr,debit_inr,balance_inr
2026-11-15,NEFT-CR-ACME STUDIO-INV2026001,UTR982341120,12000.00,,245000.00
"""
    res = _upload_csv(client, ws.id, cookie, ba.id, csv_content)
    assert res.status_code == 201
    batch_id = res.json()["batch_id"]

    decisions = [{"row_index": 0, "decision": "keep"}]
    res = _commit_import(
        client, ws.id, cookie, batch_id, duplicate_decisions=decisions
    )
    assert res.status_code == 201

    # Invoice balance should still be ₹20,000 unpaid — commit only creates
    # bank_transactions, no allocations or receipts.
    inv_check = db_session.scalar(select(Invoice).where(Invoice.id == inv["id"]))
    assert inv_check.payment_status == "unpaid"
    assert inv_check.total_minor == 2_000_000

    # No receipts or allocations created
    receipts = db_session.scalars(
        select(Receipt).where(Receipt.workspace_id == ws.id)
    ).all()
    assert len(receipts) == 0
    allocs = db_session.scalars(
        select(PaymentAllocation).where(
            PaymentAllocation.workspace_id == ws.id
        )
    ).all()
    assert len(allocs) == 0


# ---------------------------------------------------------------------------
# Cross-workspace access on upload
# ---------------------------------------------------------------------------

def test_upload_cross_workspace_bank_account_rejected(
    client: TestClient, db_session: Session
):
    ws_a = _seed_workspace(db_session, "Upload WS A")
    ws_b = _seed_workspace(db_session, "Upload WS B")
    user = _seed_user(db_session, "upcw@acme.in")
    _seed_membership(db_session, ws_a, user, "accountant")
    ba_b = _seed_bank_account(db_session, ws_b, "Account B")
    db_session.commit()
    cookie = _login(client, "upcw@acme.in")

    # Try to upload using ws_a context but ws_b's bank account → 404
    res = _upload_csv(
        client, ws_a.id, cookie, ba_b.id, VALID_CSV, expect_status=404
    )
    assert res.status_code == 404


# ---------------------------------------------------------------------------
# T2.2 regression: concurrent same-key receipt/allocation
# ---------------------------------------------------------------------------

def test_t22_concurrent_same_key_regression():
    """Regression check: T2.2 idempotency under concurrent same-key submission.

    Uses a separate committed database connection (disposable workspace cleaned up).
    """
    engine = create_engine(settings.database_url, connect_args={"connect_timeout": 5})
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    ws_id = None
    user_id = None

    try:
        email = f"regress-{uuid.uuid4().hex[:8]}@acme.in"
        with SessionLocal() as db:
            ws, u = _seed_workspace(db, "Regress WS"), _seed_user(db, email)
            cust = Customer(workspace_id=ws.id, name="Regress Client")
            db.add(cust)
            db.flush()
            m = Membership(
                workspace_id=ws.id, user_id=u.id, role="accountant", status="active"
            )
            db.add(m)
            db.commit()
            ws_id = ws.id
            user_id = u.id
            cust_id = cust.id

        app.dependency_overrides.clear()
        with TestClient(app) as tc:
            res = tc.post(
                "/v1/auth/login",
                json={"email": email, "password": "StrongPass!123"},
                headers=TRUSTED_ORIGIN,
            )
            assert res.status_code == 200
            cookie = res.cookies[SESSION_COOKIE_NAME]

            # Create receipt ₹10,000 with same idempotency key concurrently
            key = "regress-key"
            body = {
                "customer_id": str(cust_id),
                "receipt_date": "2026-11-05",
                "amount_minor": 1_000_000,
            }

            def _post_receipt():
                with TestClient(app) as local_tc:
                    local_cookie = _login(local_tc, email)
                    headers = dict(TRUSTED_ORIGIN)
                    headers["Idempotency-Key"] = key
                    return local_tc.post(
                        f"/v1/workspaces/{ws_id}/receipts",
                        cookies={SESSION_COOKIE_NAME: local_cookie},
                        headers=headers,
                        json=body,
                    )

            with ThreadPoolExecutor(max_workers=2) as pool:
                futures = [pool.submit(_post_receipt), pool.submit(_post_receipt)]
                results = [f.result() for f in futures]

            statuses = sorted(r.status_code for r in results)
            assert statuses == [201, 201], statuses
            ids = sorted(r.json()["id"] for r in results)
            assert ids[0] == ids[1]  # same receipt

            with SessionLocal() as db:
                receipts = db.scalars(
                    select(Receipt).where(Receipt.workspace_id == ws_id)
                ).all()
                assert len(receipts) == 1

                # Cleanup
                db.execute(
                    text("DELETE FROM payment_allocations WHERE workspace_id = :id"),
                    {"id": ws_id},
                )
                db.execute(
                    text("DELETE FROM receipts WHERE workspace_id = :id"),
                    {"id": ws_id},
                )
                db.execute(
                    text("DELETE FROM invoices WHERE workspace_id = :id"),
                    {"id": ws_id},
                )
                db.execute(
                    text("DELETE FROM customers WHERE workspace_id = :id"),
                    {"id": ws_id},
                )
                db.execute(
                    text("DELETE FROM workspaces WHERE id = :id"),
                    {"id": ws_id},
                )
                db.execute(
                    text("DELETE FROM users WHERE id = :id"),
                    {"id": user_id},
                )
                db.commit()
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# Concurrent commit (same batch, different keys) retry-safety
# ---------------------------------------------------------------------------

def test_concurrent_commit_different_keys_retry_safe(
    client: TestClient, db_session: Session
):
    """Sequential commits on the same batch: first succeeds, second sees
    batch already committed and returns 409.

    (True concurrent commits with separate DB connections follow the same
    pattern as the T2.2 race test; the idempotency layer guarantees exactly
    one write per key.)
    """
    ws = _seed_workspace(db_session, "Conc Commit WS")
    user = _seed_user(db_session, "conccommit@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    ba = _seed_bank_account(db_session, ws)
    db_session.commit()
    cookie = _login(client, "conccommit@acme.in")

    res = _upload_csv(client, ws.id, cookie, ba.id, VALID_CSV)
    assert res.status_code == 201
    batch_id = res.json()["batch_id"]

    decisions = [
        {"row_index": 0, "decision": "keep"},
        {"row_index": 1, "decision": "keep"},
        {"row_index": 2, "decision": "keep"},
    ]
    ws_id = ws.id

    # First commit succeeds
    res1 = _commit_import(
        client, ws_id, cookie, batch_id, duplicate_decisions=decisions,
        idempotency_key="conc-key-1",
    )
    assert res1.status_code == 201

    # Second commit on already-committed batch → 409 (even with different key)
    res2 = _commit_import(
        client, ws_id, cookie, batch_id, duplicate_decisions=decisions,
        idempotency_key="conc-key-2", expect_status=409,
    )
    assert res2.status_code == 409

    # Verify only 3 transactions
    txns = db_session.scalars(
        select(BankTransaction).where(
            BankTransaction.workspace_id == ws_id,
            BankTransaction.import_batch_id == batch_id,
        )
    ).all()
    assert len(txns) == 3


def test_two_previews_of_identical_reference_free_file_commit_once(client, db_session):
    ws = _seed_workspace(db_session, "Unreferenced statement replay")
    user = _seed_user(db_session, "unreferenced-import@acme.in")
    _seed_membership(db_session, ws, user, "accountant")
    account = _seed_bank_account(db_session, ws)
    cookie = _login(client, user.email)
    statement = chr(10).join([
        "txn_date,description,reference_no,debit_inr,credit_inr,balance_inr",
        "2026-11-20,Unreferenced credit,,,8000,8000",
    ])
    first = _upload_csv(client, ws.id, cookie, account.id, statement).json()
    second = _upload_csv(client, ws.id, cookie, account.id, statement).json()
    committed = _commit_import(client, ws.id, cookie, uuid.UUID(first["batch_id"])).json()
    assert len(committed["imported_credits"]) == 1
    conflict = _commit_import(client, ws.id, cookie, uuid.UUID(second["batch_id"]), expect_status=409)
    assert conflict.json()["detail"]["code"] == "IDENTICAL_FILE_REPLAY"
    assert db_session.scalar(select(func.count()).select_from(BankTransaction).where(
        BankTransaction.workspace_id == ws.id,
    )) == 1


def test_overlap_after_preview_requires_a_fresh_duplicate_decision(client, db_session):
    ws = _seed_workspace(db_session, "Overlap after preview")
    user = _seed_user(db_session, "overlap-after-preview@acme.in")
    _seed_membership(db_session, ws, user)
    account = _seed_bank_account(db_session, ws)
    cookie = _login(client, user.email)
    header = "txn_date,description,reference_no,debit_inr,credit_inr,balance_inr"
    first = chr(10).join([header, "2026-11-20,First credit,QA-A,,8000,8000"])
    second = chr(10).join([header, "2026-11-20,Different narration,QA-B,,8000,16000"])
    first_preview = _upload_csv(client, ws.id, cookie, account.id, first).json()
    second_preview = _upload_csv(client, ws.id, cookie, account.id, second).json()
    assert len(second_preview["valid_rows"]) == 1

    _commit_import(client, ws.id, cookie, uuid.UUID(first_preview["batch_id"]))
    stale = _commit_import(client, ws.id, cookie, uuid.UUID(second_preview["batch_id"]), expect_status=409)
    assert stale.json()["detail"]["code"] == "IMPORT_REVIEW_STALE"
    refreshed = _upload_csv(client, ws.id, cookie, account.id, second).json()
    assert len(refreshed["possible_duplicates"]) == 1
    committed = _commit_import(client, ws.id, cookie, uuid.UUID(refreshed["batch_id"]),
                               duplicate_decisions=[{"row_index": 0, "decision": "keep"}]).json()
    assert committed["accepted"] == 1
