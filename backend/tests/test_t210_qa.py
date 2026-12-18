"""T2.10 QA hardening: deterministic historical aging ordering."""

from test_reconciliation_confirmation import (
    client,  # noqa: F401 - pytest fixture
    db_session,  # noqa: F401 - pytest fixture
    _login,
    _seed_customer,
    _seed_invoice,
    _seed_membership,
    _seed_user,
    _seed_workspace,
)
from app.core.security import SESSION_COOKIE_NAME


def test_aging_items_order_is_deterministic_for_equal_due_dates(client, db_session):
    ws = _seed_workspace(db_session, "T2.10 aging ordering")
    user = _seed_user(db_session, "t210-aging-order@acme.in")
    _seed_membership(db_session, ws, user)
    customer = _seed_customer(db_session, ws, "Client A")
    first = _seed_invoice(db_session, ws, customer, 800_000, "INV-T210-0001")
    second = _seed_invoice(db_session, ws, customer, 800_000, "INV-T210-0002")
    db_session.flush()

    cookie = _login(client, user.email)
    url = f"/v1/workspaces/{ws.id}/reports/aging?as_of=2026-11-30"
    baseline = client.get(url, cookies={SESSION_COOKIE_NAME: cookie}).json()["items"]

    assert [row["invoice_id"] for row in baseline] == sorted(
        [str(first.id), str(second.id)]
    )
    for _ in range(5):
        repeated = client.get(url, cookies={SESSION_COOKIE_NAME: cookie}).json()["items"]
        assert repeated == baseline
