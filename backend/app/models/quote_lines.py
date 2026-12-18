import uuid
from datetime import date

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import UUIDPrimaryKeyMixin, TimestampMixin
from app.core.database import Base


class QuoteLine(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Line item belonging to a quote; mirrors InvoiceLine structure for quote-to-draft conversion."""

    __tablename__ = "quote_lines"

    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "quote_id"],
            ["quotes.workspace_id", "quotes.id"],
            name="fk_quote_lines_workspace_quote",
            ondelete="CASCADE",
        ),
        CheckConstraint("quantity_milli > 0", name="ck_quote_lines_qty_pos"),
        CheckConstraint("unit_price_minor >= 0", name="ck_quote_lines_price_nonneg"),
        CheckConstraint("tax_rate_bps >= 0", name="ck_quote_lines_tax_rate_nonneg"),
        CheckConstraint("tax_amount_minor >= 0", name="ck_quote_lines_tax_amt_nonneg"),
        CheckConstraint("line_total_minor >= 0", name="ck_quote_lines_total_nonneg"),
        UniqueConstraint("workspace_id", "quote_id", "line_order", name="uq_quote_lines_ws_quote_order"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    quote_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    line_order: Mapped[int] = mapped_column(Integer, nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    sac_hsn_code: Mapped[str | None] = mapped_column(String(12), nullable=True)
    quantity_milli: Mapped[int] = mapped_column(BigInteger, nullable=False)
    unit_price_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    tax_rate_bps: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    tax_amount_minor: Mapped[int] = mapped_column(
        BigInteger, nullable=False, server_default="0"
    )
    line_total_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
