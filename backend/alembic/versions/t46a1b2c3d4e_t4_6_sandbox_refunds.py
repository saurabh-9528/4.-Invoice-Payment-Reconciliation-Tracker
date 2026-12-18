"""T4.6 sandbox refunds schema, immutable processed records, and payout deductions.

Revision ID: t46a1b2c3d4e
Revises: t45a1b2c3d4e
Create Date: 2026-12-17 15:30:00.000000
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "t46a1b2c3d4e"
down_revision: Union[str, Sequence[str], None] = "t45a1b2c3d4e"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "payouts",
        sa.Column(
            "refund_minor",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
        ),
    )
    op.create_check_constraint(
        "ck_payouts_refund_nonneg", "payouts", "refund_minor >= 0"
    )
    op.drop_constraint("ck_payouts_net_equation", "payouts", type_="check")
    op.create_check_constraint(
        "ck_payouts_net_equation",
        "payouts",
        "net_minor = gross_minor - fee_minor - tax_on_fee_minor - chargeback_minor - refund_minor",
    )

    op.create_table(
        "refunds",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "provider",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'sandbox'"),
        ),
        sa.Column("provider_refund_id", sa.Text(), nullable=False),
        sa.Column("sandbox_payment_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("receipt_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column(
            "payment_allocation_id", postgresql.UUID(as_uuid=True), nullable=False
        ),
        sa.Column("invoice_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency_code", sa.String(length=3), nullable=False),
        sa.Column("refund_date", sa.Date(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "version",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("1"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint("workspace_id", "id", name="uq_refunds_ws_id"),
        sa.UniqueConstraint(
            "workspace_id",
            "provider",
            "provider_refund_id",
            name="uq_refunds_ws_provider_ref",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "sandbox_payment_id"],
            ["sandbox_payments.workspace_id", "sandbox_payments.id"],
            name="fk_refunds_ws_sandbox_payment",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "receipt_id"],
            ["receipts.workspace_id", "receipts.id"],
            name="fk_refunds_ws_receipt",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "payment_allocation_id"],
            ["payment_allocations.workspace_id", "payment_allocations.id"],
            name="fk_refunds_ws_allocation",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "invoice_id"],
            ["invoices.workspace_id", "invoices.id"],
            name="fk_refunds_ws_invoice",
        ),
        sa.CheckConstraint("provider = 'sandbox'", name="ck_refunds_provider_sandbox"),
        sa.CheckConstraint(
            "char_length(provider_refund_id) > 0",
            name="ck_refunds_provider_ref_nonempty",
        ),
        sa.CheckConstraint("amount_minor > 0", name="ck_refunds_amount_pos"),
        sa.CheckConstraint(
            "char_length(currency_code) = 3", name="ck_refunds_currency_len"
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'processed', 'failed')",
            name="ck_refunds_status",
        ),
        sa.CheckConstraint(
            "(status = 'processed' AND processed_at IS NOT NULL) OR "
            "(status != 'processed' AND processed_at IS NULL)",
            name="ck_refunds_processed_at",
        ),
        sa.CheckConstraint("version >= 1", name="ck_refunds_version_pos"),
    )
    op.create_index(
        "ix_refunds_ws_receipt_status",
        "refunds",
        ["workspace_id", "receipt_id", "status"],
    )
    op.create_index(
        "ix_refunds_ws_invoice_date",
        "refunds",
        ["workspace_id", "invoice_id", "refund_date"],
    )
    op.create_index(
        "ix_refunds_ws_status_date",
        "refunds",
        ["workspace_id", "status", "refund_date"],
    )

    op.execute(
        """
        CREATE OR REPLACE FUNCTION prevent_processed_refund_mutation()
        RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF OLD.status = 'processed' THEN
                IF TG_OP = 'DELETE' THEN
                    IF NOT EXISTS (
                        SELECT 1 FROM workspaces WHERE id = OLD.workspace_id
                    ) THEN
                        RETURN OLD;
                    END IF;
                    RAISE EXCEPTION 'Processed refund records are immutable'
                        USING ERRCODE = 'check_violation';
                END IF;

                IF TG_OP = 'UPDATE' THEN
                    IF OLD.created_by IS NOT NULL
                        AND NEW.created_by IS NULL
                        AND NOT EXISTS (
                            SELECT 1 FROM users WHERE id = OLD.created_by
                        )
                        AND NEW.id IS NOT DISTINCT FROM OLD.id
                        AND NEW.workspace_id IS NOT DISTINCT FROM OLD.workspace_id
                        AND NEW.provider IS NOT DISTINCT FROM OLD.provider
                        AND NEW.provider_refund_id IS NOT DISTINCT FROM OLD.provider_refund_id
                        AND NEW.sandbox_payment_id IS NOT DISTINCT FROM OLD.sandbox_payment_id
                        AND NEW.receipt_id IS NOT DISTINCT FROM OLD.receipt_id
                        AND NEW.payment_allocation_id IS NOT DISTINCT FROM OLD.payment_allocation_id
                        AND NEW.invoice_id IS NOT DISTINCT FROM OLD.invoice_id
                        AND NEW.amount_minor IS NOT DISTINCT FROM OLD.amount_minor
                        AND NEW.currency_code IS NOT DISTINCT FROM OLD.currency_code
                        AND NEW.refund_date IS NOT DISTINCT FROM OLD.refund_date
                        AND NEW.reason IS NOT DISTINCT FROM OLD.reason
                        AND NEW.status IS NOT DISTINCT FROM OLD.status
                        AND NEW.opened_at IS NOT DISTINCT FROM OLD.opened_at
                        AND NEW.processed_at IS NOT DISTINCT FROM OLD.processed_at
                        AND NEW.version IS NOT DISTINCT FROM OLD.version
                        AND NEW.created_at IS NOT DISTINCT FROM OLD.created_at
                        AND NEW.updated_at IS NOT DISTINCT FROM OLD.updated_at
                    THEN
                        RETURN NEW;
                    END IF;
                    RAISE EXCEPTION 'Processed refund records are immutable'
                        USING ERRCODE = 'check_violation';
                END IF;
            END IF;

            IF TG_OP = 'DELETE' THEN
                RETURN OLD;
            END IF;
            RETURN NEW;
        END;
        $$;
        """
    )
    op.execute(
        """
        CREATE TRIGGER trg_refunds_processed_immutable
        BEFORE UPDATE OR DELETE ON refunds
        FOR EACH ROW
        EXECUTE FUNCTION prevent_processed_refund_mutation();
        """
    )

    op.create_table(
        "refund_events",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column(
            "workspace_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("workspaces.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "provider",
            sa.String(length=32),
            nullable=False,
            server_default=sa.text("'sandbox'"),
        ),
        sa.Column("provider_event_id", sa.Text(), nullable=False),
        sa.Column("sandbox_payment_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("refund_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("outcome", sa.String(length=20), nullable=False),
        sa.Column("request_payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("response_status", sa.Integer(), nullable=False),
        sa.Column("response_body", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.UniqueConstraint(
            "provider",
            "provider_event_id",
            name="uq_refund_events_provider_event_id",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "sandbox_payment_id"],
            ["sandbox_payments.workspace_id", "sandbox_payments.id"],
            name="fk_refund_events_ws_sandbox_payment",
        ),
        sa.ForeignKeyConstraint(
            ["workspace_id", "refund_id"],
            ["refunds.workspace_id", "refunds.id"],
            name="fk_refund_events_ws_refund",
        ),
        sa.CheckConstraint(
            "provider = 'sandbox'", name="ck_refund_events_provider_sandbox"
        ),
        sa.CheckConstraint(
            "char_length(provider_event_id) > 0",
            name="ck_refund_events_provider_event_id_nonempty",
        ),
        sa.CheckConstraint(
            "outcome IN ('pending', 'processed', 'failed')",
            name="ck_refund_events_outcome",
        ),
        sa.CheckConstraint(
            "response_status BETWEEN 100 AND 599",
            name="ck_refund_events_response_status",
        ),
    )
    op.create_index(
        "ix_refund_events_ws_payment",
        "refund_events",
        ["workspace_id", "sandbox_payment_id"],
    )

    op.add_column(
        "payout_items",
        sa.Column("refund_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_payout_items_ws_refund",
        "payout_items",
        "refunds",
        ["workspace_id", "refund_id"],
        ["workspace_id", "id"],
    )
    op.create_check_constraint(
        "ck_payout_items_refund_link",
        "payout_items",
        "refund_id IS NULL OR (item_type = 'refund' AND amount_minor < 0)",
    )
    op.create_index(
        "uq_payout_items_ws_refund",
        "payout_items",
        ["workspace_id", "refund_id"],
        unique=True,
        postgresql_where=sa.text("refund_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_payout_items_ws_refund", table_name="payout_items")
    op.drop_constraint(
        "ck_payout_items_refund_link", "payout_items", type_="check"
    )
    op.drop_constraint(
        "fk_payout_items_ws_refund", "payout_items", type_="foreignkey"
    )
    op.drop_column("payout_items", "refund_id")

    op.drop_index("ix_refund_events_ws_payment", table_name="refund_events")
    op.drop_table("refund_events")

    op.execute(
        "DROP TRIGGER IF EXISTS trg_refunds_processed_immutable ON refunds;"
    )
    op.execute("DROP FUNCTION IF EXISTS prevent_processed_refund_mutation();")

    op.drop_index("ix_refunds_ws_status_date", table_name="refunds")
    op.drop_index("ix_refunds_ws_invoice_date", table_name="refunds")
    op.drop_index("ix_refunds_ws_receipt_status", table_name="refunds")
    op.drop_table("refunds")

    op.drop_constraint("ck_payouts_net_equation", "payouts", type_="check")
    op.create_check_constraint(
        "ck_payouts_net_equation",
        "payouts",
        "net_minor = gross_minor - fee_minor - tax_on_fee_minor - chargeback_minor",
    )
    op.drop_constraint("ck_payouts_refund_nonneg", "payouts", type_="check")
    op.drop_column("payouts", "refund_minor")
