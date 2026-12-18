import uuid

from sqlalchemy import (
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.base import TimestampMixin, UUIDPrimaryKeyMixin


class OpeningBalanceImport(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Import batch for an opening-balance source file.

    A batch is created by preview and may be committed later. Preview may
    persist the batch and its normalized rows, but the batch itself is not a
    financial record. File identity is the SHA-256 of the uploaded bytes,
    scoped by (workspace_id, source) so the same file replayed for the same
    source resolves to the existing batch.
    """

    __tablename__ = "opening_balance_imports"

    __table_args__ = (
        UniqueConstraint("workspace_id", "id", name="uq_opening_balance_imports_ws_id"),
        UniqueConstraint(
            "workspace_id",
            "source",
            "file_sha256",
            name="uq_opening_balance_imports_ws_source_sha",
        ),
        CheckConstraint(
            "status IN ('preview', 'committed', 'failed')",
            name="ck_opening_balance_imports_status",
        ),
        CheckConstraint(
            "char_length(source) BETWEEN 1 AND 64",
            name="ck_opening_balance_imports_source_len",
        ),
        Index("ix_opening_balance_imports_ws_status", "workspace_id", "status"),
        Index("ix_opening_balance_imports_ws_source", "workspace_id", "source"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    filename: Mapped[str] = mapped_column(Text, nullable=False)
    file_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    storage_key: Mapped[str] = mapped_column(Text, nullable=False)
    uploaded_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="preview",
        server_default=text("'preview'"),
    )
    total_rows: Mapped[int | None] = mapped_column(Integer, nullable=True)
    eligible_rows: Mapped[int | None] = mapped_column(Integer, nullable=True)
    imported_rows: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duplicate_rows: Mapped[int | None] = mapped_column(Integer, nullable=True)
    conflict_rows: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_rows: Mapped[int | None] = mapped_column(Integer, nullable=True)
