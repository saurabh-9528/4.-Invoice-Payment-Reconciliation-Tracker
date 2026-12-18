import uuid
from datetime import date

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKeyConstraint,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import UUIDPrimaryKeyMixin, TimestampMixin
from app.core.database import Base


class Quote(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A quoted proposal for future invoicing; convertible to a draft invoice once."""

    __tablename__ = "quotes"

    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "customer_id"],
            ["customers.workspace_id", "customers.id"],
            name="fk_quotes_workspace_customer",
            ondelete="SET NULL",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "converted_invoice_id"],
            ["invoices.workspace_id", "invoices.id"],
            name="fk_quotes_workspace_converted_invoice",
            ondelete="SET NULL",
        ),
        UniqueConstraint("workspace_id", "reference_number", name="uq_quotes_ws_ref"),
        UniqueConstraint("workspace_id", "id", name="uq_quotes_workspace_id_id"),
        CheckConstraint("quoted_amount_minor > 0", name="ck_quotes_amount_positive"),
        CheckConstraint(
            "status IN ('draft', 'sent', 'accepted', 'declined', 'converted')",
            name="ck_quotes_status",
        ),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    customer_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    reference_number: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="draft"
    )
    quoted_amount_minor: Mapped[int] = mapped_column(BigInteger, nullable=False)
    quoted_date: Mapped[date] = mapped_column(Date, nullable=False)
    valid_until: Mapped[date | None] = mapped_column(Date, nullable=True)
    converted_invoice_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
