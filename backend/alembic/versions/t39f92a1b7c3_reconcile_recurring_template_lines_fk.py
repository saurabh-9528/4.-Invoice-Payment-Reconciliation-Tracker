"""reconcile_recurring_template_lines_fk

Revision ID: t39f92a1b7c3
Revises: 59d754d12b8c
Create Date: 2026-12-15 12:00:00.000000

Forward reconciliation (T3.9) for the freshly-replayed migration chain:
6909755f6fc9 originally created this composite FK before the unique constraint
backing its target (uq_recurring_templates_workspace_id_id, added in
2ae218029846) existed, so a fresh replay aborted there. The replay-safe
6909755f6fc9 now omits the FK; this revision re-adds it idempotently so the
final schema matches the ORM. Databases that already created the FK (for
example via create_all) are left untouched.
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 't39f92a1b7c3'
down_revision: Union[str, None] = '59d754d12b8c'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


_FK_NAME = 'fk_recurring_template_lines_workspace_template'


def upgrade() -> None:
    bind = op.get_bind()
    existing = bind.execute(
        sa.text(
            "SELECT 1 FROM pg_constraint "
            "WHERE conname = :name "
            "AND conrelid = 'recurring_template_lines'::regclass"
        ),
        {'name': _FK_NAME},
    ).scalar()
    if existing is not None:
        return
    op.create_foreign_key(
        _FK_NAME,
        'recurring_template_lines',
        'recurring_templates',
        ['workspace_id', 'template_id'],
        ['workspace_id', 'id'],
        ondelete='CASCADE',
    )


def downgrade() -> None:
    op.drop_constraint(_FK_NAME, 'recurring_template_lines', type_='foreignkey')
