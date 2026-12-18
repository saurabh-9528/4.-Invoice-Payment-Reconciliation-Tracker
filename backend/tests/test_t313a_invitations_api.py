"""T3.13-A: Team Invitations (existing-account slice) — focused API tests.

Run against disposable PostgreSQL port 55432:
    DATABASE_URL=postgresql+psycopg2://invoice_app:<pw>@127.0.0.1:55432/invoice_tracker \
        python -m pytest tests/test_t313a_invitations_api.py -v
"""

import json
import sys
import threading
import uuid
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, func, select, text
from sqlalchemy.orm import Session, sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import settings
from app.core.database import get_db
from app.core.portal_tokens import hash_portal_token
from app.core.security import SESSION_COOKIE_NAME, hash_password
from app.main import app
from app.models.base import utc_now
from app.models.core import AuditEvent, Membership, User, Workspace
from app.models.workspace_invitations import WorkspaceInvitation

TRUSTED_ORIGIN = {"Origin": "http://localhost:3000"}
UNTRUSTED_ORIGIN = {"Origin": "https://evil.example"}


@pytest.fixture(scope="module")
def db_engine():
    """Verify disposable PostgreSQL identity on port 55432 at revision t313a1b2c3d4."""
    engine = create_engine(settings.database_url, connect_args={"connect_timeout": 5})
    assert engine.url.port == 55432, f"Expected port 55432, got {engine.url.port}"
    with engine.connect() as conn:
        db_name, db_user, srv_port = conn.execute(
            text("SELECT current_database(), current_user, inet_server_port()")
        ).fetchone()
        assert db_name == "invoice_tracker"
        assert db_user == "invoice_app"
        assert srv_port == 55432
        version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
        assert version == "t313a1b2c3d4", f"Expected t313a1b2c3d4, got {version}"
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture()
def db_session(db_engine):
    """Per-test PostgreSQL session wrapped in a rolled-back transaction."""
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
    """FastAPI TestClient backed by rolled-back db_session."""
    def _override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app, headers=TRUSTED_ORIGIN) as tc:
        yield tc
    app.dependency_overrides.clear()


def _seed_user(db: Session, prefix: str, *, is_active: bool = True) -> User:
    u = User(
        email=f"t313a-{prefix}-{uuid.uuid4().hex[:8]}@acme.in",
        full_name=f"User {prefix}",
        password_hash=hash_password("StrongPass!123"),
        is_active=is_active,
    )
    db.add(u)
    db.flush()
    return u


def _seed_workspace_with_owner(db: Session, label: str) -> tuple[Workspace, User]:
    ws = Workspace(name=f"T3.13-A {label} {uuid.uuid4().hex[:6]}")
    owner = _seed_user(db, f"owner-{label}")
    db.add(ws)
    db.flush()
    db.add(
        Membership(
            workspace_id=ws.id,
            user_id=owner.id,
            role="owner",
            status="active",
        )
    )
    db.flush()
    return ws, owner


def _login(client: TestClient, email: str) -> str:
    resp = client.post(
        "/v1/auth/login",
        json={"email": email, "password": "StrongPass!123"},
        headers=TRUSTED_ORIGIN,
    )
    assert resp.status_code == 200, resp.text
    cookie = resp.cookies.get(SESSION_COOKIE_NAME)
    assert cookie
    return cookie


class TestT313AInvitationsAPI:
    """Focused T3.13-A invitation API tests."""

    def test_owner_create_list_accept_and_token_redaction(
        self, client: TestClient, db_session: Session
    ):
        ws, owner = _seed_workspace_with_owner(db_session, "happy")
        invitee = _seed_user(db_session, "invitee")

        owner_cookie = _login(client, owner.email)
        client.cookies.set(SESSION_COOKIE_NAME, owner_cookie)

        # Create invitation using mixed-case/whitespace email
        create_resp = client.post(
            f"/v1/workspaces/{ws.id}/invitations",
            json={"email": f"  {invitee.email.upper()}  ", "role": "accountant"},
        )
        assert create_resp.status_code == 201, create_resp.text
        assert "no-store" in create_resp.headers.get("cache-control", "").lower()
        created = create_resp.json()
        raw_token = created["invite_token"]
        assert raw_token
        assert created["email"] == invitee.email.lower()
        assert created["role"] == "accountant"
        assert created["status"] == "pending"

        # DB stores only SHA-256 digest, never raw token
        inv_id = uuid.UUID(created["id"])
        inv_row = db_session.get(WorkspaceInvitation, inv_id)
        assert inv_row is not None
        assert inv_row.token_hash == hash_portal_token(raw_token)
        assert inv_row.token_hash != raw_token

        # List excludes raw token and digest
        list_resp = client.get(f"/v1/workspaces/{ws.id}/invitations")
        assert list_resp.status_code == 200, list_resp.text
        listed = list_resp.json()
        assert len(listed) == 1
        assert "invite_token" not in listed[0]
        assert "token_hash" not in listed[0]
        assert raw_token not in list_resp.text
        assert inv_row.token_hash not in list_resp.text

        # Sign in as invitee and accept via JSON body
        invitee_cookie = _login(client, invitee.email)
        client.cookies.set(SESSION_COOKIE_NAME, invitee_cookie)
        accept_resp = client.post(
            "/v1/invitations/accept",
            json={"token": raw_token},
        )
        assert accept_resp.status_code == 200, accept_resp.text
        acc = accept_resp.json()
        assert acc["workspace_id"] == str(ws.id)
        assert acc["role"] == "accountant"
        assert acc["status"] == "active"
        assert acc["can_issue_invoice"] is False
        assert acc["can_refund"] is False
        assert acc["can_export"] is False

        # Audit events contain neither raw token nor token_hash
        events = list(
            db_session.scalars(
                select(AuditEvent).where(
                    AuditEvent.workspace_id == ws.id,
                    AuditEvent.resource_id == inv_id,
                )
            ).all()
        )
        actions = {e.action for e in events}
        assert {"invitation.created", "invitation.accepted"} <= actions
        for ev in events:
            dumped = json.dumps(ev.payload)
            assert raw_token not in dumped
            assert inv_row.token_hash not in dumped

        # Replaying accepted token returns 409
        replay_resp = client.post(
            "/v1/invitations/accept",
            json={"token": raw_token},
        )
        assert replay_resp.status_code == 409, replay_resp.text

    def test_rbac_disallowed_roles_and_inactive_or_missing_accounts(
        self, client: TestClient, db_session: Session
    ):
        ws, owner = _seed_workspace_with_owner(db_session, "rbac")
        staff_user = _seed_user(db_session, "staff")
        acct_user = _seed_user(db_session, "acct")
        auditor_user = _seed_user(db_session, "auditor")
        outsider = _seed_user(db_session, "outsider")
        inactive = _seed_user(db_session, "inactive", is_active=False)

        db_session.add_all(
            [
                Membership(workspace_id=ws.id, user_id=staff_user.id, role="staff", status="active"),
                Membership(workspace_id=ws.id, user_id=acct_user.id, role="accountant", status="active"),
                Membership(workspace_id=ws.id, user_id=auditor_user.id, role="auditor", status="active"),
            ]
        )
        db_session.flush()

        # Non-owners cannot create, list, or revoke
        for non_owner in (staff_user, acct_user, auditor_user, outsider):
            c = _login(client, non_owner.email)
            client.cookies.set(SESSION_COOKIE_NAME, c)
            r_post = client.post(
                f"/v1/workspaces/{ws.id}/invitations",
                json={"email": outsider.email, "role": "staff"},
            )
            assert r_post.status_code == 403
            r_get = client.get(f"/v1/workspaces/{ws.id}/invitations")
            assert r_get.status_code == 403
            r_del = client.delete(f"/v1/workspaces/{ws.id}/invitations/{uuid.uuid4()}")
            assert r_del.status_code == 403

        # Owner: disallowed role 'owner' -> 422; missing/inactive user -> 422
        owner_cookie = _login(client, owner.email)
        client.cookies.set(SESSION_COOKIE_NAME, owner_cookie)

        assert (
            client.post(
                f"/v1/workspaces/{ws.id}/invitations",
                json={"email": outsider.email, "role": "owner"},
            ).status_code
            == 422
        )
        assert (
            client.post(
                f"/v1/workspaces/{ws.id}/invitations",
                json={"email": f"missing-{uuid.uuid4().hex[:6]}@acme.in", "role": "staff"},
            ).status_code
            == 422
        )
        assert (
            client.post(
                f"/v1/workspaces/{ws.id}/invitations",
                json={"email": inactive.email, "role": "auditor"},
            ).status_code
            == 422
        )

        # Unauthenticated accept -> 401
        client.cookies.clear()
        assert (
            client.post("/v1/invitations/accept", json={"token": "some-token"}).status_code
            == 401
        )

    def test_trusted_origin_enforced_on_all_writes(
        self, client: TestClient, db_session: Session
    ):
        ws, owner = _seed_workspace_with_owner(db_session, "csrf")
        target = _seed_user(db_session, "target")
        owner_cookie = _login(client, owner.email)
        client.cookies.set(SESSION_COOKIE_NAME, owner_cookie)

        # Create with untrusted origin -> 403
        r1 = client.post(
            f"/v1/workspaces/{ws.id}/invitations",
            json={"email": target.email, "role": "staff"},
            headers=UNTRUSTED_ORIGIN,
        )
        assert r1.status_code == 403

        # Create validly to get ID and token
        r_ok = client.post(
            f"/v1/workspaces/{ws.id}/invitations",
            json={"email": target.email, "role": "staff"},
        )
        assert r_ok.status_code == 201
        inv_id = r_ok.json()["id"]
        raw_token = r_ok.json()["invite_token"]

        # Revoke with untrusted origin -> 403
        r2 = client.delete(
            f"/v1/workspaces/{ws.id}/invitations/{inv_id}",
            headers=UNTRUSTED_ORIGIN,
        )
        assert r2.status_code == 403

        # Accept with untrusted origin -> 403
        target_cookie = _login(client, target.email)
        client.cookies.set(SESSION_COOKIE_NAME, target_cookie)
        r3 = client.post(
            "/v1/invitations/accept",
            json={"token": raw_token},
            headers=UNTRUSTED_ORIGIN,
        )
        assert r3.status_code == 403

    def test_workspace_isolation_and_cross_workspace_revoke_404(
        self, client: TestClient, db_session: Session
    ):
        ws_a, owner_a = _seed_workspace_with_owner(db_session, "wsa")
        ws_b, owner_b = _seed_workspace_with_owner(db_session, "wsb")
        target = _seed_user(db_session, "iso-target")

        cookie_a = _login(client, owner_a.email)
        client.cookies.set(SESSION_COOKIE_NAME, cookie_a)
        r_create = client.post(
            f"/v1/workspaces/{ws_a.id}/invitations",
            json={"email": target.email, "role": "auditor"},
        )
        assert r_create.status_code == 201
        inv_a_id = r_create.json()["id"]
        token_a = r_create.json()["invite_token"]

        # Owner B cannot list or revoke WS A's invite
        cookie_b = _login(client, owner_b.email)
        client.cookies.set(SESSION_COOKIE_NAME, cookie_b)
        assert client.get(f"/v1/workspaces/{ws_a.id}/invitations").status_code == 403
        assert client.delete(f"/v1/workspaces/{ws_b.id}/invitations/{inv_a_id}").status_code == 404
        assert client.get(f"/v1/workspaces/{ws_b.id}/invitations").json() == []

        # Target accepts WS A's invite -> gets WS A access only, still 403 in WS B
        target_cookie = _login(client, target.email)
        client.cookies.set(SESSION_COOKIE_NAME, target_cookie)
        assert client.post("/v1/invitations/accept", json={"token": token_a}).status_code == 200
        assert client.get(f"/v1/workspaces/{ws_a.id}").status_code == 200
        assert client.get(f"/v1/workspaces/{ws_b.id}").status_code == 403

    def test_duplicate_unexpired_409_and_expired_replacement_transaction(
        self, client: TestClient, db_session: Session
    ):
        ws, owner = _seed_workspace_with_owner(db_session, "exp-repl")
        target = _seed_user(db_session, "exp-target")

        owner_cookie = _login(client, owner.email)
        client.cookies.set(SESSION_COOKIE_NAME, owner_cookie)

        r1 = client.post(
            f"/v1/workspaces/{ws.id}/invitations",
            json={"email": target.email, "role": "staff"},
        )
        assert r1.status_code == 201
        inv1_id = uuid.UUID(r1.json()["id"])
        token1 = r1.json()["invite_token"]

        # Duplicate unexpired invite -> 409
        r_dup = client.post(
            f"/v1/workspaces/{ws.id}/invitations",
            json={"email": target.email, "role": "auditor"},
        )
        assert r_dup.status_code == 409

        # Force invite 1 to be expired
        inv1 = db_session.get(WorkspaceInvitation, inv1_id)
        assert inv1 is not None
        inv1.expires_at = utc_now() - timedelta(minutes=5)
        db_session.flush()

        # Expired token returns 404 on accept
        target_cookie = _login(client, target.email)
        client.cookies.set(SESSION_COOKIE_NAME, target_cookie)
        assert client.post("/v1/invitations/accept", json={"token": token1}).status_code == 404

        # Owner creates replacement -> revokes expired invite + creates new invite atomically
        client.cookies.set(SESSION_COOKIE_NAME, owner_cookie)
        r2 = client.post(
            f"/v1/workspaces/{ws.id}/invitations",
            json={"email": target.email, "role": "accountant"},
        )
        assert r2.status_code == 201, r2.text
        inv2_id = uuid.UUID(r2.json()["id"])
        token2 = r2.json()["invite_token"]
        assert inv2_id != inv1_id

        db_session.refresh(inv1)
        assert inv1.revoked_at is not None
        assert inv1.revoked_by == owner.id

        # Old token still 404; replacement token succeeds
        client.cookies.set(SESSION_COOKIE_NAME, target_cookie)
        assert client.post("/v1/invitations/accept", json={"token": token1}).status_code == 404
        r_acc = client.post("/v1/invitations/accept", json={"token": token2})
        assert r_acc.status_code == 200
        assert r_acc.json()["role"] == "accountant"

    def test_revoke_blocks_accept_and_accepted_cannot_be_revoked(
        self, client: TestClient, db_session: Session
    ):
        ws, owner = _seed_workspace_with_owner(db_session, "revoke")
        u1 = _seed_user(db_session, "rev-u1")
        u2 = _seed_user(db_session, "acc-u2")

        owner_cookie = _login(client, owner.email)
        client.cookies.set(SESSION_COOKIE_NAME, owner_cookie)

        r1 = client.post(
            f"/v1/workspaces/{ws.id}/invitations",
            json={"email": u1.email, "role": "staff"},
        )
        assert r1.status_code == 201
        inv1_id = r1.json()["id"]
        token1 = r1.json()["invite_token"]

        rev_resp = client.delete(f"/v1/workspaces/{ws.id}/invitations/{inv1_id}")
        assert rev_resp.status_code == 200
        assert rev_resp.json()["status"] == "revoked"

        # Accept revoked token -> 404
        u1_cookie = _login(client, u1.email)
        client.cookies.set(SESSION_COOKIE_NAME, u1_cookie)
        assert client.post("/v1/invitations/accept", json={"token": token1}).status_code == 404

        # Second invite accepted, then revoke -> 409
        client.cookies.set(SESSION_COOKIE_NAME, owner_cookie)
        r2 = client.post(
            f"/v1/workspaces/{ws.id}/invitations",
            json={"email": u2.email, "role": "auditor"},
        )
        assert r2.status_code == 201
        inv2_id = r2.json()["id"]
        token2 = r2.json()["invite_token"]

        u2_cookie = _login(client, u2.email)
        client.cookies.set(SESSION_COOKIE_NAME, u2_cookie)
        assert client.post("/v1/invitations/accept", json={"token": token2}).status_code == 200

        client.cookies.set(SESSION_COOKIE_NAME, owner_cookie)
        assert client.delete(f"/v1/workspaces/{ws.id}/invitations/{inv2_id}").status_code == 409

    def test_wrong_account_acceptance_rejected_without_consuming_invite(
        self, client: TestClient, db_session: Session
    ):
        ws, owner = _seed_workspace_with_owner(db_session, "wrong-acct")
        intended = _seed_user(db_session, "intended")
        wrong = _seed_user(db_session, "wrong")

        owner_cookie = _login(client, owner.email)
        client.cookies.set(SESSION_COOKIE_NAME, owner_cookie)
        r = client.post(
            f"/v1/workspaces/{ws.id}/invitations",
            json={"email": intended.email, "role": "staff"},
        )
        assert r.status_code == 201
        inv_id = uuid.UUID(r.json()["id"])
        token = r.json()["invite_token"]

        # Wrong account -> 403, invite untouched
        wrong_cookie = _login(client, wrong.email)
        client.cookies.set(SESSION_COOKIE_NAME, wrong_cookie)
        r_wrong = client.post("/v1/invitations/accept", json={"token": token})
        assert r_wrong.status_code == 403

        inv_row = db_session.get(WorkspaceInvitation, inv_id)
        assert inv_row is not None and inv_row.accepted_at is None

        # Intended account can still accept -> 200
        intended_cookie = _login(client, intended.email)
        client.cookies.set(SESSION_COOKIE_NAME, intended_cookie)
        assert client.post("/v1/invitations/accept", json={"token": token}).status_code == 200

    @pytest.mark.parametrize("existing_status", ["active", "suspended"])
    def test_existing_active_and_suspended_memberships_rejected_without_changing_access(
        self, client: TestClient, db_session: Session, existing_status: str
    ):
        ws, owner = _seed_workspace_with_owner(db_session, f"exist-{existing_status}")
        member_user = _seed_user(db_session, f"mem-{existing_status}")
        existing_m = Membership(
            workspace_id=ws.id,
            user_id=member_user.id,
            role="auditor",
            can_export=True,
            status=existing_status,
        )
        db_session.add(existing_m)
        db_session.flush()

        # Creating invite for existing active or suspended member -> 409
        owner_cookie = _login(client, owner.email)
        client.cookies.set(SESSION_COOKIE_NAME, owner_cookie)
        r_create = client.post(
            f"/v1/workspaces/{ws.id}/invitations",
            json={"email": member_user.email, "role": "accountant"},
        )
        assert r_create.status_code == 409

        # Even if a pending invite existed before membership was inserted, accept returns 409 without altering membership
        raw_tok = f"manual-tok-{uuid.uuid4().hex}"
        inv = WorkspaceInvitation(
            workspace_id=ws.id,
            email=member_user.email.lower(),
            role="accountant",
            token_hash=hash_portal_token(raw_tok),
            invited_by=owner.id,
            expires_at=utc_now() + timedelta(days=7),
        )
        db_session.add(inv)
        db_session.flush()

        mem_cookie = _login(client, member_user.email)
        client.cookies.set(SESSION_COOKIE_NAME, mem_cookie)
        r_accept = client.post("/v1/invitations/accept", json={"token": raw_tok})
        assert r_accept.status_code == 409

        db_session.refresh(existing_m)
        db_session.refresh(inv)
        assert existing_m.role == "auditor"
        assert existing_m.can_export is True
        assert existing_m.status == existing_status
        assert inv.accepted_at is None

        # Suspended member remains blocked from workspace access
        ws_get = client.get(f"/v1/workspaces/{ws.id}")
        expected_code = 200 if existing_status == "active" else 403
        assert ws_get.status_code == expected_code

    def test_concurrent_acceptance_creates_one_membership_and_one_audit_event(
        self, db_engine
    ):
        SessionLocal = sessionmaker(bind=db_engine, autoflush=False, autocommit=False)
        ws_id = uuid.uuid4()
        owner_id = uuid.uuid4()
        invitee_id = uuid.uuid4()
        owner_email = f"t313a-conc-own-{uuid.uuid4().hex[:8]}@acme.in"
        invitee_email = f"t313a-conc-inv-{uuid.uuid4().hex[:8]}@acme.in"

        with SessionLocal() as seed_db:
            ws = Workspace(id=ws_id, name="T3.13-A Concurrency WS")
            owner = User(
                id=owner_id,
                email=owner_email,
                full_name="Conc Owner",
                password_hash=hash_password("StrongPass!123"),
                is_active=True,
            )
            invitee = User(
                id=invitee_id,
                email=invitee_email,
                full_name="Conc Invitee",
                password_hash=hash_password("StrongPass!123"),
                is_active=True,
            )
            seed_db.add_all([ws, owner, invitee])
            seed_db.flush()
            seed_db.add(
                Membership(
                    workspace_id=ws_id,
                    user_id=owner_id,
                    role="owner",
                    status="active",
                )
            )
            seed_db.commit()

        def _real_get_db():
            s = SessionLocal()
            try:
                yield s
            finally:
                s.close()

        app.dependency_overrides[get_db] = _real_get_db
        try:
            with TestClient(app, headers=TRUSTED_ORIGIN) as tc:
                owner_cookie = _login(tc, owner_email)
                tc.cookies.set(SESSION_COOKIE_NAME, owner_cookie)
                r_inv = tc.post(
                    f"/v1/workspaces/{ws_id}/invitations",
                    json={"email": invitee_email, "role": "staff"},
                )
                assert r_inv.status_code == 201, r_inv.text
                inv_id = uuid.UUID(r_inv.json()["id"])
                raw_token = r_inv.json()["invite_token"]

                invitee_cookie = _login(tc, invitee_email)

            results: list[int] = []
            errors: list[Exception] = []
            barrier = threading.Barrier(2)

            def _accept_worker():
                try:
                    with TestClient(app, headers=TRUSTED_ORIGIN) as worker_tc:
                        worker_tc.cookies.set(SESSION_COOKIE_NAME, invitee_cookie)
                        barrier.wait(timeout=5)
                        resp = worker_tc.post(
                            "/v1/invitations/accept",
                            json={"token": raw_token},
                        )
                        results.append(resp.status_code)
                except Exception as exc:
                    errors.append(exc)

            t1 = threading.Thread(target=_accept_worker)
            t2 = threading.Thread(target=_accept_worker)
            t1.start()
            t2.start()
            t1.join()
            t2.join()

            assert not errors, f"Thread errors: {errors}"
            assert sorted(results) == [200, 409], f"Expected [200, 409], got {results}"

            with SessionLocal() as check_db:
                mem_count = check_db.scalar(
                    select(func.count(Membership.id)).where(
                        Membership.workspace_id == ws_id,
                        Membership.user_id == invitee_id,
                    )
                )
                assert mem_count == 1, f"Expected 1 membership, got {mem_count}"

                acc_audit_count = check_db.scalar(
                    select(func.count(AuditEvent.id)).where(
                        AuditEvent.workspace_id == ws_id,
                        AuditEvent.resource_id == inv_id,
                        AuditEvent.action == "invitation.accepted",
                    )
                )
                assert acc_audit_count == 1, f"Expected 1 acceptance audit event, got {acc_audit_count}"
        finally:
            app.dependency_overrides.clear()
            with SessionLocal() as cleanup_db:
                cleanup_db.execute(delete(Workspace).where(Workspace.id == ws_id))
                cleanup_db.execute(delete(User).where(User.id.in_([owner_id, invitee_id])))
                cleanup_db.commit()
