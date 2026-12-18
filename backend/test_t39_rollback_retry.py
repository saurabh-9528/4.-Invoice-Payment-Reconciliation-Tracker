"""T3.9 focused rollback/retry test.

Run (PowerShell, from backend/):
    $env:DATABASE_URL = "<disposable-DATABASE_URL>"
    .\\.venv\\Scripts\\python.exe -m pytest test_t39_rollback_retry.py -v

Disposable-DB only. Creates one synthetic due template with a saved ₹5,000
line and an explicit pending occurrence, then:
  1. calls generate_recurring_invoice_for_occurrence through its normal
     transaction boundary with a failure injected after the draft and its
     lines are flushed, before the outer transaction commits;
  2. in a fresh read session, verifies zero committed drafts/lines from that
     attempt, zero generation audit events, the occurrence still pending with
     no draft reference, and next_run_date unchanged;
  3. removes the injected failure and retries the same occurrence in a fresh
     session; verifies one ₹5,000 draft linked to the original occurrence,
     one generation audit event, and one schedule advance.
"""

import os
import uuid
from datetime import date

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url
from app.models.core import AuditEvent
from sqlalchemy.orm import sessionmaker

import app.services.recurring_generation as recurring_generation
from app.core.config import settings
from app.models import Customer, Invoice, InvoiceLine, Workspace
from app.models.recurring_occurrences import RecurringOccurrence
from app.models.recurring_template_lines import RecurringTemplateLine
from app.models.recurring_templates import RecurringTemplate
from app.services.recurring_generation import (
    generate_recurring_invoice_for_occurrence,
)

EXPECTED_DB_NAME = "invoice_tracker"
EXPECTED_DB_USER = "invoice_app"
EXPECTED_DB_PORT = 55432
EXPECTED_DB_REVISION = "t313a1b2c3d4"
SCHEDULED = date(2026, 3, 15)
EXPECTED_NEXT_RUN = date(2026, 4, 15)  # monthly +1 month, no clamp needed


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


def _setup(session):
    _verify_live_db(session)
    ws_id = uuid.uuid4()
    cust_id = uuid.uuid4()
    template_id = uuid.uuid4()
    occurrence_id = uuid.uuid4()

    session.add(Workspace(id=ws_id, name="T39 Rollback Retry WS"))
    session.flush()
    session.add(Customer(id=cust_id, workspace_id=ws_id, name="T39 Rollback Retry Customer"))
    session.flush()
    session.add(
        RecurringTemplate(
            id=template_id,
            workspace_id=ws_id,
            customer_id=cust_id,
            interval="monthly",
            interval_count=1,
            next_run_date=SCHEDULED,
            template_name="T39 Rollback Retry Monthly",
            description="Synthetic T3.9 rollback/retry template",
        )
    )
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
    session.add(
        RecurringOccurrence(
            id=occurrence_id,
            workspace_id=ws_id,
            template_id=template_id,
            scheduled_date=SCHEDULED,
            occurrence_key=SCHEDULED.isoformat(),
            status="pending",
        )
    )
    session.commit()
    return {
        "workspace_id": ws_id,
        "customer_id": cust_id,
        "template_id": template_id,
        "occurrence_id": occurrence_id,
    }


def test_rollback_then_clean_retry():
    url = _url()
    engine, factory = _factory(url)
    with factory() as session:
        payload = _setup(session)
    engine.dispose()

    # 1) Normal transaction boundary with an injected failure after the draft
    #    and its lines are flushed, before the outer transaction commits.
    original_record_audit_event = recurring_generation.record_audit_event

    def _boom(*args, **kwargs):
        raise RuntimeError("injected failure after draft/line flush")

    recurring_generation.record_audit_event = _boom
    try:
        engine, factory = _factory(url)
        try:
            with factory() as session:
                with pytest.raises(RuntimeError, match="injected failure"):
                    generate_recurring_invoice_for_occurrence(
                        session, payload["occurrence_id"]
                    )
                # The injected failure aborted the transaction; the caller
                # must roll back rather than commit the flushed rows.
                session.rollback()
        except Exception:
            # Surface unexpected failures with their traceback.
            raise
        finally:
            engine.dispose()
    finally:
        recurring_generation.record_audit_event = original_record_audit_event

    # 2) Fresh read session: the failed attempt left nothing behind.
    engine, factory = _factory(url)
    try:
        with factory() as session:
            ws_id = payload["workspace_id"]
            cust_id = payload["customer_id"]
            template_id = payload["template_id"]
            occurrence_id = payload["occurrence_id"]

            draft_count = session.scalar(
                select(func.count())
                .select_from(Invoice)
                .where(
                    Invoice.workspace_id == ws_id,
                    Invoice.customer_id == cust_id,
                    Invoice.lifecycle_status == "draft",
                )
            )
            line_count = session.scalar(
                select(func.count())
                .select_from(InvoiceLine)
                .where(InvoiceLine.workspace_id == ws_id)
            )
            occ = session.get(RecurringOccurrence, occurrence_id)
            template = session.get(RecurringTemplate, template_id)

            audit_count = session.scalar(
                select(func.count())
                .select_from(AuditEvent)
                .where(
                    AuditEvent.workspace_id == ws_id,
                    AuditEvent.action == "recurring_invoice.generated",
                )
            )

            assert draft_count == 0, f"expected 0 committed drafts after rollback, got {draft_count}"
            assert line_count == 0, f"expected 0 committed lines after rollback, got {line_count}"
            assert audit_count == 0, f"expected 0 generation audit events after rollback, got {audit_count}"
            assert occ.status == "pending", f"expected occurrence still pending, got {occ.status!r}"
            assert occ.draft_invoice_reference is None, (
                f"expected no draft reference after rollback, got {occ.draft_invoice_reference!r}"
            )
            assert template.next_run_date == SCHEDULED, (
                f"expected next_run_date unchanged at {SCHEDULED}, got {template.next_run_date}"
            )
    finally:
        engine.dispose()

    # 3) Failure removed; retry the same occurrence in a fresh session.
    engine, factory = _factory(url)
    try:
        with factory() as session:
            draft = generate_recurring_invoice_for_occurrence(
                session, payload["occurrence_id"]
            )
            draft_id = str(draft.id) if draft is not None else None
            session.commit()
    finally:
        engine.dispose()

    assert draft_id, "retry produced no draft"

    # Fresh read session: exactly one draft, one audit event, one advance.
    engine, factory = _factory(url)
    try:
        with factory() as session:
            ws_id = payload["workspace_id"]
            cust_id = payload["customer_id"]
            template_id = payload["template_id"]
            occurrence_id = payload["occurrence_id"]

            drafts = list(
                session.scalars(
                    select(Invoice).where(
                        Invoice.workspace_id == ws_id,
                        Invoice.customer_id == cust_id,
                        Invoice.lifecycle_status == "draft",
                    )
                ).all()
            )
            line_count = session.scalar(
                select(func.count())
                .select_from(InvoiceLine)
                .where(InvoiceLine.workspace_id == ws_id)
            )
            occ = session.get(RecurringOccurrence, occurrence_id)
            template = session.get(RecurringTemplate, template_id)

            audit_count = session.scalar(
                select(func.count())
                .select_from(AuditEvent)
                .where(
                    AuditEvent.workspace_id == ws_id,
                    AuditEvent.action == "recurring_invoice.generated",
                )
            )

            assert len(drafts) == 1, f"expected exactly 1 draft after retry, got {len(drafts)}"
            assert drafts[0].id == uuid.UUID(draft_id)
            assert drafts[0].total_minor == 500000, (
                f"expected total_minor=500000, got {drafts[0].total_minor}"
            )
            assert drafts[0].customer_id == cust_id, "draft customer mismatch"
            assert line_count == 1, f"expected exactly 1 draft line after retry, got {line_count}"
            assert audit_count == 1, f"expected exactly 1 generation audit event, got {audit_count}"
            assert occ.status == "generated", f"expected occurrence generated, got {occ.status!r}"
            assert occ.draft_invoice_reference == draft_id, (
                f"occurrence draft_invoice_reference={occ.draft_invoice_reference!r} != draft {draft_id!r}"
            )
            assert template.next_run_date == EXPECTED_NEXT_RUN, (
                f"expected schedule advance to {EXPECTED_NEXT_RUN}, got {template.next_run_date}"
            )
    finally:
        engine.dispose()
