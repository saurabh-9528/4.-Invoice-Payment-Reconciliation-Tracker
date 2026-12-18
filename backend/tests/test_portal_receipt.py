"""API tests for T3.4: customer-facing receipt download.

Covers:
  - Receipt download when fully paid by one receipt
  - Installments (multiple receipts) itemized in one invoice-scoped PDF
  - Split receipt across invoices: only the amount applied to this invoice
  - Payment plus credit note: cash allocation only
  - Denial: unpaid, partially paid, credit-note-only invoices
  - Reversed allocation excluded; receipt eligibility recalculated
  - Generic unavailable for invalid / unknown / expired / revoked tokens

Uses the real PostgreSQL database (rolled back per test) via TestClient.
No app server beyond TestClient; no external sends.
"""

import base64
import re
import sys
import uuid
import zlib
from datetime import timedelta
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
from app.core.portal_tokens import generate_portal_token
from app.domain.payments import refresh_invoice_payment_status
from app.main import app
from app.models.base import utc_now
from app.models.core import (
    CreditNote,
    Customer,
    Invoice,
    Membership,
    PaymentAllocation,
    Receipt,
    User,
    Workspace,
)

TRUSTED_ORIGIN = {"Origin": "http://localhost:3000"}

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def db_session():
    """Provide a PostgreSQL session wrapped in a rolled-back transaction."""
    engine = create_engine(settings.database_url, connect_args={"connect_timeout": 5})
    connection = engine.connect()
    outer_tx = connection.begin()
    connection.execute(text("SELECT current_database(), current_user")).fetchone()

    SessionLocal = sessionmaker(bind=connection, autoflush=False, autocommit=False)
    session = SessionLocal()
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


def _seed_membership(db: Session, ws: Workspace, user: User, role: str = "owner") -> Membership:
    m = Membership(workspace_id=ws.id, user_id=user.id, role=role, status="active")
    db.add(m)
    db.flush()
    return m


def _login(client: TestClient, email: str) -> str:
    res = client.post(
        "/v1/auth/login",
        json={"email": email, "password": "StrongPass!123"},
        headers=TRUSTED_ORIGIN,
    )
    assert res.status_code == 200, res.text
    return res.cookies[SESSION_COOKIE_NAME]


def _create_customer(client: TestClient, cookie: str, ws_id: uuid.UUID) -> uuid.UUID:
    res = client.post(
        f"/v1/workspaces/{ws_id}/customers",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
        json={"name": "Client A", "email": "a@client.in"},
    )
    assert res.status_code == 201, res.text
    return res.json()["id"]


def _create_issued_invoice(
    client: TestClient,
    cookie: str,
    ws_id: uuid.UUID,
    cust_id: uuid.UUID,
    amount_minor: int,
) -> dict:
    draft = client.post(
        f"/v1/workspaces/{ws_id}/invoices",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
        json={
            "customer_id": str(cust_id),
            "issue_date": "2026-11-16",
            "due_date": "2026-11-30",
            "lines": [
                {"description": "Service", "quantity_milli": 1000, "unit_price_minor": amount_minor}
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


def _issue_portal_link(
    client: TestClient, cookie: str, ws_id: uuid.UUID, inv_id: uuid.UUID | str
) -> str:
    res = client.post(
        f"/v1/workspaces/{ws_id}/invoices/{inv_id}/portal-link",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
    )
    assert res.status_code == 200, res.text
    return res.json()["portal_token"]


def _make_receipt(
    client: TestClient,
    ws_id: uuid.UUID,
    cookie: str,
    cust_id: uuid.UUID,
    amount_minor: int,
    receipt_date: str = "2026-11-05",
) -> dict:
    res = client.post(
        f"/v1/workspaces/{ws_id}/receipts",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
        json={
            "customer_id": str(cust_id),
            "receipt_date": receipt_date,
            "amount_minor": amount_minor,
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


def _allocate(
    client: TestClient,
    ws_id: uuid.UUID,
    cookie: str,
    receipt_id: uuid.UUID | str,
    allocations: list[dict],
) -> dict:
    res = client.post(
        f"/v1/workspaces/{ws_id}/receipts/{receipt_id}/allocations",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
        json={"allocations": allocations},
    )
    assert res.status_code == 201, res.text
    return res.json()


def _create_credit_note(
    client: TestClient,
    ws_id: uuid.UUID,
    cookie: str,
    inv_id: uuid.UUID | str,
    amount_minor: int,
) -> dict:
    res = client.post(
        f"/v1/workspaces/{ws_id}/invoices/{inv_id}/credit-notes",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
        json={
            "amount_minor": amount_minor,
            "issue_date": "2026-11-10",
            "reason": "Overbilling adjustment",
        },
    )
    assert res.status_code == 201, res.text
    return res.json()


# ---------------------------------------------------------------------------
# PDF text extraction (reportlab streams are ASCII85 + Flate compressed)
# ---------------------------------------------------------------------------


def _pdf_text(pdf_bytes: bytes) -> str:
    """Return the visible text of a reportlab PDF, whitespace-normalized."""
    chunks: list[str] = []
    for stream in re.findall(rb"stream\r?\n(.*?)endstream", pdf_bytes, re.S):
        raw = stream.lstrip(b"\r\n ")
        if not raw:
            continue
        try:
            data = zlib.decompress(base64.a85decode(raw, adobe=True))
        except Exception:
            continue
        chunks.append(data.decode("latin-1", errors="replace"))
    texts: list[str] = []
    for piece in chunks:
        for m in re.finditer(
            rb"\((?:[^()\\]|\\.)*\)", piece.encode("latin-1", errors="replace")
        ):
            raw_str = m.group(0)[1:-1]
            out: list[bytes] = []
            i = 0
            while i < len(raw_str):
                c = raw_str[i : i + 1]
                if c == b"\\" and i + 1 < len(raw_str):
                    nxt = raw_str[i + 1 : i + 2]
                    if nxt in (b"(", b")", b"\\"):
                        out.append(nxt)
                        i += 2
                    elif nxt in b"nrtbf":
                        out.append(
                            {
                                "n": b"\n",
                                "r": b"\r",
                                "t": b"\t",
                                "b": b"\b",
                                "f": b"\f",
                            }[nxt.decode()]
                        )
                        i += 2
                    else:
                        mo = re.match(rb"\\([0-7]{1,3})", raw_str[i:])
                        if mo:
                            out.append(bytes([int(mo.group(1), 8)]))
                            i += mo.end()
                        else:
                            i += 1
                else:
                    out.append(c)
                    i += 1
            texts.append(b"".join(out).decode("latin-1", errors="replace"))
    return re.sub(r"\s+", " ", " ".join(texts))


# ---------------------------------------------------------------------------
# Eligible receipt downloads
# ---------------------------------------------------------------------------


def test_receipt_download_paid_by_one_receipt(client, db_session):
    ws = _seed_workspace(db_session, "Acme Studio")
    owner = _seed_user(db_session, "owner@acme.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@acme.in")
    cust_id = _create_customer(client, cookie, ws.id)
    inv = _create_issued_invoice(client, cookie, ws.id, cust_id, 1_500_000)  # ₹15,000
    inv_id = inv["id"]
    inv_number = inv["invoice_number"]
    token = _issue_portal_link(client, cookie, ws.id, inv_id)

    rcpt = _make_receipt(client, ws.id, cookie, cust_id, 1_500_000)  # ₹15,000
    _allocate(
        client, ws.id, cookie, rcpt["id"], [{"invoice_id": inv_id, "amount_minor": 1_500_000}]
    )

    content = client.get(f"/v1/portal/invoices/{token}/receipt").content
    headers = client.get(f"/v1/portal/invoices/{token}/receipt").headers
    assert content.startswith(b"%PDF-")
    assert headers["content-type"] == "application/pdf"
    assert "no-store" in headers["Cache-Control"]
    assert f'RECEIPT-{inv_number}' in headers["Content-Disposition"]
    assert headers["Content-Disposition"].endswith('.pdf"')

    text = _pdf_text(content)
    assert "INR 15,000.00" in text, text
    assert "2026-11-05" in text, text
    assert inv_number in text, text
    assert "Total Payment Applied to This Invoice" in text, text
    # Customer-facing allowlist only.
    for forbidden in ("reference", "workspace_id", "customer_id", "version", "void_reason"):
        assert forbidden not in text, f"{forbidden} must not appear on the receipt"


def test_receipt_download_installments_itemized(client, db_session):
    ws = _seed_workspace(db_session, "Installments WS")
    owner = _seed_user(db_session, "owner@install.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@install.in")
    cust_id = _create_customer(client, cookie, ws.id)
    inv = _create_issued_invoice(client, cookie, ws.id, cust_id, 2_000_000)  # ₹20,000
    inv_id = inv["id"]

    # ₹12,000 then ₹8,000 → fully paid, two itemized receipts.
    rcpt1 = _make_receipt(client, ws.id, cookie, cust_id, 1_200_000, receipt_date="2026-11-05")
    rcpt2 = _make_receipt(client, ws.id, cookie, cust_id, 800_000, receipt_date="2026-11-10")
    _allocate(client, ws.id, cookie, rcpt1["id"], [{"invoice_id": inv_id, "amount_minor": 1_200_000}])
    _allocate(client, ws.id, cookie, rcpt2["id"], [{"invoice_id": inv_id, "amount_minor": 800_000}])

    token = _issue_portal_link(client, cookie, ws.id, inv_id)
    content = client.get(f"/v1/portal/invoices/{token}/receipt").content
    text = _pdf_text(content)
    assert "INR 12,000.00" in text, text
    assert "INR 8,000.00" in text, text
    assert "2026-11-05" in text and "2026-11-10" in text, text
    assert "INR 20,000.00" in text, text
    assert "Total Payment Applied to This Invoice" in text, text
    # Byte-for-byte deterministic across repeated downloads.
    assert client.get(f"/v1/portal/invoices/{token}/receipt").content == content


def test_receipt_split_across_invoices_shows_only_allocated_amount(client, db_session):
    ws = _seed_workspace(db_session, "Split WS")
    owner = _seed_user(db_session, "owner@split.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@split.in")
    cust_id = _create_customer(client, cookie, ws.id)

    inv1 = _create_issued_invoice(client, cookie, ws.id, cust_id, 600_000)  # ₹6,000
    inv2 = _create_issued_invoice(client, cookie, ws.id, cust_id, 900_000)  # ₹9,000

    # One ₹15,000 receipt split across both invoices.
    rcpt = _make_receipt(client, ws.id, cookie, cust_id, 1_500_000)
    _allocate(
        client,
        ws.id,
        cookie,
        rcpt["id"],
        [
            {"invoice_id": inv1["id"], "amount_minor": 600_000},
            {"invoice_id": inv2["id"], "amount_minor": 900_000},
        ],
    )

    token1 = _issue_portal_link(client, cookie, ws.id, inv1["id"])
    token2 = _issue_portal_link(client, cookie, ws.id, inv2["id"])

    text1 = _pdf_text(client.get(f"/v1/portal/invoices/{token1}/receipt").content)
    assert "INR 6,000.00" in text1, text1
    assert "INR 15,000.00" not in text1  # full split-receipt total must not leak

    text2 = _pdf_text(client.get(f"/v1/portal/invoices/{token2}/receipt").content)
    assert "INR 9,000.00" in text2, text2
    assert "INR 15,000.00" not in text2  # full split-receipt total must not leak


def test_receipt_download_payment_plus_credit_note(client, db_session):
    ws = _seed_workspace(db_session, "Credit WS")
    owner = _seed_user(db_session, "owner@credit.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@credit.in")
    cust_id = _create_customer(client, cookie, ws.id)
    inv = _create_issued_invoice(client, cookie, ws.id, cust_id, 2_000_000)  # ₹20,000
    inv_id = inv["id"]

    # Credit note clears ₹5,000; ₹15,000 receipt pays the remaining cash.
    _create_credit_note(client, ws.id, cookie, inv_id, 500_000)
    rcpt = _make_receipt(client, ws.id, cookie, cust_id, 1_500_000)
    _allocate(client, ws.id, cookie, rcpt["id"], [{"invoice_id": inv_id, "amount_minor": 1_500_000}])

    token = _issue_portal_link(client, cookie, ws.id, inv_id)
    content = client.get(f"/v1/portal/invoices/{token}/receipt").content
    text = _pdf_text(content)
    assert "INR 15,000.00" in text, text
    assert "Total Payment Applied to This Invoice" in text, text
    # No credit-note figures on the customer-facing receipt.
    assert "INR 5,000.00" not in text, text


# ---------------------------------------------------------------------------
# Denials
# ---------------------------------------------------------------------------


def _portal_receipt_status(client: TestClient, token: str) -> int:
    return client.get(f"/v1/portal/invoices/{token}/receipt").status_code


def test_receipt_denied_unpaid(client, db_session):
    ws = _seed_workspace(db_session, "Unpaid WS")
    owner = _seed_user(db_session, "owner@unpaid.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@unpaid.in")
    cust_id = _create_customer(client, cookie, ws.id)
    inv = _create_issued_invoice(client, cookie, ws.id, cust_id, 1_500_000)
    token = _issue_portal_link(client, cookie, ws.id, inv["id"])

    res = client.get(f"/v1/portal/invoices/{token}/receipt")
    assert res.status_code == 404, res.text
    assert res.json().get("detail") == "Link not found or unavailable."
    assert token not in res.text  # raw token never echoed


def test_receipt_denied_partially_paid(client, db_session):
    ws = _seed_workspace(db_session, "Partial WS")
    owner = _seed_user(db_session, "owner@partial.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@partial.in")
    cust_id = _create_customer(client, cookie, ws.id)
    inv = _create_issued_invoice(client, cookie, ws.id, cust_id, 2_000_000)  # ₹20,000
    inv_id = inv["id"]

    rcpt = _make_receipt(client, ws.id, cookie, cust_id, 800_000)  # ₹8,000 only
    _allocate(client, ws.id, cookie, rcpt["id"], [{"invoice_id": inv_id, "amount_minor": 800_000}])

    token = _issue_portal_link(client, cookie, ws.id, inv_id)
    res = client.get(f"/v1/portal/invoices/{token}/receipt")
    assert res.status_code == 404, res.text
    assert res.json().get("detail") == "Link not found or unavailable."


def test_receipt_denied_credit_note_only(client, db_session):
    ws = _seed_workspace(db_session, "CNOnly WS")
    owner = _seed_user(db_session, "owner@cn.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@cn.in")
    cust_id = _create_customer(client, cookie, ws.id)
    inv = _create_issued_invoice(client, cookie, ws.id, cust_id, 2_000_000)  # ₹20,000
    inv_id = inv["id"]

    # Cleared entirely by credit note: paid status, but no cash receipt.
    _create_credit_note(client, ws.id, cookie, inv_id, 2_000_000)
    inv_row = db_session.scalar(select(Invoice).where(Invoice.id == inv_id))
    assert inv_row.payment_status == "paid"

    token = _issue_portal_link(client, cookie, ws.id, inv_id)
    res = client.get(f"/v1/portal/invoices/{token}/receipt")
    assert res.status_code == 404, res.text
    assert res.json().get("detail") == "Link not found or unavailable."


def test_reversed_allocation_excluded_eligibility_recalculated(client, db_session):
    ws = _seed_workspace(db_session, "Reverse WS")
    owner = _seed_user(db_session, "owner@rev.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@rev.in")
    cust_id = _create_customer(client, cookie, ws.id)
    inv = _create_issued_invoice(client, cookie, ws.id, cust_id, 1_500_000)  # ₹15,000
    inv_id = uuid.UUID(inv["id"])

    rcpt = _make_receipt(client, ws.id, cookie, cust_id, 1_500_000)
    _allocate(
        client, ws.id, cookie, rcpt["id"], [{"invoice_id": str(inv_id), "amount_minor": 1_500_000}]
    )
    token = _issue_portal_link(client, cookie, ws.id, str(inv_id))
    assert _portal_receipt_status(client, token) == 200

    # Reverse the allocation directly (simulates a receipt reversal). The
    # invoice payment status must be recalculated from active allocations.
    alloc = db_session.scalar(
        select(PaymentAllocation).where(
            PaymentAllocation.invoice_id == inv_id,
            PaymentAllocation.status == "active",
        )
    )
    assert alloc is not None
    alloc.status = "reversed"
    alloc.reversed_at = utc_now()
    db_session.flush()
    inv_row = db_session.scalar(select(Invoice).where(Invoice.id == inv_id))
    refresh_invoice_payment_status(db_session, inv_row)
    db_session.commit()
    assert inv_row.payment_status == "unpaid"

    # Receipt download now ineligible; eligibility recalculated from live state.
    res = client.get(f"/v1/portal/invoices/{token}/receipt")
    assert res.status_code == 404, res.text
    assert res.json().get("detail") == "Link not found or unavailable."

    # Fresh allocation restores eligibility.
    rcpt2 = _make_receipt(client, ws.id, cookie, cust_id, 1_500_000)
    _allocate(
        client, ws.id, cookie, rcpt2["id"], [{"invoice_id": str(inv_id), "amount_minor": 1_500_000}]
    )
    assert _portal_receipt_status(client, token) == 200


def test_receipt_denied_invalid_and_unknown_tokens(client, db_session):
    ws = _seed_workspace(db_session, "Token WS")
    owner = _seed_user(db_session, "owner@tok.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@tok.in")
    cust_id = _create_customer(client, cookie, ws.id)
    inv = _create_issued_invoice(client, cookie, ws.id, cust_id, 1_500_000)
    _issue_portal_link(client, cookie, ws.id, inv["id"])

    for bad_token in ("not-a-token", "!!!invalid!!!"):
        res = client.get(f"/v1/portal/invoices/{bad_token}/receipt")
        assert res.status_code in (404, 410), (bad_token, res.status_code, res.text)
        assert bad_token not in res.text, "raw token must not appear in error"
    unknown = generate_portal_token()
    res = client.get(f"/v1/portal/invoices/{unknown}/receipt")
    assert res.status_code == 404, res.text
    assert res.json().get("detail") == "Link not found or unavailable."


def test_receipt_denied_after_revoke_and_expired(client, db_session):
    ws = _seed_workspace(db_session, "Revoke WS")
    owner = _seed_user(db_session, "owner@rvk.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@rvk.in")
    cust_id = _create_customer(client, cookie, ws.id)
    inv = _create_issued_invoice(client, cookie, ws.id, cust_id, 1_500_000)
    inv_id = inv["id"]

    rcpt = _make_receipt(client, ws.id, cookie, cust_id, 1_500_000)
    _allocate(client, ws.id, cookie, rcpt["id"], [{"invoice_id": inv_id, "amount_minor": 1_500_000}])
    token = _issue_portal_link(client, cookie, ws.id, inv_id)
    assert _portal_receipt_status(client, token) == 200

    # Revoked: generic unavailable for receipt (like JSON and PDF).
    client.delete(
        f"/v1/workspaces/{ws.id}/invoices/{inv_id}/portal-link",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
    )
    assert _portal_receipt_status(client, token) == 404

    # Reissue, then backdate expiry: expired link → same generic 404.
    token = _issue_portal_link(client, cookie, ws.id, inv_id)
    inv_row = db_session.scalar(select(Invoice).where(Invoice.id == inv_id))
    inv_row.portal_token_expires_at = utc_now() - timedelta(days=1)
    db_session.flush()
    res = client.get(f"/v1/portal/invoices/{token}/receipt")
    assert res.status_code == 404, res.text
    assert res.json().get("detail") == "Link not found or unavailable."
    assert token not in res.text, "raw token must not appear in error"
