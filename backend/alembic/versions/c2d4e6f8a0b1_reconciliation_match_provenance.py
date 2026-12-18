"""reconciliation_match_provenance

Revision ID: c2d4e6f8a0b1
Revises: b5c6d7e8f9a0
Create Date: 2026-12-11 20:00:00.000000

T2.5 forward migration:
  - reconciliation_matches.receipt_provenance ('created' | 'linked') records
    whether the confirmed match created a receipt or linked an existing one.
  - uq_receipts_bank_transaction: one receipt per bank transaction.
  - uq_payment_allocations_active_receipt_invoice: one active allocation per
    (receipt, invoice) pair, so a retry cannot reapply an existing allocation.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "c2d4e6f8a0b1"
down_revision: Union[str, None] = "b5c6d7e8f9a0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "reconciliation_matches",
        sa.Column("receipt_provenance", sa.String(length=16), nullable=True),
    )
    op.execute(
        "UPDATE reconciliation_matches "
        "SET receipt_provenance = 'created' "
        "WHERE receipt_provenance IS NULL"
    )
    op.alter_column(
        "reconciliation_matches",
        "receipt_provenance",
        existing_type=sa.String(length=16),
        nullable=False,
        server_default=sa.text("'created'"),
    )
    op.create_check_constraint(
        "ck_reconciliation_matches_receipt_provenance",
        "reconciliation_matches",
        "receipt_provenance IN ('created', 'linked')",
    )

    op.create_index(
        "uq_receipts_bank_transaction",
        "receipts",
        ["bank_transaction_id"],
        unique=True,
        postgresql_where=sa.text("bank_transaction_id IS NOT NULL"),
    )
    op.create_index(
        "uq_payment_allocations_active_receipt_invoice",
        "payment_allocations",
        ["workspace_id", "receipt_id", "invoice_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_payment_allocations_active_receipt_invoice",
        table_name="payment_allocations",
        postgresql_where=sa.text("status = 'active'"),
    )
    op.drop_index(
        "uq_receipts_bank_transaction",
        table_name="receipts",
        postgresql_where=sa.text("bank_transaction_id IS NOT NULL"),
    )
    op.drop_constraint(
        "ck_reconciliation_matches_receipt_provenance",
        "reconciliation_matches",
        type_="check",
    )
    op.drop_column("reconciliation_matches", "receipt_provenance")
