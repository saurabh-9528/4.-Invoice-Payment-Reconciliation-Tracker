"""T3.7 Quotes HTTP API — focused verification tests.

Run against disposable PostgreSQL port 55432 at Alembic head t313a1b2c3d4:
    DATABASE_URL=postgresql+psycopg2://invoice_app:<pw>@127.0.0.1:55432/invoice_tracker \
        python -m pytest tests/test_t37_quotes_api.py tests/test_quotes_t37.py -v
"""

import sys
import threading
import uuid
from datetime import date, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import settings
from app.core.database import get_db
from app.core.security import SESSION_COOKIE_NAME, hash_password
from app.main import app
from app.models.base import utc_now
from app.models.core import (
    AuditEvent,
    Customer,
    Invoice,
    InvoiceLine,
    Membership,
    User,
    Workspace,
)
from app.models.quote_lines import QuoteLine
from app.models.quotes import Quote

TRUSTED_ORIGIN = {"Origin": "http://localhost:3000"}
UNTRUSTED_ORIGIN = {"Origin": "https://evil.example"}


@pytest.fixture(scope="module")
def db_engine():
    """Verify disposable PostgreSQL identity on port 55432 at revision t313a1b2c3d4."""
    parsed = make_url(settings.database_url)
    safe_url = parsed.render_as_string(hide_password=True)
    assert parsed.port == 55432, f"Expected port 55432 for {safe_url!r}, got {parsed.port}"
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
            for row in conn.execute(text("SELECT version_num FROM alembic_version")).fetchall()
        ]
        assert revs == ["t313a1b2c3d4"], f"Expected ['t313a1b2c3d4'], got {revs!r}"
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


def _seed_user(db: Session, prefix: str) -> User:
    u = User(
        email=f"t37-{prefix}-{uuid.uuid4().hex[:8]}@acme.in",
        full_name=f"T37 {prefix}",
        password_hash=hash_password("StrongPass!123"),
        is_active=True,
    )
    db.add(u)
    db.flush()
    return u


def _seed_workspace(db: Session, name: str) -> Workspace:
    ws = Workspace(name=name, timezone="Asia/Kolkata", base_currency="INR")
    db.add(ws)
    db.flush()
    return ws


def _seed_membership(
    db: Session, ws: Workspace, user: User, role: str, *, status: str = "active"
) -> Membership:
    m = Membership(workspace_id=ws.id, user_id=user.id, role=role, status=status)
    db.add(m)
    db.flush()
    return m


def _seed_customer(db: Session, ws: Workspace, name: str = "Client A") -> Customer:
    c = Customer(
        workspace_id=ws.id,
        name=name,
        email=f"cust-{uuid.uuid4().hex[:8]}@client.in",
        is_archived=False,
    )
    db.add(c)
    db.flush()
    return c


def _login(client: TestClient, email: str) -> str:
    res = client.post(
        "/v1/auth/login",
        json={"email": email, "password": "StrongPass!123"},
        headers=TRUSTED_ORIGIN,
    )
    assert res.status_code == 200, res.text
    return res.cookies[SESSION_COOKIE_NAME]


def _quote_payload(customer_id: uuid.UUID, **overrides) -> dict:
    payload = {
        "customer_id": str(customer_id),
        "lines": [
            {
                "description": "Consulting Retainer",
                "sac_hsn_code": "998314",
                "quantity_milli": 1000,
                "unit_price_minor": 100000,
            }
        ],
    }
    payload.update(overrides)
    return payload


class TestT37QuotesHTTP:
    """Focused HTTP contract tests for /v1/workspaces/{workspace_id}/quotes."""

    def test_rbac_and_trusted_origin(self, client: TestClient, db_session: Session):
        ws = _seed_workspace(db_session, "T37 RBAC WS")
        owner = _seed_user(db_session, "owner")
        accountant = _seed_user(db_session, "acct")
        staff = _seed_user(db_session, "staff")
        auditor = _seed_user(db_session, "auditor")
        suspended = _seed_user(db_session, "susp")
        _seed_membership(db_session, ws, owner, "owner")
        _seed_membership(db_session, ws, accountant, "accountant")
        _seed_membership(db_session, ws, staff, "staff")
        _seed_membership(db_session, ws, auditor, "auditor")
        _seed_membership(db_session, ws, suspended, "staff", status="suspended")
        cust = _seed_customer(db_session, ws)

        # Unauthenticated -> 401
        assert client.get(f"/v1/workspaces/{ws.id}/quotes").status_code == 401
        assert (
            client.post(
                f"/v1/workspaces/{ws.id}/quotes",
                json=_quote_payload(cust.id),
            ).status_code
            == 401
        )

        # Staff can create, edit, accept, convert
        staff_cookie = _login(client, staff.email)
        client.cookies.set(SESSION_COOKIE_NAME, staff_cookie)
        r_staff = client.post(
            f"/v1/workspaces/{ws.id}/quotes",
            json=_quote_payload(cust.id),
        )
        assert r_staff.status_code == 201, r_staff.text
        q_staff = r_staff.json()

        # Untrusted Origin rejected (403) on POST and PATCH writes
        assert (
            client.post(
                f"/v1/workspaces/{ws.id}/quotes",
                json=_quote_payload(cust.id),
                headers=UNTRUSTED_ORIGIN,
            ).status_code
            == 403
        )
        assert (
            client.patch(
                f"/v1/workspaces/{ws.id}/quotes/{q_staff['id']}",
                json={"expected_version": q_staff["version"], "status": "sent"},
                headers=UNTRUSTED_ORIGIN,
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/v1/workspaces/{ws.id}/quotes/{q_staff['id']}/accept",
                json={},
                headers=UNTRUSTED_ORIGIN,
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/v1/workspaces/{ws.id}/quotes/{q_staff['id']}/convert",
                headers=UNTRUSTED_ORIGIN,
            ).status_code
            == 403
        )

        # Missing Origin header also rejected (403)
        with TestClient(app) as bare_tc:
            bare_tc.cookies.set(SESSION_COOKIE_NAME, staff_cookie)
            assert (
                bare_tc.post(
                    f"/v1/workspaces/{ws.id}/quotes",
                    json=_quote_payload(cust.id),
                ).status_code
                == 403
            )

        # Auditor can read, denied writes (403)
        auditor_cookie = _login(client, auditor.email)
        client.cookies.set(SESSION_COOKIE_NAME, auditor_cookie)
        assert client.get(f"/v1/workspaces/{ws.id}/quotes").status_code == 200
        assert client.get(f"/v1/workspaces/{ws.id}/quotes/{q_staff['id']}").status_code == 200
        assert (
            client.post(
                f"/v1/workspaces/{ws.id}/quotes",
                json=_quote_payload(cust.id),
            ).status_code
            == 403
        )
        assert (
            client.patch(
                f"/v1/workspaces/{ws.id}/quotes/{q_staff['id']}",
                json={"expected_version": q_staff["version"], "status": "sent"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/v1/workspaces/{ws.id}/quotes/{q_staff['id']}/accept",
                json={},
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/v1/workspaces/{ws.id}/quotes/{q_staff['id']}/convert",
            ).status_code
            == 403
        )

        # Suspended member denied (403)
        susp_cookie = _login(client, suspended.email)
        client.cookies.set(SESSION_COOKIE_NAME, susp_cookie)
        assert client.get(f"/v1/workspaces/{ws.id}/quotes").status_code == 403

        # Accountant and Owner allowed on lifecycle writes
        acct_cookie = _login(client, accountant.email)
        client.cookies.set(SESSION_COOKIE_NAME, acct_cookie)
        r_acct = client.post(
            f"/v1/workspaces/{ws.id}/quotes",
            json=_quote_payload(cust.id),
        )
        assert r_acct.status_code == 201
        owner_cookie = _login(client, owner.email)
        client.cookies.set(SESSION_COOKIE_NAME, owner_cookie)
        assert (
            client.post(
                f"/v1/workspaces/{ws.id}/quotes/{r_acct.json()['id']}/accept",
                json={},
            ).status_code
            == 200
        )

    def test_cross_workspace_isolation(self, client: TestClient, db_session: Session):
        ws_a = _seed_workspace(db_session, "T37 WS A")
        ws_b = _seed_workspace(db_session, "T37 WS B")
        owner_a = _seed_user(db_session, "own-a")
        owner_b = _seed_user(db_session, "own-b")
        _seed_membership(db_session, ws_a, owner_a, "owner")
        _seed_membership(db_session, ws_b, owner_b, "owner")
        cust_a = _seed_customer(db_session, ws_a, "Cust A")
        cust_b = _seed_customer(db_session, ws_b, "Cust B")

        cookie_a = _login(client, owner_a.email)
        client.cookies.set(SESSION_COOKIE_NAME, cookie_a)
        r_create_a = client.post(
            f"/v1/workspaces/{ws_a.id}/quotes",
            json=_quote_payload(cust_a.id),
        )
        assert r_create_a.status_code == 201
        quote_a_id = r_create_a.json()["id"]

        # Creating quote in WS A using WS B's customer_id -> 404
        assert (
            client.post(
                f"/v1/workspaces/{ws_a.id}/quotes",
                json=_quote_payload(cust_b.id),
            ).status_code
            == 404
        )

        # Owner B cannot access WS A path (403), and sees 404 when passing quote_a_id under WS B
        cookie_b = _login(client, owner_b.email)
        client.cookies.set(SESSION_COOKIE_NAME, cookie_b)
        assert client.get(f"/v1/workspaces/{ws_a.id}/quotes").status_code == 403
        assert (
            client.post(
                f"/v1/workspaces/{ws_a.id}/quotes",
                json=_quote_payload(cust_a.id),
            ).status_code
            == 403
        )
        assert client.get(f"/v1/workspaces/{ws_b.id}/quotes").json() == []
        assert (
            client.get(f"/v1/workspaces/{ws_b.id}/quotes/{quote_a_id}").status_code == 404
        )
        assert (
            client.patch(
                f"/v1/workspaces/{ws_b.id}/quotes/{quote_a_id}",
                json={"expected_version": 1, "status": "sent"},
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/v1/workspaces/{ws_b.id}/quotes/{quote_a_id}/accept",
                json={},
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/v1/workspaces/{ws_b.id}/quotes/{quote_a_id}/convert",
            ).status_code
            == 404
        )

    def test_stale_edits_and_lifecycle_validation(
        self, client: TestClient, db_session: Session
    ):
        ws = _seed_workspace(db_session, "T37 Stale & Lifecycle WS")
        owner = _seed_user(db_session, "life-own")
        _seed_membership(db_session, ws, owner, "owner")
        cust = _seed_customer(db_session, ws)
        client.cookies.set(SESSION_COOKIE_NAME, _login(client, owner.email))

        # Invalid dates on create -> 422
        assert (
            client.post(
                f"/v1/workspaces/{ws.id}/quotes",
                json=_quote_payload(
                    cust.id,
                    quoted_date="2026-12-10",
                    valid_until="2026-12-09",
                ),
            ).status_code
            == 422
        )

        # Create quote 1 (draft, version=1)
        r1 = client.post(
            f"/v1/workspaces/{ws.id}/quotes",
            json=_quote_payload(cust.id, reference_number="Q-DUP-01"),
        )
        assert r1.status_code == 201
        q1 = r1.json()
        assert q1["version"] == 1
        assert q1["status"] == "draft"

        # Duplicate reference_number in same workspace -> 409
        assert (
            client.post(
                f"/v1/workspaces/{ws.id}/quotes",
                json=_quote_payload(cust.id, reference_number="Q-DUP-01"),
            ).status_code
            == 409
        )

        # Cannot convert while draft -> 409
        assert (
            client.post(
                f"/v1/workspaces/{ws.id}/quotes/{q1['id']}/convert",
            ).status_code
            == 409
        )

        # Stale expected_version on PATCH -> 409 (zero mutation)
        assert (
            client.patch(
                f"/v1/workspaces/{ws.id}/quotes/{q1['id']}",
                json={"expected_version": 99, "status": "sent"},
            ).status_code
            == 409
        )

        # Cannot jump to accepted/converted via PATCH -> 409; bogus status -> 422
        assert (
            client.patch(
                f"/v1/workspaces/{ws.id}/quotes/{q1['id']}",
                json={"expected_version": 1, "status": "accepted"},
            ).status_code
            == 409
        )
        assert (
            client.patch(
                f"/v1/workspaces/{ws.id}/quotes/{q1['id']}",
                json={"expected_version": 1, "status": "bogus"},
            ).status_code
            == 422
        )

        # Valid PATCH draft -> sent bumps version to 2; re-using expected_version=1 returns 409
        r_sent = client.patch(
            f"/v1/workspaces/{ws.id}/quotes/{q1['id']}",
            json={"expected_version": 1, "status": "sent"},
        )
        assert r_sent.status_code == 200
        assert r_sent.json()["status"] == "sent"
        assert r_sent.json()["version"] == 2
        assert (
            client.patch(
                f"/v1/workspaces/{ws.id}/quotes/{q1['id']}",
                json={"expected_version": 1, "status": "declined"},
            ).status_code
            == 409
        )

        # Cannot convert while sent -> 409
        assert (
            client.post(
                f"/v1/workspaces/{ws.id}/quotes/{q1['id']}/convert",
            ).status_code
            == 409
        )

        # Decline sent quote with expected_version=2 -> version=3, terminal
        r_dec = client.patch(
            f"/v1/workspaces/{ws.id}/quotes/{q1['id']}",
            json={"expected_version": 2, "status": "declined"},
        )
        assert r_dec.status_code == 200
        assert r_dec.json()["status"] == "declined"
        assert r_dec.json()["version"] == 3

        # Declined quote rejects PATCH, accept, and convert -> 409
        assert (
            client.patch(
                f"/v1/workspaces/{ws.id}/quotes/{q1['id']}",
                json={"expected_version": 3, "status": "sent"},
            ).status_code
            == 409
        )
        assert (
            client.post(
                f"/v1/workspaces/{ws.id}/quotes/{q1['id']}/accept",
                json={},
            ).status_code
            == 409
        )
        assert (
            client.post(
                f"/v1/workspaces/{ws.id}/quotes/{q1['id']}/convert",
            ).status_code
            == 409
        )

    def test_newly_created_quote_edit_accept_convert_and_repeat_200(
        self, client: TestClient, db_session: Session
    ):
        ws = _seed_workspace(db_session, "T37 Newly Created WS")
        owner = _seed_user(db_session, "conv-own")
        _seed_membership(db_session, ws, owner, "owner")
        cust = _seed_customer(db_session, ws)
        client.cookies.set(SESSION_COOKIE_NAME, _login(client, owner.email))

        # Create quote (ROUND_HALF_UP check: (1500 * 333 + 500) // 1000 == 500)
        r_create = client.post(
            f"/v1/workspaces/{ws.id}/quotes",
            json=_quote_payload(
                cust.id,
                valid_until=(date.today() + timedelta(days=14)).isoformat(),
                lines=[
                    {
                        "description": "Design Hours",
                        "sac_hsn_code": "998314",
                        "quantity_milli": 1500,
                        "unit_price_minor": 333,
                    },
                    {
                        "description": "Setup Fee",
                        "quantity_milli": 2000,
                        "unit_price_minor": 125000,
                    },
                ],
            ),
        )
        assert r_create.status_code == 201, r_create.text
        created = r_create.json()
        assert created["quoted_amount_minor"] == 250500
        assert len(created["lines"]) == 2

        # Edit lines before acceptance with expected_version=1 -> version=2, total updated
        r_patch = client.patch(
            f"/v1/workspaces/{ws.id}/quotes/{created['id']}",
            json={
                "expected_version": 1,
                "status": "sent",
                "lines": [
                    {
                        "description": "Updated Retainer",
                        "sac_hsn_code": "998314",
                        "quantity_milli": 2000,
                        "unit_price_minor": 150000,
                    }
                ],
            },
        )
        assert r_patch.status_code == 200, r_patch.text
        patched = r_patch.json()
        assert patched["quoted_amount_minor"] == 300000
        assert patched["status"] == "sent"
        assert patched["version"] == 2

        # Accept with stale version -> 409, then accept with {} -> 200 (version=3)
        assert (
            client.post(
                f"/v1/workspaces/{ws.id}/quotes/{created['id']}/accept",
                json={"expected_version": 1},
            ).status_code
            == 409
        )
        r_accept = client.post(
            f"/v1/workspaces/{ws.id}/quotes/{created['id']}/accept",
            json={},
        )
        assert r_accept.status_code == 200, r_accept.text
        assert r_accept.json()["status"] == "accepted"
        assert r_accept.json()["version"] == 3

        # Accepted quote cannot be edited or re-accepted -> 409
        assert (
            client.patch(
                f"/v1/workspaces/{ws.id}/quotes/{created['id']}",
                json={"expected_version": 3, "status": "declined"},
            ).status_code
            == 409
        )
        assert (
            client.post(
                f"/v1/workspaces/{ws.id}/quotes/{created['id']}/accept",
                json={},
            ).status_code
            == 409
        )

        # First conversion -> 201 Created, replayed=False
        r_conv1 = client.post(
            f"/v1/workspaces/{ws.id}/quotes/{created['id']}/convert",
        )
        assert r_conv1.status_code == 201, r_conv1.text
        c1 = r_conv1.json()
        assert c1["quote_id"] == created["id"]
        assert c1["status"] == "converted"
        assert c1["replayed"] is False
        assert c1["subtotal_minor"] == 300000
        assert c1["tax_total_minor"] == 0
        assert c1["total_minor"] == 300000
        assert c1["line_count"] == 1
        draft_id = c1["draft_invoice_id"]

        # Repeat conversion -> 200 OK with original draft ID and persisted totals
        r_conv2 = client.post(
            f"/v1/workspaces/{ws.id}/quotes/{created['id']}/convert",
        )
        assert r_conv2.status_code == 200, r_conv2.text
        c2 = r_conv2.json()
        assert c2 == {
            "quote_id": created["id"],
            "draft_invoice_id": draft_id,
            "status": "converted",
            "replayed": True,
            "subtotal_minor": 300000,
            "tax_total_minor": 0,
            "total_minor": 300000,
            "line_count": 1,
        }

        # Converted quote rejects PATCH & accept -> 409; GET shows converted_invoice_id
        r_get = client.get(f"/v1/workspaces/{ws.id}/quotes/{created['id']}")
        assert r_get.status_code == 200
        assert r_get.json()["status"] == "converted"
        assert r_get.json()["converted_invoice_id"] == draft_id
        assert (
            client.patch(
                f"/v1/workspaces/{ws.id}/quotes/{created['id']}",
                json={"expected_version": r_get.json()["version"], "status": "declined"},
            ).status_code
            == 409
        )
        assert (
            client.post(
                f"/v1/workspaces/{ws.id}/quotes/{created['id']}/accept",
                json={},
            ).status_code
            == 409
        )

        # Verify persisted DB state: exactly 1 draft invoice, 1 line, 1 conversion audit event
        inv_count = db_session.scalar(
            select(func.count(Invoice.id)).where(
                Invoice.workspace_id == ws.id,
                Invoice.id == uuid.UUID(draft_id),
            )
        )
        assert inv_count == 1
        draft_row = db_session.get(Invoice, uuid.UUID(draft_id))
        assert draft_row is not None
        assert draft_row.lifecycle_status == "draft"
        assert draft_row.payment_status == "unpaid"
        assert draft_row.total_minor == 300000
        audit_count = db_session.scalar(
            select(func.count(AuditEvent.id)).where(
                AuditEvent.workspace_id == ws.id,
                AuditEvent.resource_id == uuid.UUID(created["id"]),
                AuditEvent.action == "quote.converted",
            )
        )
        assert audit_count == 1

    def test_convert_quote_with_existing_db_lines_and_repeat_200(
        self, client: TestClient, db_session: Session
    ):
        ws = _seed_workspace(db_session, "T37 Existing Lines WS")
        owner = _seed_user(db_session, "existing-own")
        _seed_membership(db_session, ws, owner, "owner")
        cust = _seed_customer(db_session, ws)

        # Seed a pre-existing accepted quote with persisted QuoteLine rows in DB
        quote = Quote(
            id=uuid.uuid4(),
            workspace_id=ws.id,
            customer_id=cust.id,
            reference_number=f"Q-EXIST-{uuid.uuid4().hex[:6].upper()}",
            status="accepted",
            quoted_amount_minor=150000,
            quoted_date=date(2026, 12, 1),
            valid_until=date(2026, 12, 31),
            version=2,
            created_at=utc_now(),
            updated_at=utc_now(),
        )
        db_session.add(quote)
        db_session.flush()
        db_session.add_all(
            [
                QuoteLine(
                    id=uuid.uuid4(),
                    workspace_id=ws.id,
                    quote_id=quote.id,
                    line_order=1,
                    description="Pre-existing Item 1",
                    sac_hsn_code="998313",
                    quantity_milli=1000,
                    unit_price_minor=100000,
                    tax_rate_bps=0,
                    tax_amount_minor=0,
                    line_total_minor=100000,
                ),
                QuoteLine(
                    id=uuid.uuid4(),
                    workspace_id=ws.id,
                    quote_id=quote.id,
                    line_order=2,
                    description="Pre-existing Item 2",
                    sac_hsn_code="998314",
                    quantity_milli=500,
                    unit_price_minor=100000,
                    tax_rate_bps=0,
                    tax_amount_minor=0,
                    line_total_minor=50000,
                ),
            ]
        )
        db_session.flush()

        client.cookies.set(SESSION_COOKIE_NAME, _login(client, owner.email))

        # Initial convert -> 201 Created copying both pre-existing QuoteLine rows
        r1 = client.post(f"/v1/workspaces/{ws.id}/quotes/{quote.id}/convert")
        assert r1.status_code == 201, r1.text
        body1 = r1.json()
        assert body1["replayed"] is False
        assert body1["subtotal_minor"] == 150000
        assert body1["tax_total_minor"] == 0
        assert body1["total_minor"] == 150000
        assert body1["line_count"] == 2
        draft_id = uuid.UUID(body1["draft_invoice_id"])

        inv_lines = db_session.scalars(
            select(InvoiceLine)
            .where(InvoiceLine.workspace_id == ws.id, InvoiceLine.invoice_id == draft_id)
            .order_by(InvoiceLine.line_order.asc())
        ).all()
        assert [(ln.description, ln.sac_hsn_code, ln.line_total_minor) for ln in inv_lines] == [
            ("Pre-existing Item 1", "998313", 100000),
            ("Pre-existing Item 2", "998314", 50000),
        ]

        # Repeat convert -> 200 OK with persisted totals and 1 invoice row
        r2 = client.post(f"/v1/workspaces/{ws.id}/quotes/{quote.id}/convert")
        assert r2.status_code == 200, r2.text
        assert r2.json() == {
            "quote_id": str(quote.id),
            "draft_invoice_id": str(draft_id),
            "status": "converted",
            "replayed": True,
            "subtotal_minor": 150000,
            "tax_total_minor": 0,
            "total_minor": 150000,
            "line_count": 2,
        }

    def test_concurrent_conversion_yields_one_draft_and_one_audit_event(
        self, db_engine
    ):
        SessionLocal = sessionmaker(bind=db_engine, autoflush=False, autocommit=False)
        ws_id = uuid.uuid4()
        owner_id = uuid.uuid4()
        owner_email = f"t37-conc-{uuid.uuid4().hex[:8]}@acme.in"

        with SessionLocal() as seed_db:
            ws = Workspace(
                id=ws_id,
                name="T37 Concurrency WS",
                timezone="Asia/Kolkata",
                base_currency="INR",
            )
            owner = User(
                id=owner_id,
                email=owner_email,
                full_name="T37 Conc Owner",
                password_hash=hash_password("StrongPass!123"),
                is_active=True,
            )
            seed_db.add_all([ws, owner])
            seed_db.flush()
            seed_db.add(
                Membership(
                    workspace_id=ws_id,
                    user_id=owner_id,
                    role="owner",
                    status="active",
                )
            )
            cust = Customer(
                workspace_id=ws_id,
                name="Conc Client",
                email=f"t37-conc-cust-{uuid.uuid4().hex[:8]}@client.in",
                is_archived=False,
            )
            seed_db.add(cust)
            seed_db.flush()
            cust_id = cust.id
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
                r_create = tc.post(
                    f"/v1/workspaces/{ws_id}/quotes",
                    json=_quote_payload(
                        cust_id,
                        lines=[
                            {
                                "description": "Parallel Item",
                                "quantity_milli": 2000,
                                "unit_price_minor": 75000,
                            }
                        ],
                    ),
                )
                assert r_create.status_code == 201, r_create.text
                quote_id = r_create.json()["id"]
                assert (
                    tc.post(
                        f"/v1/workspaces/{ws_id}/quotes/{quote_id}/accept",
                        json={},
                    ).status_code
                    == 200
                )

            outcomes: list[tuple[int, dict]] = []
            errors: list[Exception] = []
            lock = threading.Lock()
            barrier = threading.Barrier(2)

            def _convert_worker():
                try:
                    with TestClient(app, headers=TRUSTED_ORIGIN) as worker_tc:
                        worker_tc.cookies.set(SESSION_COOKIE_NAME, owner_cookie)
                        barrier.wait(timeout=5)
                        resp = worker_tc.post(
                            f"/v1/workspaces/{ws_id}/quotes/{quote_id}/convert",
                        )
                        with lock:
                            outcomes.append((resp.status_code, resp.json()))
                except Exception as exc:
                    with lock:
                        errors.append(exc)

            t1 = threading.Thread(target=_convert_worker)
            t2 = threading.Thread(target=_convert_worker)
            t1.start()
            t2.start()
            t1.join(timeout=30)
            t2.join(timeout=30)

            assert not errors, f"Thread errors: {errors}"
            assert len(outcomes) == 2
            statuses = sorted(code for code, _ in outcomes)
            assert statuses == [200, 201], f"Expected [200, 201], got {outcomes}"

            bodies = [body for _, body in outcomes]
            assert bodies[0]["draft_invoice_id"] == bodies[1]["draft_invoice_id"]
            assert {bodies[0]["replayed"], bodies[1]["replayed"]} == {False, True}
            for body in bodies:
                assert body["quote_id"] == quote_id
                assert body["status"] == "converted"
                assert body["subtotal_minor"] == 150000
                assert body["tax_total_minor"] == 0
                assert body["total_minor"] == 150000
                assert body["line_count"] == 1

            with SessionLocal() as check_db:
                inv_count = check_db.scalar(
                    select(func.count(Invoice.id)).where(Invoice.workspace_id == ws_id)
                )
                assert inv_count == 1, f"Expected 1 draft invoice, got {inv_count}"

                audit_count = check_db.scalar(
                    select(func.count(AuditEvent.id)).where(
                        AuditEvent.workspace_id == ws_id,
                        AuditEvent.resource_id == uuid.UUID(quote_id),
                        AuditEvent.action == "quote.converted",
                    )
                )
                assert audit_count == 1, f"Expected 1 conversion audit event, got {audit_count}"

                q_row = check_db.get(Quote, uuid.UUID(quote_id))
                assert q_row is not None
                assert q_row.status == "converted"
                assert str(q_row.converted_invoice_id) == bodies[0]["draft_invoice_id"]
        finally:
            app.dependency_overrides.clear()
            with SessionLocal() as cleanup_db:
                cleanup_db.execute(delete(Quote).where(Quote.workspace_id == ws_id))
                cleanup_db.execute(delete(Invoice).where(Invoice.workspace_id == ws_id))
                cleanup_db.execute(delete(Workspace).where(Workspace.id == ws_id))
                cleanup_db.execute(delete(User).where(User.id == owner_id))
                cleanup_db.commit()
