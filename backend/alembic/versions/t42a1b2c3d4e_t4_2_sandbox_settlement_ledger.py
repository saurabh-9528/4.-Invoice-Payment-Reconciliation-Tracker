"""t4.2 sandbox settlement ledger

Revision ID: t42a1b2c3d4e
Revises: t41a1b2c3d4e
Create Date: 2026-12-17 10:00:00.000000

T4.2 (approved sandbox settlement ledger slice):

* Adds nullable capture-estimate fields to ``sandbox_payments``:
  ``estimated_fee_minor``, ``estimated_tax_minor``, ``estimated_net_minor``.
  Legacy T4.1 captures stay NULL ("estimate unknown"); new capture successes
  persist all three values and settlement never rewrites them.
* Adds ``payouts`` storing actual settlement header amounts
  (``gross_minor``, ``fee_minor``, ``tax_on_fee_minor``, ``net_minor``) with
  ``net_minor = gross_minor - fee_minor - tax_on_fee_minor`` enforced by CHECK.
* Adds signed ``payout_items`` rows that itemize capture, fee/tax and any
  explicit ``DEC-07`` adjustment entries; service verifies their sum equals
  the payout's actual net_minor.
* Adds nullable ``receipts.payout_id`` with a workspace-scoped composite FK to
  ``payouts(workspace_id, id)`` and an index.

No financial rows are created or backfilled by this migration.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 't42a1b2c3d4e'
down_revision: Union[str, None] = 't41a1b2c3d4e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        'sandbox_payments',
        sa.Column('estimated_fee_minor', sa.BigInteger(), nullable=True),
    )
    op.add_column(
        'sandbox_payments',
        sa.Column('estimated_tax_minor', sa.BigInteger(), nullable=True),
    )
    op.add_column(
        'sandbox_payments',
        sa.Column('estimated_net_minor', sa.BigInteger(), nullable=True),
    )
    op.create_check_constraint(
        'ck_sandbox_payments_estimate_all_or_none',
        'sandbox_payments',
        "(estimated_fee_minor IS NULL AND estimated_tax_minor IS NULL "
        "AND estimated_net_minor IS NULL) OR "
        "(estimated_fee_minor IS NOT NULL AND estimated_tax_minor IS NOT NULL "
        "AND estimated_net_minor IS NOT NULL)",
    )
    op.create_check_constraint(
        'ck_sandbox_payments_estimate_values',
        'sandbox_payments',
        "estimated_fee_minor IS NULL OR ("
        "estimated_fee_minor >= 0 AND estimated_tax_minor >= 0 "
        "AND estimated_net_minor >= 0 "
        "AND estimated_net_minor = amount_minor - estimated_fee_minor - estimated_tax_minor"
        ")",
    )

    op.create_table(
        'payouts',
        sa.Column('workspace_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('provider', sa.String(length=32), server_default=sa.text("'sandbox'"), nullable=False),
        sa.Column('provider_payout_id', sa.Text(), nullable=False),
        sa.Column('settlement_date', sa.Date(), nullable=False),
        sa.Column('currency_code', sa.String(length=3), server_default=sa.text("'INR'"), nullable=False),
        sa.Column('gross_minor', sa.BigInteger(), nullable=False),
        sa.Column('fee_minor', sa.BigInteger(), nullable=False),
        sa.Column('tax_on_fee_minor', sa.BigInteger(), server_default=sa.text('0'), nullable=False),
        sa.Column('net_minor', sa.BigInteger(), nullable=False),
        sa.Column('status', sa.String(length=20), server_default=sa.text("'settled'"), nullable=False),
        sa.Column('version', sa.Integer(), server_default=sa.text('1'), nullable=False),
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("provider = 'sandbox'", name='ck_payouts_provider_sandbox'),
        sa.CheckConstraint('char_length(provider_payout_id) > 0', name='ck_payouts_provider_payout_id_nonempty'),
        sa.CheckConstraint('char_length(currency_code) = 3', name='ck_payouts_currency_len'),
        sa.CheckConstraint('gross_minor > 0', name='ck_payouts_gross_pos'),
        sa.CheckConstraint('fee_minor >= 0', name='ck_payouts_fee_nonneg'),
        sa.CheckConstraint('tax_on_fee_minor >= 0', name='ck_payouts_tax_nonneg'),
        sa.CheckConstraint('net_minor >= 0', name='ck_payouts_net_nonneg'),
        sa.CheckConstraint(
            'net_minor = gross_minor - fee_minor - tax_on_fee_minor',
            name='ck_payouts_net_equation',
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'settled', 'reconciled')",
            name='ck_payouts_status',
        ),
        sa.CheckConstraint('version >= 1', name='ck_payouts_version_pos'),
        sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint(
            'workspace_id',
            'provider',
            'provider_payout_id',
            name='uq_payouts_ws_provider_payout',
        ),
        sa.UniqueConstraint('workspace_id', 'id', name='uq_payouts_ws_id'),
    )
    op.create_index(
        'ix_payouts_ws_settlement_date',
        'payouts',
        ['workspace_id', 'settlement_date'],
        unique=False,
    )
    op.create_index(
        'ix_payouts_ws_status',
        'payouts',
        ['workspace_id', 'status'],
        unique=False,
    )

    op.create_table(
        'payout_items',
        sa.Column('workspace_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('payout_id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('item_type', sa.String(length=20), nullable=False),
        sa.Column('provider_ref_id', sa.Text(), nullable=False),
        sa.Column('amount_minor', sa.BigInteger(), nullable=False),
        sa.Column('id', postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint(
            "item_type IN ('capture', 'refund', 'fee', 'tax', 'chargeback', 'adjustment')",
            name='ck_payout_items_type',
        ),
        sa.CheckConstraint(
            'char_length(provider_ref_id) > 0',
            name='ck_payout_items_provider_ref_nonempty',
        ),
        sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(
            ['workspace_id', 'payout_id'],
            ['payouts.workspace_id', 'payouts.id'],
            ondelete='CASCADE',
            name='fk_payout_items_ws_payout',
        ),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('workspace_id', 'id', name='uq_payout_items_ws_id'),
    )
    op.create_index(
        'ix_payout_items_ws_payout',
        'payout_items',
        ['workspace_id', 'payout_id'],
        unique=False,
    )

    op.add_column(
        'receipts',
        sa.Column('payout_id', postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        'fk_receipts_ws_payout',
        'receipts',
        'payouts',
        ['workspace_id', 'payout_id'],
        ['workspace_id', 'id'],
    )
    op.create_index(
        'ix_receipts_ws_payout',
        'receipts',
        ['workspace_id', 'payout_id'],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index('ix_receipts_ws_payout', table_name='receipts')
    op.drop_constraint('fk_receipts_ws_payout', 'receipts', type_='foreignkey')
    op.drop_column('receipts', 'payout_id')
    op.drop_index('ix_payout_items_ws_payout', table_name='payout_items')
    op.drop_table('payout_items')
    op.drop_index('ix_payouts_ws_status', table_name='payouts')
    op.drop_index('ix_payouts_ws_settlement_date', table_name='payouts')
    op.drop_table('payouts')
    op.drop_constraint(
        'ck_sandbox_payments_estimate_values',
        'sandbox_payments',
        type_='check',
    )
    op.drop_constraint(
        'ck_sandbox_payments_estimate_all_or_none',
        'sandbox_payments',
        type_='check',
    )
    op.drop_column('sandbox_payments', 'estimated_net_minor')
    op.drop_column('sandbox_payments', 'estimated_tax_minor')
    op.drop_column('sandbox_payments', 'estimated_fee_minor')
