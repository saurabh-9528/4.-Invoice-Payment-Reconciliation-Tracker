"""Add workspace review cases.

Revision ID: e4f6a8b0c2d7
Revises: d3e5f7a9b1c2
"""

import sqlalchemy as sa
from alembic import op

revision = "e4f6a8b0c2d7"
down_revision = "d3e5f7a9b1c2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "review_cases",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("workspace_id", sa.UUID(), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("bank_transaction_id", sa.UUID(), sa.ForeignKey("bank_transactions.id", ondelete="CASCADE"), nullable=False),
        sa.Column("assigned_to", sa.UUID(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("case_type", sa.String(24), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="open"),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("resolution_note", sa.Text()),
        sa.Column("resolved_at", sa.DateTime(timezone=True)),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.PrimaryKeyConstraint("id"),
        sa.CheckConstraint(
            "case_type IN ('duplicate', 'ambiguous', 'missing_reference', 'amount_difference')",
            name="ck_review_cases_type",
        ),
        sa.CheckConstraint("status IN ('open', 'resolved', 'reopened')", name="ck_review_cases_status"),
        sa.CheckConstraint("version >= 1", name="ck_review_cases_version"),
        sa.CheckConstraint("(status = 'resolved') = (resolved_at IS NOT NULL)", name="ck_review_cases_resolved_at"),
    )
    op.create_index(
        "uq_review_cases_active_bank", "review_cases", ["workspace_id", "bank_transaction_id"],
        unique=True, postgresql_where=sa.text("status IN ('open', 'reopened')"),
    )
    op.create_index("ix_review_cases_workspace_created", "review_cases", ["workspace_id", "created_at"])


def downgrade() -> None:
    op.drop_table("review_cases")
