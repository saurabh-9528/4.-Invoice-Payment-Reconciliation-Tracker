import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import settings
from app.core.database import get_db
from app.core.security import SESSION_COOKIE_NAME, hash_password
from app.domain.billing import round_half_up_line_subtotal
from app.main import app
from app.models.core import AuditEvent, Customer, Membership, User, Workspace

TRUSTED_ORIGIN = {"Origin": "http://localhost:3000"}
EXPECTED_REVISION = "t46a1b2c3d4e"


@pytest.fixture()
def db_session():
    """Provide a PostgreSQL session wrapped in a rolled-back transaction."""
    parsed = make_url(settings.database_url)
    safe_url = parsed.render_as_string(hide_password=True)
    assert parsed.port == 55432, f"Expected port 55432 for {safe_url!r}, got {parsed.port}"
    assert parsed.database == "invoice_tracker", f"Unexpected database in {safe_url!r}"
    assert parsed.username == "invoice_app", f"Unexpected user in {safe_url!r}"

    engine = create_engine(settings.database_url, connect_args={"connect_timeout": 5})
    try:
        with engine.connect() as guard_conn:
            db_name, db_user, srv_port = guard_conn.execute(
                text("SELECT current_database(), current_user, inet_server_port()")
            ).fetchone()
            assert (db_name, db_user, srv_port) == (
                "invoice_tracker",
                "invoice_app",
                55432,
            ), f"Unexpected live DB identity {(db_name, db_user, srv_port)!r}"
            revs = [
                row[0]
                for row in guard_conn.execute(
                    text("SELECT version_num FROM alembic_version")
                ).fetchall()
            ]
            assert revs == [EXPECTED_REVISION], (
                f"Expected [{EXPECTED_REVISION!r}], got {revs!r}"
            )
    except BaseException:
        engine.dispose()
        raise

    connection = engine.connect()
    outer_tx = connection.begin()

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


def _seed_ws_user(
    db: Session,
    email: str,
    ws_name: str,
    role: str = "owner",
    *,
    can_issue: bool = False,
) -> tuple[Workspace, User]:
    u = User(
        email=email,
        full_name=email.split("@")[0],
        password_hash=hash_password("StrongPass!123"),
        is_active=True,
    )
    ws = Workspace(
        name=ws_name,
        billing_address={"city": "Mumbai", "country": "IN"},
    )
    db.add_all([u, ws])
    db.flush()
    m = Membership(
        workspace_id=ws.id,
        user_id=u.id,
        role=role,
        status="active",
        can_issue_invoice=can_issue,
    )
    db.add(m)
    db.flush()
    return ws, u


def _login(client: TestClient, email: str) -> str:
    res = client.post(
        "/v1/auth/login",
        json={"email": email, "password": "StrongPass!123"},
        headers=TRUSTED_ORIGIN,
    )
    assert res.status_code == 200
    return res.cookies[SESSION_COOKIE_NAME]


def test_rounding_and_draft_validation(client: TestClient, db_session: Session):
    # Concrete ROUND_HALF_UP paise math: 1.5 * ₹3.33 = 499.5 paise -> 500 paise (₹5.00)
    assert round_half_up_line_subtotal(1500, 333) == 500
    assert round_half_up_line_subtotal(1000, 1500000) == 1500000

    ws, _ = _seed_ws_user(db_session, "draft@acme.in", "Acme Studio")
    cookie = _login(client, "draft@acme.in")

    cust_res = client.post(
        f"/v1/workspaces/{ws.id}/customers",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
        json={"name": "Client A", "email": "a@client.in"},
    )
    assert cust_res.status_code == 201
    cust_id = cust_res.json()["id"]

    # Untrusted origin rejected
    assert (
        client.post(
            f"/v1/workspaces/{ws.id}/invoices",
            cookies={SESSION_COOKIE_NAME: cookie},
            headers={"Origin": "https://evil.example"},
            json={"customer_id": cust_id, "lines": []},
        ).status_code
        == 403
    )

    # Invalid lines / dates rejected
    for bad_payload in [
        {
            "customer_id": cust_id,
            "issue_date": "2026-11-16",
            "due_date": "2026-11-01",
            "lines": [{"description": "Work", "quantity_milli": 1000, "unit_price_minor": 10000}],
        },
        {
            "customer_id": cust_id,
            "lines": [{"description": "   ", "quantity_milli": 1000, "unit_price_minor": 10000}],
        },
        {
            "customer_id": cust_id,
            "lines": [{"description": "Work", "quantity_milli": 0, "unit_price_minor": 10000}],
        },
        {
            "customer_id": cust_id,
            "lines": [{"description": "Work", "quantity_milli": 1000, "unit_price_minor": -5}],
        },
    ]:
        res = client.post(
            f"/v1/workspaces/{ws.id}/invoices",
            cookies={SESSION_COOKIE_NAME: cookie},
            headers=TRUSTED_ORIGIN,
            json=bad_payload,
        )
        assert res.status_code == 422

    # Valid draft computes server-side paise totals
    draft_res = client.post(
        f"/v1/workspaces/{ws.id}/invoices",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
        json={
            "customer_id": cust_id,
            "issue_date": "2026-11-16",
            "due_date": "2026-11-30",
            "lines": [
                {"description": "Retainer", "quantity_milli": 1000, "unit_price_minor": 1500000},
                {"description": "Extra Hours", "quantity_milli": 1500, "unit_price_minor": 333},
            ],
        },
    )
    assert draft_res.status_code == 201
    body = draft_res.json()
    assert body["subtotal_minor"] == 1500500
    assert body["tax_total_minor"] == 0
    assert body["total_minor"] == 1500500
    assert body["lifecycle_status"] == "draft"


def test_cross_workspace_isolation_and_issue_grant(client: TestClient, db_session: Session):
    ws_a, _ = _seed_ws_user(db_session, "ownera@x.in", "WS A")
    ws_b, _ = _seed_ws_user(db_session, "ownerb@x.in", "WS B")

    staff_no_grant = User(
        email="staff1@x.in",
        full_name="Staff 1",
        password_hash=hash_password("StrongPass!123"),
        is_active=True,
    )
    staff_with_grant = User(
        email="staff2@x.in",
        full_name="Staff 2",
        password_hash=hash_password("StrongPass!123"),
        is_active=True,
    )
    db_session.add_all([staff_no_grant, staff_with_grant])
    db_session.flush()
    db_session.add_all(
        [
            Membership(workspace_id=ws_a.id, user_id=staff_no_grant.id, role="staff", status="active", can_issue_invoice=False),
            Membership(workspace_id=ws_a.id, user_id=staff_with_grant.id, role="staff", status="active", can_issue_invoice=True),
        ]
    )
    db_session.flush()

    c_owner_b = _login(client, "ownerb@x.in")
    cust_b = client.post(
        f"/v1/workspaces/{ws_b.id}/customers",
        cookies={SESSION_COOKIE_NAME: c_owner_b},
        headers=TRUSTED_ORIGIN,
        json={"name": "Beta Client"},
    ).json()

    c_staff1 = _login(client, "staff1@x.in")
    c_staff2 = _login(client, "staff2@x.in")

    # Cross-workspace customer rejected (404)
    assert (
        client.get(
            f"/v1/workspaces/{ws_a.id}/customers/{cust_b['id']}",
            cookies={SESSION_COOKIE_NAME: c_staff1},
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/v1/workspaces/{ws_a.id}/invoices",
            cookies={SESSION_COOKIE_NAME: c_staff1},
            headers=TRUSTED_ORIGIN,
            json={"customer_id": cust_b["id"], "lines": []},
        ).status_code
        == 404
    )

    cust_a = client.post(
        f"/v1/workspaces/{ws_a.id}/customers",
        cookies={SESSION_COOKIE_NAME: c_staff1},
        headers=TRUSTED_ORIGIN,
        json={"name": "Alpha Client"},
    ).json()
    inv_a = client.post(
        f"/v1/workspaces/{ws_a.id}/invoices",
        cookies={SESSION_COOKIE_NAME: c_staff1},
        headers=TRUSTED_ORIGIN,
        json={
            "customer_id": cust_a["id"],
            "issue_date": "2026-11-16",
            "due_date": "2026-11-30",
            "lines": [{"description": "Design", "quantity_milli": 1000, "unit_price_minor": 2000000}],
        },
    ).json()

    # Cross-workspace invoice lookup -> 404
    assert (
        client.get(
            f"/v1/workspaces/{ws_b.id}/invoices/{inv_a['id']}",
            cookies={SESSION_COOKIE_NAME: c_owner_b},
        ).status_code
        == 404
    )

    # Staff without grant cannot issue (403); staff with can_issue_invoice=True can issue (200)
    assert (
        client.post(
            f"/v1/workspaces/{ws_a.id}/invoices/{inv_a['id']}/issue",
            cookies={SESSION_COOKIE_NAME: c_staff1},
            headers=TRUSTED_ORIGIN,
        ).status_code
        == 403
    )
    issued = client.post(
        f"/v1/workspaces/{ws_a.id}/invoices/{inv_a['id']}/issue",
        cookies={SESSION_COOKIE_NAME: c_staff2},
        headers=TRUSTED_ORIGIN,
    )
    assert issued.status_code == 200
    assert issued.json()["invoice_number"] == "INV-2026-27-0001"

    # Repeat issuance returns 409; editing issued invoice returns 409
    assert (
        client.post(
            f"/v1/workspaces/{ws_a.id}/invoices/{inv_a['id']}/issue",
            cookies={SESSION_COOKIE_NAME: c_staff2},
            headers=TRUSTED_ORIGIN,
        ).status_code
        == 409
    )
    assert (
        client.patch(
            f"/v1/workspaces/{ws_a.id}/invoices/{inv_a['id']}",
            cookies={SESSION_COOKIE_NAME: c_staff2},
            headers=TRUSTED_ORIGIN,
            json={"due_date": "2026-12-15"},
        ).status_code
        == 409
    )

    # Updating & archiving customer preserves immutable customer_snapshot on issued invoice
    client.patch(
        f"/v1/workspaces/{ws_a.id}/customers/{cust_a['id']}",
        cookies={SESSION_COOKIE_NAME: c_staff1},
        headers=TRUSTED_ORIGIN,
        json={"name": "Alpha Renamed"},
    )
    client.post(
        f"/v1/workspaces/{ws_a.id}/customers/{cust_a['id']}/archive",
        cookies={SESSION_COOKIE_NAME: c_staff1},
        headers=TRUSTED_ORIGIN,
    )
    fetched = client.get(
        f"/v1/workspaces/{ws_a.id}/invoices/{inv_a['id']}",
        cookies={SESSION_COOKIE_NAME: c_staff1},
    ).json()
    assert fetched["customer_snapshot"]["name"] == "Alpha Client"
    assert fetched["supplier_snapshot"]["name"] == "WS A"


def test_void_credit_notes_and_aging_boundaries(
    client: TestClient, db_session: Session, monkeypatch,
):
    from app.api import invoices

    ws, _ = _seed_ws_user(db_session, "aging@acme.in", "Aging WS")
    ws.timezone = "Asia/Kolkata"
    db_session.flush()
    cookie = _login(client, "aging@acme.in")
    cust = client.post(
        f"/v1/workspaces/{ws.id}/customers",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
        json={"name": "Aging Client"},
    ).json()

    def _make_issued(issue_d: str, due_d: str, amount_minor: int) -> dict:
        d = client.post(
            f"/v1/workspaces/{ws.id}/invoices",
            cookies={SESSION_COOKIE_NAME: cookie},
            headers=TRUSTED_ORIGIN,
            json={
                "customer_id": cust["id"],
                "issue_date": issue_d,
                "due_date": due_d,
                "lines": [{"description": "Service", "quantity_milli": 1000, "unit_price_minor": amount_minor}],
            },
        ).json()
        r = client.post(
            f"/v1/workspaces/{ws.id}/invoices/{d['id']}/issue",
            cookies={SESSION_COOKIE_NAME: cookie},
            headers=TRUSTED_ORIGIN,
        )
        assert r.status_code == 200
        return r.json()

    # Void tests
    inv_voidable = _make_issued("2026-11-01", "2026-11-10", 500000)
    assert (
        client.post(
            f"/v1/workspaces/{ws.id}/invoices/{inv_voidable['id']}/void",
            cookies={SESSION_COOKIE_NAME: cookie},
            headers=TRUSTED_ORIGIN,
            json={"reason": "   "},
        ).status_code
        == 422
    )
    monkeypatch.setattr(
        invoices, "utc_now", lambda: datetime(2026, 11, 16, 18, 30, tzinfo=timezone.utc)
    )
    voided = client.post(
        f"/v1/workspaces/{ws.id}/invoices/{inv_voidable['id']}/void",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
        json={"reason": "Issued in error"},
    )
    assert voided.status_code == 200
    assert voided.json()["lifecycle_status"] == "void"

    # Credit note cap & void rejection when credit note applied
    inv_cn = _make_issued("2026-11-01", "2026-11-16", 1000000)  # current as of 2026-11-16
    assert (
        client.post(
            f"/v1/workspaces/{ws.id}/invoices/{inv_cn['id']}/credit-notes",
            cookies={SESSION_COOKIE_NAME: cookie},
            headers=TRUSTED_ORIGIN,
            json={"issue_date": "2026-11-16", "amount_minor": 1000001, "reason": "Over"},
        ).status_code
        == 409
    )
    cn1 = client.post(
        f"/v1/workspaces/{ws.id}/invoices/{inv_cn['id']}/credit-notes",
        cookies={SESSION_COOKIE_NAME: cookie},
        headers=TRUSTED_ORIGIN,
        json={"issue_date": "2026-11-16", "amount_minor": 400000, "reason": "Discount"},
    )
    assert cn1.status_code == 201
    # Cannot void invoice with applied credit note
    assert (
        client.post(
            f"/v1/workspaces/{ws.id}/invoices/{inv_cn['id']}/void",
            cookies={SESSION_COOKIE_NAME: cookie},
            headers=TRUSTED_ORIGIN,
            json={"reason": "Try void"},
        ).status_code
        == 409
    )

    # Aging buckets as of 2026-11-16:
    # inv_cn: due 2026-11-16 (0 days) -> current = 600,000
    # inv_voidable: voided at the next workspace midnight -> days_1_30 += 500,000
    # inv_1_30: due 2026-10-17 (30 days) -> days_1_30 = 200,000
    # inv_31_60: due 2026-10-16 (31 days) -> days_31_60 = 300,000
    # inv_90_plus: due 2026-08-17 (91 days) -> days_90_plus = 400,000
    # inv_future: issue 2026-11-20 -> excluded as of 2026-11-16
    _make_issued("2026-10-01", "2026-10-17", 200000)
    _make_issued("2026-10-01", "2026-10-16", 300000)
    _make_issued("2026-08-01", "2026-08-17", 400000)
    _make_issued("2026-11-20", "2026-11-30", 900000)

    aging = client.get(
        f"/v1/workspaces/{ws.id}/reports/aging?as_of=2026-11-16",
        cookies={SESSION_COOKIE_NAME: cookie},
    )
    assert aging.status_code == 200
    ag = aging.json()
    assert ag["buckets"]["current"] == 600000
    assert ag["buckets"]["days_1_30"] == 700000
    assert ag["buckets"]["days_31_60"] == 300000
    assert ag["buckets"]["days_61_90"] == 0
    assert ag["buckets"]["days_90_plus"] == 400000
    assert ag["total_outstanding_minor"] == 2000000
    after_void = client.get(
        f"/v1/workspaces/{ws.id}/reports/aging?as_of=2026-11-17",
        cookies={SESSION_COOKIE_NAME: cookie},
    )
    assert after_void.status_code == 200
    assert inv_voidable["id"] not in {row["invoice_id"] for row in after_void.json()["items"]}


def test_concurrent_issuance_and_credit_note_cap():
    """Verify real multi-connection concurrency on PostgreSQL (disposable committed workspace cleaned up)."""
    engine = create_engine(settings.database_url, connect_args={"connect_timeout": 5})
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    ws_id = None
    user_id = None

    try:
        email = f"conc-{uuid.uuid4().hex[:8]}@acme.in"
        with SessionLocal() as db:
            ws, u = _seed_ws_user(db, email, "Conc WS")
            cust = Customer(workspace_id=ws.id, name="Conc Cust")
            db.add(cust)
            db.flush()
            ws_id = ws.id
            user_id = u.id
            cust_id = cust.id
            db.commit()

        app.dependency_overrides.clear()
        with TestClient(app) as tc:
            res = tc.post(
                "/v1/auth/login",
                json={"email": email, "password": "StrongPass!123"},
                headers=TRUSTED_ORIGIN,
            )
            cookie = res.cookies[SESSION_COOKIE_NAME]

            def _create_draft(amount: int) -> str:
                r = tc.post(
                    f"/v1/workspaces/{ws_id}/invoices",
                    cookies={SESSION_COOKIE_NAME: cookie},
                    headers=TRUSTED_ORIGIN,
                    json={
                        "customer_id": str(cust_id),
                        "issue_date": "2026-11-16",
                        "due_date": "2026-11-30",
                        "lines": [{"description": "Work", "quantity_milli": 1000, "unit_price_minor": amount}],
                    },
                )
                assert r.status_code == 201
                return r.json()["id"]

            d1 = _create_draft(500000)
            d2 = _create_draft(700000)

            # 1. Simultaneous issuance of the SAME draft -> 1 succeeds (200), 1 gets 409
            def _issue(inv_id: str) -> tuple[int, str | None]:
                with TestClient(app) as local_tc:
                    r = local_tc.post(
                        f"/v1/workspaces/{ws_id}/invoices/{inv_id}/issue",
                        cookies={SESSION_COOKIE_NAME: cookie},
                        headers=TRUSTED_ORIGIN,
                    )
                    num = r.json().get("invoice_number") if r.status_code == 200 else None
                    return r.status_code, num

            with ThreadPoolExecutor(max_workers=2) as pool:
                same_results = list(pool.map(_issue, [d1, d1]))
            assert sorted(r[0] for r in same_results) == [200, 409]

            # 2. Concurrent issuance of TWO DIFFERENT drafts -> both succeed with distinct sequential numbers
            d3 = _create_draft(800000)
            with ThreadPoolExecutor(max_workers=2) as pool:
                diff_results = list(pool.map(_issue, [d2, d3]))
            assert all(r[0] == 200 for r in diff_results)
            nums = sorted(r[1] for r in diff_results)
            assert nums == ["INV-2026-27-0002", "INV-2026-27-0003"]

            # 3. Concurrent credit notes each requesting 400,000 on a 500,000 invoice -> 1 succeeds (201), 1 gets 409
            def _cn(_: int) -> int:
                with TestClient(app) as local_tc:
                    r = local_tc.post(
                        f"/v1/workspaces/{ws_id}/invoices/{d1}/credit-notes",
                        cookies={SESSION_COOKIE_NAME: cookie},
                        headers=TRUSTED_ORIGIN,
                        json={"issue_date": "2026-11-16", "amount_minor": 400000, "reason": "Race CN"},
                    )
                    return r.status_code

            with ThreadPoolExecutor(max_workers=2) as pool:
                cn_statuses = list(pool.map(_cn, [1, 2]))
            assert sorted(cn_statuses) == [201, 409]
    finally:
        with SessionLocal() as db:
            if ws_id:
                db.execute(text("DELETE FROM credit_notes WHERE workspace_id = :id"), {"id": ws_id})
                db.execute(text("DELETE FROM invoices WHERE workspace_id = :id"), {"id": ws_id})
                db.execute(text("DELETE FROM customers WHERE workspace_id = :id"), {"id": ws_id})
                db.execute(text("DELETE FROM workspaces WHERE id = :id"), {"id": ws_id})
            if user_id:
                db.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})
            db.commit()
        engine.dispose()
