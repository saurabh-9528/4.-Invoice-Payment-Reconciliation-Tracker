"""Public client-portal invoice read and PDF download tests (T3.3).

Uses the real PostgreSQL database (rolled back per test) via TestClient.
No app server beyond TestClient; no external sends.

Covers: valid access without a staff session, invoice isolation, malformed
and unknown tokens, expiry, reissue, revoke, void, denial for both JSON and
PDF, no-store headers, and raw-token redaction in errors.
"""

import sys
import uuid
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
from app.core.portal_tokens import generate_portal_token, hash_portal_token
from app.main import app
from app.models.base import utc_now
from app.models.core import (
    CreditNote,
    Customer,
    Invoice,
    Membership,
    User,
    UserSession,
    Workspace,
)

TRUSTED_ORIGIN = {"Origin": "http://localhost:3000"}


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
    assert res.status_code == 200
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
    amount_minor: int = 1500000,  # ₹15,000 default
) -> uuid.UUID:
    draft = client.post(
        f"/v1/workspaces/{ws_id}/invoices",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
        json={
            "customer_id": cust_id,
            "issue_date": "2026-11-16",
            "due_date": "2026-11-30",
            "lines": [
                {"description": "Retainer", "quantity_milli": 1000, "unit_price_minor": amount_minor}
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
    return inv_id


def _issue_portal_link(
    client: TestClient, cookie: str, ws_id: uuid.UUID, inv_id: uuid.UUID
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


def _get_invoice_row(db: Session, ws_id: uuid.UUID, inv_id: uuid.UUID) -> Invoice:
    return db.scalar(
        select(Invoice).where(
            Invoice.workspace_id == ws_id,
            Invoice.id == inv_id,
        )
    )


# ---------------------------------------------------------------------------
# Valid access without a staff session
# ---------------------------------------------------------------------------


def test_valid_portal_access_without_staff_session(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "Acme Studio")
    owner = _seed_user(db_session, "owner@acme.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@acme.in")
    cust_id = _create_customer(client, cookie, ws.id)
    inv_id = _create_issued_invoice(client, cookie, ws.id, cust_id)
    token = _issue_portal_link(client, cookie, ws.id, inv_id)

    # No session cookie at all: portal is token-only.
    res = client.get(f"/v1/portal/invoices/{token}")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["invoice_id"] == str(inv_id)
    assert body["lifecycle_status"] == "issued"
    assert body["total_minor"] == 1500000
    assert body["outstanding_minor"] == 1500000
    assert body["pdf_url"] == f"/v1/portal/invoices/{token}/pdf"
    # Customer-visible allowlist only: no internal/staff-only fields.
    for forbidden in ("void_reason", "voided_at", "supplier_snapshot", "customer_snapshot", "version", "workspace_id", "customer_id"):
        assert forbidden not in body, f"{forbidden} must not be exposed via portal"
    assert "Cache-Control" in res.headers
    assert "no-store" in res.headers["Cache-Control"]


def test_portal_pdf_matches_staff_pdf_and_retains_snapshot(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "Acme Studio")
    owner = _seed_user(db_session, "owner@acme.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@acme.in")
    cust_id = _create_customer(client, cookie, ws.id)
    inv_id = _create_issued_invoice(client, cookie, ws.id, cust_id)
    token = _issue_portal_link(client, cookie, ws.id, inv_id)

    staff_pdf = client.get(
        f"/v1/workspaces/{ws.id}/invoices/{inv_id}/pdf",
        cookies={SESSION_COOKIE_NAME: cookie},
    )
    assert staff_pdf.status_code == 200
    assert staff_pdf.content.startswith(b"%PDF-")

    portal_pdf = client.get(f"/v1/portal/invoices/{token}/pdf")
    assert portal_pdf.status_code == 200, portal_pdf.text
    assert portal_pdf.content.startswith(b"%PDF-")
    assert portal_pdf.content == staff_pdf.content
    assert "no-store" in portal_pdf.headers["Cache-Control"]

    # Change customer billing AFTER issuance: portal PDF must retain frozen snapshot.
    client.patch(
        f"/v1/workspaces/{ws.id}/customers/{cust_id}",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
        json={"name": "Mutated Customer Name"},
    )
    portal_pdf_2 = client.get(f"/v1/portal/invoices/{token}/pdf")
    assert portal_pdf_2.status_code == 200
    assert portal_pdf_2.content == portal_pdf.content


# ---------------------------------------------------------------------------
# Invoice isolation
# ---------------------------------------------------------------------------


def test_portal_token_is_bound_to_one_invoice(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "Acme Studio")
    owner = _seed_user(db_session, "owner@acme.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@acme.in")
    cust_id = _create_customer(client, cookie, ws.id)

    inv_a_id = _create_issued_invoice(client, cookie, ws.id, cust_id)
    inv_b_id = _create_issued_invoice(client, cookie, ws.id, cust_id)
    token_a = _issue_portal_link(client, cookie, ws.id, inv_a_id)

    res = client.get(f"/v1/portal/invoices/{token_a}")
    assert res.status_code == 200
    assert res.json()["invoice_id"] == str(inv_a_id)
    assert res.json()["invoice_id"] != str(inv_b_id)


# ---------------------------------------------------------------------------
# Malformed / unknown tokens
# ---------------------------------------------------------------------------


def test_malformed_token_returns_generic_unavailable(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "Acme Studio")
    owner = _seed_user(db_session, "owner@acme.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@acme.in")
    cust_id = _create_customer(client, cookie, ws.id)
    inv_id = _create_issued_invoice(client, cookie, ws.id, cust_id)
    _issue_portal_link(client, cookie, ws.id, inv_id)

    for bad_token in ("not-a-token", "short", "!!!invalid!!!"):
        res = client.get(f"/v1/portal/invoices/{bad_token}")
        assert res.status_code in (404, 410), (bad_token, res.status_code, res.text)
        detail = res.json().get("detail", "")
        assert bad_token not in detail, "raw token must not appear in error"
        res_pdf = client.get(f"/v1/portal/invoices/{bad_token}/pdf")
        assert res_pdf.status_code in (404, 410)
    # A whitespace-only token trivially shares characters with any sentence;
    # verify it still yields a generic unavailable response without echo.
    res = client.get("/v1/portal/invoices/%20")
    assert res.status_code in (404, 410)
    res_pdf = client.get("/v1/portal/invoices/%20/pdf")
    assert res_pdf.status_code in (404, 410)


def test_unknown_token_returns_generic_unavailable(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "Acme Studio")
    owner = _seed_user(db_session, "owner@acme.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@acme.in")
    cust_id = _create_customer(client, cookie, ws.id)
    inv_id = _create_issued_invoice(client, cookie, ws.id, cust_id)
    _issue_portal_link(client, cookie, ws.id, inv_id)

    # Valid-format token that was never issued for any invoice.
    unknown = generate_portal_token()
    assert hash_portal_token(unknown) != _get_invoice_row(db_session, ws.id, inv_id).portal_token_hash
    res = client.get(f"/v1/portal/invoices/{unknown}")
    assert res.status_code == 404, res.text
    assert res.json().get("detail") == "Link not found or unavailable."
    res_pdf = client.get(f"/v1/portal/invoices/{unknown}/pdf")
    assert res_pdf.status_code == 404


# ---------------------------------------------------------------------------
# Expiry
# ---------------------------------------------------------------------------


def test_expired_token_returns_generic_unavailable(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "Acme Studio")
    owner = _seed_user(db_session, "owner@acme.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@acme.in")
    cust_id = _create_customer(client, cookie, ws.id)
    inv_id = _create_issued_invoice(client, cookie, ws.id, cust_id)
    token = _issue_portal_link(client, cookie, ws.id, inv_id)

    # Backdate the expiry into the past directly on the row.
    inv = _get_invoice_row(db_session, ws.id, inv_id)
    inv.portal_token_expires_at = utc_now() - timedelta(days=1)
    db_session.flush()

    # All three endpoints return the same generic 404 for an expired link.
    for path in ("", "/pdf", "/receipt"):
        res = client.get(f"/v1/portal/invoices/{token}{path}")
        assert res.status_code == 404, (path, res.status_code, res.text)
        assert res.json().get("detail") == "Link not found or unavailable."
        # Generic body: no void/revoke/expire terminology, no raw token echo.
        body = res.text.lower()
        assert "expired" not in body
        assert token not in res.text, "raw token must not appear in error"


# ---------------------------------------------------------------------------
# Reissue invalidates old token
# ---------------------------------------------------------------------------


def test_reissue_supersedes_old_token(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "Acme Studio")
    owner = _seed_user(db_session, "owner@acme.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@acme.in")
    cust_id = _create_customer(client, cookie, ws.id)
    inv_id = _create_issued_invoice(client, cookie, ws.id, cust_id)

    old_token = _issue_portal_link(client, cookie, ws.id, inv_id)
    new_token = _issue_portal_link(client, cookie, ws.id, inv_id)
    assert new_token != old_token

    # Old token is superseded: generic unavailable for both JSON and PDF.
    assert client.get(f"/v1/portal/invoices/{old_token}").status_code == 404
    assert client.get(f"/v1/portal/invoices/{old_token}/pdf").status_code == 404

    # New token works.
    assert client.get(f"/v1/portal/invoices/{new_token}").status_code == 200
    assert client.get(f"/v1/portal/invoices/{new_token}/pdf").status_code == 200


# ---------------------------------------------------------------------------
# Explicit revoke
# ---------------------------------------------------------------------------


def test_explicit_revoke_denies_json_and_pdf(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "Acme Studio")
    owner = _seed_user(db_session, "owner@acme.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@acme.in")
    cust_id = _create_customer(client, cookie, ws.id)
    inv_id = _create_issued_invoice(client, cookie, ws.id, cust_id)
    token = _issue_portal_link(client, cookie, ws.id, inv_id)

    client.delete(
        f"/v1/workspaces/{ws.id}/invoices/{inv_id}/portal-link",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
    )

    assert client.get(f"/v1/portal/invoices/{token}").status_code == 404
    assert client.get(f"/v1/portal/invoices/{token}/pdf").status_code == 404


# ---------------------------------------------------------------------------
# Automatic revocation on void
# ---------------------------------------------------------------------------


def test_void_auto_revokes_portal_link(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "Acme Studio")
    owner = _seed_user(db_session, "owner@acme.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@acme.in")
    cust_id = _create_customer(client, cookie, ws.id)
    inv_id = _create_issued_invoice(client, cookie, ws.id, cust_id)
    token = _issue_portal_link(client, cookie, ws.id, inv_id)

    client.post(
        f"/v1/workspaces/{ws.id}/invoices/{inv_id}/void",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
        json={"reason": "duplicate"},
    )

    # Void reason must not leak through the public portal.
    res = client.get(f"/v1/portal/invoices/{token}")
    assert res.status_code == 404, res.text
    assert "duplicate" not in res.text and "void" not in res.json().get("detail", "").lower()
    res_pdf = client.get(f"/v1/portal/invoices/{token}/pdf")
    assert res_pdf.status_code == 404


# ---------------------------------------------------------------------------
# Staff session cookie grants no special portal access
# ---------------------------------------------------------------------------


def test_staff_session_cookie_not_required_or_sufficient(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "Acme Studio")
    owner = _seed_user(db_session, "owner@acme.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@acme.in")
    cust_id = _create_customer(client, cookie, ws.id)
    inv_id = _create_issued_invoice(client, cookie, ws.id, cust_id)
    token = _issue_portal_link(client, cookie, ws.id, inv_id)

    # Token alone (no cookie) works.
    assert client.get(f"/v1/portal/invoices/{token}").status_code == 200

    # No token at all: there is no staff-only portal path; a staff cookie cannot
    # reach /v1/portal/... without a valid token bound to an invoice.
    assert client.get("/v1/portal/invoices/missing").status_code == 404

def test_mixed_payment_portal_and_staff_agree(client, db_session):
    """Regression: 20000 invoice with 15000 cash + 5000 CN must show Paid, 0 outstanding.
    After reversing cash allocation, both portal and staff show 15000 outstanding, CN stays 5000.
    """
    ws = _seed_workspace(db_session, "Mixed Pay WS")
    owner = _seed_user(db_session, "owner@mixed.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@mixed.in")
    cust_id = _create_customer(client, cookie, ws.id)
    inv_id = _create_issued_invoice(client, cookie, ws.id, cust_id, 2000000)  # 20000 in minor
    token = _issue_portal_link(client, cookie, ws.id, inv_id)

    # Create 5000 issued credit note
    _create_credit_note(client, ws.id, cookie, inv_id, 500000)  # 5000 in minor

    # Create 15000 receipt and allocate it
    rcpt = _make_receipt(client, ws.id, cookie, cust_id, 1500000)  # 15000 in minor
    _allocate(client, ws.id, cookie, rcpt["id"], [
        {"invoice_id": str(inv_id), "amount_minor": 1500000}
    ])

    # ---- Check portal values ----
    portal_res = client.get(f"/v1/portal/invoices/{token}")
    assert portal_res.status_code == 200, portal_res.text
    portal_body = portal_res.json()
    assert portal_body["payment_status"] == "paid", f"Expected paid, got {portal_body['payment_status']}"
    assert portal_body["outstanding_minor"] == 0, f"Expected 0 outstanding, got {portal_body['outstanding_minor']}"
    assert portal_body["credit_notes_applied_minor"] == 500000, f"Expected 500000 CN applied, got {portal_body['credit_notes_applied_minor']}"
    assert portal_body["total_minor"] == 2000000, f"Expected total 2000000, got {portal_body['total_minor']}"

    # ---- Reverse the cash allocation ----
    from app.models.core import PaymentAllocation
    from datetime import datetime, timezone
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

    # Refresh invoice from staff API
    staff_res = client.get(f"/v1/workspaces/{ws.id}/invoices/{inv_id}")
    assert staff_res.status_code == 200, staff_res.text
    staff_body = staff_res.json()

    # ---- Check both portal and staff agree after reversal ----
    # Portal: re-fetch with same token
    portal_res_2 = client.get(f"/v1/portal/invoices/{token}")
    assert portal_res_2.status_code == 200, portal_res_2.text
    portal_body_2 = portal_res_2.json()

    assert portal_body_2["outstanding_minor"] == 1500000, f"Expected 1500000 outstanding after reversal, got {portal_body_2['outstanding_minor']}"
    assert portal_body_2["credit_notes_applied_minor"] == 500000, f"Expected CN 500000 still, got {portal_body_2['credit_notes_applied_minor']}"

    # Staff invoice: verify outstanding and CN agree
    assert staff_body["outstanding_minor"] == 1500000, f"Staff expected 1500000 outstanding, got {staff_body['outstanding_minor']}"
    assert staff_body["credit_notes_applied_minor"] == 500000, f"Staff expected CN 500000, got {staff_body['credit_notes_applied_minor']}"




