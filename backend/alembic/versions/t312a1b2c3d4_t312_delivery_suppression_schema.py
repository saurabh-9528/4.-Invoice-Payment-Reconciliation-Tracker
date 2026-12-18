"""t3.12 delivery suppression schema: suppression_reason and suppressed statuses

Revision ID: t312a1b2c3d4
Revises: 129ad17636e1
Create Date: 2026-12-16 15:54:00.000000

T3.12 (schema only):
* Add nullable delivery_jobs.suppression_reason VARCHAR(64)
* Extend chk_delivery_status on delivery_jobs to include 'suppressed'
* Extend chk_delivery_attempt_status on delivery_job_attempts to include 'suppressed'
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

# revision identifiers, used by Alembic.
revision: str = 't312a1b2c3d4'
down_revision: Union[str, None] = '129ad17636e1'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'delivery_jobs',
        sa.Column('suppression_reason', sa.String(length=64), nullable=True),
    )

    op.drop_constraint('chk_delivery_status', 'delivery_jobs', type_='check')
    op.create_check_constraint(
        'chk_delivery_status',
        'delivery_jobs',
        "status IN ('queued','processing','sent','failed','suppressed')",
    )

    op.drop_constraint('chk_delivery_attempt_status', 'delivery_job_attempts', type_='check')
    op.create_check_constraint(
        'chk_delivery_attempt_status',
        'delivery_job_attempts',
        "status IN ('started','succeeded','failed','suppressed')",
    )


def downgrade() -> None:
    op.drop_constraint('chk_delivery_attempt_status', 'delivery_job_attempts', type_='check')
    op.create_check_constraint(
        'chk_delivery_attempt_status',
        'delivery_job_attempts',
        "status IN ('started','succeeded','failed')",
    )

    op.drop_constraint('chk_delivery_status', 'delivery_jobs', type_='check')
    op.create_check_constraint(
        'chk_delivery_status',
        'delivery_jobs',
        "status IN ('queued','processing','sent','failed')",
    )

    op.drop_column('delivery_jobs', 'suppression_reason')
