"""add anchor_day column to recurring_templates

Revision ID: t39a6b7c8d9e
Revises: t39d2e3f4a5b6
Create Date: 2026-12-15 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision = 't39a6b7c8d9e'
down_revision = 't39d2e3f4a5b6'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column('recurring_templates', sa.Column('anchor_day', sa.Integer(), nullable=True))


def downgrade() -> None:
    op.drop_column('recurring_templates', 'anchor_day')