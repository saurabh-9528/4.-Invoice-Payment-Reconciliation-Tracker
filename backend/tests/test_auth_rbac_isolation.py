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

from app.core.config import Settings, settings
from app.core.database import get_db
from app.core.permissions import Permission, has_permission
from app.core.security import SESSION_COOKIE_NAME, hash_password, hash_session_token
from app.main import app
from app.models.base import utc_now
from app.models.core import AuditEvent, Membership, User, UserSession, Workspace

TRUSTED_ORIGIN = {"Origin": "http://localhost:3000"}


@pytest.fixture()
def db_session():
    """Provide a PostgreSQL session wrapped in a rolled-back transaction."""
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


def _seed_user(
    db: Session, email: str, password: str = "StrongPass!123", active: bool = True
) -> User:
    u = User(
        email=email,
        full_name=email.split("@")[0],
        password_hash=hash_password(password),
        is_active=active,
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
    role: str,
    *,
    status: str = "active",
    can_issue_invoice: bool = False,
    can_refund: bool = False,
    can_export: bool = False,
) -> Membership:
    m = Membership(
        workspace_id=ws.id,
        user_id=user.id,
        role=role,
        status=status,
        can_issue_invoice=can_issue_invoice,
        can_refund=can_refund,
        can_export=can_export,
    )
    db.add(m)
    db.flush()
    return m


def _login_cookie(
    client: TestClient, email: str, password: str = "StrongPass!123"
) -> str:
    res = client.post(
        "/v1/auth/login",
        json={"email": email, "password": password},
        headers=TRUSTED_ORIGIN,
    )
    assert res.status_code == 200
    body = res.json()
    assert "access_token" not in body
    assert "token_type" not in body
    assert "password_hash" not in body["user"]
    raw_cookie = res.cookies.get(SESSION_COOKIE_NAME)
    assert raw_cookie
    assert raw_cookie not in res.text
    return raw_cookie


def test_cookie_session_logout_expiry_and_bearer_rejection(
    client: TestClient, db_session: Session
):
    u = _seed_user(db_session, "owner@acme.in")
    _seed_user(db_session, "disabled@acme.in", active=False)

    # Unauthenticated & Bearer-only requests rejected
    assert client.get("/v1/auth/me").status_code == 401
    assert client.get(
        "/v1/auth/me", headers={"Authorization": "Bearer fake.jwt.token"}
    ).status_code == 401

    # Bad password & inactive user rejected
    assert (
        client.post(
            "/v1/auth/login",
            json={"email": "owner@acme.in", "password": "wrong"},
            headers=TRUSTED_ORIGIN,
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/v1/auth/login",
            json={"email": "disabled@acme.in", "password": "StrongPass!123"},
            headers=TRUSTED_ORIGIN,
        ).status_code
        == 401
    )

    # Valid login sets HttpOnly cookie, stores only digest, returns no raw token
    raw_cookie = _login_cookie(client, "owner@acme.in")
    session_row = db_session.scalar(
        select(UserSession).where(
            UserSession.token_digest == hash_session_token(raw_cookie)
        )
    )
    assert session_row is not None
    assert session_row.user_id == u.id
    assert session_row.revoked_at is None

    # Cookie works for /me
    me_res = client.get("/v1/auth/me", cookies={SESSION_COOKIE_NAME: raw_cookie})
    assert me_res.status_code == 200
    assert me_res.json()["user"]["email"] == "owner@acme.in"

    # Logout revokes session server-side; re-presenting original cookie is rejected
    out_res = client.post(
        "/v1/auth/logout",
        cookies={SESSION_COOKIE_NAME: raw_cookie},
        headers=TRUSTED_ORIGIN,
    )
    assert out_res.status_code == 200
    assert (
        client.get("/v1/auth/me", cookies={SESSION_COOKIE_NAME: raw_cookie}).status_code
        == 401
    )

    # Expired session is rejected independently
    raw_cookie_2 = _login_cookie(client, "owner@acme.in")
    session_row_2 = db_session.scalar(
        select(UserSession).where(
            UserSession.token_digest == hash_session_token(raw_cookie_2)
        )
    )
    assert session_row_2 is not None
    session_row_2.expires_at = utc_now() - timedelta(minutes=1)
    db_session.flush()
    assert (
        client.get("/v1/auth/me", cookies={SESSION_COOKIE_NAME: raw_cookie_2}).status_code
        == 401
    )

    # Production config forces Secure cookies
    assert Settings(app_env="production").effective_cookie_secure is True


def test_csrf_trusted_origin_and_workspace_isolation(
    client: TestClient, db_session: Session
):
    owner_a = _seed_user(db_session, "ownera@acme.in")
    owner_b = _seed_user(db_session, "ownerb@beta.in")

    ws_a = _seed_workspace(db_session, "Acme Studio")
    ws_b = _seed_workspace(db_session, "Beta Corp")

    m_a = _seed_membership(db_session, ws_a, owner_a, "owner")
    _seed_membership(db_session, ws_b, owner_a, "owner")
    m_b = _seed_membership(db_session, ws_b, owner_b, "owner")

    # Missing or untrusted Origin rejected on login
    assert (
        client.post(
            "/v1/auth/login",
            json={"email": "ownera@acme.in", "password": "StrongPass!123"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/v1/auth/login",
            json={"email": "ownera@acme.in", "password": "StrongPass!123"},
            headers={"Origin": "https://evil.example"},
        ).status_code
        == 403
    )

    cookie_a = _login_cookie(client, "ownera@acme.in")

    # Untrusted Origin rejected on workspace write
    assert (
        client.patch(
            f"/v1/workspaces/{ws_a.id}/settings",
            cookies={SESSION_COOKIE_NAME: cookie_a},
            headers={"Origin": "https://evil.example"},
            json={"name": "Hijacked"},
        ).status_code
        == 403
    )

    # Cookie-authenticated write with trusted Origin succeeds; body/header cannot override route ws
    res = client.patch(
        f"/v1/workspaces/{ws_a.id}/settings",
        cookies={SESSION_COOKIE_NAME: cookie_a},
        headers={**TRUSTED_ORIGIN, "X-Workspace-Id": str(ws_b.id)},
        json={"name": "Acme Updated", "workspace_id": str(ws_b.id)},
    )
    assert res.status_code == 200
    assert res.json()["name"] == "Acme Updated"
    db_session.refresh(ws_b)
    assert ws_b.name == "Beta Corp"

    # Cross-workspace resource lookup -> 404
    assert (
        client.get(
            f"/v1/workspaces/{ws_a.id}/memberships/{m_b.id}",
            cookies={SESSION_COOKIE_NAME: cookie_a},
        ).status_code
        == 404
    )

    # Forged workspace ID -> 403
    assert (
        client.get(
            f"/v1/workspaces/{uuid.uuid4()}",
            cookies={SESSION_COOKIE_NAME: cookie_a},
        ).status_code
        == 403
    )

    # Revoking membership in ws_a denies ws_a (403) while preserving ws_b (200)
    m_a.status = "suspended"
    db_session.flush()
    assert (
        client.get(
            f"/v1/workspaces/{ws_a.id}",
            cookies={SESSION_COOKIE_NAME: cookie_a},
        ).status_code
        == 403
    )
    assert (
        client.get(
            f"/v1/workspaces/{ws_b.id}",
            cookies={SESSION_COOKIE_NAME: cookie_a},
        ).status_code
        == 200
    )


def test_roles_grants_and_readonly_export_check(
    client: TestClient, db_session: Session
):
    owner = _seed_user(db_session, "owner@r.in")
    acct = _seed_user(db_session, "acct@r.in")
    staff_plain = _seed_user(db_session, "staff1@r.in")
    staff_granted = _seed_user(db_session, "staff2@r.in")
    auditor_plain = _seed_user(db_session, "aud1@r.in")
    auditor_export = _seed_user(db_session, "aud2@r.in")
    invitee = _seed_user(db_session, "new@r.in")

    ws = _seed_workspace(db_session, "Role Test WS")
    _seed_membership(db_session, ws, owner, "owner")
    m_acct = _seed_membership(db_session, ws, acct, "accountant")
    m_staff1 = _seed_membership(db_session, ws, staff_plain, "staff")
    m_staff2 = _seed_membership(
        db_session, ws, staff_granted, "staff", can_issue_invoice=True, can_refund=True
    )
    m_aud1 = _seed_membership(db_session, ws, auditor_plain, "auditor")
    m_aud2 = _seed_membership(db_session, ws, auditor_export, "auditor", can_export=True)

    assert has_permission(m_acct, Permission.RECONCILIATION_WRITE)
    assert not has_permission(m_acct, Permission.PERIOD_REOPEN)
    assert not has_permission(m_staff1, Permission.BILLING_ISSUE_VOID)
    assert has_permission(m_staff2, Permission.BILLING_ISSUE_VOID)
    assert has_permission(m_staff2, Permission.BILLING_REFUND)
    assert not has_permission(m_aud1, Permission.REPORTS_EXPORT)
    assert has_permission(m_aud2, Permission.REPORTS_EXPORT)

    c_owner = _login_cookie(client, "owner@r.in")
    c_acct = _login_cookie(client, "acct@r.in")
    c_aud1 = _login_cookie(client, "aud1@r.in")
    c_aud2 = _login_cookie(client, "aud2@r.in")

    assert (
        client.post(
            f"/v1/workspaces/{ws.id}/memberships",
            cookies={SESSION_COOKIE_NAME: c_acct},
            headers=TRUSTED_ORIGIN,
            json={"user_id": str(invitee.id), "role": "staff"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/v1/workspaces/{ws.id}/memberships",
            cookies={SESSION_COOKIE_NAME: c_owner},
            headers=TRUSTED_ORIGIN,
            json={"user_id": str(invitee.id), "role": "staff"},
        ).status_code
        == 201
    )

    events_before = db_session.scalars(
        select(AuditEvent).where(AuditEvent.workspace_id == ws.id)
    ).all()
    assert len(events_before) == 1
    assert events_before[0].action == "membership.created"

    # export-check is read-only: leaves audit_events unchanged
    assert (
        client.get(
            f"/v1/workspaces/{ws.id}/reports/export-check",
            cookies={SESSION_COOKIE_NAME: c_aud1},
        ).status_code
        == 403
    )
    assert (
        client.get(
            f"/v1/workspaces/{ws.id}/reports/export-check",
            cookies={SESSION_COOKIE_NAME: c_aud2},
        ).status_code
        == 200
    )
    events_after = db_session.scalars(
        select(AuditEvent).where(AuditEvent.workspace_id == ws.id)
    ).all()
    assert len(events_after) == 1
