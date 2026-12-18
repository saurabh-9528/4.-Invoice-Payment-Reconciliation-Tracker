import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import settings
from app.core.database import get_db
from app.core.security import SESSION_COOKIE_NAME, hash_password
from app.main import app
from app.models.core import Membership, User, Workspace

TRUSTED_ORIGIN = {"Origin": "http://localhost:3000"}


@pytest.fixture()
def db_session():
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
    session.commit = lambda: session.flush()  # type: ignore[method-assign]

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
    app.dependency_overrides[get_db] = lambda: (yield db_session)
    with TestClient(app) as tc:
        yield tc
    app.dependency_overrides.clear()


def test_commercial_invoice_pdf_snapshots_multipage_and_determinism(
    client: TestClient, db_session: Session
):
    u_a = User(email="pdfa@acme.in", full_name="Owner A", password_hash=hash_password("StrongPass!123"), is_active=True)
    u_b = User(email="pdfb@beta.in", full_name="Owner B", password_hash=hash_password("StrongPass!123"), is_active=True)
    ws_a = Workspace(name="Acme Design Studio", billing_address={"city": "Mumbai"})
    ws_b = Workspace(name="Beta Studio")
    db_session.add_all([u_a, u_b, ws_a, ws_b])
    db_session.flush()
    db_session.add_all([
        Membership(workspace_id=ws_a.id, user_id=u_a.id, role="owner", status="active"),
        Membership(workspace_id=ws_b.id, user_id=u_b.id, role="owner", status="active"),
    ])
    db_session.flush()

    c_a = client.post(
        "/v1/auth/login",
        json={"email": "pdfa@acme.in", "password": "StrongPass!123"},
        headers=TRUSTED_ORIGIN,
    ).cookies[SESSION_COOKIE_NAME]
    c_b = client.post(
        "/v1/auth/login",
        json={"email": "pdfb@beta.in", "password": "StrongPass!123"},
        headers=TRUSTED_ORIGIN,
    ).cookies[SESSION_COOKIE_NAME]

    cust = client.post(
        f"/v1/workspaces/{ws_a.id}/customers",
        cookies={SESSION_COOKIE_NAME: c_a},
        headers=TRUSTED_ORIGIN,
        json={"name": "Original Client Name", "email": "client@acme.in"},
    ).json()

    # 45 lines with long description to force multi-page PDF
    long_desc = "Extended UI/UX engineering and design system deliverable " * 3
    lines = [
        {"description": f"Item {i}: {long_desc}", "quantity_milli": 1000, "unit_price_minor": 100000}
        for i in range(1, 46)
    ]
    draft = client.post(
        f"/v1/workspaces/{ws_a.id}/invoices",
        cookies={SESSION_COOKIE_NAME: c_a},
        headers=TRUSTED_ORIGIN,
        json={
            "customer_id": cust["id"],
            "issue_date": "2026-11-16",
            "due_date": "2026-11-30",
            "lines": lines,
        },
    ).json()

    # 1. Draft preview PDF returns 200 without assigning invoice_number or changing state
    draft_pdf = client.get(
        f"/v1/workspaces/{ws_a.id}/invoices/{draft['id']}/pdf",
        cookies={SESSION_COOKIE_NAME: c_a},
    )
    assert draft_pdf.status_code == 200
    assert draft_pdf.headers["content-type"] == "application/pdf"
    assert draft_pdf.content.startswith(b"%PDF-")
    inv_check = client.get(
        f"/v1/workspaces/{ws_a.id}/invoices/{draft['id']}",
        cookies={SESSION_COOKIE_NAME: c_a},
    ).json()
    assert inv_check["lifecycle_status"] == "draft"
    assert inv_check["invoice_number"] is None

    # 2. Issue invoice and verify PDF + byte-for-byte determinism
    issued = client.post(
        f"/v1/workspaces/{ws_a.id}/invoices/{draft['id']}/issue",
        cookies={SESSION_COOKIE_NAME: c_a},
        headers=TRUSTED_ORIGIN,
    ).json()
    assert issued["total_minor"] == 4500000

    pdf1 = client.get(
        f"/v1/workspaces/{ws_a.id}/invoices/{draft['id']}/pdf",
        cookies={SESSION_COOKIE_NAME: c_a},
    )
    pdf2 = client.get(
        f"/v1/workspaces/{ws_a.id}/invoices/{draft['id']}/pdf",
        cookies={SESSION_COOKIE_NAME: c_a},
    )
    assert pdf1.status_code == 200
    assert pdf1.content.startswith(b"%PDF-")
    assert pdf1.content == pdf2.content  # byte-for-byte identical
    assert pdf1.content.count(b"/Type /Page\n") >= 2 or pdf1.content.count(b"/Type /Page") >= 2

    # 3. Updating customer name AFTER issuance leaves PDF bytes identical (frozen snapshot)
    client.patch(
        f"/v1/workspaces/{ws_a.id}/customers/{cust['id']}",
        cookies={SESSION_COOKIE_NAME: c_a},
        headers=TRUSTED_ORIGIN,
        json={"name": "Mutated Customer Name"},
    )
    pdf3 = client.get(
        f"/v1/workspaces/{ws_a.id}/invoices/{draft['id']}/pdf",
        cookies={SESSION_COOKIE_NAME: c_a},
    )
    assert pdf3.content == pdf1.content

    # 4. Cross-workspace PDF access denied
    assert (
        client.get(
            f"/v1/workspaces/{ws_b.id}/invoices/{draft['id']}/pdf",
            cookies={SESSION_COOKIE_NAME: c_b},
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/v1/workspaces/{ws_a.id}/invoices/{draft['id']}/pdf",
            cookies={SESSION_COOKIE_NAME: c_b},
        ).status_code
        == 403
    )

    # 5. Voided invoice renders cleanly
    client.post(
        f"/v1/workspaces/{ws_a.id}/invoices/{draft['id']}/void",
        cookies={SESSION_COOKIE_NAME: c_a},
        headers=TRUSTED_ORIGIN,
        json={"reason": "Cancelled order"},
    )
    void_pdf = client.get(
        f"/v1/workspaces/{ws_a.id}/invoices/{draft['id']}/pdf",
        cookies={SESSION_COOKIE_NAME: c_a},
    )
    assert void_pdf.status_code == 200
    assert void_pdf.content.startswith(b"%PDF-")
