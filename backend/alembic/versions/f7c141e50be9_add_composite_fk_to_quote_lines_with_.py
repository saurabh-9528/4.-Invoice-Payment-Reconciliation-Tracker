"""add composite FK to quote_lines with workspace scoping

Revision ID: f7c141e50be9
Revises: 378024a515b3
Create Date: 2026-12-14 13:43:37.166711

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f7c141e50be9'
down_revision: Union[str, None] = '378024a515b3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Add UniqueConstraint on quotes(workspace_id, id) so the composite FK has a unique target
    op.create_unique_constraint(
        "uq_quotes_workspace_id_id",
        "quotes",
        ["workspace_id", "id"],
    )
    # Add composite FK: quote_lines(workspace_id, quote_id) -> quotes(workspace_id, id)
    # This enforces that each quote_line's workspace_id must match the parent quote's workspace_id
    op.create_foreign_key(
        "fk_quote_lines_workspace_quote",
        "quote_lines",
        "quotes",
        ["workspace_id", "quote_id"],
        ["workspace_id", "id"],
        ondelete="CASCADE",
    )


def downgrade() -> None:
    op.drop_constraint("fk_quote_lines_workspace_quote", "quote_lines", type_="foreignkey")
    op.drop_constraint("uq_quotes_workspace_id_id", "quotes", type_="unique")
