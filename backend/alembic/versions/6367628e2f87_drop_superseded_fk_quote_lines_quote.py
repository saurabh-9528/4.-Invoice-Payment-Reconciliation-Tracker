"""drop superseded fk_quote_lines_quote

Revision ID: 6367628e2f87
Revises: f7c141e50be9
Create Date: 2026-12-14 13:58:23.355756

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '6367628e2f87'
down_revision: Union[str, None] = 'f7c141e50be9'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_constraint("fk_quote_lines_quote", "quote_lines", type_="foreignkey")


def downgrade() -> None:
    op.create_foreign_key(
        "fk_quote_lines_quote",
        "quote_lines",
        "quotes",
        ["quote_id"],
        ["id"],
        ondelete="CASCADE",
    )
