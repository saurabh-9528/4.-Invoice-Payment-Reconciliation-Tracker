import uuid
from sqlalchemy import (
    ForeignKeyConstraint,
    Integer,
    String,
    Boolean,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import UUIDPrimaryKeyMixin, TimestampMixin
from app.core.database import Base


class RecurringTemplateLine(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """A persisted line item for a recurring template.

    Each line carries a description, quantity, and unit price (in paise).
    Lines are workspace-scoped and linked to a template via the composite
    key (workspace_id, template_id).  The cascade delete-orphan on the
    template side ensures that lines are removed when the template is
    archived or deleted.

    The ``template`` backref is provided via the SQLAlchemy relationship
    on ``RecurringTemplate.lines``; it is not defined as a direct
    attribute on this model to avoid mapper configuration conflicts with
    the existing test suite.
    """

    __tablename__ = "recurring_template_lines"

    __table_args__ = (
        ForeignKeyConstraint(
            ["workspace_id", "template_id"],
            ["recurring_templates.workspace_id", "recurring_templates.id"],
            name="fk_recurring_template_lines_workspace_template",
            ondelete="CASCADE",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    template_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), nullable=False
    )
    line_order: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    description: Mapped[str] = mapped_column(String(128), nullable=False)
    quantity_milli: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="1000"
    )
    unit_price_minor: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    tax_rate_bps: Mapped[int] = mapped_column(
        Integer, nullable=True, server_default=None
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="True"
    )