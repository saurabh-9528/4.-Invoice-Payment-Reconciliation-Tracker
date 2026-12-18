"""t4.5 dec-14 frozen month-end reporting snapshots

Revision ID: t45a1b2c3d4e
Revises: t44a1b2c3d4e
Create Date: 2026-12-17 15:15:00.000000

T4.5 (approved DEC-14 frozen month-end snapshots with Option A replay):

* Adds composite ``uq_closed_periods_ws_id`` on ``closed_periods``.
* Adds ``period_reporting_snapshots`` (immutable versioned month-end aging +
  collection/reconciliation summary snapshots, protected by a trigger that
  rejects direct UPDATE/DELETE while allowing workspace-cascade teardown and
  user-deletion ``ON DELETE SET NULL`` on ``created_by``).
* Adds ``period_close_events`` (workspace-scoped durable close replay table
  with month-in-fingerprint conflict detection and no TTL expiry).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 't45a1b2c3d4e'
down_revision: Union[str, None] = 't44a1b2c3d4e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_unique_constraint(
        'uq_closed_periods_ws_id',
        'closed_periods',
        ['workspace_id', 'id'],
    )

    op.create_table(
        'period_reporting_snapshots',
        sa.Column('workspace_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('closed_period_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('period_ym', sa.String(length=7), nullable=False),
        sa.Column(
            'report_type',
            sa.String(length=32),
            server_default=sa.text("'month_end'"),
            nullable=False,
        ),
        sa.Column('snapshot_version', sa.Integer(), nullable=False),
        sa.Column('as_of_date', sa.Date(), nullable=False),
        sa.Column('currency_code', sa.String(length=3), nullable=False),
        sa.Column('total_outstanding_minor', sa.BigInteger(), nullable=False),
        sa.Column(
            'payload_json',
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column('content_hash', sa.String(length=64), nullable=False),
        sa.Column('created_by', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            server_default=sa.text('now()'),
            nullable=False,
        ),
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.CheckConstraint(
            "report_type = 'month_end'",
            name='ck_period_reporting_snapshots_type',
        ),
        sa.CheckConstraint(
            "period_ym ~ '^[0-9]{4}-(0[1-9]|1[0-2])$' AND left(period_ym, 4) <> '0000'",
            name='ck_period_reporting_snapshots_month',
        ),
        sa.CheckConstraint(
            'snapshot_version >= 1',
            name='ck_period_reporting_snapshots_version_pos',
        ),
        sa.CheckConstraint(
            'char_length(currency_code) = 3',
            name='ck_period_reporting_snapshots_currency_len',
        ),
        sa.CheckConstraint(
            'total_outstanding_minor >= 0',
            name='ck_period_reporting_snapshots_outstanding_nonneg',
        ),
        sa.CheckConstraint(
            "content_hash ~ '^[0-9a-f]{64}$'",
            name='ck_period_reporting_snapshots_hash_hex',
        ),
        sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['created_by'], ['users.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(
            ['workspace_id', 'closed_period_id'],
            ['closed_periods.workspace_id', 'closed_periods.id'],
            name='fk_period_reporting_snapshots_ws_closed_period',
        ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint(
            'workspace_id', 'id', name='uq_period_reporting_snapshots_ws_id'
        ),
        sa.UniqueConstraint(
            'workspace_id',
            'period_ym',
            'report_type',
            'snapshot_version',
            name='uq_period_reporting_snapshots_ws_period_ver',
        ),
    )
    op.create_index(
        'ix_period_reporting_snapshots_ws_period_ver',
        'period_reporting_snapshots',
        ['workspace_id', 'period_ym', 'report_type', 'snapshot_version'],
        unique=False,
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION enforce_period_reporting_snapshot_immutability()
        RETURNS trigger AS $$
        BEGIN
            IF TG_OP = 'DELETE'
               AND NOT EXISTS (
                   SELECT 1 FROM workspaces WHERE id = OLD.workspace_id
               ) THEN
                RETURN OLD;
            END IF;
            IF TG_OP = 'UPDATE'
               AND OLD.created_by IS NOT NULL
               AND NEW.created_by IS NULL
               AND NOT EXISTS (
                   SELECT 1 FROM users WHERE id = OLD.created_by
               )
               AND NEW.id IS NOT DISTINCT FROM OLD.id
               AND NEW.workspace_id IS NOT DISTINCT FROM OLD.workspace_id
               AND NEW.closed_period_id IS NOT DISTINCT FROM OLD.closed_period_id
               AND NEW.period_ym IS NOT DISTINCT FROM OLD.period_ym
               AND NEW.report_type IS NOT DISTINCT FROM OLD.report_type
               AND NEW.snapshot_version IS NOT DISTINCT FROM OLD.snapshot_version
               AND NEW.as_of_date IS NOT DISTINCT FROM OLD.as_of_date
               AND NEW.currency_code IS NOT DISTINCT FROM OLD.currency_code
               AND NEW.total_outstanding_minor IS NOT DISTINCT FROM OLD.total_outstanding_minor
               AND NEW.payload_json IS NOT DISTINCT FROM OLD.payload_json
               AND NEW.content_hash IS NOT DISTINCT FROM OLD.content_hash
               AND NEW.created_at IS NOT DISTINCT FROM OLD.created_at THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'period_reporting_snapshots rows are immutable'
                USING ERRCODE = '23514';
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_period_reporting_snapshots_immutable
        BEFORE UPDATE OR DELETE ON period_reporting_snapshots
        FOR EACH ROW EXECUTE FUNCTION enforce_period_reporting_snapshot_immutability();
        """
    )

    op.create_table(
        'period_close_events',
        sa.Column('workspace_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('idempotency_key', sa.Text(), nullable=False),
        sa.Column('period_ym', sa.String(length=7), nullable=False),
        sa.Column('request_body_hash', sa.String(length=64), nullable=False),
        sa.Column('closed_period_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('snapshot_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('result_status', sa.Integer(), nullable=False),
        sa.Column(
            'result_body',
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
        ),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            server_default=sa.text('now()'),
            nullable=False,
        ),
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.CheckConstraint(
            'char_length(idempotency_key) > 0',
            name='ck_period_close_events_key_nonempty',
        ),
        sa.CheckConstraint(
            "period_ym ~ '^[0-9]{4}-(0[1-9]|1[0-2])$' AND left(period_ym, 4) <> '0000'",
            name='ck_period_close_events_month',
        ),
        sa.CheckConstraint(
            "request_body_hash ~ '^[0-9a-f]{64}$'",
            name='ck_period_close_events_hash_hex',
        ),
        sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(
            ['workspace_id', 'closed_period_id'],
            ['closed_periods.workspace_id', 'closed_periods.id'],
            name='fk_period_close_events_ws_closed_period',
        ),
        sa.ForeignKeyConstraint(
            ['workspace_id', 'snapshot_id'],
            ['period_reporting_snapshots.workspace_id', 'period_reporting_snapshots.id'],
            name='fk_period_close_events_ws_snapshot',
        ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('workspace_id', 'id', name='uq_period_close_events_ws_id'),
        sa.UniqueConstraint(
            'workspace_id',
            'idempotency_key',
            name='uq_period_close_events_ws_key',
        ),
    )
    op.create_index(
        'ix_period_close_events_ws_period',
        'period_close_events',
        ['workspace_id', 'period_ym'],
        unique=False,
    )
    op.create_index(
        'ix_period_close_events_ws_snapshot',
        'period_close_events',
        ['workspace_id', 'snapshot_id'],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index('ix_period_close_events_ws_snapshot', table_name='period_close_events')
    op.drop_index('ix_period_close_events_ws_period', table_name='period_close_events')
    op.drop_table('period_close_events')

    op.execute(
        'DROP TRIGGER IF EXISTS trg_period_reporting_snapshots_immutable '
        'ON period_reporting_snapshots'
    )
    op.execute(
        'DROP FUNCTION IF EXISTS enforce_period_reporting_snapshot_immutability()'
    )

    op.drop_index(
        'ix_period_reporting_snapshots_ws_period_ver',
        table_name='period_reporting_snapshots',
    )
    op.drop_table('period_reporting_snapshots')

    op.drop_constraint('uq_closed_periods_ws_id', 'closed_periods', type_='unique')
