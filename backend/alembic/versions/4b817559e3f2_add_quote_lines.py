"""'add_quote_lines'

Revision ID: 4b817559e3f2
Revises: 8e32988c05d0
Create Date: 2026-12-13 19:58:16.371916

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '4b817559e3f2'
down_revision: Union[str, None] = '8e32988c05d0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "quote_lines",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), nullable=False),
        sa.Column("quote_id", sa.UUID(), nullable=False),
        sa.Column("line_order", sa.Integer(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("sac_hsn_code", sa.String(12), nullable=True),
        sa.Column("quantity_milli", sa.BigInteger(), nullable=False),
        sa.Column("unit_price_minor", sa.BigInteger(), nullable=False),
        sa.Column("tax_rate_bps", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("tax_amount_minor", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("line_total_minor", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.text("now()"),
                  onupdate=sa.text("now()")),
        sa.ForeignKeyConstraint(
            ["quote_id"],
            ["quotes.id"],
            name="fk_quote_lines_quote",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("workspace_id", "quote_id", "line_order", name="uq_quote_lines_ws_quote_order"),
        sa.CheckConstraint("quantity_milli > 0", name="ck_quote_lines_qty_pos"),
        sa.CheckConstraint("unit_price_minor >= 0", name="ck_quote_lines_price_nonneg"),
        sa.CheckConstraint("tax_rate_bps >= 0", name="ck_quote_lines_tax_rate_nonneg"),
        sa.CheckConstraint("tax_amount_minor >= 0", name="ck_quote_lines_tax_amt_nonneg"),
        sa.CheckConstraint("line_total_minor >= 0", name="ck_quote_lines_total_nonneg"),
    )


def downgrade() -> None:
    op.drop_table("quote_lines")
