import uuid
from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.base import TimestampMixin, UUIDPrimaryKeyMixin, utc_now


class User(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Platform user identity referenced by workspace memberships and audit logs."""

    __tablename__ = "users"

    email: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    full_name: Mapped[str] = mapped_column(Text, nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )


class UserSession(UUIDPrimaryKeyMixin, Base):
    """Server-side browser session storing only SHA-256 digest of opaque token."""

    __tablename__ = "sessions"
    __table_args__ = (
        Index("ix_sessions_user_active", "user_id", "revoked_at", "expires_at"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    token_digest: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=text("now()"),
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Workspace(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Tenant workspace owning billing settings, customers, invoices, and audit logs."""

    __tablename__ = "workspaces"
    __table_args__ = (
        CheckConstraint("char_length(base_currency) = 3", name="ck_workspaces_currency_len"),
        CheckConstraint("next_invoice_seq >= 1", name="ck_workspaces_next_seq_pos"),
    )

    name: Mapped[str] = mapped_column(Text, nullable=False)
    base_currency: Mapped[str] = mapped_column(
        String(3), nullable=False, default="INR", server_default=text("'INR'")
    )
    timezone: Mapped[str] = mapped_column(
        String(64), nullable=False, default="Asia/Kolkata", server_default=text("'Asia/Kolkata'")
    )
    billing_address: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    # Preserves DEC-05 future workspace billing-profile design; deferred in Phase 1
    is_gst_registered: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    gstin: Mapped[str | None] = mapped_column(String(15), nullable=True)
    invoice_prefix: Mapped[str] = mapped_column(
        String(16), nullable=False, default="INV", server_default=text("'INV'")
    )
    next_invoice_seq: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )


class Membership(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Workspace-scoped user membership and RBAC role/permission grants."""

    __tablename__ = "memberships"
    __table_args__ = (
        UniqueConstraint("workspace_id", "user_id", name="uq_memberships_ws_user"),
        CheckConstraint(
            "role IN ('owner', 'accountant', 'staff', 'auditor')",
            name="ck_memberships_role",
        ),
        CheckConstraint(
            "status IN ('active', 'invited', 'suspended')",
            name="ck_memberships_status",
        ),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    can_issue_invoice: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    can_refund: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    can_export: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="active", server_default=text("'active'")
    )


class Customer(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Workspace-scoped customer directory."""

    __tablename__ = "customers"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_customers_ws_id"),
        Index("ix_customers_ws_archived_name", "workspace_id", "is_archived", "name"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    email: Mapped[str | None] = mapped_column(Text, nullable=True)
    phone: Mapped[str | None] = mapped_column(String(20), nullable=True)
    gstin: Mapped[str | None] = mapped_column(String(15), nullable=True)
    billing_address: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    is_archived: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )


class Invoice(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Commercial invoice with immutable supplier & customer snapshots on issue."""

    __tablename__ = "invoices"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_invoices_ws_id"),
        ForeignKeyConstraint(
            ["workspace_id", "customer_id"],
            ["customers.workspace_id", "customers.id"],
            name="fk_invoices_ws_customer",
        ),
        Index(
            "uq_invoices_ws_fy_num",
            "workspace_id",
            "financial_year",
            "invoice_number",
            unique=True,
            postgresql_where=text("invoice_number IS NOT NULL"),
        ),
        Index(
            "ix_invoices_ws_status_due",
            "workspace_id",
            "lifecycle_status",
            "payment_status",
            "due_date",
        ),
        CheckConstraint(
            "lifecycle_status IN ('draft', 'issued', 'void')",
            name="ck_invoices_lifecycle",
        ),
        CheckConstraint(
            "payment_status IN ('unpaid', 'partial', 'paid')",
            name="ck_invoices_payment_status",
        ),
        CheckConstraint(
            "lifecycle_status = 'draft' OR invoice_number IS NOT NULL",
            name="ck_invoices_issued_has_number",
        ),
        CheckConstraint(
            "due_date IS NULL OR issue_date IS NULL OR due_date >= issue_date",
            name="ck_invoices_due_after_issue",
        ),
        CheckConstraint(
            "subtotal_minor >= 0 AND tax_total_minor >= 0 AND total_minor >= 0",
            name="ck_invoices_non_negative_amounts",
        ),
        CheckConstraint(
            "lifecycle_status <> 'issued' OR total_minor > 0",
            name="ck_invoices_issued_positive_total",
        ),
        CheckConstraint("version >= 1", name="ck_invoices_version_pos"),
        CheckConstraint(
            "NOT is_opening_balance OR opening_balance_effective_date IS NOT NULL",
            name="ck_invoices_opening_balance_effective_date",
        ),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    customer_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    invoice_number: Mapped[str | None] = mapped_column(String(32), nullable=True)
    financial_year: Mapped[str | None] = mapped_column(String(9), nullable=True)
    lifecycle_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="draft", server_default=text("'draft'")
    )
    payment_status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="unpaid", server_default=text("'unpaid'")
    )
    issue_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    currency_code: Mapped[str] = mapped_column(
        String(3), nullable=False, default="INR", server_default=text("'INR'")
    )
    subtotal_minor: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    tax_total_minor: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    total_minor: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    supplier_snapshot: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    customer_snapshot: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    void_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    voided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    portal_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    portal_token_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    pdf_storage_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    # T3.10-S (DEC-06): opening receivables are synthetic issued invoices.
    # The financial effective date is stored separately from the original
    # invoice dates, which remain on issue_date/due_date for aging.
    is_opening_balance: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    opening_balance_effective_date: Mapped[date | None] = mapped_column(
        Date, nullable=True
    )
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )


class InvoiceLine(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Line item belonging to a workspace-scoped invoice."""

    __tablename__ = "invoice_lines"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "invoice_id"],
            ["invoices.workspace_id", "invoices.id"],
            ondelete="CASCADE",
            name="fk_invoice_lines_ws_invoice",
        ),
        Index("ix_invoice_lines_ws_invoice_order", "workspace_id", "invoice_id", "line_order"),
        CheckConstraint("line_order >= 1", name="ck_invoice_lines_order_pos"),
        CheckConstraint("quantity_milli > 0", name="ck_invoice_lines_qty_pos"),
        CheckConstraint("unit_price_minor >= 0", name="ck_invoice_lines_price_nonneg"),
        CheckConstraint("tax_rate_bps >= 0", name="ck_invoice_lines_tax_rate_nonneg"),
        CheckConstraint("tax_amount_minor >= 0", name="ck_invoice_lines_tax_amt_nonneg"),
        CheckConstraint("line_total_minor >= 0", name="ck_invoice_lines_total_nonneg"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    invoice_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    line_order: Mapped[int] = mapped_column(Integer, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    sac_hsn_code: Mapped[str | None] = mapped_column(String(12), nullable=True)
    quantity_milli: Mapped[int] = mapped_column(BigInteger, nullable=False)
    unit_price_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    tax_rate_bps: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    tax_amount_minor: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    line_total_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)


class CreditNote(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Auditable credit-note reduction against an issued invoice."""

    __tablename__ = "credit_notes"
    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "invoice_id"],
            ["invoices.workspace_id", "invoices.id"],
            name="fk_credit_notes_ws_invoice",
        ),
        UniqueConstraint("workspace_id", "credit_note_number", name="uq_credit_notes_ws_num"),
        Index("ix_credit_notes_ws_invoice_status", "workspace_id", "invoice_id", "status"),
        CheckConstraint("amount_minor > 0", name="ck_credit_notes_amount_pos"),
        CheckConstraint("status IN ('issued', 'void')", name="ck_credit_notes_status"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    invoice_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    credit_note_number: Mapped[str] = mapped_column(String(32), nullable=False)
    issue_date: Mapped[date] = mapped_column(Date, nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="issued", server_default=text("'issued'")
    )


class AuditEvent(UUIDPrimaryKeyMixin, Base):
    """Append-only audit trail for financial and governance mutations."""

    __tablename__ = "audit_events"
    __table_args__ = (
        Index(
            "ix_audit_events_ws_resource",
            "workspace_id",
            "resource_type",
            "resource_id",
            "created_at",
        ),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    actor_role: Mapped[str | None] = mapped_column(String(20), nullable=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(32), nullable=False)
    resource_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=text("now()"),
    )


class Receipt(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Record of money received from a customer.

    T2.2 scope: manually recorded receipts (`source_type = 'manual'`).
    T2.5 scope (deferred): bank-direct and gateway receipts created by a
    confirmed reconciliation match. The `source_type` column and its CHECK
    constraint are present now so the table is forward-compatible; the T2.2
    API only inserts `manual` receipts.
    T3.10-S scope (DEC-06): `source_type = 'opening_balance'` is reserved for
    unapplied opening-credit receipts imported by the opening-balance wizard.
    No receipt is written by the schema task itself.
    """

    __tablename__ = "receipts"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_receipts_ws_id"),
        ForeignKeyConstraint(
            ["workspace_id", "customer_id"],
            ["customers.workspace_id", "customers.id"],
            name="fk_receipts_ws_customer",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "payout_id"],
            ["payouts.workspace_id", "payouts.id"],
            name="fk_receipts_ws_payout",
        ),
        CheckConstraint(
            "source_type IN ('manual', 'bank_direct', 'gateway', 'opening_balance')",
            name="ck_receipts_source_type",
        ),
        CheckConstraint(
            "char_length(currency_code) = 3", name="ck_receipts_currency_len"
        ),
        CheckConstraint("amount_minor > 0", name="ck_receipts_amount_pos"),
        CheckConstraint(
            "status IN ('confirmed', 'reversed')", name="ck_receipts_status"
        ),
        CheckConstraint("version >= 1", name="ck_receipts_version_pos"),
        Index("ix_receipts_ws_customer", "workspace_id", "customer_id"),
        Index("ix_receipts_ws_payout", "workspace_id", "payout_id"),
        Index("ix_receipts_ws_bank_transaction", "bank_transaction_id"),
        # Keep one confirmed bank-created receipt per credit and retain reversal history.
        Index(
            "uq_receipts_bank_transaction",
            "bank_transaction_id",
            unique=True,
            postgresql_where=text("bank_transaction_id IS NOT NULL AND status = 'confirmed'"),
        ),
        # T4.1: one gateway receipt per sandbox payment (partial unique).
        Index(
            "uq_receipts_ws_gateway_payment",
            "workspace_id",
            "gateway_payment_id",
            unique=True,
            postgresql_where=text("gateway_payment_id IS NOT NULL"),
        ),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    customer_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    source_type: Mapped[str] = mapped_column(
        String(20), nullable=False, default="manual", server_default=text("'manual'")
    )
    receipt_date: Mapped[date] = mapped_column(Date, nullable=False)
    currency_code: Mapped[str] = mapped_column(
        String(3), nullable=False, default="INR", server_default=text("'INR'")
    )
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reference: Mapped[str | None] = mapped_column(Text, nullable=True)
    # bank_transaction_id is set when the receipt was created by a confirmed
    # direct bank match (T2.5). Null for manually recorded receipts.
    bank_transaction_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("bank_transactions.id", ondelete="SET NULL"),
        nullable=True,
    )
    # T4.1: set when the receipt was created by a sandbox gateway capture.
    # Null for manual, bank-direct, and opening-balance receipts.
    gateway_payment_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    # T4.2: set when a confirmed gateway receipt is settled into a payout.
    payout_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="confirmed", server_default=text("'confirmed'")
    )
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )


class SandboxPayment(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """T4.1 in-house sandbox payment attempt for one issued invoice."""

    __tablename__ = "sandbox_payments"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_sandbox_payments_ws_id"),
        ForeignKeyConstraint(
            ["workspace_id", "invoice_id"],
            ["invoices.workspace_id", "invoices.id"],
            name="fk_sandbox_payments_ws_invoice",
        ),
        CheckConstraint(
            "amount_minor > 0", name="ck_sandbox_payments_amount_pos"
        ),
        CheckConstraint(
            "char_length(currency_code) = 3",
            name="ck_sandbox_payments_currency_len",
        ),
        CheckConstraint(
            "status IN ('pending', 'succeeded', 'failed', 'superseded')",
            name="ck_sandbox_payments_status",
        ),
        CheckConstraint(
            "(estimated_fee_minor IS NULL AND estimated_tax_minor IS NULL "
            "AND estimated_net_minor IS NULL) OR "
            "(estimated_fee_minor IS NOT NULL AND estimated_tax_minor IS NOT NULL "
            "AND estimated_net_minor IS NOT NULL)",
            name="ck_sandbox_payments_estimate_all_or_none",
        ),
        CheckConstraint(
            "estimated_fee_minor IS NULL OR ("
            "estimated_fee_minor >= 0 AND estimated_tax_minor >= 0 "
            "AND estimated_net_minor >= 0 "
            "AND estimated_net_minor = amount_minor - estimated_fee_minor - estimated_tax_minor"
            ")",
            name="ck_sandbox_payments_estimate_values",
        ),
        Index(
            "ix_sandbox_payments_ws_invoice_status",
            "workspace_id",
            "invoice_id",
            "status",
        ),
        # At most one pending sandbox payment per invoice (and workspace).
        Index(
            "uq_sandbox_payments_pending_invoice",
            "workspace_id",
            "invoice_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    invoice_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency_code: Mapped[str] = mapped_column(
        String(3), nullable=False, default="INR", server_default=text("'INR'")
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default=text("'pending'")
    )
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    supersede_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # T4.2 capture-time estimate snapshot. All three stay NULL for legacy T4.1
    # captures; new capture successes persist all three and never rewrite them.
    estimated_fee_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    estimated_tax_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    estimated_net_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class Payout(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """T4.2 sandbox settlement header holding actual fee/tax/net amounts."""

    __tablename__ = "payouts"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "provider",
            "provider_payout_id",
            name="uq_payouts_ws_provider_payout",
        ),
        UniqueConstraint("workspace_id", "id", name="uq_payouts_ws_id"),
        CheckConstraint("provider = 'sandbox'", name="ck_payouts_provider_sandbox"),
        CheckConstraint(
            "char_length(provider_payout_id) > 0",
            name="ck_payouts_provider_payout_id_nonempty",
        ),
        CheckConstraint(
            "char_length(currency_code) = 3", name="ck_payouts_currency_len"
        ),
        CheckConstraint("gross_minor > 0", name="ck_payouts_gross_pos"),
        CheckConstraint("fee_minor >= 0", name="ck_payouts_fee_nonneg"),
        CheckConstraint(
            "tax_on_fee_minor >= 0", name="ck_payouts_tax_nonneg"
        ),
        CheckConstraint("net_minor >= 0", name="ck_payouts_net_nonneg"),
        CheckConstraint(
            "chargeback_minor >= 0", name="ck_payouts_chargeback_nonneg"
        ),
        CheckConstraint(
            "refund_minor >= 0", name="ck_payouts_refund_nonneg"
        ),
        CheckConstraint(
            "net_minor = gross_minor - fee_minor - tax_on_fee_minor - chargeback_minor - refund_minor",
            name="ck_payouts_net_equation",
        ),
        CheckConstraint(
            "status IN ('pending', 'settled', 'reconciled')",
            name="ck_payouts_status",
        ),
        CheckConstraint("version >= 1", name="ck_payouts_version_pos"),
        Index("ix_payouts_ws_settlement_date", "workspace_id", "settlement_date"),
        Index("ix_payouts_ws_status", "workspace_id", "status"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(
        String(32), nullable=False, default="sandbox", server_default=text("'sandbox'")
    )
    provider_payout_id: Mapped[str] = mapped_column(Text, nullable=False)
    settlement_date: Mapped[date] = mapped_column(Date, nullable=False)
    currency_code: Mapped[str] = mapped_column(
        String(3), nullable=False, default="INR", server_default=text("'INR'")
    )
    gross_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    fee_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    tax_on_fee_minor: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    net_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    chargeback_minor: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    refund_minor: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="settled", server_default=text("'settled'")
    )
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )


class PayoutItem(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """T4.2 itemized payout component; signed amounts sum to payout net_minor."""

    __tablename__ = "payout_items"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_payout_items_ws_id"),
        ForeignKeyConstraint(
            ["workspace_id", "payout_id"],
            ["payouts.workspace_id", "payouts.id"],
            ondelete="CASCADE",
            name="fk_payout_items_ws_payout",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "chargeback_debit_id"],
            ["chargeback_debits.workspace_id", "chargeback_debits.id"],
            name="fk_payout_items_ws_chargeback_debit",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "refund_id"],
            ["refunds.workspace_id", "refunds.id"],
            name="fk_payout_items_ws_refund",
        ),
        CheckConstraint(
            "item_type IN ('capture', 'refund', 'fee', 'tax', 'chargeback', 'adjustment')",
            name="ck_payout_items_type",
        ),
        CheckConstraint(
            "char_length(provider_ref_id) > 0",
            name="ck_payout_items_provider_ref_nonempty",
        ),
        CheckConstraint(
            "chargeback_debit_id IS NULL OR "
            "(item_type = 'chargeback' AND amount_minor < 0)",
            name="ck_payout_items_chargeback_link",
        ),
        CheckConstraint(
            "refund_id IS NULL OR (item_type = 'refund' AND amount_minor < 0)",
            name="ck_payout_items_refund_link",
        ),
        Index("ix_payout_items_ws_payout", "workspace_id", "payout_id"),
        Index(
            "uq_payout_items_ws_chargeback_debit",
            "workspace_id",
            "chargeback_debit_id",
            unique=True,
            postgresql_where=text("chargeback_debit_id IS NOT NULL"),
        ),
        Index(
            "uq_payout_items_ws_refund",
            "workspace_id",
            "refund_id",
            unique=True,
            postgresql_where=text("refund_id IS NOT NULL"),
        ),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    payout_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    item_type: Mapped[str] = mapped_column(String(20), nullable=False)
    provider_ref_id: Mapped[str] = mapped_column(Text, nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    chargeback_debit_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    refund_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )


class Refund(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """T4.6 sandbox refund record; processed rows are immutable via DB trigger."""

    __tablename__ = "refunds"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_refunds_ws_id"),
        UniqueConstraint(
            "workspace_id",
            "provider",
            "provider_refund_id",
            name="uq_refunds_ws_provider_ref",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "sandbox_payment_id"],
            ["sandbox_payments.workspace_id", "sandbox_payments.id"],
            name="fk_refunds_ws_sandbox_payment",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "receipt_id"],
            ["receipts.workspace_id", "receipts.id"],
            name="fk_refunds_ws_receipt",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "payment_allocation_id"],
            ["payment_allocations.workspace_id", "payment_allocations.id"],
            name="fk_refunds_ws_allocation",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "invoice_id"],
            ["invoices.workspace_id", "invoices.id"],
            name="fk_refunds_ws_invoice",
        ),
        CheckConstraint("provider = 'sandbox'", name="ck_refunds_provider_sandbox"),
        CheckConstraint(
            "char_length(provider_refund_id) > 0",
            name="ck_refunds_provider_ref_nonempty",
        ),
        CheckConstraint("amount_minor > 0", name="ck_refunds_amount_pos"),
        CheckConstraint(
            "char_length(currency_code) = 3", name="ck_refunds_currency_len"
        ),
        CheckConstraint(
            "status IN ('pending', 'processed', 'failed')",
            name="ck_refunds_status",
        ),
        CheckConstraint(
            "(status = 'processed' AND processed_at IS NOT NULL) OR "
            "(status != 'processed' AND processed_at IS NULL)",
            name="ck_refunds_processed_at",
        ),
        CheckConstraint("version >= 1", name="ck_refunds_version_pos"),
        Index("ix_refunds_ws_receipt_status", "workspace_id", "receipt_id", "status"),
        Index("ix_refunds_ws_invoice_date", "workspace_id", "invoice_id", "refund_date"),
        Index("ix_refunds_ws_status_date", "workspace_id", "status", "refund_date"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(
        String(32), nullable=False, default="sandbox", server_default=text("'sandbox'")
    )
    provider_refund_id: Mapped[str] = mapped_column(Text, nullable=False)
    sandbox_payment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    receipt_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    payment_allocation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    invoice_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency_code: Mapped[str] = mapped_column(String(3), nullable=False)
    refund_date: Mapped[date] = mapped_column(Date, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    opened_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    processed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )


class RefundEvent(UUIDPrimaryKeyMixin, Base):
    """T4.6 durable refund webhook simulation replay log."""

    __tablename__ = "refund_events"
    __table_args__ = (
        UniqueConstraint(
            "provider",
            "provider_event_id",
            name="uq_refund_events_provider_event_id",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "sandbox_payment_id"],
            ["sandbox_payments.workspace_id", "sandbox_payments.id"],
            name="fk_refund_events_ws_sandbox_payment",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "refund_id"],
            ["refunds.workspace_id", "refunds.id"],
            name="fk_refund_events_ws_refund",
        ),
        CheckConstraint(
            "provider = 'sandbox'", name="ck_refund_events_provider_sandbox"
        ),
        CheckConstraint(
            "char_length(provider_event_id) > 0",
            name="ck_refund_events_provider_event_id_nonempty",
        ),
        CheckConstraint(
            "outcome IN ('pending', 'processed', 'failed')",
            name="ck_refund_events_outcome",
        ),
        CheckConstraint(
            "response_status BETWEEN 100 AND 599",
            name="ck_refund_events_response_status",
        ),
        Index("ix_refund_events_ws_payment", "workspace_id", "sandbox_payment_id"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(
        String(32), nullable=False, default="sandbox", server_default=text("'sandbox'")
    )
    provider_event_id: Mapped[str] = mapped_column(Text, nullable=False)
    sandbox_payment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    refund_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    outcome: Mapped[str] = mapped_column(String(20), nullable=False)
    request_payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    response_status: Mapped[int] = mapped_column(Integer, nullable=False)
    response_body: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=text("now()"),
    )


class Chargeback(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """T4.4 sandbox chargeback lifecycle header (provisional/lost/won)."""

    __tablename__ = "chargebacks"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_chargebacks_ws_id"),
        UniqueConstraint(
            "workspace_id",
            "provider",
            "provider_chargeback_id",
            name="uq_chargebacks_ws_provider_ref",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "sandbox_payment_id"],
            ["sandbox_payments.workspace_id", "sandbox_payments.id"],
            name="fk_chargebacks_ws_payment",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "receipt_id"],
            ["receipts.workspace_id", "receipts.id"],
            name="fk_chargebacks_ws_receipt",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "payment_allocation_id"],
            ["payment_allocations.workspace_id", "payment_allocations.id"],
            name="fk_chargebacks_ws_allocation",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "invoice_id"],
            ["invoices.workspace_id", "invoices.id"],
            name="fk_chargebacks_ws_invoice",
        ),
        CheckConstraint("provider = 'sandbox'", name="ck_chargebacks_provider_sandbox"),
        CheckConstraint(
            "char_length(provider_chargeback_id) > 0",
            name="ck_chargebacks_provider_chargeback_id_nonempty",
        ),
        CheckConstraint(
            "char_length(currency_code) = 3", name="ck_chargebacks_currency_len"
        ),
        CheckConstraint("amount_minor > 0", name="ck_chargebacks_amount_pos"),
        CheckConstraint(
            "status IN ('provisional', 'lost', 'won')", name="ck_chargebacks_status"
        ),
        CheckConstraint("version >= 1", name="ck_chargebacks_version_pos"),
        CheckConstraint(
            "(status = 'provisional' AND resolved_at IS NULL) OR "
            "(status IN ('lost', 'won') AND resolved_at IS NOT NULL)",
            name="ck_chargebacks_resolution_consistency",
        ),
        Index(
            "ix_chargebacks_ws_payment_status",
            "workspace_id",
            "sandbox_payment_id",
            "status",
        ),
        Index(
            "ix_chargebacks_ws_receipt_status",
            "workspace_id",
            "receipt_id",
            "status",
        ),
        Index(
            "ix_chargebacks_ws_invoice_status",
            "workspace_id",
            "invoice_id",
            "status",
        ),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(
        String(32), nullable=False, default="sandbox", server_default=text("'sandbox'")
    )
    provider_chargeback_id: Mapped[str] = mapped_column(Text, nullable=False)
    sandbox_payment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    receipt_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    payment_allocation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    invoice_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency_code: Mapped[str] = mapped_column(
        String(3), nullable=False, default="INR", server_default=text("'INR'")
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="provisional", server_default=text("'provisional'")
    )
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    opened_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, server_default=text("now()")
    )
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )


class ChargebackDebit(UUIDPrimaryKeyMixin, Base):
    """T4.4 immutable compensating debit ledger; one row per lost chargeback."""

    __tablename__ = "chargeback_debits"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_chargeback_debits_ws_id"),
        UniqueConstraint(
            "workspace_id",
            "chargeback_id",
            name="uq_chargeback_debits_ws_chargeback",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "chargeback_id"],
            ["chargebacks.workspace_id", "chargebacks.id"],
            name="fk_chargeback_debits_ws_chargeback",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "sandbox_payment_id"],
            ["sandbox_payments.workspace_id", "sandbox_payments.id"],
            name="fk_chargeback_debits_ws_payment",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "receipt_id"],
            ["receipts.workspace_id", "receipts.id"],
            name="fk_chargeback_debits_ws_receipt",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "payment_allocation_id"],
            ["payment_allocations.workspace_id", "payment_allocations.id"],
            name="fk_chargeback_debits_ws_allocation",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "invoice_id"],
            ["invoices.workspace_id", "invoices.id"],
            name="fk_chargeback_debits_ws_invoice",
        ),
        CheckConstraint("amount_minor > 0", name="ck_chargeback_debits_amount_pos"),
        CheckConstraint(
            "char_length(currency_code) = 3", name="ck_chargeback_debits_currency_len"
        ),
        Index(
            "ix_chargeback_debits_ws_invoice_effective",
            "workspace_id",
            "invoice_id",
            "effective_date",
        ),
        Index("ix_chargeback_debits_ws_receipt", "workspace_id", "receipt_id"),
        Index(
            "ix_chargeback_debits_ws_allocation",
            "workspace_id",
            "payment_allocation_id",
        ),
        Index(
            "ix_chargeback_debits_ws_currency_effective_id",
            "workspace_id",
            "currency_code",
            "effective_date",
            "id",
        ),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    chargeback_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    sandbox_payment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    receipt_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    payment_allocation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    invoice_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency_code: Mapped[str] = mapped_column(String(3), nullable=False)
    effective_date: Mapped[date] = mapped_column(Date, nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utc_now, server_default=text("now()")
    )


class ChargebackEvent(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """T4.4 deduplicated sandbox chargeback event with stored HTTP result."""

    __tablename__ = "chargeback_events"
    __table_args__ = (
        UniqueConstraint(
            "provider", "provider_event_id", name="uq_chargeback_events_provider_event"
        ),
        UniqueConstraint("workspace_id", "id", name="uq_chargeback_events_ws_id"),
        ForeignKeyConstraint(
            ["workspace_id", "sandbox_payment_id"],
            ["sandbox_payments.workspace_id", "sandbox_payments.id"],
            name="fk_chargeback_events_ws_payment",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "chargeback_id"],
            ["chargebacks.workspace_id", "chargebacks.id"],
            name="fk_chargeback_events_ws_chargeback",
        ),
        CheckConstraint("provider = 'sandbox'", name="ck_chargeback_events_provider"),
        CheckConstraint(
            "char_length(provider_event_id) > 0",
            name="ck_chargeback_events_event_id_nonempty",
        ),
        CheckConstraint(
            "char_length(provider_chargeback_id) > 0",
            name="ck_chargeback_events_chargeback_id_nonempty",
        ),
        CheckConstraint(
            "outcome IN ('provisional', 'lost', 'won')",
            name="ck_chargeback_events_outcome",
        ),
        CheckConstraint("amount_minor > 0", name="ck_chargeback_events_amount_pos"),
        Index("ix_chargeback_events_ws_payment", "workspace_id", "sandbox_payment_id"),
        Index("ix_chargeback_events_ws_chargeback", "workspace_id", "chargeback_id"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(
        String(32), nullable=False, default="sandbox", server_default=text("'sandbox'")
    )
    provider_event_id: Mapped[str] = mapped_column(Text, nullable=False)
    sandbox_payment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    provider_chargeback_id: Mapped[str] = mapped_column(Text, nullable=False)
    chargeback_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    result_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    result_body: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class GatewayEvent(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """T4.1 deduplicated sandbox gateway event with a stored HTTP result."""

    __tablename__ = "gateway_events"
    __table_args__ = (
        UniqueConstraint(
            "provider", "provider_event_id", name="uq_gateway_events_provider_event"
        ),
        ForeignKeyConstraint(
            ["workspace_id", "sandbox_payment_id"],
            ["sandbox_payments.workspace_id", "sandbox_payments.id"],
            ondelete="CASCADE",
            name="fk_gateway_events_ws_payment",
        ),
        CheckConstraint("provider = 'sandbox'", name="ck_gateway_events_provider"),
        CheckConstraint(
            "char_length(provider_event_id) > 0",
            name="ck_gateway_events_event_id_nonempty",
        ),
        CheckConstraint(
            "outcome IN ('success', 'failure')", name="ck_gateway_events_outcome"
        ),
        Index("ix_gateway_events_ws_payment", "workspace_id", "sandbox_payment_id"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(
        String(32), nullable=False, default="sandbox", server_default=text("'sandbox'")
    )
    provider_event_id: Mapped[str] = mapped_column(Text, nullable=False)
    sandbox_payment_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    result_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    result_body: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class PaymentAllocation(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Link assigning a portion of a Receipt to an Invoice of the same customer.

    A receipt's paid amount is the sum of its active allocations (net of
    reversals). An invoice's paid amount is the sum of its active
    allocations (net of reversals). Both sides are guarded by the same
    workspace-scoped composite foreign keys and the unified FOR UPDATE
    lock order documented in docs/12-phase-2-reconciliation-readiness.md §5.
    """

    __tablename__ = "payment_allocations"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_payment_allocations_ws_id"),
        ForeignKeyConstraint(
            ["workspace_id", "receipt_id"],
            ["receipts.workspace_id", "receipts.id"],
            name="fk_allocations_ws_receipt",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "invoice_id"],
            ["invoices.workspace_id", "invoices.id"],
            name="fk_allocations_ws_invoice",
        ),
        CheckConstraint(
            "amount_minor > 0", name="ck_payment_allocations_amount_pos"
        ),
        CheckConstraint(
            "status IN ('active', 'reversed')", name="ck_payment_allocations_status"
        ),
        CheckConstraint("version >= 1", name="ck_payment_allocations_version_pos"),
        Index(
            "ix_payment_allocations_ws_invoice_status",
            "workspace_id",
            "invoice_id",
            "status",
        ),
        Index(
            "ix_payment_allocations_ws_receipt_status",
            "workspace_id",
            "receipt_id",
            "status",
        ),
        Index("ix_payment_allocations_ws_match", "reconciliation_match_id"),
        # Not unique: the same receipt may allocate again to the same invoice
        # (top-up of the unapplied remainder). Over-allocation is prevented by
        # the receipt and invoice caps under FOR UPDATE (docs/02 §5).
        Index(
            "ix_payment_allocations_ws_receipt_invoice",
            "workspace_id",
            "receipt_id",
            "invoice_id",
        ),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    receipt_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    invoice_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    allocated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default=text("'active'")
    )
    reversed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    reversed_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    reversal_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    # reconciliation_match_id is set when the allocation was created by a
    # confirmed bank match (T2.5). Null for manually allocated receipts.
    reconciliation_match_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("reconciliation_matches.id", ondelete="SET NULL"),
        nullable=True,
    )
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )


class IdempotencyKey(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Idempotency record for financial POST endpoints.

    Stores the cached response for an (workspace_id, route, key) triple so an
    identical retry returns the original result without another financial write.
    Reuse of the same key with a different payload returns 409.
    Records expire after 24h.
    """

    __tablename__ = "idempotency_keys"
    __table_args__ = (
        UniqueConstraint(
            "workspace_id", "route", "key", name="uq_idempotency_ws_route_key"
        ),
        ForeignKeyConstraint(
            ["workspace_id"], ["workspaces.id"], ondelete="CASCADE"
        ),
        Index("ix_idempotency_ws_expires", "workspace_id", "expires_at"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    route: Mapped[str] = mapped_column(Text, nullable=False)
    key: Mapped[str] = mapped_column(Text, nullable=False)
    request_body_hash: Mapped[str] = mapped_column(Text, nullable=False)
    response_status: Mapped[int] = mapped_column(Integer, nullable=False)
    response_body: Mapped[dict] = mapped_column(JSONB, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )


class BankAccount(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A bank account owned by a workspace, used for CSV import scope."""

    __tablename__ = "bank_accounts"
    __table_args__ = (
        CheckConstraint(
            "char_length(currency_code) = 3", name="ck_bank_accounts_currency_len"
        ),
        Index("ix_bank_accounts_ws", "workspace_id"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    account_name: Mapped[str] = mapped_column(Text, nullable=False)
    bank_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    masked_account_no: Mapped[str | None] = mapped_column(String(24), nullable=True)
    currency_code: Mapped[str] = mapped_column(
        String(3), nullable=False, default="INR", server_default=text("'INR'")
    )


class ImportBatch(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A CSV import batch: preview state before commit, committed after."""

    __tablename__ = "import_batches"
    __table_args__ = (
        CheckConstraint(
            "status IN ('preview', 'committed', 'failed')",
            name="ck_import_batches_status",
        ),
        Index("ix_import_batches_ws_bank", "workspace_id", "bank_account_id"),
        Index("ix_import_batches_ws_sha256", "workspace_id", "file_sha256"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    bank_account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("bank_accounts.id", ondelete="CASCADE"),
        nullable=False,
    )
    uploaded_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    filename: Mapped[str] = mapped_column(Text, nullable=False)
    file_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    storage_key: Mapped[str] = mapped_column(Text, nullable=False)
    total_rows: Mapped[int | None] = mapped_column(Integer, nullable=True)
    imported_rows: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duplicate_rows: Mapped[int | None] = mapped_column(Integer, nullable=True)
    possible_duplicate_rows: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_rows: Mapped[int | None] = mapped_column(Integer, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="preview",
        server_default=text("'preview'"),
    )
    preview_payload: Mapped[dict | None] = mapped_column(JSONB, nullable=True)


class BankTransaction(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A single imported bank statement line item (credit or debit)."""

    __tablename__ = "bank_transactions"
    __table_args__ = (
        CheckConstraint(
            "direction IN ('credit', 'debit')",
            name="ck_bank_transactions_direction",
        ),
        CheckConstraint(
            "amount_minor > 0", name="ck_bank_transactions_amount_pos"
        ),
        CheckConstraint(
            "duplicate_review_status IN ('none', 'possible_duplicate', 'confirmed_duplicate', 'skipped_duplicate', 'confirmed_unique')",
            name="ck_bank_transactions_dup_status",
        ),
        CheckConstraint(
            "reconciliation_status IN ('unmatched', 'suggested', 'partially_matched', 'matched', 'exception', 'ignored')",
            name="ck_bank_transactions_recon_status",
        ),
        CheckConstraint("version >= 1", name="ck_bank_transactions_version_pos"),
        Index("ix_bank_transactions_ws_account", "workspace_id", "bank_account_id"),
        Index("ix_bank_transactions_ws_batch", "workspace_id", "import_batch_id"),
        Index("ix_bank_transactions_ws_fingerprint", "workspace_id", "dedup_fingerprint"),
        Index(
            "ix_bank_transactions_ws_recon",
            "workspace_id",
            "reconciliation_status",
            "txn_date",
        ),
        Index(
            "ix_bank_transactions_ws_ext_ref",
            "workspace_id",
            "bank_account_id",
            "external_txn_ref",
            postgresql_where=text("external_txn_ref IS NOT NULL"),
        ),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    bank_account_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("bank_accounts.id", ondelete="CASCADE"),
        nullable=False,
    )
    import_batch_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("import_batches.id", ondelete="CASCADE"),
        nullable=False,
    )
    txn_date: Mapped[date] = mapped_column(Date, nullable=False)
    direction: Mapped[str] = mapped_column(String(10), nullable=False)
    amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    running_balance_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    external_txn_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_description: Mapped[str] = mapped_column(Text, nullable=False)
    normalized_description: Mapped[str] = mapped_column(Text, nullable=False)
    dedup_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    duplicate_review_status: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="none",
        server_default=text("'none'"),
    )
    reconciliation_status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="unmatched",
        server_default=text("'unmatched'"),
    )
    assigned_to: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )


class ReconciliationMatch(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Auditable link connecting a Bank Transaction to a Receipt or Payout.

    T2.5 scope: direct_invoice matches between a bank credit and one or more
    invoices via a receipt. T2.6 scope (deferred): payout-to-bank matching.

    Provenance fields (source_type on receipts, reconciliation_match_id on
    allocations) let T2.8 distinguish match-created receipts/allocations from
    independently recorded ones.
    """

    __tablename__ = "reconciliation_matches"
    __table_args__ = (
        CheckConstraint(
            "target_type IN ('receipt', 'payout')",
            name="ck_reconciliation_matches_target_type",
        ),
        CheckConstraint(
            "matched_amount_minor > 0",
            name="ck_reconciliation_matches_amount_pos",
        ),
        CheckConstraint(
            "match_mode IN ('suggested', 'manual', 'grouped')",
            name="ck_reconciliation_matches_match_mode",
        ),
        CheckConstraint(
            "status IN ('active', 'reversed')",
            name="ck_reconciliation_matches_status",
        ),
        CheckConstraint("version >= 1", name="ck_reconciliation_matches_version_pos"),
        CheckConstraint(
            "receipt_provenance IN ('created', 'linked')",
            name="ck_reconciliation_matches_receipt_provenance",
        ),
        ForeignKeyConstraint(
            ["bank_transaction_id"],
            ["bank_transactions.id"],
            ondelete="CASCADE",
            name="fk_reconciliation_matches_ws_bank_txn",
        ),
        ForeignKeyConstraint(
            ["confirmed_by"],
            ["users.id"],
            ondelete="CASCADE",
            name="fk_reconciliation_matches_confirmed_by",
        ),
        ForeignKeyConstraint(
            ["reversed_by"],
            ["users.id"],
            ondelete="SET NULL",
            name="fk_reconciliation_matches_reversed_by",
        ),
        ForeignKeyConstraint(
            ["workspace_id"],
            ["workspaces.id"],
            ondelete="CASCADE",
            name="fk_reconciliation_matches_ws",
        ),
        Index(
            "ix_reconciliation_matches_ws_bank_txn",
            "workspace_id",
            "bank_transaction_id",
        ),
        Index(
            "ix_reconciliation_matches_ws_target",
            "workspace_id",
            "target_type",
            "target_id",
        ),
        Index(
            "uq_reconciliation_matches_active",
            "bank_transaction_id",
            "target_type",
            "target_id",
            unique=True,
            postgresql_where=text("status = 'active'"),
        ),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    bank_transaction_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("bank_transactions.id", ondelete="CASCADE"),
        nullable=False,
    )
    target_type: Mapped[str] = mapped_column(String(16), nullable=False)
    target_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    matched_amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Provenance (T2.5): did this match create the target receipt, or link an
    # independently recorded receipt? T2.8 uses this to choose the reversal
    # treatment.
    receipt_provenance: Mapped[str] = mapped_column(
        String(16), nullable=False, default="created", server_default=text("'created'")
    )
    match_mode: Mapped[str] = mapped_column(
        String(20), nullable=False, default="suggested", server_default=text("'suggested'")
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="active", server_default=text("'active'")
    )
    confirmed_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    confirmed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    reversed_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    reversed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    reversal_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default=text("1")
    )


class ReviewCase(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "review_cases"
    __table_args__ = (
        CheckConstraint(
            "case_type IN ('duplicate', 'ambiguous', 'missing_reference', 'amount_difference')",
            name="ck_review_cases_type",
        ),
        CheckConstraint("status IN ('open', 'resolved', 'reopened')", name="ck_review_cases_status"),
        CheckConstraint("version >= 1", name="ck_review_cases_version"),
        CheckConstraint(
            "(status = 'resolved') = (resolved_at IS NOT NULL)",
            name="ck_review_cases_resolved_at",
        ),
        Index(
            "uq_review_cases_active_bank", "workspace_id", "bank_transaction_id",
            unique=True, postgresql_where=text("status IN ('open', 'reopened')"),
        ),
        Index("ix_review_cases_workspace_created", "workspace_id", "created_at"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False,
    )
    bank_transaction_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("bank_transactions.id", ondelete="CASCADE"), nullable=False,
    )
    assigned_to: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    case_type: Mapped[str] = mapped_column(String(24), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, server_default=text("'open'"))
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    resolution_note: Mapped[str | None] = mapped_column(Text)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))


class ClosedPeriod(UUIDPrimaryKeyMixin, Base):
    __tablename__ = "closed_periods"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_closed_periods_ws_id"),
        UniqueConstraint("workspace_id", "period_ym", name="uq_closed_period_workspace_month"),
        CheckConstraint("status IN ('closed', 'reopened')", name="ck_closed_period_status"),
        CheckConstraint(
            "period_ym ~ '^[0-9]{4}-(0[1-9]|1[0-2])$' AND left(period_ym, 4) <> '0000'",
            name="ck_closed_period_month",
        ),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("workspaces.id", ondelete="CASCADE"))
    period_ym: Mapped[str] = mapped_column(String(7))
    status: Mapped[str] = mapped_column(String(16))
    closed_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    closed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reopened_by: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    reopened_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reopen_reason: Mapped[str | None] = mapped_column(Text)


class PeriodReportingSnapshot(UUIDPrimaryKeyMixin, Base):
    """T4.5 immutable versioned month-end aging + summary snapshot (DEC-14)."""

    __tablename__ = "period_reporting_snapshots"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_period_reporting_snapshots_ws_id"),
        UniqueConstraint(
            "workspace_id",
            "period_ym",
            "report_type",
            "snapshot_version",
            name="uq_period_reporting_snapshots_ws_period_ver",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "closed_period_id"],
            ["closed_periods.workspace_id", "closed_periods.id"],
            name="fk_period_reporting_snapshots_ws_closed_period",
        ),
        CheckConstraint(
            "report_type = 'month_end'",
            name="ck_period_reporting_snapshots_type",
        ),
        CheckConstraint(
            "period_ym ~ '^[0-9]{4}-(0[1-9]|1[0-2])$' AND left(period_ym, 4) <> '0000'",
            name="ck_period_reporting_snapshots_month",
        ),
        CheckConstraint(
            "snapshot_version >= 1",
            name="ck_period_reporting_snapshots_version_pos",
        ),
        CheckConstraint(
            "char_length(currency_code) = 3",
            name="ck_period_reporting_snapshots_currency_len",
        ),
        CheckConstraint(
            "total_outstanding_minor >= 0",
            name="ck_period_reporting_snapshots_outstanding_nonneg",
        ),
        CheckConstraint(
            "content_hash ~ '^[0-9a-f]{64}$'",
            name="ck_period_reporting_snapshots_hash_hex",
        ),
        Index(
            "ix_period_reporting_snapshots_ws_period_ver",
            "workspace_id",
            "period_ym",
            "report_type",
            "snapshot_version",
        ),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    closed_period_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    period_ym: Mapped[str] = mapped_column(String(7), nullable=False)
    report_type: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="month_end",
        server_default=text("'month_end'"),
    )
    snapshot_version: Mapped[int] = mapped_column(Integer, nullable=False)
    as_of_date: Mapped[date] = mapped_column(Date, nullable=False)
    currency_code: Mapped[str] = mapped_column(String(3), nullable=False)
    total_outstanding_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    payload_json: Mapped[dict] = mapped_column(JSONB, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=text("now()"),
    )


class PeriodCloseEvent(UUIDPrimaryKeyMixin, Base):
    """T4.5 durable workspace-scoped period close replay & conflict log."""

    __tablename__ = "period_close_events"
    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_period_close_events_ws_id"),
        UniqueConstraint(
            "workspace_id",
            "idempotency_key",
            name="uq_period_close_events_ws_key",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "closed_period_id"],
            ["closed_periods.workspace_id", "closed_periods.id"],
            name="fk_period_close_events_ws_closed_period",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "snapshot_id"],
            ["period_reporting_snapshots.workspace_id", "period_reporting_snapshots.id"],
            name="fk_period_close_events_ws_snapshot",
        ),
        CheckConstraint(
            "char_length(idempotency_key) > 0",
            name="ck_period_close_events_key_nonempty",
        ),
        CheckConstraint(
            "period_ym ~ '^[0-9]{4}-(0[1-9]|1[0-2])$' AND left(period_ym, 4) <> '0000'",
            name="ck_period_close_events_month",
        ),
        CheckConstraint(
            "request_body_hash ~ '^[0-9a-f]{64}$'",
            name="ck_period_close_events_hash_hex",
        ),
        Index(
            "ix_period_close_events_ws_period",
            "workspace_id",
            "period_ym",
        ),
        Index(
            "ix_period_close_events_ws_snapshot",
            "workspace_id",
            "snapshot_id",
        ),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    idempotency_key: Mapped[str] = mapped_column(Text, nullable=False)
    period_ym: Mapped[str] = mapped_column(String(7), nullable=False)
    request_body_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    closed_period_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    snapshot_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    result_status: Mapped[int] = mapped_column(Integer, nullable=False)
    result_body: Mapped[dict] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=text("now()"),
    )
