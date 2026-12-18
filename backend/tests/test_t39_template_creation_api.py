"""T3.9-B: Recurring-template create/list API & schedule continuity tests.

Run against disposable PostgreSQL port 55432 at Alembic head t313a1b2c3d4:
    DATABASE_URL=postgresql+psycopg2://invoice_app:<pw>@127.0.0.1:55432/invoice_tracker \
        python -m pytest tests/test_t39_template_creation_api.py -v
"""

import sys
import uuid
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import app.domain.billing as billing
import app.services.recurring_generation as recurring_generation
from app.core.config import settings
from app.core.database import get_db
from app.core.security import SESSION_COOKIE_NAME, hash_password
from app.main import app
from app.models.core import AuditEvent, Customer, Invoice, Membership, User, Workspace
from app.models.recurring_occurrences import RecurringOccurrence
from app.models.recurring_template_lines import RecurringTemplateLine
from app.models.recurring_templates import RecurringTemplate
from app.services.recurring_generation import (
    generate_recurring_invoice_for_occurrence,
    generate_recurring_invoices,
)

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


def _freeze_clock(monkeypatch, aware_dt: datetime) -> None:
    class _FixedDatetime:
        @staticmethod
        def now(tz=None):
            return aware_dt

    monkeypatch.setattr(billing, "datetime", _FixedDatetime)


def _seed_user(db: Session, prefix: str) -> User:
    u = User(
        email=f"t39b-{prefix}-{uuid.uuid4().hex[:8]}@acme.in",
        full_name=f"T39B {prefix}",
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


def _seed_customer(
    db: Session, ws: Workspace, name: str = "Recurring Client", *, is_archived: bool = False
) -> Customer:
    c = Customer(
        workspace_id=ws.id,
        name=name,
        email=f"t39b-cust-{uuid.uuid4().hex[:8]}@client.in",
        is_archived=is_archived,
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


def _payload(customer_id: uuid.UUID, **overrides) -> dict:
    data = {
        "customer_id": str(customer_id),
        "template_name": "Monthly Retainer",
        "description": "Recurring design retainer",
        "interval": "monthly",
        "interval_count": 1,
        "initial_scheduled_date": "2026-01-31",
        "lines": [
            {
                "description": "Monthly Fee",
                "quantity_milli": 1000,
                "unit_price_minor": 500000,
            }
        ],
    }
    data.update(overrides)
    return data


class TestT39BRecurringTemplateAPI:
    """Focused acceptance tests for T3.9-B create/list API and schedule continuity."""

    def test_rbac_and_trusted_origin(self, client: TestClient, db_session: Session, monkeypatch):
        _freeze_clock(monkeypatch, datetime(2026, 1, 15, 10, 0, tzinfo=ZoneInfo("Asia/Kolkata")))
        ws = _seed_workspace(db_session, "T39B RBAC WS")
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
        assert client.get(f"/v1/workspaces/{ws.id}/recurring-templates").status_code == 401
        assert (
            client.post(
                f"/v1/workspaces/{ws.id}/recurring-templates",
                json=_payload(cust.id),
            ).status_code
            == 401
        )

        # Staff, Accountant, Owner can create (201)
        for u in (staff, accountant, owner):
            cookie = _login(client, u.email)
            client.cookies.set(SESSION_COOKIE_NAME, cookie)
            res = client.post(
                f"/v1/workspaces/{ws.id}/recurring-templates",
                json=_payload(cust.id, template_name=f"Tpl-{u.full_name}"),
            )
            assert res.status_code == 201, res.text

        # Untrusted and missing Origin rejected -> 403
        staff_cookie = _login(client, staff.email)
        client.cookies.set(SESSION_COOKIE_NAME, staff_cookie)
        assert (
            client.post(
                f"/v1/workspaces/{ws.id}/recurring-templates",
                json=_payload(cust.id),
                headers=UNTRUSTED_ORIGIN,
            ).status_code
            == 403
        )
        with TestClient(app) as bare_tc:
            bare_tc.cookies.set(SESSION_COOKIE_NAME, staff_cookie)
            assert (
                bare_tc.post(
                    f"/v1/workspaces/{ws.id}/recurring-templates",
                    json=_payload(cust.id),
                ).status_code
                == 403
            )

        # Auditor can list (200), denied create (403)
        client.cookies.set(SESSION_COOKIE_NAME, _login(client, auditor.email))
        r_list = client.get(f"/v1/workspaces/{ws.id}/recurring-templates")
        assert r_list.status_code == 200
        assert len(r_list.json()) == 3
        assert (
            client.post(
                f"/v1/workspaces/{ws.id}/recurring-templates",
                json=_payload(cust.id),
            ).status_code
            == 403
        )

        # Suspended member denied -> 403
        client.cookies.set(SESSION_COOKIE_NAME, _login(client, suspended.email))
        assert client.get(f"/v1/workspaces/{ws.id}/recurring-templates").status_code == 403

    def test_customer_validation_and_workspace_isolation(
        self, client: TestClient, db_session: Session, monkeypatch
    ):
        _freeze_clock(monkeypatch, datetime(2026, 1, 15, 10, 0, tzinfo=ZoneInfo("Asia/Kolkata")))
        ws_a = _seed_workspace(db_session, "T39B WS A")
        ws_b = _seed_workspace(db_session, "T39B WS B")
        owner_a = _seed_user(db_session, "own-a")
        owner_b = _seed_user(db_session, "own-b")
        _seed_membership(db_session, ws_a, owner_a, "owner")
        _seed_membership(db_session, ws_b, owner_b, "owner")
        cust_a = _seed_customer(db_session, ws_a, "Client A")
        cust_a_arch = _seed_customer(db_session, ws_a, "Archived A", is_archived=True)
        cust_b = _seed_customer(db_session, ws_b, "Client B")

        client.cookies.set(SESSION_COOKIE_NAME, _login(client, owner_a.email))

        # Archived, missing, and cross-workspace customers rejected (404)
        for bad_cust in (cust_a_arch.id, uuid.uuid4(), cust_b.id):
            res = client.post(
                f"/v1/workspaces/{ws_a.id}/recurring-templates",
                json=_payload(bad_cust),
            )
            assert res.status_code == 404

        assert (
            db_session.scalar(
                select(func.count(RecurringTemplate.id)).where(
                    RecurringTemplate.workspace_id == ws_a.id
                )
            )
            == 0
        )

        # Valid WS A create succeeds
        r_ok = client.post(
            f"/v1/workspaces/{ws_a.id}/recurring-templates",
            json=_payload(cust_a.id),
        )
        assert r_ok.status_code == 201

        # Owner B cannot view or create in WS A (403) and sees empty list in WS B
        client.cookies.set(SESSION_COOKIE_NAME, _login(client, owner_b.email))
        assert client.get(f"/v1/workspaces/{ws_a.id}/recurring-templates").status_code == 403
        assert (
            client.post(
                f"/v1/workspaces/{ws_a.id}/recurring-templates",
                json=_payload(cust_a.id),
            ).status_code
            == 403
        )
        assert client.get(f"/v1/workspaces/{ws_b.id}/recurring-templates").json() == []

    def test_past_date_validation_input_checks_and_rollback(
        self, client: TestClient, db_session: Session, monkeypatch
    ):
        # 2026-01-31 00:15 IST == 2026-01-30 18:45 UTC (workspace-local date is Jan 31)
        _freeze_clock(monkeypatch, datetime(2026, 1, 31, 0, 15, tzinfo=ZoneInfo("Asia/Kolkata")))
        ws = _seed_workspace(db_session, "T39B Validation WS")
        owner = _seed_user(db_session, "val-own")
        _seed_membership(db_session, ws, owner, "owner")
        cust = _seed_customer(db_session, ws)
        client.cookies.set(SESSION_COOKIE_NAME, _login(client, owner.email))

        # Past workspace-local date (2026-01-30) -> 422
        r_past = client.post(
            f"/v1/workspaces/{ws.id}/recurring-templates",
            json=_payload(cust.id, initial_scheduled_date="2026-01-30"),
        )
        assert r_past.status_code == 422

        # Bad interval, interval_count, template_name, lines, INT overflow -> 422
        bad_cases = [
            _payload(cust.id, interval="hourly"),
            _payload(cust.id, interval_count=0),
            _payload(cust.id, template_name="   "),
            _payload(cust.id, template_name="x" * 129),
            _payload(cust.id, lines=[]),
            _payload(
                cust.id,
                lines=[{"description": " ", "quantity_milli": 1000, "unit_price_minor": 100}],
            ),
            _payload(
                cust.id,
                lines=[
                    {"description": "x" * 129, "quantity_milli": 1000, "unit_price_minor": 100}
                ],
            ),
            _payload(
                cust.id,
                lines=[{"description": "Fee", "quantity_milli": 0, "unit_price_minor": 100}],
            ),
            _payload(
                cust.id,
                lines=[{"description": "Fee", "quantity_milli": 1000, "unit_price_minor": -1}],
            ),
            _payload(
                cust.id,
                lines=[{"description": "Fee", "quantity_milli": 1000, "unit_price_minor": 0}],
            ),
            _payload(
                cust.id,
                lines=[
                    {
                        "description": "Tax",
                        "quantity_milli": 1000,
                        "unit_price_minor": 100,
                        "tax_rate_bps": 1800,
                    }
                ],
            ),
            _payload(
                cust.id,
                lines=[
                    {
                        "description": "Overflow",
                        "quantity_milli": 1000,
                        "unit_price_minor": 2_147_483_648,
                    }
                ],
            ),
        ]
        for bad in bad_cases:
            res = client.post(
                f"/v1/workspaces/{ws.id}/recurring-templates",
                json=bad,
            )
            assert res.status_code == 422, (bad, res.text)

        assert (
            db_session.scalar(
                select(func.count(RecurringTemplate.id)).where(
                    RecurringTemplate.workspace_id == ws.id
                )
            )
            == 0
        )
        assert (
            db_session.scalar(
                select(func.count(RecurringOccurrence.id)).where(
                    RecurringOccurrence.workspace_id == ws.id
                )
            )
            == 0
        )

        # Exact workspace-local today (2026-01-31) succeeds despite UTC being Jan 30
        r_today = client.post(
            f"/v1/workspaces/{ws.id}/recurring-templates",
            json=_payload(cust.id, initial_scheduled_date="2026-01-31"),
        )
        assert r_today.status_code == 201, r_today.text
        assert r_today.json()["anchor_day"] == 31

    def test_api_created_jan31_to_feb28_to_mar31_continuity_and_no_duplicates(
        self, client: TestClient, db_session: Session, monkeypatch
    ):
        _freeze_clock(monkeypatch, datetime(2026, 1, 31, 12, 0, tzinfo=ZoneInfo("Asia/Kolkata")))
        ws = _seed_workspace(db_session, "T39B MonthEnd WS")
        owner = _seed_user(db_session, "me-own")
        _seed_membership(db_session, ws, owner, "owner")
        cust = _seed_customer(db_session, ws)
        # Legacy null-anchor template must remain untouched (anchor_day IS NULL)
        legacy = RecurringTemplate(
            id=uuid.uuid4(),
            workspace_id=ws.id,
            customer_id=cust.id,
            interval="monthly",
            interval_count=1,
            next_run_date=date(2026, 12, 15),
            template_name="Legacy Null Anchor",
            anchor_day=None,
        )
        db_session.add(legacy)
        db_session.flush()

        client.cookies.set(SESSION_COOKIE_NAME, _login(client, owner.email))
        r_create = client.post(
            f"/v1/workspaces/{ws.id}/recurring-templates",
            json=_payload(cust.id, initial_scheduled_date="2026-01-31"),
        )
        assert r_create.status_code == 201, r_create.text
        body = r_create.json()
        tpl_id = uuid.UUID(body["id"])
        assert body["anchor_day"] == 31
        assert body["next_run_date"] == "2026-01-31"
        assert len(body["lines"]) == 1

        # Legacy template stays anchor_day=None; audit event recorded for new template
        db_session.refresh(legacy)
        assert legacy.anchor_day is None
        create_audits = db_session.scalar(
            select(func.count(AuditEvent.id)).where(
                AuditEvent.workspace_id == ws.id,
                AuditEvent.resource_id == tpl_id,
                AuditEvent.action == "recurring_template.created",
            )
        )
        assert create_audits == 1

        # Initial pending occurrence exists for 2026-01-31
        occs = db_session.scalars(
            select(RecurringOccurrence)
            .where(
                RecurringOccurrence.workspace_id == ws.id,
                RecurringOccurrence.template_id == tpl_id,
            )
            .order_by(RecurringOccurrence.scheduled_date.asc())
        ).all()
        assert [(o.scheduled_date, o.occurrence_key, o.status) for o in occs] == [
            (date(2026, 1, 31), "2026-01-31", "pending")
        ]

        # Run 1 (2026-01-31): generates Jan 31 draft, creates pending 2026-02-28 occurrence
        assert generate_recurring_invoices(db_session, workspace_id=ws.id) == 1
        db_session.commit()
        tpl = db_session.get(RecurringTemplate, tpl_id)
        assert tpl.anchor_day == 31
        assert tpl.next_run_date == date(2026, 2, 28)
        assert generate_recurring_invoices(db_session, workspace_id=ws.id) == 0  # retry creates zero duplicates

        # Run 2 (2026-02-28): generates Feb 28 draft, creates pending 2026-03-31 occurrence
        _freeze_clock(monkeypatch, datetime(2026, 2, 28, 12, 0, tzinfo=ZoneInfo("Asia/Kolkata")))
        assert generate_recurring_invoices(db_session, workspace_id=ws.id) == 1
        db_session.commit()
        db_session.refresh(tpl)
        assert tpl.anchor_day == 31
        assert tpl.next_run_date == date(2026, 3, 31)
        assert generate_recurring_invoices(db_session, workspace_id=ws.id) == 0

        # Run 3 (2026-03-31): generates Mar 31 draft, creates pending 2026-04-30 occurrence
        _freeze_clock(monkeypatch, datetime(2026, 3, 31, 12, 0, tzinfo=ZoneInfo("Asia/Kolkata")))
        assert generate_recurring_invoices(db_session, workspace_id=ws.id) == 1
        db_session.commit()
        db_session.refresh(tpl)
        assert tpl.anchor_day == 31
        assert tpl.next_run_date == date(2026, 4, 30)
        assert generate_recurring_invoices(db_session, workspace_id=ws.id) == 0

        drafts = db_session.scalars(
            select(Invoice)
            .where(
                Invoice.workspace_id == ws.id,
                Invoice.customer_id == cust.id,
                Invoice.lifecycle_status == "draft",
            )
            .order_by(Invoice.issue_date.asc())
        ).all()
        assert len(drafts) == 3
        assert [d.issue_date for d in drafts] == [
            date(2026, 1, 31),
            date(2026, 2, 28),
            date(2026, 3, 31),
        ]
        assert all(d.total_minor == 500000 for d in drafts)

        all_occs = db_session.scalars(
            select(RecurringOccurrence)
            .where(
                RecurringOccurrence.workspace_id == ws.id,
                RecurringOccurrence.template_id == tpl_id,
            )
            .order_by(RecurringOccurrence.scheduled_date.asc())
        ).all()
        assert [(o.scheduled_date, o.status) for o in all_occs] == [
            (date(2026, 1, 31), "generated"),
            (date(2026, 2, 28), "generated"),
            (date(2026, 3, 31), "generated"),
            (date(2026, 4, 30), "pending"),
        ]

    def test_generation_failure_rolls_back_successor_occurrence(
        self, db_engine, monkeypatch
    ):
        _freeze_clock(monkeypatch, datetime(2026, 1, 31, 12, 0, tzinfo=ZoneInfo("Asia/Kolkata")))
        SessionLocal = sessionmaker(bind=db_engine, autoflush=False, autocommit=False)
        ws_id = uuid.uuid4()
        owner_id = uuid.uuid4()
        owner_email = f"t39b-rb-{uuid.uuid4().hex[:8]}@acme.in"

        with SessionLocal() as seed_db:
            ws = Workspace(
                id=ws_id,
                name="T39B Rollback WS",
                timezone="Asia/Kolkata",
                base_currency="INR",
            )
            owner = User(
                id=owner_id,
                email=owner_email,
                full_name="T39B RB Owner",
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
                name="RB Client",
                email=f"t39b-rb-cust-{uuid.uuid4().hex[:8]}@client.in",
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
                tc.cookies.set(SESSION_COOKIE_NAME, _login(tc, owner_email))
                r_create = tc.post(
                    f"/v1/workspaces/{ws_id}/recurring-templates",
                    json=_payload(cust_id, initial_scheduled_date="2026-01-31"),
                )
                assert r_create.status_code == 201, r_create.text
                tpl_id = uuid.UUID(r_create.json()["id"])

            with SessionLocal() as read_db:
                occ_id = read_db.scalar(
                    select(RecurringOccurrence.id).where(
                        RecurringOccurrence.workspace_id == ws_id,
                        RecurringOccurrence.template_id == tpl_id,
                    )
                )
                assert occ_id is not None

            # Inject failure after draft, occurrence update, next_run_date, and successor occurrence flush
            orig_audit = recurring_generation.record_audit_event

            def _boom(*args, **kwargs):
                raise RuntimeError("injected audit failure")

            recurring_generation.record_audit_event = _boom
            try:
                with SessionLocal() as fail_db:
                    with pytest.raises(RuntimeError, match="injected audit failure"):
                        generate_recurring_invoice_for_occurrence(fail_db, occ_id)
                    fail_db.rollback()
            finally:
                recurring_generation.record_audit_event = orig_audit

            # Fresh read session: draft, schedule advance, and successor occurrence all rolled back
            with SessionLocal() as check_db:
                assert (
                    check_db.scalar(
                        select(func.count(Invoice.id)).where(Invoice.workspace_id == ws_id)
                    )
                    == 0
                )
                tpl = check_db.get(RecurringTemplate, tpl_id)
                assert tpl.next_run_date == date(2026, 1, 31)
                occs = check_db.scalars(
                    select(RecurringOccurrence).where(
                        RecurringOccurrence.workspace_id == ws_id,
                        RecurringOccurrence.template_id == tpl_id,
                    )
                ).all()
                assert [(o.scheduled_date, o.status) for o in occs] == [
                    (date(2026, 1, 31), "pending")
                ]

            # Clean retry succeeds and persists successor occurrence 2026-02-28
            with SessionLocal() as ok_db:
                assert generate_recurring_invoices(ok_db, workspace_id=ws_id) == 1
                ok_db.commit()

            with SessionLocal() as verify_db:
                assert (
                    verify_db.scalar(
                        select(func.count(Invoice.id)).where(Invoice.workspace_id == ws_id)
                    )
                    == 1
                )
                occs = verify_db.scalars(
                    select(RecurringOccurrence)
                    .where(
                        RecurringOccurrence.workspace_id == ws_id,
                        RecurringOccurrence.template_id == tpl_id,
                    )
                    .order_by(RecurringOccurrence.scheduled_date.asc())
                ).all()
                assert [(o.scheduled_date, o.status) for o in occs] == [
                    (date(2026, 1, 31), "generated"),
                    (date(2026, 2, 28), "pending"),
                ]
        finally:
            app.dependency_overrides.clear()
            with SessionLocal() as cleanup_db:
                cleanup_db.execute(delete(Invoice).where(Invoice.workspace_id == ws_id))
                cleanup_db.execute(
                    delete(RecurringTemplate).where(RecurringTemplate.workspace_id == ws_id)
                )
                cleanup_db.execute(delete(Workspace).where(Workspace.id == ws_id))
                cleanup_db.execute(delete(User).where(User.id == owner_id))
                cleanup_db.commit()
