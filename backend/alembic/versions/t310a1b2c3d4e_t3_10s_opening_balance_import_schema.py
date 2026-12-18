"""t3.10s opening balance import schema

Revision ID: t310a1b2c3d4e
Revises: t39a6b7c8d9e
Create Date: 2026-12-15 17:46:19.682283

T3.10-S (DEC-06, Option A) schema only:

* Adds `opening_balance_imports` (draft/committed import batches) and
  `opening_balance_import_rows` (normalized preview and committed source
  rows with provenance).
* Preview rows are identified inside their batch by (batch_id, row_index) so
  invalid, duplicate, and conflicting rows can be preserved for review.
  The source-row identity (workspace_id, source, source_row_reference) is
  unique only for committed rows.
* Financial row requirements (resolved customer, effective_date,
  amount_minor > 0, original_issue_date <= effective_date and
  original_due_date >= original_issue_date, credit rows without original
  dates) are enforced by the database only for rows eligible to commit.
  An original due date after the effective date is allowed.
* Adds `invoices.is_opening_balance` and
  `invoices.opening_balance_effective_date` for synthetic opening
  receivables, and permits `receipts.source_type = 'opening_balance'` for
  unapplied opening credits.

No financial rows are created or backfilled by this migration.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = 't310a1b2c3d4e'
down_revision: Union[str, None] = 't39a6b7c8d9e'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'opening_balance_imports',
        sa.Column('workspace_id', sa.UUID(), nullable=False),
        sa.Column('source', sa.String(length=64), nullable=False),
        sa.Column('filename', sa.Text(), nullable=False),
        sa.Column('file_sha256', sa.String(length=64), nullable=False),
        sa.Column('storage_key', sa.Text(), nullable=False),
        sa.Column('uploaded_by', sa.UUID(), nullable=False),
        sa.Column('status', sa.String(length=16), server_default=sa.text("'preview'"), nullable=False),
        sa.Column('total_rows', sa.Integer(), nullable=True),
        sa.Column('eligible_rows', sa.Integer(), nullable=True),
        sa.Column('imported_rows', sa.Integer(), nullable=True),
        sa.Column('duplicate_rows', sa.Integer(), nullable=True),
        sa.Column('conflict_rows', sa.Integer(), nullable=True),
        sa.Column('error_rows', sa.Integer(), nullable=True),
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("status IN ('preview', 'committed', 'failed')", name='ck_opening_balance_imports_status'),
        sa.CheckConstraint('char_length(source) BETWEEN 1 AND 64', name='ck_opening_balance_imports_source_len'),
        sa.ForeignKeyConstraint(['uploaded_by'], ['users.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['workspace_id'], ['workspaces.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('workspace_id', 'id', name='uq_opening_balance_imports_ws_id'),
        sa.UniqueConstraint('workspace_id', 'source', 'file_sha256', name='uq_opening_balance_imports_ws_source_sha')
    )
    op.create_index('ix_opening_balance_imports_ws_source', 'opening_balance_imports', ['workspace_id', 'source'], unique=False)
    op.create_index('ix_opening_balance_imports_ws_status', 'opening_balance_imports', ['workspace_id', 'status'], unique=False)

    op.create_table(
        'opening_balance_import_rows',
        sa.Column('workspace_id', sa.UUID(), nullable=False),
        sa.Column('batch_id', sa.UUID(), nullable=False),
        sa.Column('row_index', sa.Integer(), nullable=False),
        sa.Column('source', sa.String(length=64), nullable=False),
        sa.Column('source_row_reference', sa.String(length=128), nullable=True),
        sa.Column('row_type', sa.String(length=32), nullable=True),
        sa.Column('customer_id', sa.UUID(), nullable=True),
        sa.Column('effective_date', sa.Date(), nullable=True),
        sa.Column('amount_minor', sa.BigInteger(), nullable=True),
        sa.Column('original_issue_date', sa.Date(), nullable=True),
        sa.Column('original_due_date', sa.Date(), nullable=True),
        sa.Column('original_invoice_number', sa.Text(), nullable=True),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('canonical_payload_hash', sa.String(length=64), nullable=True),
        sa.Column('status', sa.String(length=16), server_default=sa.text("'invalid'"), nullable=False),
        sa.Column('validation_errors', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column('raw_values', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('invoice_id', sa.UUID(), nullable=True),
        sa.Column('receipt_id', sa.UUID(), nullable=True),
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("status <> 'committed' OR ( (row_type = 'opening_receivable'  AND invoice_id IS NOT NULL  AND receipt_id IS NULL) OR (row_type = 'opening_credit'  AND receipt_id IS NOT NULL  AND invoice_id IS NULL))", name='ck_opening_balance_rows_committed_targets'),
        sa.CheckConstraint("status IN ('eligible', 'invalid', 'duplicate', 'conflict', 'committed')", name='ck_opening_balance_rows_status'),
        sa.CheckConstraint("status NOT IN ('eligible', 'committed') OR ( source_row_reference IS NOT NULL AND char_length(source_row_reference) BETWEEN 1 AND 128 AND row_type IN ('opening_receivable', 'opening_credit') AND customer_id IS NOT NULL AND effective_date IS NOT NULL AND amount_minor IS NOT NULL AND amount_minor > 0 AND (   (row_type = 'opening_receivable'    AND original_issue_date IS NOT NULL    AND original_due_date IS NOT NULL    AND original_issue_date <= effective_date    AND original_due_date >= original_issue_date)   OR   (row_type = 'opening_credit'    AND original_issue_date IS NULL    AND original_due_date IS NULL) ))", name='ck_opening_balance_rows_eligible'),
        sa.CheckConstraint('char_length(source) BETWEEN 1 AND 64', name='ck_opening_balance_rows_source_len'),
        sa.CheckConstraint('row_index >= 1', name='ck_opening_balance_rows_index_pos'),
        sa.ForeignKeyConstraint(['workspace_id', 'batch_id'], ['opening_balance_imports.workspace_id', 'opening_balance_imports.id'], name='fk_opening_balance_rows_ws_batch', ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['workspace_id', 'customer_id'], ['customers.workspace_id', 'customers.id'], name='fk_opening_balance_rows_ws_customer'),
        sa.ForeignKeyConstraint(['workspace_id', 'invoice_id'], ['invoices.workspace_id', 'invoices.id'], name='fk_opening_balance_rows_ws_invoice'),
        sa.ForeignKeyConstraint(['workspace_id', 'receipt_id'], ['receipts.workspace_id', 'receipts.id'], name='fk_opening_balance_rows_ws_receipt'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('batch_id', 'row_index', name='uq_opening_balance_rows_batch_index'),
        sa.UniqueConstraint('workspace_id', 'id', name='uq_opening_balance_rows_ws_id')
    )
    op.create_index('ix_opening_balance_rows_ws_batch_status', 'opening_balance_import_rows', ['workspace_id', 'batch_id', 'status'], unique=False)
    op.create_index('ix_opening_balance_rows_ws_customer', 'opening_balance_import_rows', ['workspace_id', 'customer_id'], unique=False)
    op.create_index('ix_opening_balance_rows_ws_effective_date', 'opening_balance_import_rows', ['workspace_id', 'effective_date'], unique=False)
    op.create_index('uq_opening_balance_rows_committed_source_ref', 'opening_balance_import_rows', ['workspace_id', 'source', 'source_row_reference'], unique=True, postgresql_where=sa.text("status = 'committed'"))
    op.create_index('uq_opening_balance_rows_invoice', 'opening_balance_import_rows', ['invoice_id'], unique=True, postgresql_where=sa.text('invoice_id IS NOT NULL'))
    op.create_index('uq_opening_balance_rows_receipt', 'opening_balance_import_rows', ['receipt_id'], unique=True, postgresql_where=sa.text('receipt_id IS NOT NULL'))

    # Synthetic opening receivables (DEC-06 Option A).
    op.add_column('invoices', sa.Column('is_opening_balance', sa.Boolean(), server_default=sa.text('false'), nullable=False))
    op.add_column('invoices', sa.Column('opening_balance_effective_date', sa.Date(), nullable=True))
    op.create_check_constraint(
        'ck_invoices_opening_balance_effective_date',
        'invoices',
        'NOT is_opening_balance OR opening_balance_effective_date IS NOT NULL',
    )

    # Unapplied opening credits (DEC-06 Option A).
    op.drop_constraint('ck_receipts_source_type', 'receipts', type_='check')
    op.create_check_constraint(
        'ck_receipts_source_type',
        'receipts',
        "source_type IN ('manual', 'bank_direct', 'gateway', 'opening_balance')",
    )


def downgrade() -> None:
    op.drop_constraint('ck_receipts_source_type', 'receipts', type_='check')
    op.create_check_constraint(
        'ck_receipts_source_type',
        'receipts',
        "source_type IN ('manual', 'bank_direct', 'gateway')",
    )

    op.drop_constraint('ck_invoices_opening_balance_effective_date', 'invoices', type_='check')
    op.drop_column('invoices', 'opening_balance_effective_date')
    op.drop_column('invoices', 'is_opening_balance')

    op.drop_index('uq_opening_balance_rows_receipt', table_name='opening_balance_import_rows', postgresql_where=sa.text('receipt_id IS NOT NULL'))
    op.drop_index('uq_opening_balance_rows_invoice', table_name='opening_balance_import_rows', postgresql_where=sa.text('invoice_id IS NOT NULL'))
    op.drop_index('uq_opening_balance_rows_committed_source_ref', table_name='opening_balance_import_rows', postgresql_where=sa.text("status = 'committed'"))
    op.drop_index('ix_opening_balance_rows_ws_effective_date', table_name='opening_balance_import_rows')
    op.drop_index('ix_opening_balance_rows_ws_customer', table_name='opening_balance_import_rows')
    op.drop_index('ix_opening_balance_rows_ws_batch_status', table_name='opening_balance_import_rows')
    op.drop_table('opening_balance_import_rows')
    op.drop_index('ix_opening_balance_imports_ws_status', table_name='opening_balance_imports')
    op.drop_index('ix_opening_balance_imports_ws_source', table_name='opening_balance_imports')
    op.drop_table('opening_balance_imports')
