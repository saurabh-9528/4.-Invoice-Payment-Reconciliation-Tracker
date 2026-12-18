"""T3.9 focused concurrency test — two sessions race one occurrence.

Run (PowerShell, from backend/):
    $env:DATABASE_URL = "<disposable-DATABASE_URL>"
    .\\.venv\\Scripts\\python.exe -m pytest test_t39_concurrency.py -v

Disposable-DB only. Creates one synthetic due template with a saved ₹5,000
line and an explicit pending occurrence, then synchronizes two independent
SQLAlchemy sessions to attempt generation of the SAME occurrence concurrently
through the real generator entry point
(generate_recurring_invoice_for_occurrence). A fresh read session then asserts
exactly one committed draft, one occurrence, total_minor=500000, and a single
schedule advance, with both generation outcomes resolving to the same draft ID.
"""

import threading
import uuid
import os
from datetime import date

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
)

EXPECTED_DB_NAME = "invoice_tracker"
EXPECTED_DB_USER = "invoice_app"
EXPECTED_DB_PORT = 55432
EXPECTED_DB_REVISION = "t313a1b2c3d4"
SCHEDULED = date(2026, 1, 15)
EXPECTED_NEXT_RUN = date(2026, 2, 15)  # monthly +1 month, no clamp needed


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

    session.add(Workspace(id=ws_id, name="T39 Concurrency WS"))
    session.flush()
    session.add(Customer(id=cust_id, workspace_id=ws_id, name="T39 Concurrency Customer"))
    session.flush()
    session.add(
        RecurringTemplate(
            id=template_id,
            workspace_id=ws_id,
            customer_id=cust_id,
            interval="monthly",
            interval_count=1,
            next_run_date=SCHEDULED,
            template_name="T39 Concurrency Monthly",
            description="Synthetic T3.9 concurrency template",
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


def test_concurrent_generation_of_one_occurrence():
    url = _url()
    engine, factory = _factory(url)
    with factory() as session:
        payload = _setup(session)
    engine.dispose()

    # Coordinate the two worker threads to attempt generation at the same time.
    barrier = threading.Barrier(2)
    outcomes: dict[str, str | None] = {}
    errors: list[tuple[str, BaseException]] = []

    def worker(name: str):
        try:
            worker_engine, worker_factory = _factory(url)
            with worker_factory() as session:
                try:
                    barrier.wait(timeout=60)
                except threading.BrokenBarrierError as exc:
                    raise RuntimeError(f"{name}: barrier failed: {exc}") from exc
                draft = generate_recurring_invoice_for_occurrence(
                    session, payload["occurrence_id"]
                )
                draft_id = str(draft.id) if draft is not None else None
                session.commit()
                outcomes[name] = draft_id
            worker_engine.dispose()
        except Exception as exc:  # noqa: BLE001 - surface first failure to the main thread
            errors.append((name, exc))

    thread_a = threading.Thread(target=worker, args=("A",))
    thread_b = threading.Thread(target=worker, args=("B",))
    thread_a.start()
    thread_b.start()
    thread_a.join(timeout=120)
    thread_b.join(timeout=120)

    assert not thread_a.is_alive() and not thread_b.is_alive(), (
        "generation threads did not finish (deadlock?)"
    )
    if errors:
        name, exc = errors[0]
        raise AssertionError(f"generation thread {name} failed: {exc!r}") from exc

    # Both generation outcomes must resolve to the same draft ID.
    assert outcomes.get("A"), "thread A produced no outcome"
    assert outcomes.get("B"), "thread B produced no outcome"
    assert outcomes["A"] == outcomes["B"], (
        f"concurrent generation outcomes disagree: A={outcomes['A']!r} B={outcomes['B']!r}"
    )
    draft_id = outcomes["A"]

    # Fresh read session: the persisted state must show one draft, one
    # occurrence, and exactly one schedule advance.
    read_engine, read_factory = _factory(url)
    try:
        with read_factory() as session:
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
            occurrence_count = session.scalar(
                select(func.count())
                .select_from(RecurringOccurrence)
                .where(RecurringOccurrence.id == occurrence_id)
            )
            occ = session.get(RecurringOccurrence, occurrence_id)
            template = session.get(RecurringTemplate, template_id)
            drafts = list(
                session.scalars(
                    select(Invoice).where(
                        Invoice.workspace_id == ws_id,
                        Invoice.customer_id == cust_id,
                        Invoice.lifecycle_status == "draft",
                    )
                ).all()
            )
            draft = drafts[0] if len(drafts) == 1 else None

            assert draft_count == 1, f"expected exactly 1 draft, got {draft_count}"
            assert occurrence_count == 1, (
                f"expected exactly 1 occurrence, got {occurrence_count}"
            )
            assert draft is not None, "draft row missing"
            assert str(draft.id) == draft_id, (
                f"persisted draft {draft.id!s} != generation outcome {draft_id!r}"
            )
            assert draft.total_minor == 500000, (
                f"expected total_minor=500000, got {draft.total_minor}"
            )
            assert occ.status == "generated", f"expected occurrence status=generated, got {occ.status!r}"
            assert occ.draft_invoice_reference == draft_id, (
                f"occurrence draft_invoice_reference={occ.draft_invoice_reference!r} != draft {draft_id!r}"
            )
            assert template.next_run_date == EXPECTED_NEXT_RUN, (
                f"expected single schedule advance to {EXPECTED_NEXT_RUN}, "
                f"got {template.next_run_date}"
            )
    finally:
        read_engine.dispose()
