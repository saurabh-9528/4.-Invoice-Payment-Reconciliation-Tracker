import uuid
from datetime import date

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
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
from app.models.base import TimestampMixin, UUIDPrimaryKeyMixin


class OpeningBalanceImportRow(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A normalized source row of an opening-balance import batch.

    Preview rows are identified inside their batch by (batch_id, row_index) so
    invalid, duplicate, and conflicting rows can be preserved for review.
    The source-row identity (workspace_id, source, source_row_reference) is
    unique only for committed rows, because a preview may legitimately contain
    repeated, changed, or unusable source-row references.

    Normalized columns hold validated values only; the raw source values are
    preserved in `raw_values` and validation problems in `validation_errors`.
    Financial requirements are enforced by the database for rows that are
    eligible to commit (status 'eligible' or 'committed'); a committed row
    additionally carries the invoice or receipt it produced.
    """

    __tablename__ = "opening_balance_import_rows"

    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_opening_balance_rows_ws_id"),
        UniqueConstraint("batch_id", "row_index", name="uq_opening_balance_rows_batch_index"),
        ForeignKeyConstraint(
            ["workspace_id", "batch_id"],
            ["opening_balance_imports.workspace_id", "opening_balance_imports.id"],
            ondelete="CASCADE",
            name="fk_opening_balance_rows_ws_batch",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "customer_id"],
            ["customers.workspace_id", "customers.id"],
            name="fk_opening_balance_rows_ws_customer",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "invoice_id"],
            ["invoices.workspace_id", "invoices.id"],
            name="fk_opening_balance_rows_ws_invoice",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "receipt_id"],
            ["receipts.workspace_id", "receipts.id"],
            name="fk_opening_balance_rows_ws_receipt",
        ),
        CheckConstraint(
            "status IN ('eligible', 'invalid', 'duplicate', 'conflict', 'committed')",
            name="ck_opening_balance_rows_status",
        ),
        CheckConstraint("row_index >= 1", name="ck_opening_balance_rows_index_pos"),
        CheckConstraint(
            "char_length(source) BETWEEN 1 AND 64",
            name="ck_opening_balance_rows_source_len",
        ),
        # Financial requirements apply only to rows eligible to commit.
        CheckConstraint(
            "status NOT IN ('eligible', 'committed') OR ("
            " source_row_reference IS NOT NULL"
            " AND char_length(source_row_reference) BETWEEN 1 AND 128"
            " AND row_type IN ('opening_receivable', 'opening_credit')"
            " AND customer_id IS NOT NULL"
            " AND effective_date IS NOT NULL"
            " AND amount_minor IS NOT NULL"
            " AND amount_minor > 0"
            " AND ("
            "   (row_type = 'opening_receivable'"
            "    AND original_issue_date IS NOT NULL"
            "    AND original_due_date IS NOT NULL"
            "    AND original_issue_date <= effective_date"
            "    AND original_due_date >= original_issue_date)"
            "   OR"
            "   (row_type = 'opening_credit'"
            "    AND original_issue_date IS NULL"
            "    AND original_due_date IS NULL)"
            " )"
            ")",
            name="ck_opening_balance_rows_eligible",
        ),
        # A committed row points at exactly one financial record of its type.
        CheckConstraint(
            "status <> 'committed' OR ("
            " (row_type = 'opening_receivable'"
            "  AND invoice_id IS NOT NULL"
            "  AND receipt_id IS NULL)"
            " OR"
            " (row_type = 'opening_credit'"
            "  AND receipt_id IS NOT NULL"
            "  AND invoice_id IS NULL)"
            ")",
            name="ck_opening_balance_rows_committed_targets",
        ),
        Index(
            "uq_opening_balance_rows_committed_source_ref",
            "workspace_id",
            "source",
            "source_row_reference",
            unique=True,
            postgresql_where=text("status = 'committed'"),
        ),
        Index(
            "uq_opening_balance_rows_invoice",
            "invoice_id",
            unique=True,
            postgresql_where=text("invoice_id IS NOT NULL"),
        ),
        Index(
            "uq_opening_balance_rows_receipt",
            "receipt_id",
            unique=True,
            postgresql_where=text("receipt_id IS NOT NULL"),
        ),
        Index(
            "ix_opening_balance_rows_ws_batch_status",
            "workspace_id",
            "batch_id",
            "status",
        ),
        Index("ix_opening_balance_rows_ws_customer", "workspace_id", "customer_id"),
        Index(
            "ix_opening_balance_rows_ws_effective_date",
            "workspace_id",
            "effective_date",
        ),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    batch_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    row_index: Mapped[int] = mapped_column(Integer, nullable=False)
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    source_row_reference: Mapped[str | None] = mapped_column(String(128), nullable=True)
    row_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    customer_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    effective_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    amount_minor: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    original_issue_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    original_due_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    original_invoice_number: Mapped[str | None] = mapped_column(Text, nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    canonical_payload_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="invalid",
        server_default=text("'invalid'"),
    )
    validation_errors: Mapped[list | None] = mapped_column(JSONB, nullable=True)
    raw_values: Mapped[dict] = mapped_column(JSONB, nullable=False)
    invoice_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    receipt_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
