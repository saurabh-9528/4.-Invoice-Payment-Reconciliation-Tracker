"""Unit + API tests for T3.2: invoice portal link management.

Uses the real PostgreSQL database (rolled back per test). No app server
beyond TestClient; no external sends.
"""

import sys
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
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
from app.core.permissions import Permission
from app.core.portal_tokens import verify_portal_token
from app.core.security import SESSION_COOKIE_NAME, hash_password
from app.main import app
from app.models.base import utc_now
from app.models.core import (
    AuditEvent,
    Customer,
    Invoice,
    Membership,
    User,
    UserSession,
    Workspace,
)

TRUSTED_ORIGIN = {"Origin": "http://localhost:3000"}
DEFAULT_TTL_DAYS = 7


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
    role: str = "owner",
    *,
    can_issue_invoice: bool = False,
) -> Membership:
    m = Membership(
        workspace_id=ws.id,
        user_id=user.id,
        role=role,
        status="active",
        can_issue_invoice=can_issue_invoice,
    )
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


def _create_customer(client, cookie, ws_id: uuid.UUID) -> uuid.UUID:
    res = client.post(
        f"/v1/workspaces/{ws_id}/customers",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
        json={"name": "Client A", "email": "a@client.in"},
    )
    assert res.status_code == 201
    return res.json()["id"]


def _create_issued_invoice(
    client: TestClient, cookie: str, ws_id: uuid.UUID, cust_id: uuid.UUID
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
                {"description": "Retainer", "quantity_milli": 1000, "unit_price_minor": 1500000}
            ],
        },
    )
    assert draft.status_code == 201
    inv_id = draft.json()["id"]
    issued = client.post(
        f"/v1/workspaces/{ws_id}/invoices/{inv_id}/issue",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
    )
    assert issued.status_code == 200
    return inv_id


def _get_invoice_row(db: Session, ws_id: uuid.UUID, inv_id: uuid.UUID) -> Invoice | None:
    return db.scalar(
        select(Invoice).where(
            Invoice.workspace_id == ws_id,
            Invoice.id == inv_id,
        )
    )


def _audit_payloads(db: Session, ws_id: uuid.UUID, action: str) -> list[dict]:
    rows = db.scalars(
        select(AuditEvent).where(
            AuditEvent.workspace_id == ws_id,
            AuditEvent.action == action,
        )
    ).all()
    return [r.payload for r in rows]


# ---------------------------------------------------------------------------
# Issue / reissue / default expiry / digest-only storage
# ---------------------------------------------------------------------------


def test_issue_portal_link_default_expiry_and_digest_storage(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "Acme Studio")
    owner = _seed_user(db_session, "owner@acme.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@acme.in")
    cust_id = _create_customer(client, cookie, ws.id)
    inv_id = _create_issued_invoice(client, cookie, ws.id, cust_id)

    res = client.post(
        f"/v1/workspaces/{ws.id}/invoices/{inv_id}/portal-link",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
    )
    assert res.status_code == 200, res.text
    body = res.json()
    raw_token = body["portal_token"]
    assert isinstance(raw_token, str) and len(raw_token) == 43
    assert "=" not in raw_token

    expires_at = datetime.fromisoformat(body["portal_token_expires_at"])
    now = utc_now()
    assert now + timedelta(days=6) <= expires_at <= now + timedelta(days=8)

    # Digest-only storage: hash column holds a 64-char hex digest, never raw token.
    inv = _get_invoice_row(db_session, ws.id, inv_id)
    assert inv is not None
    assert inv.portal_token_hash is not None
    assert len(inv.portal_token_hash) == 64
    assert inv.portal_token_hash == inv.portal_token_hash.lower()
    assert inv.portal_token_hash != raw_token
    assert verify_portal_token(raw_token, inv.portal_token_hash) is True
    assert inv.portal_token_expires_at is not None


def test_reissue_invalidates_previous_token(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "Acme Studio")
    owner = _seed_user(db_session, "owner@acme.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@acme.in")
    cust_id = _create_customer(client, cookie, ws.id)
    inv_id = _create_issued_invoice(client, cookie, ws.id, cust_id)

    first = client.post(
        f"/v1/workspaces/{ws.id}/invoices/{inv_id}/portal-link",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
    )
    assert first.status_code == 200
    old_token = first.json()["portal_token"]

    second = client.post(
        f"/v1/workspaces/{ws.id}/invoices/{inv_id}/portal-link",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
    )
    assert second.status_code == 200
    new_token = second.json()["portal_token"]
    assert new_token != old_token

    inv = _get_invoice_row(db_session, ws.id, inv_id)
    # Only the new digest is stored; old token no longer verifies.
    assert verify_portal_token(new_token, inv.portal_token_hash) is True
    assert verify_portal_token(old_token, inv.portal_token_hash) is False


# ---------------------------------------------------------------------------
# Explicit revoke (idempotent) and draft/void rejection
# ---------------------------------------------------------------------------


def test_explicit_revoke_clears_link(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "Acme Studio")
    owner = _seed_user(db_session, "owner@acme.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@acme.in")
    cust_id = _create_customer(client, cookie, ws.id)
    inv_id = _create_issued_invoice(client, cookie, ws.id, cust_id)

    client.post(
        f"/v1/workspaces/{ws.id}/invoices/{inv_id}/portal-link",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
    )
    inv = _get_invoice_row(db_session, ws.id, inv_id)
    assert inv.portal_token_hash is not None

    res = client.delete(
        f"/v1/workspaces/{ws.id}/invoices/{inv_id}/portal-link",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["revoked"] is True
    assert body["had_active_link"] is True

    inv = _get_invoice_row(db_session, ws.id, inv_id)
    assert inv.portal_token_hash is None
    assert inv.portal_token_expires_at is None


def test_revoke_idempotent_when_no_link(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "Acme Studio")
    owner = _seed_user(db_session, "owner@acme.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@acme.in")
    cust_id = _create_customer(client, cookie, ws.id)
    inv_id = _create_issued_invoice(client, cookie, ws.id, cust_id)

    res = client.delete(
        f"/v1/workspaces/{ws.id}/invoices/{inv_id}/portal-link",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
    )
    assert res.status_code == 200
    assert res.json()["revoked"] is True
    assert res.json()["had_active_link"] is False


def test_generate_rejected_on_draft_and_void(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "Acme Studio")
    owner = _seed_user(db_session, "owner@acme.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@acme.in")
    cust_id = _create_customer(client, cookie, ws.id)

    # Draft invoice -> 409
    draft = client.post(
        f"/v1/workspaces/{ws.id}/invoices",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
        json={
            "customer_id": cust_id,
            "issue_date": "2026-11-16",
            "due_date": "2026-11-30",
            "lines": [
                {"description": "Retainer", "quantity_milli": 1000, "unit_price_minor": 1500000}
            ],
        },
    )
    assert draft.status_code == 201
    draft_id = draft.json()["id"]
    gen = client.post(
        f"/v1/workspaces/{ws.id}/invoices/{draft_id}/portal-link",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
    )
    assert gen.status_code == 409

    # Issued then voided -> 409
    inv_id = _create_issued_invoice(client, cookie, ws.id, cust_id)
    void_res = client.post(
        f"/v1/workspaces/{ws.id}/invoices/{inv_id}/void",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
        json={"reason": "duplicate"},
    )
    assert void_res.status_code == 200
    gen = client.post(
        f"/v1/workspaces/{ws.id}/invoices/{inv_id}/portal-link",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
    )
    assert gen.status_code == 409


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

    client.post(
        f"/v1/workspaces/{ws.id}/invoices/{inv_id}/portal-link",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
    )
    assert _get_invoice_row(db_session, ws.id, inv_id).portal_token_hash is not None

    void_res = client.post(
        f"/v1/workspaces/{ws.id}/invoices/{inv_id}/void",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
        json={"reason": "duplicate"},
    )
    assert void_res.status_code == 200

    inv = _get_invoice_row(db_session, ws.id, inv_id)
    assert inv.lifecycle_status == "void"
    assert inv.portal_token_hash is None
    assert inv.portal_token_expires_at is None


def test_concurrent_reissue_and_void_leave_no_active_link_on_void(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "Acme Studio")
    owner = _seed_user(db_session, "owner@acme.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@acme.in")
    cust_id = _create_customer(client, cookie, ws.id)
    inv_id = _create_issued_invoice(client, cookie, ws.id, cust_id)

    # Seed one link so both operations have something to race on.
    client.post(
        f"/v1/workspaces/{ws.id}/invoices/{inv_id}/portal-link",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
    )

    def do_reissue():
        return client.post(
            f"/v1/workspaces/{ws.id}/invoices/{inv_id}/portal-link",
            cookies={SESSION_COOKIE_NAME: cookie},
            headers=TRUSTED_ORIGIN,
        )

    def do_void():
        return client.post(
            f"/v1/workspaces/{ws.id}/invoices/{inv_id}/void",
            cookies={SESSION_COOKIE_NAME: cookie},
            headers=TRUSTED_ORIGIN,
            json={"reason": "race"},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            as_completed(
                [pool.submit(do_reissue), pool.submit(do_void)]
            )
        )

    statuses = {r.result().status_code for r in results}
    # One wins (200), the other either reissued-then-voided or void-then-409.
    assert 200 in statuses

    inv = _get_invoice_row(db_session, ws.id, inv_id)
    assert inv.lifecycle_status == "void"
    assert inv.portal_token_hash is None
    assert inv.portal_token_expires_at is None


# ---------------------------------------------------------------------------
# Role and workspace denials
# ---------------------------------------------------------------------------


def test_staff_and_auditor_cannot_manage_links(client: TestClient, db_session: Session):
    ws = _seed_workspace(db_session, "Acme Studio")
    owner = _seed_user(db_session, "owner@acme.in")
    _seed_membership(db_session, ws, owner, "owner")
    staff = _seed_user(db_session, "staff@acme.in")
    _seed_membership(db_session, ws, staff, "staff")
    auditor = _seed_user(db_session, "auditor@acme.in")
    _seed_membership(db_session, ws, auditor, "auditor")
    owner_cookie = _login(client, "owner@acme.in")
    staff_cookie = _login(client, "staff@acme.in")
    auditor_cookie = _login(client, "auditor@acme.in")
    cust_id = _create_customer(client, owner_cookie, ws.id)
    inv_id = _create_issued_invoice(client, owner_cookie, ws.id, cust_id)

    for cookie in (staff_cookie, auditor_cookie):
        gen = client.post(
            f"/v1/workspaces/{ws.id}/invoices/{inv_id}/portal-link",
            cookies={SESSION_COOKIE_NAME: cookie},
            headers=TRUSTED_ORIGIN,
        )
        assert gen.status_code == 403, gen.text
        rev = client.delete(
            f"/v1/workspaces/{ws.id}/invoices/{inv_id}/portal-link",
            cookies={SESSION_COOKIE_NAME: cookie},
            headers=TRUSTED_ORIGIN,
        )
        assert rev.status_code == 403, rev.text


def test_cross_workspace_denied(client: TestClient, db_session: Session):
    ws_a = _seed_workspace(db_session, "WS A")
    ws_b = _seed_workspace(db_session, "WS B")
    owner_a = _seed_user(db_session, "ownera@x.in")
    owner_b = _seed_user(db_session, "ownerb@x.in")
    _seed_membership(db_session, ws_a, owner_a, "owner")
    _seed_membership(db_session, ws_b, owner_b, "owner")
    cookie_a = _login(client, "ownera@x.in")
    cookie_b = _login(client, "ownerb@x.in")
    cust_id = _create_customer(client, cookie_a, ws_a.id)
    inv_id = _create_issued_invoice(client, cookie_a, ws_a.id, cust_id)

    # User from workspace B cannot manage a link on workspace A's invoice.
    gen = client.post(
        f"/v1/workspaces/{ws_a.id}/invoices/{inv_id}/portal-link",
        cookies={SESSION_COOKIE_NAME: cookie_b},
        headers=TRUSTED_ORIGIN,
    )
    assert gen.status_code == 403, gen.text
    rev = client.delete(
        f"/v1/workspaces/{ws_a.id}/invoices/{inv_id}/portal-link",
        cookies={SESSION_COOKIE_NAME: cookie_b},
        headers=TRUSTED_ORIGIN,
    )
    assert rev.status_code == 403, rev.text


# ---------------------------------------------------------------------------
# Audit: events recorded, raw token redacted/absent
# ---------------------------------------------------------------------------


def test_audit_records_link_events_without_raw_token(
    client: TestClient, db_session: Session
):
    ws = _seed_workspace(db_session, "Acme Studio")
    owner = _seed_user(db_session, "owner@acme.in")
    _seed_membership(db_session, ws, owner, "owner")
    cookie = _login(client, "owner@acme.in")
    cust_id = _create_customer(client, cookie, ws.id)
    inv_id = _create_issued_invoice(client, cookie, ws.id, cust_id)

    issue_res = client.post(
        f"/v1/workspaces/{ws.id}/invoices/{inv_id}/portal-link",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
    )
    assert issue_res.status_code == 200
    raw_token = issue_res.json()["portal_token"]

    client.delete(
        f"/v1/workspaces/{ws.id}/invoices/{inv_id}/portal-link",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
    )

    payloads = _audit_payloads(db_session, ws.id, "portal.token_generated") + \
        _audit_payloads(db_session, ws.id, "portal.token_revoked")
    assert len(payloads) >= 2
    for payload in payloads:
        serialized = str(payload)
        assert raw_token not in serialized, "raw token must not appear in audit"
        # No sensitive token key present unredacted.
        for key in payload:
            assert "token" not in key.lower() or payload[key] == "[REDACTED]"
