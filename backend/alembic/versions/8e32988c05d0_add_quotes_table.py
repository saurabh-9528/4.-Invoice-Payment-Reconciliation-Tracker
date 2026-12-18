"""'add_quotes_table'

Revision ID: 8e32988c05d0
Revises: c1d2e3f4a5b6
Create Date: 2026-12-13 19:48:40.291160

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '8e32988c05d0'
down_revision: Union[str, None] = 'c1d2e3f4a5b6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "quotes",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("customer_id", sa.UUID(), nullable=True),
        sa.Column("reference_number", sa.String(32), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("quoted_amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("quoted_date", sa.Date(), nullable=False),
        sa.Column("valid_until", sa.Date(), nullable=True),
        sa.Column("converted_invoice_id", sa.UUID(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.ForeignKeyConstraint(
            ["workspace_id", "customer_id"],
            ["customers.workspace_id", "customers.id"],
            name="fk_quotes_workspace_customer",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "converted_invoice_id"],
            ["invoices.workspace_id", "invoices.id"],
            name="fk_quotes_workspace_converted_invoice",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("workspace_id", "reference_number", name="uq_quotes_ws_ref"),
        sa.CheckConstraint("quoted_amount_minor > 0", name="ck_quotes_amount_positive"),
        sa.CheckConstraint("status IN ('draft', 'sent', 'accepted', 'declined', 'converted')", name="ck_quotes_status"),
    )


def downgrade() -> None:
    op.drop_table("quotes")
