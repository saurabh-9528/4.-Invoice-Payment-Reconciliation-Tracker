"""Workspace team invitation model (T3.13-S schema)."""

import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.base import TimestampMixin, UUIDPrimaryKeyMixin


class WorkspaceInvitation(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Workspace-scoped single-use invitation for an existing user account."""

    __tablename__ = "workspace_invitations"

    __table_args__ = (
        CheckConstraint(
            "email = lower(btrim(email)) AND email <> ''",
            name="ck_workspace_invitations_email_normalized",
        ),
        CheckConstraint(
            "role IN ('accountant', 'staff', 'auditor')",
            name="ck_workspace_invitations_role",
        ),
        CheckConstraint(
            "char_length(token_hash) = 64",
            name="ck_workspace_invitations_token_hash_len",
        ),
        CheckConstraint(
            "NOT (accepted_at IS NOT NULL AND revoked_at IS NOT NULL)",
            name="ck_workspace_invitations_terminal_state",
        ),
        UniqueConstraint(
            "token_hash",
            name="uq_workspace_invitations_token_hash",
        ),
        Index(
            "ix_workspace_invitations_ws_created",
            "workspace_id",
            "created_at",
        ),
        Index(
            "uq_workspace_invitations_pending_ws_email",
            "workspace_id",
            "email",
            unique=True,
            postgresql_where=text("accepted_at IS NULL AND revoked_at IS NULL"),
        ),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    email: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )
    role: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
    )
    token_hash: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
    )
    invited_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    accepted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    accepted_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    revoked_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
