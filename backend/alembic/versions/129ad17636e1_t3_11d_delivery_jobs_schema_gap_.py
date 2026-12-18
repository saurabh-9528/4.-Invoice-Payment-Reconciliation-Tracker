"""t3.11d delivery jobs schema gap: processing status, lease, claim_token, request_jsonb, payload_hash, partial index

Revision ID: 129ad17636e1
Revises: t311b1c2d3e4
Create Date: 2026-12-16 01:40:14.693828

T3.11-D schema gap: processing status, lease, claim_token, request_jsonb, payload_hash, partial index

* delivery_jobs: add processing status, lease_expires_at, claim_token, request_jsonb, payload_hash
* Partial index on lease_expires_at for processing jobs
* Preserve existing rows, both unique constraints, next_attempt_at NOT NULL
* delivery_job_attempts unchanged
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '129ad17636e1'
down_revision: Union[str, None] = 't311b1c2d3e4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 1. Add new columns to delivery_jobs
    op.add_column('delivery_jobs', sa.Column('lease_expires_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('delivery_jobs', sa.Column('claim_token', postgresql.UUID(as_uuid=True), nullable=True))
    op.add_column('delivery_jobs', sa.Column('request_jsonb', postgresql.JSONB(astext_type=sa.Text()), nullable=True))
    op.add_column('delivery_jobs', sa.Column('payload_hash', sa.Text(), nullable=False, server_default=sa.text("''")))

    # 2. Update CHECK constraint on status to include 'processing'
    op.drop_constraint('chk_delivery_status', 'delivery_jobs', type_='check')
    op.create_check_constraint(
        'chk_delivery_status',
        'delivery_jobs',
        "status IN ('queued','processing','sent','failed')",
    )

    # 3. Create partial index for lease reclaim polling
    op.create_index(
        'ix_delivery_job_lease',
        'delivery_jobs',
        ['lease_expires_at'],
        unique=False,
        postgresql_where=sa.text("status = 'processing'"),
    )


def downgrade() -> None:
    # Drop partial index
    op.drop_index('ix_delivery_job_lease', table_name='delivery_jobs')

    # Restore original CHECK constraint
    op.drop_constraint('chk_delivery_status', 'delivery_jobs', type_='check')
    op.create_check_constraint(
        'chk_delivery_status',
        'delivery_jobs',
        "status IN ('queued','sent','failed')",
    )

    # Drop added columns
    op.drop_column('delivery_jobs', 'payload_hash')
    op.drop_column('delivery_jobs', 'request_jsonb')
    op.drop_column('delivery_jobs', 'claim_token')
    op.drop_column('delivery_jobs', 'lease_expires_at')
