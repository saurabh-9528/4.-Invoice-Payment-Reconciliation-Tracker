"""add_recurring_template_lines_table

Revision ID: 6909755f6fc9
Revises: ad809f8494e6
Create Date: 2026-12-14 14:45:25.583136
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '6909755f6fc9'
down_revision: Union[str, None] = 'ad809f8494e6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Replay-compatibility fix (T3.9): the original revision created a
    # composite foreign key to recurring_templates(workspace_id, id) before
    # the unique constraint backing that key (uq_recurring_templates_workspace_id_id,
    # added in revision 2ae218029846) existed, so a fresh replay aborted here.
    # The FK is intentionally omitted here and re-added by the forward
    # reconciliation migration (t39f92a1b7c3) that runs after the unique
    # constraint exists. The table is also aligned with the ORM here:
    # quantity -> quantity_milli (integer, default 1000), plus the missing
    # tax_rate_bps (nullable) and is_active (boolean, default true) columns.
    op.create_table(
        'recurring_template_lines',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('workspace_id', sa.UUID(), nullable=False),
        sa.Column('template_id', sa.UUID(), nullable=False),
        sa.Column('line_order', sa.Integer(), nullable=False, server_default='1'),
        sa.Column('description', sa.String(length=128), nullable=False),
        sa.Column('quantity_milli', sa.Integer(), nullable=False, server_default='1000'),
        sa.Column('unit_price_minor', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('tax_rate_bps', sa.Integer(), nullable=True),
        sa.Column('is_active', sa.Boolean(), nullable=False, server_default='true'),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.PrimaryKeyConstraint('id'),
    )


def downgrade() -> None:
    op.drop_table('recurring_template_lines')
