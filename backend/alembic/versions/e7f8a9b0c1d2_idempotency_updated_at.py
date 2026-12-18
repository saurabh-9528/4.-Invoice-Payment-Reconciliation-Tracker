"""idempotency_updated_at

Revision ID: e7f8a9b0c1d2
Revises: d3e8f9a0b1c2
Create Date: 2026-12-11 18:00:00.000000

"""
from typing import Sequence, Union

from alembic import op

# revision identifiers, used by Alembic.
revision: str = 'e7f8a9b0c1d2'
down_revision: Union[str, None] = 'd3e8f9a0b1c2'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # The parent revision also declares this column on clean installs.
    op.execute(
        "ALTER TABLE idempotency_keys ADD COLUMN IF NOT EXISTS "
        "updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL"
    )


def downgrade() -> None:
    # The checked-in parent schema already owns the column.
    pass
