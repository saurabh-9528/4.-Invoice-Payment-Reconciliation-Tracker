import uuid
from datetime import date

from sqlalchemy import (
    CheckConstraint,
    Date,
    ForeignKeyConstraint,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import UUIDPrimaryKeyMixin, TimestampMixin
from app.core.database import Base


class RecurringOccurrence(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """An individual scheduled occurrence for a recurring template.

    One template can have many occurrences. Each occurrence represents
    a single scheduled run that may generate a draft invoice.
    Uniqueness is enforced on (workspace_id, template_id, occurrence_key)
    to prevent duplicate generation for the same scheduled date.
    """

    __tablename__ = "recurring_occurrences"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    template_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    scheduled_date: Mapped[date] = mapped_column(
        Date, nullable=False
    )
    occurrence_key: Mapped[str] = mapped_column(
        String(64), nullable=False
    )
    draft_invoice_reference: Mapped[str | None] = mapped_column(
        String(64), nullable=True
    )
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default="pending"
    )

    __table_args__ = (
        UniqueConstraint(
            "workspace_id",
            "template_id",
            "occurrence_key",
            name="uq_recurring_occurrences_ws_template_key",
        ),
        ForeignKeyConstraint(
            ["template_id"],
            ["recurring_templates.id"],
            name="fk_recurring_occurrences_template",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "template_id"],
            ["recurring_templates.workspace_id", "recurring_templates.id"],
            name="fk_recurring_occurrences_workspace_template",
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "status IN ('pending', 'generated', 'failed')",
            name="chk_recurring_occurrences_status",
        ),
    )