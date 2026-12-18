"""allow_receipt_invoice_top_up_allocations

Revision ID: d3e5f7a9b1c2
Revises: c2d4e6f8a0b1
Create Date: 2026-12-11 21:00:00.000000

T2.5A forward migration:
  - Drop uq_payment_allocations_active_receipt_invoice. The partial unique
    index blocked a legitimate top-up allocation: applying the unapplied
    remainder of a receipt to the same invoice later (for example a Rs 2,000
    top-up after a Rs 8,000 match allocation) raised a unique violation.
    docs/02 §5 only requires sum(active allocations) <= receipt amount and
    <= invoice outstanding; both caps are rechecked under FOR UPDATE, so the
    index is not needed for over-allocation safety.
  - Add a non-unique index on (workspace_id, receipt_id, invoice_id) so
    per-pair lookups stay fast.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = "d3e5f7a9b1c2"
down_revision: Union[str, None] = "c2d4e6f8a0b1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_index(
        "uq_payment_allocations_active_receipt_invoice",
        table_name="payment_allocations",
        postgresql_where=sa.text("status = 'active'"),
    )
    op.create_index(
        "ix_payment_allocations_ws_receipt_invoice",
        "payment_allocations",
        ["workspace_id", "receipt_id", "invoice_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(
        "ix_payment_allocations_ws_receipt_invoice",
        table_name="payment_allocations",
    )
    op.create_index(
        "uq_payment_allocations_active_receipt_invoice",
        "payment_allocations",
        ["workspace_id", "receipt_id", "invoice_id"],
        unique=True,
        postgresql_where=sa.text("status = 'active'"),
    )
