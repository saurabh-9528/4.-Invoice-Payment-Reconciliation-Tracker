"""QA-10 PostgreSQL coverage for period state, guards and historical aging."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from threading import Event

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.api import periods, receipts, reconciliations
from app.core.config import settings
from app.main import app
from test_imports import _commit_import, _upload_csv
from test_match_reversal import _allocate, _headers, _reverse, _setup
from test_reconciliation_confirmation import (
    _cleanup_committed, _confirm, _login, _seed_membership, _seed_receipt, _seed_user,
    _seed_workspace, client, db_session,
)


class MonthEndClock(datetime):
    instant = datetime(2026, 11, 30, 18, 29, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.instant.astimezone(tz) if tz else cls.instant.replace(tzinfo=None)


def _close(client, prefix, cookie, month="2026-11"):
    response = client.post(f"{prefix}/periods/{month}/close", headers=_headers(cookie))
    assert response.status_code == 200, response.text
    return response.json()


def _blocked(response, month="2026-11"):
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "PERIOD_CLOSED"
    assert month in detail["periods"]
    return detail


def _snapshot(db, ws):
    return {
        table: db.execute(text(f"SELECT to_jsonb(t) FROM {table} AS t WHERE workspace_id=:ws ORDER BY id"),
                          {"ws": ws.id}).scalars().all()
        for table in ("bank_transactions", "invoices", "receipts", "payment_allocations",
                      "reconciliation_matches", "audit_events", "idempotency_keys", "import_batches")
    }


def test_qa10_close_reversal_reopen_and_aging(client, db_session, monkeypatch):
    db = db_session
    ws, owner, customer, invoice, bank = _setup(db, "period QA10")
    _seed_membership(db, ws, _seed_user(db, "t29-accountant@acme.in"))
    db.execute(text("UPDATE memberships SET role='owner' WHERE workspace_id=:ws AND user_id=:u"),
               {"ws": ws.id, "u": owner.id})
    ws.timezone = "Asia/Kolkata"
    invoice.issue_date = date(2026, 11, 7)
    bank.txn_date = date(2026, 11, 30)
    db.flush()
    cookie = _login(client, owner.email)
    accountant = _login(client, "t29-accountant@acme.in")
    prefix = f"/v1/workspaces/{ws.id}"
    with monkeypatch.context() as patch:
        patch.setattr(reconciliations, "datetime", MonthEndClock)
        patch.setattr(MonthEndClock, "instant", datetime(2026, 11, 30, 18, 29, tzinfo=timezone.utc))
        created = _confirm(client, cookie, ws.id, bank_transaction_id=bank.id,
                           allocations=[{"invoice_id": str(invoice.id), "amount_minor": 800_000}]).json()
        aging_url = f"{prefix}/reports/aging?as_of=2026-11-30"
        before_close = client.get(aging_url, headers=_headers(cookie)).json()
        assert before_close["total_outstanding_minor"] == 200_000
        closed = _close(client, prefix, accountant)
        assert closed["status"] == "closed" and closed["history"][0]["actor_role"] == "accountant"
        assert client.post(f"{prefix}/periods/2026-11/reopen", headers=_headers(accountant),
                           json={"reason": "Unauthorized"}).status_code == 403
        assert client.post(f"{prefix}/periods/2026-11/reopen", headers=_headers(cookie),
                           json={"reason": "   "}).status_code == 422
        patch.setattr(MonthEndClock, "instant", datetime(2026, 11, 30, 18, 30, tzinfo=timezone.utc))
        before_block = _snapshot(db, ws)
        detail = _blocked(_reverse(client, ws.id, created["match_id"], cookie))
        assert detail["effective_dates"] == ["2026-11-07", "2026-11-30"]
        assert _snapshot(db, ws) == before_block
        reopened = client.post(f"{prefix}/periods/2026-11/reopen", headers=_headers(cookie),
                               json={"reason": "Correct the November match"})
        assert reopened.status_code == 200, reopened.text
        events = {event["action"]: event for event in reopened.json()["history"]}
        assert events["period.reopened"]["severity"] == "high"
        assert events["period.reopened"]["reason"] == "Correct the November match"
        reversed_match = _reverse(client, ws.id, created["match_id"], cookie)
        assert reversed_match.status_code == 200, reversed_match.text
        assert reversed_match.json()["bank_transaction_remaining_minor"] == 1_000_000
        assert client.get(aging_url, headers=_headers(cookie)).json() == before_close
        assert client.get(f"{prefix}/reports/aging?as_of=2026-12-01",
                          headers=_headers(cookie)).json()["total_outstanding_minor"] == 1_000_000
        assert db.scalar(text("SELECT count(*) FROM audit_events WHERE workspace_id=:ws AND action='period.backdated_adjustment' AND payload->>'severity'='high'"),
                         {"ws": ws.id}) == 1
        reclosed = _close(client, prefix, accountant)
        assert sum(item["action"] == "period.closed" for item in reclosed["history"]) == 2


def test_current_period_corrections_and_local_midnight(client, db_session, monkeypatch):
    db = db_session
    ws, user, customer, invoice, _ = _setup(db, "period corrections")
    ws.timezone = "Asia/Kolkata"
    invoice.issue_date = date(2026, 11, 1)
    receipt = _seed_receipt(db, ws, customer, 400_000)
    db.flush()
    cookie = _login(client, user.email)
    prefix = f"/v1/workspaces/{ws.id}"
    _close(client, prefix, cookie)
    monkeypatch.setattr(receipts, "datetime", MonthEndClock)
    monkeypatch.setattr(MonthEndClock, "instant", datetime(2026, 11, 30, 18, 29, tzinfo=timezone.utc))
    before = _snapshot(db, ws)
    _blocked(_allocate(client, ws.id, receipt.id, invoice.id, cookie))
    _blocked(client.post(f"{prefix}/receipts", headers=_headers(cookie, "blocked-receipt"),
                         json={"customer_id": str(customer.id), "amount_minor": 100, "receipt_date": "2026-11-10"}))
    _blocked(client.post(f"{prefix}/invoices/{invoice.id}/credit-notes", headers=_headers(cookie), json={
        "amount_minor": 100, "issue_date": "2026-11-30", "reason": "Backdated credit",
    }))
    assert _snapshot(db, ws) == before
    monkeypatch.setattr(MonthEndClock, "instant", datetime(2026, 11, 30, 18, 30, tzinfo=timezone.utc))
    allowed = _allocate(client, ws.id, receipt.id, invoice.id, cookie)
    assert allowed.status_code == 201, allowed.text
    allowed_credit = client.post(f"{prefix}/invoices/{invoice.id}/credit-notes", headers=_headers(cookie), json={
        "amount_minor": 100_000, "issue_date": "2026-12-01", "reason": "Current-period correction",
    })
    assert allowed_credit.status_code == 201, allowed_credit.text
    assert client.get(f"{prefix}/reports/aging?as_of=2026-11-30",
                      headers=_headers(cookie)).json()["total_outstanding_minor"] == 1_000_000
    assert client.get(f"{prefix}/reports/aging?as_of=2026-12-01",
                      headers=_headers(cookie)).json()["total_outstanding_minor"] == 700_000


def test_closed_bank_date_blocks_match_and_csv_commit_is_atomic(client, db_session):
    db = db_session
    ws, writer, _, inv, bank = _setup(db, "period CSV")
    bank.txn_date = date(2026, 11, 15)
    db.flush()
    cookie = _login(client, writer.email)
    prefix = f"/v1/workspaces/{ws.id}"
    _close(client, prefix, cookie)
    _blocked(client.post(f"{prefix}/reconciliations", headers=_headers(cookie), json={
        "bank_transaction_id": str(bank.id), "expected_bank_txn_version": 1,
        "allocations": [{"invoice_id": str(inv.id), "amount_minor": 200_000}],
    }))
    csv = chr(10).join([
        "txn_date,description,reference_no,debit_inr,credit_inr,balance_inr",
        "2026-12-02,Open credit,QA10-OPEN,,123.00,123.00",
        "2026-11-30,Closed credit,QA10-CLOSED,,145.00,268.00",
    ])
    preview = _upload_csv(client, ws.id, cookie, bank.bank_account_id, csv).json()
    before = _snapshot(db, ws)
    rejected = _commit_import(client, ws.id, cookie, uuid.UUID(preview["batch_id"]),
                              idempotency_key="closed-batch", expect_status=422)
    assert _blocked(rejected)["effective_dates"] == ["2026-11-30"]
    assert _snapshot(db, ws) == before


def test_period_scope_drafts_issue_and_void(client, db_session):
    db = db_session
    ws, user, customer, invoice, _ = _setup(db, "period invoice")
    invoice.issue_date = date(2026, 11, 1)
    cookie = _login(client, user.email)
    prefix = f"/v1/workspaces/{ws.id}"
    draft_payload = {"customer_id": str(customer.id), "issue_date": "2026-11-05", "due_date": "2026-11-20",
                     "lines": [{"description": "Service", "quantity_milli": 1000, "unit_price_minor": 10000}]}
    draft = client.post(f"{prefix}/invoices", headers=_headers(cookie), json=draft_payload)
    assert draft.status_code == 201, draft.text
    draft_id = draft.json()["id"]
    other = _seed_workspace(db, "Period isolation")
    _seed_membership(db, other, user)
    stranger = _seed_workspace(db, "Period forbidden")
    _close(client, prefix, cookie)
    assert client.get(f"/v1/workspaces/{other.id}/periods/2026-11", headers=_headers(cookie)).json()["status"] == "open"
    assert client.get(f"/v1/workspaces/{stranger.id}/periods/2026-11", headers=_headers(cookie)).status_code == 403
    before = _snapshot(db, ws)
    _blocked(client.post(f"{prefix}/invoices", headers=_headers(cookie), json=draft_payload))
    _blocked(client.patch(f"{prefix}/invoices/{draft_id}", headers=_headers(cookie),
                          json={"issue_date": "2026-12-01", "due_date": "2026-12-09"}))
    _blocked(client.post(f"{prefix}/invoices/{draft_id}/issue", headers=_headers(cookie)))
    _blocked(client.post(f"{prefix}/invoices/{invoice.id}/void", headers=_headers(cookie), json={"reason": "Wrong"}))
    assert _snapshot(db, ws) == before


def test_close_races_with_dated_receipt(monkeypatch):
    engine = create_engine(settings.database_url)
    ids = None
    try:
        with Session(engine) as db:
            assert tuple(db.execute(text("SELECT current_database(), current_user")).one()) == ("invoice_tracker", "invoice_app")
            ws, writer, customer, _, _ = _setup(db, "period race")
            ids, email, customer_id = (ws.id, writer.id), writer.email, customer.id
            db.commit()
        prefix = f"/v1/workspaces/{ids[0]}"
        close_holds_lock = Event()
        receipt_started = Event()
        release_close = Event()
        real_audit = periods.record_audit_event
        real_check = receipts._check_idempotency

        def pause_close(*args, **kwargs):
            if kwargs["action"] == "period.closed":
                close_holds_lock.set()
                assert release_close.wait(10)
            return real_audit(*args, **kwargs)

        def receipt_has_lock(*args, **kwargs):
            receipt_started.set()
            return real_check(*args, **kwargs)

        monkeypatch.setattr(periods, "record_audit_event", pause_close)
        monkeypatch.setattr(receipts, "_check_idempotency", receipt_has_lock)

        def close():
            with TestClient(app) as browser:
                cookie = _login(browser, email)
                return browser.post(f"{prefix}/periods/2026-11/close", headers=_headers(cookie))

        def write():
            with TestClient(app) as browser:
                cookie = _login(browser, email)
                return browser.post(f"{prefix}/receipts", headers=_headers(cookie, "racing-receipt"), json={
                    "customer_id": str(customer_id), "amount_minor": 100, "receipt_date": "2026-11-30",
                })

        with ThreadPoolExecutor(max_workers=2) as pool:
            closing = pool.submit(close)
            assert close_holds_lock.wait(10)
            writing = pool.submit(write)
            try:
                assert not receipt_started.wait(1)
            finally:
                release_close.set()
            assert closing.result().status_code == 200
            _blocked(writing.result())
        assert receipt_started.is_set()
        with Session(engine) as db:
            assert db.scalar(text("SELECT count(*) FROM receipts WHERE workspace_id=:ws"), {"ws": ids[0]}) == 0
            assert db.scalar(text("SELECT count(*) FROM audit_events WHERE workspace_id=:ws AND action='receipt.created'"),
                             {"ws": ids[0]}) == 0
        with TestClient(app) as browser:
            cookie = _login(browser, email)
            _blocked(browser.post(f"{prefix}/receipts", headers=_headers(cookie), json={
                "customer_id": str(customer_id), "amount_minor": 100, "receipt_date": "2026-11-30",
            }))
    finally:
        if ids:
            with Session(engine) as db:
                _cleanup_committed(db, *ids)
        engine.dispose()
