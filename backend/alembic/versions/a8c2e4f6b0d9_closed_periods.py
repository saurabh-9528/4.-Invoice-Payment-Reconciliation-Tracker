"""Add workspace period close state."""

from alembic import op
import sqlalchemy as sa

revision = "a8c2e4f6b0d9"
down_revision = "f7a9c1e3b5d8"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "closed_periods",
        sa.Column("id", sa.UUID(), primary_key=True),
        sa.Column("workspace_id", sa.UUID(), sa.ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False),
        sa.Column("period_ym", sa.String(7), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("closed_by", sa.UUID(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reopened_by", sa.UUID(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("reopened_at", sa.DateTime(timezone=True)),
        sa.Column("reopen_reason", sa.Text()),
        sa.UniqueConstraint("workspace_id", "period_ym", name="uq_closed_period_workspace_month"),
        sa.CheckConstraint("status IN ('closed', 'reopened')", name="ck_closed_period_status"),
        sa.CheckConstraint(
            "period_ym ~ '^[0-9]{4}-(0[1-9]|1[0-2])$' AND left(period_ym, 4) <> '0000'",
            name="ck_closed_period_month",
        ),
    )


def downgrade() -> None:
    op.drop_table("closed_periods")
