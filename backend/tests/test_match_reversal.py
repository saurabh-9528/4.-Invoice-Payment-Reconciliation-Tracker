"""DEC-12 reversal, concurrency and historical aging."""

import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from threading import Barrier

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from test_reconciliation_confirmation import (
    TRUSTED_ORIGIN, _cleanup_committed, _confirm, _login, _seed_allocation, _seed_bank_account,
    _seed_bank_txn, _seed_customer, _seed_import_batch, _seed_invoice,
    _seed_membership, _seed_receipt, _seed_user, _seed_workspace, client, db_session,
)
from app.api import reconciliations
from app.core.config import settings
from app.core.security import SESSION_COOKIE_NAME
from app.main import app
from app.models.core import AuditEvent, BankAccount, BankTransaction, IdempotencyKey, ImportBatch, Invoice, PaymentAllocation, Receipt, ReconciliationMatch


def _setup(db, label, bank_minor=1_000_000):
    ws = _seed_workspace(db, f"T2.8 {label}")
    user = _seed_user(db, f"t28-{uuid.uuid4().hex}@acme.in")
    _seed_membership(db, ws, user)
    customer = _seed_customer(db, ws, "Client A")
    invoice = _seed_invoice(db, ws, customer, 1_000_000, "INV-T28")
    account = _seed_bank_account(db, ws)
    batch = _seed_import_batch(db, ws, account, user)
    bank = _seed_bank_txn(db, ws, account, batch, bank_minor)
    return ws, user, customer, invoice, bank


def _headers(cookie, key=None):
    headers = {**TRUSTED_ORIGIN, "Cookie": f"{SESSION_COOKIE_NAME}={cookie}"}
    if key:
        headers["Idempotency-Key"] = key
    return headers


def _reverse(client, ws, match, cookie, key="t28-reverse", **body):
    return client.post(
        f"/v1/workspaces/{ws}/reconciliations/{match}/reverse", headers=_headers(cookie, key),
        json={"reason": "Wrong invoice", "expected_version": 1, **body},
    )


def _allocate(client, ws, receipt, invoice, cookie):
    return client.post(
        f"/v1/workspaces/{ws}/receipts/{receipt}/allocations", headers=_headers(cookie),
        json={"allocations": [{"invoice_id": str(invoice), "amount_minor": 200_000}]},
    )


def test_reversal_reopens_cash_and_preserves_workspace_day_aging(client, db_session, monkeypatch):
    db = db_session
    ws, user, _, invoice, bank = _setup(db, "aging")
    ws.timezone = "Asia/Kolkata"
    invoice.issue_date = date(2026, 11, 1)
    invoice.due_date = date(2026, 11, 10)
    db.flush()
    cookie = _login(client, user.email)
    confirmed = _confirm(client, cookie, ws.id, bank_transaction_id=bank.id,
                         allocations=[{"invoice_id": str(invoice.id), "amount_minor": 800_000}]).json()
    allocation = db.get(PaymentAllocation, uuid.UUID(confirmed["allocations"][0]["id"]))
    allocation.allocated_at = datetime(2026, 11, 18, 18, 29, tzinfo=timezone.utc)
    db.flush()

    class ReversalClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 18, 18, 30, tzinfo=timezone.utc)

    monkeypatch.setattr(reconciliations, "datetime", ReversalClock)
    match_id = confirmed["match_id"]
    response = _reverse(client, ws.id, match_id, cookie)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["receipt_status"] == "reversed"
    assert body["receipt_available_minor"] == 0
    assert body["bank_transaction_remaining_minor"] == 1_000_000
    assert body["bank_transaction_status"] == "unmatched"
    assert body["updated_invoices"][0]["outstanding_minor"] == 1_000_000
    assert body["updated_invoices"][0]["payment_status"] == "unpaid"
    assert body["reversed_allocation_ids"] == [str(allocation.id)]
    db.refresh(allocation)
    assert allocation.status == "reversed" and allocation.reversed_by == user.id
    original_receipt = db.get(Receipt, uuid.UUID(body["receipt_id"]))
    assert original_receipt.bank_transaction_id == bank.id
    assert _reverse(client, ws.id, match_id, cookie).json() == body
    assert _reverse(client, ws.id, match_id, cookie, reason="Different reason").status_code == 409
    repeat = _reverse(client, ws.id, match_id, cookie, key="new-key")
    assert repeat.status_code == 409 and repeat.json()["detail"]["code"] == "MATCH_ALREADY_REVERSED"
    audit = db.scalars(select(AuditEvent).where(AuditEvent.workspace_id == ws.id)).all()
    assert {event.action for event in audit if event.action.endswith(".reversed")} == {
        "match.reversed", "allocation.reversed", "receipt.reversed",
    }
    assert sum(event.action == "match.reversed" for event in audit) == 1
    prefix = f"/v1/workspaces/{ws.id}"
    for day, outstanding in [(17, 1_000_000), (18, 200_000), (19, 1_000_000)]:
        report = client.get(f"{prefix}/reports/aging?as_of=2026-11-{day}", headers=_headers(cookie))
        assert report.json()["total_outstanding_minor"] == outstanding
    after = client.get(f"{prefix}/bank-transactions/{bank.id}", headers=_headers(cookie)).json()
    assert after["reversed_matches"] == [{"id": match_id, "version": 2}]
    rematched = _confirm(client, cookie, ws.id, bank_transaction_id=bank.id,
                         expected_bank_txn_version=after["version"],
                         allocations=[{"invoice_id": str(invoice.id), "amount_minor": 800_000}]).json()
    assert rematched["receipt_id"] != body["receipt_id"]


def test_reversing_one_of_two_matches_only_changes_its_coverage(client, db_session):
    db = db_session
    ws, user, customer, invoice, bank = _setup(db, "two matches")
    manual = _seed_receipt(db, ws, customer, 800_000)
    independent = _seed_allocation(db, ws, manual, invoice, 800_000)
    invoice.payment_status = "partial"
    db.flush()
    cookie = _login(client, user.email)
    first = _confirm(client, cookie, ws.id, bank_transaction_id=bank.id, allocations=[],
                     existing_receipt_id=manual.id, matched_amount_minor=800_000).json()
    second = _confirm(client, cookie, ws.id, bank_transaction_id=bank.id, expected_bank_txn_version=2,
                      allocations=[{"invoice_id": str(invoice.id), "amount_minor": 200_000}]).json()
    prefix = f"/v1/workspaces/{ws.id}"
    invoice_url = f"{prefix}/invoices/{invoice.id}"
    before = client.get(invoice_url, headers=_headers(cookie)).json()
    stale = _reverse(client, ws.id, first["match_id"], cookie, expected_version=2)
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "CONFLICT_STALE_BALANCE"
    reversed_match = _reverse(client, ws.id, first["match_id"], cookie)
    assert reversed_match.status_code == 200, reversed_match.text
    body = reversed_match.json()
    assert body["reversed_allocation_ids"] == [] and body["updated_invoices"] == []
    assert body["receipt_status"] == "confirmed"
    assert body["bank_transaction_status"] == "partially_matched"
    assert body["bank_transaction_matched_minor"] == 200_000
    assert body["bank_transaction_remaining_minor"] == 800_000
    assert client.get(invoice_url, headers=_headers(cookie)).json() == before
    db.refresh(independent)
    assert independent.status == "active" and independent.reconciliation_match_id is None
    assert db.get(ReconciliationMatch, uuid.UUID(second["match_id"])).status == "active"
    assert db.get(PaymentAllocation, uuid.UUID(second["allocations"][0]["id"])).status == "active"
    other = _seed_workspace(db, "Other reversal workspace")
    _seed_membership(db, other, user)
    denied = _reverse(client, other.id, second["match_id"], cookie)
    assert denied.status_code == 404


def test_top_up_blocks_reversal_without_state_changes(client, db_session):
    db = db_session
    ws, user, _, invoice, bank = _setup(db, "dependency")
    cookie = _login(client, user.email)
    confirmed = _confirm(client, cookie, ws.id, bank_transaction_id=bank.id,
                         allocations=[{"invoice_id": str(invoice.id), "amount_minor": 800_000}]).json()
    topup = _allocate(client, ws.id, confirmed["receipt_id"], invoice.id, cookie)
    assert topup.status_code == 201, topup.text
    prefix = f"/v1/workspaces/{ws.id}"
    paths = [f"/invoices/{invoice.id}", f"/bank-transactions/{bank.id}",
             f"/receipts/{confirmed['receipt_id']}", f"/reconciliations/{confirmed['match_id']}"]
    before = [client.get(prefix + path, headers=_headers(cookie)).json() for path in paths]
    blocked = _reverse(client, ws.id, confirmed["match_id"], cookie)
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["code"] == "MATCH_DEPENDENT_ACTIVITY"
    assert blocked.json()["detail"]["allocation_ids"] == [topup.json()["allocations"][0]["id"]]
    assert [client.get(prefix + path, headers=_headers(cookie)).json() for path in paths] == before


def test_another_active_match_blocks_created_receipt_reversal(client, db_session):
    db = db_session
    ws, user, _, invoice, bank = _setup(db, "dependent match")
    cookie = _login(client, user.email)
    created = _confirm(client, cookie, ws.id, bank_transaction_id=bank.id,
                       allocations=[{"invoice_id": str(invoice.id), "amount_minor": 800_000}]).json()
    original = db.get(ReconciliationMatch, uuid.UUID(created["match_id"]))
    # Exercise a historical split-coverage receipt with a second active match.
    original.matched_amount_minor = 800_000
    other = _seed_bank_txn(db, ws, db.get(BankAccount, bank.bank_account_id),
                           db.get(ImportBatch, bank.import_batch_id), 200_000)
    dependent = _confirm(client, cookie, ws.id, bank_transaction_id=other.id, allocations=[],
                         existing_receipt_id=uuid.UUID(created["receipt_id"]),
                         matched_amount_minor=200_000).json()
    blocked = _reverse(client, ws.id, created["match_id"], cookie)
    assert blocked.status_code == 409
    assert blocked.json()["detail"] == {
        "code": "MATCH_DEPENDENT_ACTIVITY",
        "message": "This bank-created receipt has independent allocations or another active match. Review the dependencies before reversing.",
        "receipt_id": created["receipt_id"], "allocation_ids": [], "match_ids": [dependent["match_id"]],
    }
    db.refresh(original)
    assert original.status == "active"
    assert db.get(ReconciliationMatch, uuid.UUID(dependent["match_id"])).status == "active"


def test_atomic_failure_and_race_with_topup(monkeypatch):
    engine = create_engine(settings.database_url)
    ids = None
    try:
        with Session(engine) as db:
            assert tuple(db.execute(text("SELECT current_database(), current_user")).one()) == ("invoice_tracker", "invoice_app")
            ws, user, _, invoice, bank = _setup(db, "race")
            ids, email, invoice_id, bank_id = (ws.id, user.id), user.email, invoice.id, bank.id
            db.commit()

        with TestClient(app, raise_server_exceptions=False) as browser:
            cookie = _login(browser, email)
            confirmed = _confirm(browser, cookie, ids[0], bank_transaction_id=bank_id,
                                 allocations=[{"invoice_id": str(invoice_id), "amount_minor": 800_000}]).json()
            match_id, receipt_id = confirmed["match_id"], confirmed["receipt_id"]
            real_audit = reconciliations.record_audit_event

            def fail_late(*args, **kwargs):
                if kwargs["action"] == "match.reversed":
                    raise RuntimeError("Forced late failure")
                return real_audit(*args, **kwargs)

            with monkeypatch.context() as patch:
                patch.setattr(reconciliations, "record_audit_event", fail_late)
                assert _reverse(browser, ids[0], match_id, cookie).status_code == 500
        with Session(engine) as db:
            assert db.get(ReconciliationMatch, uuid.UUID(match_id)).status == "active"
            assert db.get(Receipt, uuid.UUID(receipt_id)).status == "confirmed"
            assert db.get(BankTransaction, bank_id).version == confirmed["bank_transaction_version"]
            allocation = db.get(PaymentAllocation, uuid.UUID(confirmed["allocations"][0]["id"]))
            assert allocation.status == "active" and allocation.reversed_at is None
            assert db.get(Invoice, invoice_id).payment_status == "partial"
            assert not db.scalars(select(AuditEvent).where(
                AuditEvent.workspace_id == ids[0], AuditEvent.action.like("%reversed%"))).all()
            assert not db.scalars(select(IdempotencyKey).where(
                IdempotencyKey.workspace_id == ids[0], IdempotencyKey.key == "t28-reverse")).all()

        barrier = Barrier(2, timeout=15)

        def submit(reverse):
            with TestClient(app) as browser:
                cookie = _login(browser, email)
                barrier.wait()
                if reverse:
                    return _reverse(browser, ids[0], match_id, cookie)
                return _allocate(browser, ids[0], receipt_id, invoice_id, cookie)

        with ThreadPoolExecutor(max_workers=2) as pool:
            reversal, topup = list(pool.map(submit, (True, False)))
        assert (reversal.status_code, topup.status_code) in {(200, 409), (409, 201)}, (reversal.text, topup.text)
    finally:
        if ids:
            with Session(engine) as db:
                _cleanup_committed(db, *ids)
        engine.dispose()
