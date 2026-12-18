"""Add portal_token_expires_at to invoices.

Adds an optional expiration timestamp to the existing
invoices.portal_token_hash column (Phase 1 schema). Existing rows are left
NULL, meaning no expiry (link never expires) until a token is generated.
"""

from alembic import op
import sqlalchemy as sa

revision = "c1d2e3f4a5b6"
down_revision = "a8c2e4f6b0d9"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "invoices",
        sa.Column("portal_token_expires_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("invoices", "portal_token_expires_at")
