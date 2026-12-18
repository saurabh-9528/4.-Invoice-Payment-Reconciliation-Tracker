"""t3.11b delivery jobs schema

Revision ID: t311b1c2d3e4
Revises: t310a1b2c3d4e
Create Date: 2026-12-16

T3.11-B (schema only): delivery_jobs + delivery_job_attempts tables.

* delivery_jobs: workspace-scoped delivery queue with idempotency key,
  exponential backoff scheduling (next_attempt_at), attempt counter (0..5),
  channel (email|webhook), status (queued|sent|failed), and last_error.
* delivery_job_attempts: per-attempt history (deferred for RC-4),
  workspace-scoped uniqueness, composite FK to delivery_jobs(workspace_id, id).

No API, worker, mock transport, live sends, or deployment in this slice.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 't311b1c2d3e4'
down_revision: Union[str, None] = 't310a1b2c3d4e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'delivery_jobs',
        sa.Column('workspace_id', sa.UUID(), nullable=False),
        sa.Column('channel', sa.String(length=16), nullable=False),
        sa.Column('entity_type', sa.String(length=32), nullable=False),
        sa.Column('entity_id', sa.UUID(), nullable=False),
        sa.Column('idempotency_key', sa.Text(), nullable=False),
        sa.Column('status', sa.String(length=16), nullable=False, server_default=sa.text("'queued'")),
        sa.Column('attempt_count', sa.Integer(), nullable=False, server_default=sa.text('0')),
        sa.Column('last_error', sa.Text(), nullable=True),
        sa.Column('next_attempt_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.text('now()')),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('id', sa.UUID(), nullable=False),
        sa.CheckConstraint("channel IN ('email','webhook')", name='chk_delivery_channel'),
        sa.CheckConstraint("status IN ('queued','sent','failed')", name='chk_delivery_status'),
        sa.CheckConstraint('attempt_count BETWEEN 0 AND 5', name='chk_attempt_count_range'),
        sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('workspace_id', 'idempotency_key', name='uq_delivery_job_ws_idem'),
        sa.UniqueConstraint('workspace_id', 'id', name='uq_delivery_job_ws_id'),
    )
    op.create_index(
        'ix_delivery_job_next_attempt',
        'delivery_jobs',
        ['next_attempt_at'],
        unique=False,
        postgresql_where=sa.text("status = 'queued'")
    )

    # delivery_job_attempts table (deferred for RC-4; created here but marked deferred in scope)
    op.create_table(
        'delivery_job_attempts',
        sa.Column('workspace_id', sa.UUID(), nullable=False),
        sa.Column('delivery_job_id', sa.UUID(), nullable=False),
        sa.Column('attempt_number', sa.Integer(), nullable=False),
        sa.Column('started_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('status', sa.String(length=16), nullable=False),
        sa.Column('error_text', sa.Text(), nullable=True),
        sa.Column('id', sa.UUID(), nullable=False),
        sa.CheckConstraint("attempt_number BETWEEN 1 AND 5", name='chk_delivery_attempt_number'),
        sa.CheckConstraint("status IN ('started','succeeded','failed')", name='chk_delivery_attempt_status'),
        sa.ForeignKeyConstraint(
            ['workspace_id', 'delivery_job_id'],
            ['delivery_jobs.workspace_id', 'delivery_jobs.id'],
            name='fk_delivery_attempts_ws_job',
            ondelete='CASCADE'
        ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('workspace_id', 'delivery_job_id', 'attempt_number', name='uq_delivery_attempt_ws_job_num')
    )
    op.create_index(
        'ix_delivery_attempt_job',
        'delivery_job_attempts',
        ['delivery_job_id'],
        unique=False
    )


def downgrade() -> None:
    op.drop_index('ix_delivery_attempt_job', table_name='delivery_job_attempts')
    op.drop_table('delivery_job_attempts')
    op.drop_index('ix_delivery_job_next_attempt', table_name='delivery_jobs')
    op.drop_table('delivery_jobs')
