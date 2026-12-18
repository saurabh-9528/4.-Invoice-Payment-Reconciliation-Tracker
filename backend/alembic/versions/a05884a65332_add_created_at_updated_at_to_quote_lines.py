"""add created_at/updated_at to quote_lines

Revision ID: a05884a65332
Revises: 4b817559e3f2
Create Date: 2026-12-13 20:33:13.290745
"""

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "a05884a65332"
down_revision: Union[str, None] = "4b817559e3f2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Replay-compatibility fix (T3.9): the parent revision 4b817559e3f2 already
    # creates quote_lines.created_at and updated_at. A freshly replayed chain
    # cannot run a plain ADD COLUMN here (DuplicateColumn). Add both columns
    # idempotently so this revision is a no-op on rows where the columns are
    # already owned by the parent revision, while remaining a valid no-op on
    # databases that never carried them.
    op.execute(
        "ALTER TABLE quote_lines ADD COLUMN IF NOT EXISTS "
        "created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now()"
    )
    op.execute(
        "ALTER TABLE quote_lines ADD COLUMN IF NOT EXISTS "
        "updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now()"
    )


def downgrade() -> None:
    # Columns are owned by the parent revision again after this no-op;
    # do not drop them here.
    pass
