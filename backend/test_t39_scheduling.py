"""T3.9 focused scheduling-rules test.

Run (PowerShell, from backend/):
    $env:DATABASE_URL = "<disposable-DATABASE_URL>"
    .\\.venv\\Scripts\\python.exe -m pytest test_t39_scheduling.py -v

Disposable-DB only. Uses synthetic templates, a fixed clock and the real
generation entry point (generate_recurring_invoices /
generate_recurring_invoice_for_occurrence). Covers:
  1. Monthly anchor: Jan 31 -> Feb 28 -> Mar 31 (non-leap).
  2. Leap year: Jan 31 -> Feb 29 -> Mar 31.
  3. Workspace-local date: with Asia/Kolkata, a template becomes due at
     local midnight while UTC is on the previous date.
  4. Bounded catch-up: three overdue dates with limit 2 generate the
     oldest two in the first run; the next run generates the remaining
     occurrence exactly once.
"""

import os
import uuid
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

import app.domain.billing as billing
from app.core.config import settings
from app.models import Customer, Invoice, Workspace
from app.models.recurring_occurrences import RecurringOccurrence
from app.models.recurring_template_lines import RecurringTemplateLine
from app.models.recurring_templates import RecurringTemplate
from app.services.recurring_generation import (
    generate_recurring_invoices,
    generate_recurring_invoice_for_occurrence,
)

EXPECTED_DB_NAME = "invoice_tracker"
EXPECTED_DB_USER = "invoice_app"
EXPECTED_DB_PORT = 55432
EXPECTED_DB_REVISION = "t313a1b2c3d4"


def _url() -> str:
    url = os.environ.get("DATABASE_URL") or settings.database_url
    if not url:
        raise RuntimeError("DATABASE_URL is required (disposable test DB).")
    try:
        parsed = make_url(url)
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
    return url


def _verify_live_db(session) -> None:
    db_name, db_user, db_port = session.execute(
        text("SELECT current_database(), current_user, inet_server_port()")
    ).fetchone()
    assert (db_name, db_user, db_port) == (
        EXPECTED_DB_NAME,
        EXPECTED_DB_USER,
        EXPECTED_DB_PORT,
    ), f"Unexpected live DB identity {(db_name, db_user, db_port)!r}"
    revs = [
        row[0]
        for row in session.execute(
            text("SELECT version_num FROM alembic_version")
        ).fetchall()
    ]
    assert revs == [EXPECTED_DB_REVISION], (
        f"Expected database revision [{EXPECTED_DB_REVISION}], got {revs!r}"
    )


def _factory(url):
    engine = create_engine(url, pool_pre_ping=True, connect_args={"connect_timeout": 5})
    return engine, sessionmaker(autocommit=False, autoflush=False, bind=engine)


def _freeze_clock(monkeypatch, aware_dt):
    class _FixedDatetime:
        @staticmethod
        def now(tz=None):
            return aware_dt

    monkeypatch.setattr(billing, "datetime", _FixedDatetime)


def _setup_workspace(session, name):
    _verify_live_db(session)
    ws_id = uuid.uuid4()
    cust_id = uuid.uuid4()
    session.add(Workspace(id=ws_id, name=name))
    session.flush()
    session.add(Customer(id=cust_id, workspace_id=ws_id, name=f"{name} Customer"))
    session.flush()
    return ws_id, cust_id


def _add_template(session, ws_id, cust_id, template_name, anchor_date):
    template_id = uuid.uuid4()
    template = RecurringTemplate(
        id=template_id,
        workspace_id=ws_id,
        customer_id=cust_id,
        interval="monthly",
        interval_count=1,
        next_run_date=anchor_date,
        template_name=template_name,
        description="Synthetic T3.9 scheduling template",
    )
    template.anchor_day = anchor_date.day
    session.add(template)
    session.flush()
    session.add(
        RecurringTemplateLine(
            id=uuid.uuid4(),
            workspace_id=ws_id,
            template_id=template_id,
            line_order=1,
            description="Synthetic RS 5,000 line",
            quantity_milli=1000,
            unit_price_minor=500000,
            tax_rate_bps=0,
            is_active=True,
        )
    )
    session.flush()
    return template_id


def _add_occurrence(session, ws_id, template_id, scheduled, key_suffix=None):
    occurrence_id = uuid.uuid4()
    occurrence = RecurringOccurrence(
        id=occurrence_id,
        workspace_id=ws_id,
        template_id=template_id,
        scheduled_date=scheduled,
        occurrence_key=f"{scheduled.isoformat()}-{key_suffix or occurrence_id.hex[:4]}",
        status="pending",
    )
    session.add(occurrence)
    session.flush()
    return occurrence_id


def _drafts(session, ws_id, cust_id):
    return list(
        session.scalars(
            select(Invoice).where(
                Invoice.workspace_id == ws_id,
                Invoice.customer_id == cust_id,
                Invoice.lifecycle_status == "draft",
            )
        ).all()
    )


def test_monthly_anchor_non_leap_year(monkeypatch):
    url = _url()
    _freeze_clock(monkeypatch, datetime(2026, 3, 31, 12, 0, 0, tzinfo=ZoneInfo("Asia/Kolkata")))

    engine, factory = _factory(url)
    with factory() as session:
        ws_id, cust_id = _setup_workspace(session, "T39 Anchor NonLeap WS")
        template_id = _add_template(session, ws_id, cust_id, "T39 NonLeap Monthly", date(2026, 1, 31))
        first_occ_id = _add_occurrence(session, ws_id, template_id, date(2026, 1, 31))
        second_occ_id = _add_occurrence(session, ws_id, template_id, date(2026, 2, 28))
        session.commit()

        created = generate_recurring_invoices(session, workspace_id=ws_id)
        session.commit()
        template = session.get(RecurringTemplate, template_id)
        first_occ = session.get(RecurringOccurrence, first_occ_id)
        second_occ = session.get(RecurringOccurrence, second_occ_id)

        drafts = _drafts(session, ws_id, cust_id)
        assert len(drafts) == 2, f"expected 2 drafts, got {len(drafts)}"
        assert created == 2, f"expected 2 generated, got {created}"
        assert first_occ.scheduled_date == date(2026, 1, 31)
        assert second_occ.scheduled_date == date(2026, 2, 28)
        assert first_occ.status == "generated"
        assert second_occ.status == "generated"
        assert template.next_run_date == date(2026, 3, 31), (
            f"expected next_run_date=2026-03-31 (original anchor day 31), "
            f"got {template.next_run_date}"
        )
    engine.dispose()


def test_leap_year_anchor(monkeypatch):
    url = _url()
    _freeze_clock(monkeypatch, datetime(2028, 3, 31, 12, 0, 0, tzinfo=ZoneInfo("Asia/Kolkata")))

    engine, factory = _factory(url)
    with factory() as session:
        ws_id, cust_id = _setup_workspace(session, "T39 Anchor Leap WS")
        template_id = _add_template(session, ws_id, cust_id, "T39 Leap Monthly", date(2028, 1, 31))
        first_occ_id = _add_occurrence(session, ws_id, template_id, date(2028, 1, 31))
        second_occ_id = _add_occurrence(session, ws_id, template_id, date(2028, 2, 29))
        session.commit()

        created = generate_recurring_invoices(session, workspace_id=ws_id)
        session.commit()
        template = session.get(RecurringTemplate, template_id)
        first_occ = session.get(RecurringOccurrence, first_occ_id)
        second_occ = session.get(RecurringOccurrence, second_occ_id)

        drafts = _drafts(session, ws_id, cust_id)
        assert len(drafts) == 2
        assert created == 2
        assert first_occ.scheduled_date == date(2028, 1, 31)
        assert second_occ.scheduled_date == date(2028, 2, 29)
        assert first_occ.status == "generated"
        assert second_occ.status == "generated"
        assert template.next_run_date == date(2028, 3, 31), (
            f"expected next_run_date=2028-03-31 (original anchor day 31), "
            f"got {template.next_run_date}"
        )
    engine.dispose()


def test_workspace_local_date_boundary(monkeypatch):
    url = _url()
    # 2026-01-15 00:00 Asia/Kolkata == 2026-01-14 18:30 UTC (UTC still on the previous date)
    _freeze_clock(monkeypatch, datetime(2026, 1, 15, 0, 0, 0, tzinfo=ZoneInfo("Asia/Kolkata")))

    engine, factory = _factory(url)
    with factory() as session:
        ws_id, cust_id = _setup_workspace(session, "T39 LocalMidnight WS")
        template_id = _add_template(session, ws_id, cust_id, "T39 LocalMidnight Monthly", date(2026, 1, 15))
        occ_id = _add_occurrence(session, ws_id, template_id, date(2026, 1, 15))
        session.commit()

        # Frozen 2026-01-14 23:59 Asia/Kolkata: occurrence NOT yet due.
        _freeze_clock(
            monkeypatch,
            datetime(2026, 1, 14, 23, 59, 59, tzinfo=ZoneInfo("Asia/Kolkata")),
        )
        created = generate_recurring_invoices(session)
        session.rollback()
        assert created == 0, f"expected 0 drafts before local midnight, got {created}"
        occ = session.get(RecurringOccurrence, occ_id)
        template = session.get(RecurringTemplate, template_id)
        assert occ.status == "pending"
        assert template.next_run_date == date(2026, 1, 15)

        # Frozen 2026-01-15 00:00 Asia/Kolkata: occurrence becomes due even though
        # UTC is still 2026-01-14.
        _freeze_clock(
            monkeypatch,
            datetime(2026, 1, 15, 0, 0, 0, tzinfo=ZoneInfo("Asia/Kolkata")),
        )
        created = generate_recurring_invoices(session)
        session.commit()

        occ = session.get(RecurringOccurrence, occ_id)
        template = session.get(RecurringTemplate, template_id)
        drafts = _drafts(session, ws_id, cust_id)
        assert created == 1, f"expected 1 draft at local midnight, got {created}"
        assert occ.status == "generated"
        assert occ.scheduled_date == date(2026, 1, 15)
        assert template.next_run_date == date(2026, 2, 15), (
            f"expected next_run_date=2026-02-15, got {template.next_run_date}"
        )
        assert len(drafts) == 1
        assert drafts[0].issue_date == date(2026, 1, 15)
    engine.dispose()


def test_bounded_catch_up_oldest_first_and_idempotent(monkeypatch):
    url = _url()
    _freeze_clock(monkeypatch, datetime(2026, 1, 4, 12, 0, 0, tzinfo=ZoneInfo("Asia/Kolkata")))

    engine, factory = _factory(url)
    with factory() as session:
        ws_id, cust_id = _setup_workspace(session, "T39 CatchUp WS")
        template_id = _add_template(session, ws_id, cust_id, "T39 CatchUp Monthly", date(2026, 1, 1))
        occ1_id = _add_occurrence(session, ws_id, template_id, date(2026, 1, 1))
        occ2_id = _add_occurrence(session, ws_id, template_id, date(2026, 1, 2))
        occ3_id = _add_occurrence(session, ws_id, template_id, date(2026, 1, 3))
        session.commit()

        # First run: bounded to two occurrences; oldest two are generated.
        created = generate_recurring_invoices(session, limit=2)
        session.commit()

        occ1 = session.get(RecurringOccurrence, occ1_id)
        occ2 = session.get(RecurringOccurrence, occ2_id)
        occ3 = session.get(RecurringOccurrence, occ3_id)
        template = session.get(RecurringTemplate, template_id)
        assert created == 2, f"expected 2 drafts in first run, got {created}"
        assert occ1.status == "generated"
        assert occ2.status == "generated"
        assert occ3.status == "pending"
        assert occ1.scheduled_date == date(2026, 1, 1)
        assert occ2.scheduled_date == date(2026, 1, 2)
        assert occ3.scheduled_date == date(2026, 1, 3)
        assert template.next_run_date == date(2026, 3, 1), (
            f"expected next_run_date=2026-03-01 after two generations, got {template.next_run_date}"
        )

        # Second run: remaining occurrence generated exactly once.
        created = generate_recurring_invoices(session, limit=2)
        session.commit()
        occ1 = session.get(RecurringOccurrence, occ1_id)
        occ2 = session.get(RecurringOccurrence, occ2_id)
        occ3 = session.get(RecurringOccurrence, occ3_id)
        template = session.get(RecurringTemplate, template_id)
        drafts = _drafts(session, ws_id, cust_id)
        assert created == 1, f"expected 1 draft in second run, got {created}"
        assert occ3.status == "generated"
        assert occ1.scheduled_date == date(2026, 1, 1)
        assert occ2.scheduled_date == date(2026, 1, 2)
        assert occ3.scheduled_date == date(2026, 1, 3)
        assert len(drafts) == 3, f"expected 3 drafts total, got {len(drafts)}"
        assert template.next_run_date == date(2026, 4, 1), (
            f"expected next_run_date=2026-04-01 after remaining occurrence, got {template.next_run_date}"
        )
        issue_dates = [d.issue_date for d in drafts]
        assert issue_dates == [date(2026, 1, 4), date(2026, 1, 4), date(2026, 1, 4)], (
            f"expected drafts issue_dates [2026-01-04, 2026-01-04, 2026-01-04], got {issue_dates}"
        )

        # Third run: nothing left to generate.
        created = generate_recurring_invoices(session, limit=2)
        session.commit()
        assert created == 0, f"expected 0 new drafts in third run, got {created}"
    engine.dispose()
