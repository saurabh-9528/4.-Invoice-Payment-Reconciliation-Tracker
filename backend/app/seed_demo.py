"""Idempotent synthetic dev/demo bootstrap fixture for local Phase 1 review."""

from datetime import date

from sqlalchemy import select

from app.core.database import get_session_factory
from app.core.security import hash_password
from app.domain.billing import round_half_up_line_subtotal
from app.models.core import Customer, Invoice, InvoiceLine, Membership, User, Workspace


def seed_demo() -> None:
    """Create synthetic demo workspace, roles, customer, and sample invoice if absent."""
    SessionLocal = get_session_factory()
    with SessionLocal() as db:
        ws = db.scalar(select(Workspace).where(Workspace.name == "Acme Design Studio"))
        if not ws:
            ws = Workspace(
                name="Acme Design Studio",
                base_currency="INR",
                timezone="Asia/Kolkata",
                billing_address={"city": "Mumbai", "state": "Maharashtra", "country": "IN"},
                invoice_prefix="INV",
                next_invoice_seq=1,
            )
            db.add(ws)
            db.flush()

        demo_users = [
            ("owner@acme.in", "Aarav Mehta (Owner)", "owner", True, True, True),
            ("staff@acme.in", "Neha Rao (Staff)", "staff", False, False, False),
            ("auditor@acme.in", "Vikram Sen (Auditor)", "auditor", False, False, False),
        ]
        for email, full_name, role, c_issue, c_ref, c_exp in demo_users:
            u = db.scalar(select(User).where(User.email == email))
            if not u:
                u = User(
                    email=email,
                    full_name=full_name,
                    password_hash=hash_password("DemoPass!2026"),
                    is_active=True,
                )
                db.add(u)
                db.flush()
            m = db.scalar(
                select(Membership).where(
                    Membership.workspace_id == ws.id,
                    Membership.user_id == u.id,
                )
            )
            if not m:
                db.add(
                    Membership(
                        workspace_id=ws.id,
                        user_id=u.id,
                        role=role,
                        status="active",
                        can_issue_invoice=c_issue,
                        can_refund=c_ref,
                        can_export=c_exp,
                    )
                )

        cust = db.scalar(
            select(Customer).where(
                Customer.workspace_id == ws.id,
                Customer.name == "Client A",
            )
        )
        if not cust:
            cust = Customer(
                workspace_id=ws.id,
                name="Client A",
                email="clienta@example.in",
                phone="+91-98200-00001",
                billing_address={"city": "Bengaluru", "country": "IN"},
            )
            db.add(cust)
            db.flush()

            inv = Invoice(
                workspace_id=ws.id,
                customer_id=cust.id,
                invoice_number="INV-2026-27-0001",
                financial_year="2026-27",
                lifecycle_status="issued",
                payment_status="unpaid",
                issue_date=date(2026, 11, 1),
                due_date=date(2026, 11, 10),
                currency_code="INR",
                subtotal_minor=2000000,
                tax_total_minor=0,
                total_minor=2000000,
                supplier_snapshot={"name": ws.name, "billing_address": ws.billing_address},
                customer_snapshot={"id": str(cust.id), "name": cust.name, "email": cust.email},
            )
            ws.next_invoice_seq = 2
            db.add(inv)
            db.flush()
            db.add(
                InvoiceLine(
                    workspace_id=ws.id,
                    invoice_id=inv.id,
                    line_order=1,
                    description="Brand Architecture & UI Kit",
                    quantity_milli=1000,
                    unit_price_minor=2000000,
                    tax_rate_bps=0,
                    tax_amount_minor=0,
                    line_total_minor=round_half_up_line_subtotal(1000, 2000000),
                )
            )

        db.commit()
    print("Demo seed ready (Acme Design Studio).")


if __name__ == "__main__":
    seed_demo()
