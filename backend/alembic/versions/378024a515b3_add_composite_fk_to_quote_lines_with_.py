"""add composite FK to quote_lines with workspace scoping

Revision ID: 378024a515b3
Revises: a05884a65332
Create Date: 2026-12-14 13:41:18.759364

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '378024a515b3'
down_revision: Union[str, None] = 'a05884a65332'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
