"""drop legacy server default on recurring_template_lines.id

Revision ID: t39d2e3f4a5b6
Revises: t39f92a1b7c3
Create Date: 2026-12-15 15:00:00.000000

Forward reconciliation (T3.9) for the freshly-replayed migration chain:
the development-based disposable copy carries a legacy gen_random_uuid()
server default on recurring_template_lines.id that the ORM and the
6909755f6fc9 creation migration never intended (the ORM defaults the id
client-side with uuid.uuid4; the 6909755f6fc9 table definition has no
server default for id). Drop the legacy default, idempotently, so both
the fresh-replay and the development-based copies converge on the same
final state. New rows are still keyed client-side; no rows are modified.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 't39d2e3f4a5b6'
down_revision: Union[str, None] = 't39f92a1b7c3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_TABLE = 'recurring_template_lines'
_COLUMN = 'id'


def _current_default(bind) -> str | None:
    return bind.execute(
        sa.text(
            "SELECT column_default FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = :table AND column_name = :column"
        ),
        {'table': _TABLE, 'column': _COLUMN},
    ).scalar()


def upgrade() -> None:
    bind = op.get_bind()
    if _current_default(bind) is None:
        return
    op.execute(
        "ALTER TABLE recurring_template_lines ALTER COLUMN id DROP DEFAULT"
    )


def downgrade() -> None:
    bind = op.get_bind()
    if _current_default(bind) is not None:
        return
    op.execute(
        "ALTER TABLE recurring_template_lines ALTER COLUMN id SET DEFAULT gen_random_uuid()"
    )
