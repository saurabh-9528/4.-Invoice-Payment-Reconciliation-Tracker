"""T3.9 Focused Recurring Invoice Test.

Run from ``backend/`` with ``DATABASE_URL`` pointing at the disposable
PostgreSQL database:

    python -m pytest test_t39_focused.py -v

The test creates a new synthetic workspace and uses the per-occurrence entry
point so existing rows in the disposable database are neither selected nor
modified by the batch worker.
"""

import os
import uuid
from datetime import date

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app.core.config import settings
from app.models import Customer, Invoice, Workspace
from app.models.recurring_occurrences import RecurringOccurrence
from app.models.recurring_template_lines import RecurringTemplateLine
from app.models.recurring_templates import RecurringTemplate
from app.services.recurring_generation import (
    generate_recurring_invoice_for_occurrence,
    retry_recurring_occurrence,
)

EXPECTED_DB_NAME = "invoice_tracker"
EXPECTED_DB_USER = "invoice_app"
EXPECTED_DB_PORT = 55432
EXPECTED_DB_REVISION = "t313a1b2c3d4"
SCHEDULED_DATE = date(2026, 1, 15)


def _db_url() -> str:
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


@pytest.fixture
def db_session_factory():
    """Create sessions against the disposable PostgreSQL database."""
    engine = create_engine(
        _db_url(),
        pool_pre_ping=True,
        connect_args={"connect_timeout": 5},
    )
    factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    try:
        yield factory
    finally:
        engine.dispose()


@pytest.fixture
def synthetic_recurring_fixture(db_session_factory):
    """Create a fresh workspace, template, line, customer, and occurrence."""
    workspace_id = uuid.uuid4()
    customer_id = uuid.uuid4()
    template_id = uuid.uuid4()
    occurrence_id = uuid.uuid4()

    with db_session_factory() as session:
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

        session.add(
            Workspace(
                id=workspace_id,
                name=f"T39 Focused Synthetic Workspace {workspace_id}",
            )
        )
        session.flush()

        session.add(
            Customer(
                id=customer_id,
                workspace_id=workspace_id,
                name=f"T39 Focused Synthetic Customer {customer_id}",
                email=f"t39-focused-{customer_id}@example.com",
                gstin="24ABCDE1234F1Z5",
            )
        )
        session.flush()

        session.add(
            RecurringTemplate(
                id=template_id,
                workspace_id=workspace_id,
                customer_id=customer_id,
                interval="monthly",
                template_name=f"T39 Focused Synthetic Template {template_id}",
                description="Synthetic monthly test invoice",
                interval_count=1,
                next_run_date=SCHEDULED_DATE,
            )
        )
        session.flush()

        session.add(
            RecurringTemplateLine(
                id=uuid.uuid4(),
                workspace_id=workspace_id,
                template_id=template_id,
                line_order=1,
                description="Synthetic INR 5,000 line item",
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
                workspace_id=workspace_id,
                template_id=template_id,
                scheduled_date=SCHEDULED_DATE,
                occurrence_key=SCHEDULED_DATE.isoformat(),
                status="pending",
            )
        )
        session.commit()

    return {
        "workspace_id": workspace_id,
        "customer_id": customer_id,
        "template_id": template_id,
        "occurrence_id": occurrence_id,
    }


class TestT39Focused:
    """Focused test: first run + retry for the same synthetic occurrence."""

    def test_first_run_and_retry_same_draft_id(
        self, db_session_factory, synthetic_recurring_fixture
    ):
        """First run creates an INR 5,000 draft; retry returns the same draft ID."""
        workspace_id = synthetic_recurring_fixture["workspace_id"]
        customer_id = synthetic_recurring_fixture["customer_id"]
        template_id = synthetic_recurring_fixture["template_id"]
        occurrence_id = synthetic_recurring_fixture["occurrence_id"]

        # First run: target only this synthetic occurrence.
        with db_session_factory() as gen_session:
            first_draft = generate_recurring_invoice_for_occurrence(
                gen_session, occurrence_id
            )
            gen_session.commit()

            assert first_draft is not None, "First run should create a draft"
            first_draft_id = str(first_draft.id)
            first_total = first_draft.total_minor

            occurrence = gen_session.get(RecurringOccurrence, occurrence_id)
            assert occurrence.status == "generated", (
                f"Expected occurrence status=generated, got {occurrence.status!r}"
            )
            assert occurrence.draft_invoice_reference == first_draft_id

        # Retry: the same occurrence must resolve to the already-created draft.
        with db_session_factory() as retry_session:
            second_draft = retry_recurring_occurrence(retry_session, occurrence_id)
            retry_session.commit()

            assert second_draft is not None, "Retry should return the existing draft"
            second_draft_id = str(second_draft.id)
            second_total = second_draft.total_minor

        # All persisted assertions are scoped to the synthetic fixture.
        with db_session_factory() as check_session:
            draft_count = check_session.scalar(
                select(func.count())
                .select_from(Invoice)
                .where(
                    Invoice.workspace_id == workspace_id,
                    Invoice.customer_id == customer_id,
                    Invoice.lifecycle_status == "draft",
                )
            )
            occurrence_count = check_session.scalar(
                select(func.count())
                .select_from(RecurringOccurrence)
                .where(
                    RecurringOccurrence.workspace_id == workspace_id,
                    RecurringOccurrence.template_id == template_id,
                    RecurringOccurrence.id == occurrence_id,
                )
            )

            assert draft_count == 1, f"Expected exactly 1 draft, got {draft_count}"
            assert occurrence_count == 1, (
                f"Expected exactly 1 occurrence, got {occurrence_count}"
            )
            assert first_draft_id == second_draft_id, (
                f"Retry should return same draft ID: {first_draft_id} != {second_draft_id}"
            )
            assert first_total == 500000, (
                f"Expected total_minor=500000, got {first_total}"
            )
            assert second_total == 500000, (
                f"Expected retried total_minor=500000, got {second_total}"
            )
