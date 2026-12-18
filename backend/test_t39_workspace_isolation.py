"""T3.9 Workspace Isolation Test for Recurring Templates.

Verifies composite FK enforcement on recurring_template_lines and recurring_occurrences.
"""

import os
import uuid
from datetime import date

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import settings
from app.models import Customer, Workspace
from app.models.recurring_occurrences import RecurringOccurrence
from app.models.recurring_template_lines import RecurringTemplateLine
from app.models.recurring_templates import RecurringTemplate


# ──────────────────────────────────────────────────────────────────────
# DB session fixture (disposable DB only)
# ──────────────────────────────────────────────────────────────────────

EXPECTED_DB_NAME = "invoice_tracker"
EXPECTED_DB_USER = "invoice_app"
EXPECTED_DB_PORT = 55432
EXPECTED_DB_REVISION = "t313a1b2c3d4"


def _verified_db_url() -> str:
    raw_url = os.environ.get("DATABASE_URL") or settings.database_url
    if not raw_url:
        raise RuntimeError("DATABASE_URL is required (disposable test DB).")
    try:
        parsed = make_url(raw_url)
    except Exception as exc:
        raise RuntimeError("Invalid DATABASE_URL format.") from exc
    safe_url = parsed.render_as_string(hide_password=True)
    if (
        parsed.database != EXPECTED_DB_NAME
        or parsed.username != EXPECTED_DB_USER
        or parsed.port != EXPECTED_DB_PORT
    ):
        raise RuntimeError(
            f"Refusing to run against unexpected DB target: {safe_url!r} "
            f"(expected {EXPECTED_DB_NAME} / {EXPECTED_DB_USER} / port {EXPECTED_DB_PORT})."
        )
    return raw_url


@pytest.fixture(scope="function")
def db_session() -> Session:
    """Get a DB session after fail-closed identity and revision checks."""
    raw_url = _verified_db_url()
    safe_url = make_url(raw_url).render_as_string(hide_password=True)
    engine = create_engine(
        raw_url,
        pool_pre_ping=True,
        connect_args={"connect_timeout": 5},
    )
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    session = factory()
    try:
        db_name, db_user, db_port = session.execute(
            text("SELECT current_database(), current_user, inet_server_port()")
        ).fetchone()
        assert (db_name, db_user, db_port) == (
            EXPECTED_DB_NAME,
            EXPECTED_DB_USER,
            EXPECTED_DB_PORT,
        ), f"Unexpected live DB identity {(db_name, db_user, db_port)!r} for {safe_url!r}"
        revs = [
            row[0]
            for row in session.execute(
                text("SELECT version_num FROM alembic_version")
            ).fetchall()
        ]
        assert revs == [EXPECTED_DB_REVISION], (
            f"Expected Alembic revision [{EXPECTED_DB_REVISION}], got {revs!r}"
        )
        yield session
    finally:
        session.rollback()
        session.close()
        engine.dispose()


# ──────────────────────────────────────────────────────────────────────
# Workspace fixtures
# ──────────────────────────────────────────────────────────────────────

@pytest.fixture(scope="function")
def workspace_1_and_customer_1(db_session):
    """Create workspace 1 + customer 1. Return (workspace_id, customer_id)."""
    ws = Workspace(id=uuid.uuid4(), name="ws-1")
    db_session.add(ws)
    db_session.flush()

    cust = Customer(
        id=uuid.uuid4(),
        workspace_id=ws.id,
        name="Customer 1",
        email=f"c1-{uuid.uuid4()}@example.com",
    )
    db_session.add(cust)
    db_session.flush()
    return ws.id, cust.id


@pytest.fixture(scope="function")
def workspace_2_and_customer_2(db_session):
    """Create workspace 2 + customer 2. Return (workspace_id, customer_id)."""
    ws = Workspace(id=uuid.uuid4(), name="ws-2")
    db_session.add(ws)
    db_session.flush()

    cust = Customer(
        id=uuid.uuid4(),
        workspace_id=ws.id,
        name="Customer 2",
        email=f"c2-{uuid.uuid4()}@example.com",
    )
    db_session.add(cust)
    db_session.flush()
    return ws.id, cust.id


# ──────────────────────────────────────────────────────────────────────
# Template fixtures
# ──────────────────────────────────────────────────────────────────────

def create_template(db_session, workspace_id, customer_id, template_name):
    """Create a recurring template and return it."""
    template = RecurringTemplate(
        id=uuid.uuid4(),
        workspace_id=workspace_id,
        customer_id=customer_id,
        interval="monthly",
        interval_count=1,
        template_name=template_name,
        next_run_date=date(2026, 1, 15),
    )
    db_session.add(template)
    db_session.flush()
    return template


@pytest.fixture(scope="function")
def template_ws1(db_session, workspace_1_and_customer_1):
    ws_id, cust_id = workspace_1_and_customer_1
    return create_template(db_session, ws_id, cust_id, "Template WS1")


@pytest.fixture(scope="function")
def template_ws2(db_session, workspace_2_and_customer_2):
    ws_id, cust_id = workspace_2_and_customer_2
    return create_template(db_session, ws_id, cust_id, "Template WS2")


# ──────────────────────────────────────────────────────────────────────
# Tests
# ──────────────────────────────────────────────────────────────────────

def test_recurring_template_lines_same_workspace_succeeds(db_session, template_ws1):
    """Verify template lines can be created in the same workspace."""
    line = RecurringTemplateLine(
        id=uuid.uuid4(),
        workspace_id=template_ws1.workspace_id,
        template_id=template_ws1.id,
        line_order=1,
        description="Valid line in same workspace",
        quantity_milli=1000,
        unit_price_minor=500000,
        tax_rate_bps=0,
        is_active=True,
    )
    db_session.add(line)
    db_session.commit()

    # Verify it can be read back
    result = db_session.query(RecurringTemplateLine).filter_by(id=line.id).first()
    assert result is not None
    assert result.workspace_id == template_ws1.workspace_id
    assert result.template_id == template_ws1.id
    print("PASS: Same-workspace template line insert succeeded")


def test_recurring_occurrences_same_workspace_succeeds(db_session, template_ws1):
    """Verify occurrences can be created in the same workspace."""
    occ = RecurringOccurrence(
        id=uuid.uuid4(),
        workspace_id=template_ws1.workspace_id,
        template_id=template_ws1.id,
        scheduled_date=date(2026, 1, 15),
        occurrence_key="2026-01-15",
        status="pending",
    )
    db_session.add(occ)
    db_session.commit()

    # Verify it can be read back
    result = db_session.query(RecurringOccurrence).filter_by(id=occ.id).first()
    assert result is not None
    assert result.workspace_id == template_ws1.workspace_id
    assert result.template_id == template_ws1.id
    print("PASS: Same-workspace occurrence insert succeeded")


def test_recurring_template_lines_cross_workspace_rejected(db_session, template_ws1, template_ws2):
    """Verify cross-workspace template line insert is rejected by composite FK."""
    # Try to insert a line for template_ws1 using template_ws2's ID but workspace 1's workspace_id
    cross_line = RecurringTemplateLine(
        id=uuid.uuid4(),
        workspace_id=template_ws1.workspace_id,  # workspace 1
        template_id=template_ws2.id,             # template from workspace 2 -- SHOULD BE REJECTED
        line_order=1,
        description="Cross-workspace line (should fail)",
        quantity_milli=1000,
        unit_price_minor=500000,
        tax_rate_bps=0,
        is_active=True,
    )
    db_session.add(cross_line)

    try:
        db_session.commit()
        db_session.rollback()
        pytest.fail("Cross-workspace template line insert should have been rejected by composite FK")
    except IntegrityError as e:
        db_session.rollback()
        assert "fk_recurring_template_lines_workspace_template" in str(e)
        print("PASS: Cross-workspace template line insert correctly rejected by composite FK")


def test_recurring_occurrences_cross_workspace_rejected(db_session, template_ws1, template_ws2):
    """Verify cross-workspace occurrence insert is rejected by composite FK."""
    # Try to insert an occurrence for template_ws1 using template_ws2's ID but workspace 1's workspace_id
    cross_occ = RecurringOccurrence(
        id=uuid.uuid4(),
        workspace_id=template_ws1.workspace_id,  # workspace 1
        template_id=template_ws2.id,             # template from workspace 2 -- SHOULD BE REJECTED
        scheduled_date=date(2026, 1, 15),
        occurrence_key="2026-01-15",
        status="pending",
    )
    db_session.add(cross_occ)

    try:
        db_session.commit()
        db_session.rollback()
        pytest.fail("Cross-workspace occurrence insert should have been rejected by composite FK")
    except IntegrityError as e:
        db_session.rollback()
        assert "fk_recurring_occurrences_workspace_template" in str(e)
        print("PASS: Cross-workspace occurrence insert correctly rejected by composite FK")