import uuid
from datetime import date

from sqlalchemy import (
    Date,
    ForeignKeyConstraint,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import UUIDPrimaryKeyMixin, TimestampMixin
from app.core.database import Base
from app.models.recurring_template_lines import RecurringTemplateLine

class RecurringTemplate(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Template for generating recurring invoices.

    One template can be associated with a customer and/or workspace.
    Multiple templates may exist for the same customer and interval.
    Persisted template lines (description, quantity, unit price) are used
    when generating draft invoices in T3.9.  Occurrence generation and
    draft creation belong to T3.9.

    """
    __tablename__ = "recurring_templates"

    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "customer_id"],
            ["customers.workspace_id", "customers.id"],
            name="fk_recurring_templates_workspace_customer",
            ondelete="SET NULL",
        ),
        UniqueConstraint(
            "workspace_id", "id", name="uq_recurring_templates_workspace_id_id"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    customer_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    interval: Mapped[str] = mapped_column(String(32), nullable=False)
    next_run_date: Mapped[date | None] = mapped_column(
        Date, nullable=True
    )
    interval_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="1"
    )
    template_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    anchor_day: Mapped[int] = mapped_column(Integer, nullable=True)

    # T3.9: persisted workspace-scoped template lines used for draft
    # invoicing.  A template with no valid lines creates no draft and
    # keeps its schedule unchanged.
    lines: Mapped[list["RecurringTemplateLine"]] = relationship(
        cascade="all, delete-orphan",
    )