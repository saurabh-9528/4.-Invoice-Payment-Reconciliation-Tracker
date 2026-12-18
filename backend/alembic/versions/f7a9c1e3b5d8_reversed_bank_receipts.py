"""Keep reversed receipt provenance while permitting rematching."""

from alembic import op
import sqlalchemy as sa

revision = "f7a9c1e3b5d8"
down_revision = "e4f6a8b0c2d7"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_index("uq_receipts_bank_transaction", table_name="receipts")
    op.create_index(
        "uq_receipts_bank_transaction", "receipts", ["bank_transaction_id"], unique=True,
        postgresql_where=sa.text("bank_transaction_id IS NOT NULL AND status = 'confirmed'"),
    )


def downgrade() -> None:
    # PostgreSQL rejects the old invariant if historical receipts share a credit.
    # Transactional DDL preserves the newer index on failure.
    op.drop_index("uq_receipts_bank_transaction", table_name="receipts")
    op.create_index(
        "uq_receipts_bank_transaction", "receipts", ["bank_transaction_id"], unique=True,
        postgresql_where=sa.text("bank_transaction_id IS NOT NULL"),
    )
