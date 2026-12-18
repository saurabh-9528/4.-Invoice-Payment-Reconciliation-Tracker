"""t4.1 sandbox payments schema

Revision ID: t41a1b2c3d4e
Revises: t313a1b2c3d4
Create Date: 2026-12-16 18:30:00.000000

T4.1 (Phase 4 approved in-house sandbox slice): schema only.

* Adds `sandbox_payments` for simulated local payment attempts with status
  `pending | succeeded | failed | superseded` and at most one pending payment
  per invoice (partial unique index).
* Adds `gateway_events` with `provider = 'sandbox'`, unique
  `(provider, provider_event_id)`, outcome, stored HTTP result status/body,
  and processed timestamp.
* Adds nullable `receipts.gateway_payment_id` with a partial unique index
  `(workspace_id, gateway_payment_id) WHERE gateway_payment_id IS NOT NULL`
  so a sandbox payment can produce at most one gateway receipt.

No financial rows are created or backfilled by this migration.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 't41a1b2c3d4e'
down_revision: Union[str, None] = 't313a1b2c3d4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'sandbox_payments',
        sa.Column('workspace_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('invoice_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('amount_minor', sa.BigInteger(), nullable=False),
        sa.Column('currency_code', sa.String(length=3), server_default=sa.text("'INR'"), nullable=False),
        sa.Column('status', sa.String(length=16), server_default=sa.text("'pending'"), nullable=False),
        sa.Column('failure_reason', sa.Text(), nullable=True),
        sa.Column('supersede_reason', sa.Text(), nullable=True),
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint('amount_minor > 0', name='ck_sandbox_payments_amount_pos'),
        sa.CheckConstraint('char_length(currency_code) = 3', name='ck_sandbox_payments_currency_len'),
        sa.CheckConstraint(
            "status IN ('pending', 'succeeded', 'failed', 'superseded')",
            name='ck_sandbox_payments_status',
        ),
        sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(
            ['workspace_id', 'invoice_id'],
            ['invoices.workspace_id', 'invoices.id'],
            name='fk_sandbox_payments_ws_invoice',
        ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('workspace_id', 'id', name='uq_sandbox_payments_ws_id'),
    )
    op.create_index(
        'ix_sandbox_payments_ws_invoice_status',
        'sandbox_payments',
        ['workspace_id', 'invoice_id', 'status'],
        unique=False,
    )
    op.create_index(
        'uq_sandbox_payments_pending_invoice',
        'sandbox_payments',
        ['workspace_id', 'invoice_id'],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )

    op.create_table(
        'gateway_events',
        sa.Column('workspace_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('provider', sa.String(length=32), server_default=sa.text("'sandbox'"), nullable=False),
        sa.Column('provider_event_id', sa.Text(), nullable=False),
        sa.Column('sandbox_payment_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('outcome', sa.String(length=16), nullable=False),
        sa.Column('result_status', sa.Integer(), nullable=True),
        sa.Column('result_body', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('processed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("provider = 'sandbox'", name='ck_gateway_events_provider'),
        sa.CheckConstraint('char_length(provider_event_id) > 0', name='ck_gateway_events_event_id_nonempty'),
        sa.CheckConstraint("outcome IN ('success', 'failure')", name='ck_gateway_events_outcome'),
        sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(
            ['workspace_id', 'sandbox_payment_id'],
            ['sandbox_payments.workspace_id', 'sandbox_payments.id'],
            ondelete='CASCADE',
            name='fk_gateway_events_ws_payment',
        ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('provider', 'provider_event_id', name='uq_gateway_events_provider_event'),
    )
    op.create_index(
        'ix_gateway_events_ws_payment',
        'gateway_events',
        ['workspace_id', 'sandbox_payment_id'],
        unique=False,
    )

    op.add_column(
        'receipts',
        sa.Column('gateway_payment_id', sa.Text(), nullable=True),
    )
    op.create_index(
        'uq_receipts_ws_gateway_payment',
        'receipts',
        ['workspace_id', 'gateway_payment_id'],
        unique=True,
        postgresql_where=sa.text('gateway_payment_id IS NOT NULL'),
    )


def downgrade() -> None:
    op.drop_index('uq_receipts_ws_gateway_payment', table_name='receipts')
    op.drop_column('receipts', 'gateway_payment_id')
    op.drop_index('ix_gateway_events_ws_payment', table_name='gateway_events')
    op.drop_table('gateway_events')
    op.drop_index('uq_sandbox_payments_pending_invoice', table_name='sandbox_payments')
    op.drop_index('ix_sandbox_payments_ws_invoice_status', table_name='sandbox_payments')
    op.drop_table('sandbox_payments')
