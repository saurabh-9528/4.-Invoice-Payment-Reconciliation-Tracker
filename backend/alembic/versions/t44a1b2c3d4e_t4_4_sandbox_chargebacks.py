"""t4.4 sandbox chargeback accounting

Revision ID: t44a1b2c3d4e
Revises: t42a1b2c3d4e
Create Date: 2026-12-17 12:00:00.000000

T4.4 (approved DEC-08 sandbox chargeback slice):

* Adds ``chargebacks`` (provisional/lost/won lifecycle header),
  ``chargeback_debits`` (immutable compensating debit ledger with an
  update/delete guard trigger permitting only workspace-cascade teardown),
  and ``chargeback_events`` (deduplicated provider event replay/conflict).
* Extends ``payouts`` with ``chargeback_minor`` (default 0 for existing rows)
  and updates the net equation to include chargeback deductions.
* Extends ``payout_items`` with a nullable unique workspace-scoped
  ``chargeback_debit_id`` link so each lost debit is recorded once on a later
  settlement payout.

No existing financial rows are changed or backfilled.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 't44a1b2c3d4e'
down_revision: Union[str, None] = 't42a1b2c3d4e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'payouts',
        sa.Column(
            'chargeback_minor',
            sa.BigInteger(),
            server_default=sa.text('0'),
            nullable=False,
        ),
    )
    op.create_check_constraint(
        'ck_payouts_chargeback_nonneg',
        'payouts',
        'chargeback_minor >= 0',
    )
    op.drop_constraint('ck_payouts_net_equation', 'payouts', type_='check')
    op.create_check_constraint(
        'ck_payouts_net_equation',
        'payouts',
        'net_minor = gross_minor - fee_minor - tax_on_fee_minor - chargeback_minor',
    )

    op.create_table(
        'chargebacks',
        sa.Column('workspace_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            'provider',
            sa.String(length=32),
            server_default=sa.text("'sandbox'"),
            nullable=False,
        ),
        sa.Column('provider_chargeback_id', sa.Text(), nullable=False),
        sa.Column('sandbox_payment_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('receipt_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('payment_allocation_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('invoice_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('amount_minor', sa.BigInteger(), nullable=False),
        sa.Column(
            'currency_code',
            sa.String(length=3),
            server_default=sa.text("'INR'"),
            nullable=False,
        ),
        sa.Column(
            'status',
            sa.String(length=16),
            server_default=sa.text("'provisional'"),
            nullable=False,
        ),
        sa.Column('reason', sa.Text(), nullable=True),
        sa.Column(
            'opened_at',
            sa.DateTime(timezone=True),
            server_default=sa.text('now()'),
            nullable=False,
        ),
        sa.Column('resolved_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('version', sa.Integer(), server_default=sa.text('1'), nullable=False),
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            server_default=sa.text('now()'),
            nullable=False,
        ),
        sa.Column(
            'updated_at',
            sa.DateTime(timezone=True),
            server_default=sa.text('now()'),
            nullable=False,
        ),
        sa.CheckConstraint('provider = \'sandbox\'', name='ck_chargebacks_provider_sandbox'),
        sa.CheckConstraint(
            'char_length(provider_chargeback_id) > 0',
            name='ck_chargebacks_provider_chargeback_id_nonempty',
        ),
        sa.CheckConstraint(
            'char_length(currency_code) = 3', name='ck_chargebacks_currency_len'
        ),
        sa.CheckConstraint('amount_minor > 0', name='ck_chargebacks_amount_pos'),
        sa.CheckConstraint(
            "status IN ('provisional', 'lost', 'won')", name='ck_chargebacks_status'
        ),
        sa.CheckConstraint('version >= 1', name='ck_chargebacks_version_pos'),
        sa.CheckConstraint(
            "(status = 'provisional' AND resolved_at IS NULL) OR "
            "(status IN ('lost', 'won') AND resolved_at IS NOT NULL)",
            name='ck_chargebacks_resolution_consistency',
        ),
        sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(
            ['workspace_id', 'sandbox_payment_id'],
            ['sandbox_payments.workspace_id', 'sandbox_payments.id'],
            name='fk_chargebacks_ws_payment',
        ),
        sa.ForeignKeyConstraint(
            ['workspace_id', 'receipt_id'],
            ['receipts.workspace_id', 'receipts.id'],
            name='fk_chargebacks_ws_receipt',
        ),
        sa.ForeignKeyConstraint(
            ['workspace_id', 'payment_allocation_id'],
            ['payment_allocations.workspace_id', 'payment_allocations.id'],
            name='fk_chargebacks_ws_allocation',
        ),
        sa.ForeignKeyConstraint(
            ['workspace_id', 'invoice_id'],
            ['invoices.workspace_id', 'invoices.id'],
            name='fk_chargebacks_ws_invoice',
        ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('workspace_id', 'id', name='uq_chargebacks_ws_id'),
        sa.UniqueConstraint(
            'workspace_id',
            'provider',
            'provider_chargeback_id',
            name='uq_chargebacks_ws_provider_ref',
        ),
    )
    op.create_index(
        'ix_chargebacks_ws_payment_status',
        'chargebacks',
        ['workspace_id', 'sandbox_payment_id', 'status'],
        unique=False,
    )
    op.create_index(
        'ix_chargebacks_ws_receipt_status',
        'chargebacks',
        ['workspace_id', 'receipt_id', 'status'],
        unique=False,
    )
    op.create_index(
        'ix_chargebacks_ws_invoice_status',
        'chargebacks',
        ['workspace_id', 'invoice_id', 'status'],
        unique=False,
    )

    op.create_table(
        'chargeback_debits',
        sa.Column('workspace_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('chargeback_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('sandbox_payment_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('receipt_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('payment_allocation_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('invoice_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('amount_minor', sa.BigInteger(), nullable=False),
        sa.Column('currency_code', sa.String(length=3), nullable=False),
        sa.Column('effective_date', sa.Date(), nullable=False),
        sa.Column('created_by', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            server_default=sa.text('now()'),
            nullable=False,
        ),
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.CheckConstraint('amount_minor > 0', name='ck_chargeback_debits_amount_pos'),
        sa.CheckConstraint(
            'char_length(currency_code) = 3', name='ck_chargeback_debits_currency_len'
        ),
        sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['created_by'], ['users.id'], ondelete='SET NULL'),
        sa.ForeignKeyConstraint(
            ['workspace_id', 'chargeback_id'],
            ['chargebacks.workspace_id', 'chargebacks.id'],
            name='fk_chargeback_debits_ws_chargeback',
        ),
        sa.ForeignKeyConstraint(
            ['workspace_id', 'sandbox_payment_id'],
            ['sandbox_payments.workspace_id', 'sandbox_payments.id'],
            name='fk_chargeback_debits_ws_payment',
        ),
        sa.ForeignKeyConstraint(
            ['workspace_id', 'receipt_id'],
            ['receipts.workspace_id', 'receipts.id'],
            name='fk_chargeback_debits_ws_receipt',
        ),
        sa.ForeignKeyConstraint(
            ['workspace_id', 'payment_allocation_id'],
            ['payment_allocations.workspace_id', 'payment_allocations.id'],
            name='fk_chargeback_debits_ws_allocation',
        ),
        sa.ForeignKeyConstraint(
            ['workspace_id', 'invoice_id'],
            ['invoices.workspace_id', 'invoices.id'],
            name='fk_chargeback_debits_ws_invoice',
        ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('workspace_id', 'id', name='uq_chargeback_debits_ws_id'),
        sa.UniqueConstraint(
            'workspace_id',
            'chargeback_id',
            name='uq_chargeback_debits_ws_chargeback',
        ),
    )
    op.create_index(
        'ix_chargeback_debits_ws_invoice_effective',
        'chargeback_debits',
        ['workspace_id', 'invoice_id', 'effective_date'],
        unique=False,
    )
    op.create_index(
        'ix_chargeback_debits_ws_receipt',
        'chargeback_debits',
        ['workspace_id', 'receipt_id'],
        unique=False,
    )
    op.create_index(
        'ix_chargeback_debits_ws_allocation',
        'chargeback_debits',
        ['workspace_id', 'payment_allocation_id'],
        unique=False,
    )
    op.create_index(
        'ix_chargeback_debits_ws_currency_effective_id',
        'chargeback_debits',
        ['workspace_id', 'currency_code', 'effective_date', 'id'],
        unique=False,
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION enforce_chargeback_debit_immutability()
        RETURNS trigger AS $$
        BEGIN
            IF TG_OP = 'DELETE'
               AND NOT EXISTS (
                   SELECT 1 FROM workspaces WHERE id = OLD.workspace_id
               ) THEN
                RETURN OLD;
            END IF;
            RAISE EXCEPTION 'chargeback_debits rows are immutable'
                USING ERRCODE = '23514';
        END;
        $$ LANGUAGE plpgsql;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_chargeback_debits_immutable
        BEFORE UPDATE OR DELETE ON chargeback_debits
        FOR EACH ROW EXECUTE FUNCTION enforce_chargeback_debit_immutability();
        """
    )

    op.create_table(
        'chargeback_events',
        sa.Column('workspace_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            'provider',
            sa.String(length=32),
            server_default=sa.text("'sandbox'"),
            nullable=False,
        ),
        sa.Column('provider_event_id', sa.Text(), nullable=False),
        sa.Column('sandbox_payment_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('provider_chargeback_id', sa.Text(), nullable=False),
        sa.Column('chargeback_id', postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column('outcome', sa.String(length=16), nullable=False),
        sa.Column('amount_minor', sa.BigInteger(), nullable=False),
        sa.Column('result_status', sa.Integer(), nullable=True),
        sa.Column('result_body', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('processed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            'created_at',
            sa.DateTime(timezone=True),
            server_default=sa.text('now()'),
            nullable=False,
        ),
        sa.Column(
            'updated_at',
            sa.DateTime(timezone=True),
            server_default=sa.text('now()'),
            nullable=False,
        ),
        sa.CheckConstraint('provider = \'sandbox\'', name='ck_chargeback_events_provider'),
        sa.CheckConstraint(
            'char_length(provider_event_id) > 0',
            name='ck_chargeback_events_event_id_nonempty',
        ),
        sa.CheckConstraint(
            'char_length(provider_chargeback_id) > 0',
            name='ck_chargeback_events_chargeback_id_nonempty',
        ),
        sa.CheckConstraint(
            "outcome IN ('provisional', 'lost', 'won')",
            name='ck_chargeback_events_outcome',
        ),
        sa.CheckConstraint('amount_minor > 0', name='ck_chargeback_events_amount_pos'),
        sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(
            ['workspace_id', 'sandbox_payment_id'],
            ['sandbox_payments.workspace_id', 'sandbox_payments.id'],
            name='fk_chargeback_events_ws_payment',
        ),
        sa.ForeignKeyConstraint(
            ['workspace_id', 'chargeback_id'],
            ['chargebacks.workspace_id', 'chargebacks.id'],
            name='fk_chargeback_events_ws_chargeback',
        ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint(
            'provider', 'provider_event_id', name='uq_chargeback_events_provider_event'
        ),
        sa.UniqueConstraint('workspace_id', 'id', name='uq_chargeback_events_ws_id'),
    )
    op.create_index(
        'ix_chargeback_events_ws_payment',
        'chargeback_events',
        ['workspace_id', 'sandbox_payment_id'],
        unique=False,
    )
    op.create_index(
        'ix_chargeback_events_ws_chargeback',
        'chargeback_events',
        ['workspace_id', 'chargeback_id'],
        unique=False,
    )

    op.add_column(
        'payout_items',
        sa.Column(
            'chargeback_debit_id',
            postgresql.UUID(as_uuid=True),
            nullable=True,
        ),
    )
    op.create_foreign_key(
        'fk_payout_items_ws_chargeback_debit',
        'payout_items',
        'chargeback_debits',
        ['workspace_id', 'chargeback_debit_id'],
        ['workspace_id', 'id'],
    )
    op.create_check_constraint(
        'ck_payout_items_chargeback_link',
        'payout_items',
        "chargeback_debit_id IS NULL OR "
        "(item_type = 'chargeback' AND amount_minor < 0)",
    )
    op.create_index(
        'uq_payout_items_ws_chargeback_debit',
        'payout_items',
        ['workspace_id', 'chargeback_debit_id'],
        unique=True,
        postgresql_where=sa.text('chargeback_debit_id IS NOT NULL'),
    )


def downgrade() -> None:
    op.drop_index('uq_payout_items_ws_chargeback_debit', table_name='payout_items')
    op.drop_constraint(
        'ck_payout_items_chargeback_link', 'payout_items', type_='check'
    )
    op.drop_constraint(
        'fk_payout_items_ws_chargeback_debit', 'payout_items', type_='foreignkey'
    )
    op.drop_column('payout_items', 'chargeback_debit_id')

    op.drop_index('ix_chargeback_events_ws_chargeback', table_name='chargeback_events')
    op.drop_index('ix_chargeback_events_ws_payment', table_name='chargeback_events')
    op.drop_table('chargeback_events')

    op.execute(
        'DROP TRIGGER IF EXISTS trg_chargeback_debits_immutable ON chargeback_debits'
    )
    op.execute('DROP FUNCTION IF EXISTS enforce_chargeback_debit_immutability()')

    op.drop_index(
        'ix_chargeback_debits_ws_currency_effective_id',
        table_name='chargeback_debits',
    )
    op.drop_index('ix_chargeback_debits_ws_allocation', table_name='chargeback_debits')
    op.drop_index('ix_chargeback_debits_ws_receipt', table_name='chargeback_debits')
    op.drop_index(
        'ix_chargeback_debits_ws_invoice_effective', table_name='chargeback_debits'
    )
    op.drop_table('chargeback_debits')

    op.drop_index('ix_chargebacks_ws_invoice_status', table_name='chargebacks')
    op.drop_index('ix_chargebacks_ws_receipt_status', table_name='chargebacks')
    op.drop_index('ix_chargebacks_ws_payment_status', table_name='chargebacks')
    op.drop_table('chargebacks')

    op.drop_constraint('ck_payouts_net_equation', 'payouts', type_='check')
    op.create_check_constraint(
        'ck_payouts_net_equation',
        'payouts',
        'net_minor = gross_minor - fee_minor - tax_on_fee_minor',
    )
    op.drop_constraint('ck_payouts_chargeback_nonneg', 'payouts', type_='check')
    op.drop_column('payouts', 'chargeback_minor')
