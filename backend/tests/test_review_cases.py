"""T2.7 review lifecycle and workspace boundaries."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from test_reconciliation_confirmation import (
    TRUSTED_ORIGIN, _cleanup_committed, _login, _seed_bank_account, _seed_bank_txn,
    _seed_customer, _seed_import_batch, _seed_invoice, _seed_membership, _seed_user,
    client, db_session,
)
from app.core.config import settings
from app.core.security import SESSION_COOKIE_NAME
from app.main import app
from test_reconciliation_confirmation import _seed_workspace


def _setup(db, name):
    writer = _seed_user(db, f"t27-{uuid.uuid4().hex}@acme.in")
    workspace = _seed_workspace(db, name)
    _seed_membership(db, workspace, writer)
    account = _seed_bank_account(db, workspace)
    batch = _seed_import_batch(db, workspace, account, writer)
    bank = _seed_bank_txn(db, workspace, account, batch, 800_000)
    return workspace, writer, bank


def _headers(client, user):
    return {**TRUSTED_ORIGIN, "Cookie": f"{SESSION_COOKIE_NAME}={_login(client, user.email)}"}


def _snapshot(db, workspace):
    return {
        table: db.execute(text(f"SELECT to_jsonb(t) FROM {table} t WHERE workspace_id=:ws ORDER BY id"),
                          {"ws": workspace.id}).scalars().all()
        for table in ("bank_transactions", "receipts", "payment_allocations", "invoices", "reconciliation_matches")
    }


def test_review_lifecycle_preserves_financial_rows(client, db_session):
    db = db_session
    ws, writer, bank = _setup(db, "T2.7 lifecycle")
    customer = _seed_customer(db, ws, "Client A")
    _seed_invoice(db, ws, customer, 800_000, "INV-A")
    _seed_invoice(db, ws, customer, 800_000, "INV-B")
    reviewer = _seed_user(db, "t27-reviewer@acme.in")
    _seed_membership(db, ws, reviewer)
    headers = _headers(client, writer)
    prefix = f"/v1/workspaces/{ws.id}"
    endpoint = f"{prefix}/bank-transactions/{bank.id}/exception"
    before = _snapshot(db, ws)

    created = client.post(endpoint, headers=headers, json={"case_type": "ambiguous", "reason": "Two exact candidates"})
    assert created.status_code == 201, created.text
    case = created.json()
    detail = f"{prefix}/review-cases/{case['id']}"
    assert case["status"] == "open" and case["version"] == 1
    repeat = client.post(endpoint, headers=headers, json={"case_type": "duplicate", "reason": "Repeated"})
    assert repeat.status_code == 409
    assert repeat.json()["detail"]["case_id"] == case["id"]
    assert client.post(detail + "/reopen", headers=headers,
                       json={"expected_version": 1, "reason": "Too early"}).status_code == 409

    assigned = client.post(detail + "/assign", headers=headers,
                           json={"expected_version": 1, "reason": "Review owner", "assigned_to": str(reviewer.id)})
    assert assigned.status_code == 200, assigned.text
    assert assigned.json()["assignee_name"] == reviewer.full_name
    assert client.post(detail + "/resolve", headers=headers,
                       json={"expected_version": 1, "reason": "Stale request"}).status_code == 409
    resolved = client.post(detail + "/resolve", headers=headers,
                           json={"expected_version": 2, "reason": "Reviewed references"})
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["resolved_at"]
    assert client.get(f"{prefix}/review-cases", headers=headers).json()["items"] == []
    assert client.get(f"{prefix}/review-cases?status=resolved", headers=headers).json()["items"][0]["id"] == case["id"]
    assert client.post(detail + "/resolve", headers=headers,
                       json={"expected_version": 3, "reason": "Already resolved"}).status_code == 409
    reopened = client.post(detail + "/reopen", headers=headers,
                           json={"expected_version": 3, "reason": "New evidence"})
    assert reopened.status_code == 200, reopened.text
    assert reopened.json()["status"] == "reopened" and reopened.json()["resolved_at"] is None
    assert client.get(f"{prefix}/review-cases?case_type=ambiguous", headers=headers).json()["items"][0]["id"] == case["id"]
    history = client.get(detail, headers=headers).json()["history"]
    assert [event["action"] for event in history] == [
        "review_case.opened", "review_case.assigned", "review_case.resolved", "review_case.reopened",
    ]
    assert all(event["actor_id"] == str(writer.id) and event["created_at"] for event in history)
    assert [event["changes"]["reason"] for event in history] == [
        "Two exact candidates", "Review owner", "Reviewed references", "New evidence",
    ]
    assert _snapshot(db, ws) == before


def test_workspace_scope_and_auditor(client, db_session):
    db = db_session
    ws, writer, bank = _setup(db, "T2.7 scope A")
    other, foreign_user, foreign_bank = _setup(db, "T2.7 scope B")
    reader = _seed_user(db, "t27-auditor@acme.in")
    _seed_membership(db, ws, reader).role = "auditor"
    headers = _headers(client, writer)
    prefix = f"/v1/workspaces/{ws.id}"
    endpoint = f"{prefix}/bank-transactions/{bank.id}/exception"
    payload = {"case_type": "missing_reference", "reason": "No reference"}
    assert client.post(f"{prefix}/bank-transactions/{foreign_bank.id}/exception",
                       headers=headers, json=payload).status_code == 404
    assert client.post(endpoint, headers=headers, json={**payload, "assigned_to": str(foreign_user.id)}).status_code == 404
    assert client.post(endpoint, headers={**headers, "Origin": "https://example.invalid"}, json=payload).status_code == 403
    case = client.post(endpoint, headers=headers, json=payload).json()
    detail = f"{prefix}/review-cases/{case['id']}"
    assert client.post(detail + "/assign", headers=headers, json={
        "expected_version": 1, "reason": "Out of scope", "assigned_to": str(foreign_user.id),
    }).status_code == 404
    foreign_headers = _headers(client, foreign_user)
    assert client.get(detail, headers=foreign_headers).status_code == 403
    assert client.get(f"/v1/workspaces/{other.id}/review-cases/{case['id']}", headers=foreign_headers).status_code == 404
    reader_headers = _headers(client, reader)
    assert client.get(f"{prefix}/review-cases", headers=reader_headers).status_code == 200
    assert client.get(detail, headers=reader_headers).status_code == 200
    assert client.post(detail + "/resolve", headers=reader_headers,
                       json={"expected_version": 1, "reason": "Auditor"}).status_code == 403
    assert client.post(endpoint, headers=reader_headers, json=payload).status_code == 403


def test_reopening_cannot_displace_new_active_case(client, db_session):
    ws, writer, bank = _setup(db_session, "T2.7 reopened collision")
    headers = _headers(client, writer)
    prefix = f"/v1/workspaces/{ws.id}"
    endpoint = f"{prefix}/bank-transactions/{bank.id}/exception"
    first = client.post(endpoint, headers=headers,
                        json={"case_type": "duplicate", "reason": "Duplicate candidate"}).json()
    detail = f"{prefix}/review-cases/{first['id']}"
    assert client.post(detail + "/resolve", headers=headers,
                       json={"expected_version": 1, "reason": "Reviewed"}).status_code == 200
    second = client.post(endpoint, headers=headers,
                         json={"case_type": "amount_difference", "reason": "Different issue"})
    assert second.status_code == 201
    assert client.post(detail + "/reopen", headers=headers,
                       json={"expected_version": 2, "reason": "New concern"}).status_code == 409


def test_concurrent_flags_create_one_active_case():
    engine = create_engine(settings.database_url)
    ids = None
    try:
        with Session(engine) as db:
            assert tuple(db.execute(text("SELECT current_database(), current_user")).one()) == ("invoice_tracker", "invoice_app")
            ws, writer, bank = _setup(db, "T2.7 concurrent")
            ids = ws.id, writer.id
            email = writer.email
            endpoint = f"/v1/workspaces/{ws.id}/bank-transactions/{bank.id}/exception"
            prefix = f"/v1/workspaces/{ws.id}"
            db.commit()
        barrier = Barrier(2, timeout=15)

        def submit(case_type):
            with TestClient(app) as test_client:
                cookie = _login(test_client, email)
                barrier.wait()
                return test_client.post(endpoint, headers={**TRUSTED_ORIGIN, "Cookie": f"{SESSION_COOKIE_NAME}={cookie}"},
                                        json={"case_type": case_type, "reason": "Concurrent escalation"})

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(submit, ("duplicate", "ambiguous")))
        assert sorted(response.status_code for response in responses) == [201, 409]
        winner = next(response.json() for response in responses if response.status_code == 201)
        conflict = next(response.json() for response in responses if response.status_code == 409)
        assert conflict["detail"]["case_id"] == winner["id"]
        with Session(engine) as db:
            assert db.scalar(text("SELECT count(*) FROM review_cases WHERE workspace_id=:ws"), {"ws": ids[0]}) == 1
            assert db.scalar(text("SELECT count(*) FROM audit_events WHERE workspace_id=:ws AND resource_type='review_case'"),
                             {"ws": ids[0]}) == 1
    finally:
        if ids is not None:
            with Session(engine) as db:
                _cleanup_committed(db, *ids)
        engine.dispose()
