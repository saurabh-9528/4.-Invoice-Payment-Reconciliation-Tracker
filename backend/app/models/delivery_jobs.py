"""Delivery jobs and attempt history models (T3.11-B schema)."""

import uuid
from datetime import datetime
from enum import Enum
from typing import List

from sqlalchemy import (
    CheckConstraint,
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
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.base import TimestampMixin, UUIDPrimaryKeyMixin, utc_now


class DeliveryChannel(str, Enum):
    """Allowed delivery channels per docs/04 §2.8."""
    email = "email"
    webhook = "webhook"


class DeliveryStatus(str, Enum):
    """Delivery job status lifecycle."""
    queued = "queued"
    processing = "processing"
    sent = "sent"
    failed = "failed"
    suppressed = "suppressed"


class DeliveryAttemptStatus(str, Enum):
    """Per-attempt status for delivery_job_attempts."""
    started = "started"
    succeeded = "succeeded"
    failed = "failed"
    suppressed = "suppressed"


class DeliveryJob(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """Workspace-scoped delivery job with exponential backoff scheduling."""

    __tablename__ = "delivery_jobs"

    __table_args__ = (
        CheckConstraint(
            "channel IN ('email','webhook')",
            name="chk_delivery_channel",
        ),
        CheckConstraint(
            "status IN ('queued','processing','sent','failed','suppressed')",
            name="chk_delivery_status",
        ),
        CheckConstraint(
            "attempt_count BETWEEN 0 AND 5",
            name="chk_attempt_count_range",
        ),
        UniqueConstraint(
            "workspace_id", "idempotency_key",
            name="uq_delivery_job_ws_idem",
        ),
        UniqueConstraint(
            "workspace_id", "id",
            name="uq_delivery_job_ws_id",
        ),
        Index(
            "ix_delivery_job_next_attempt",
            "next_attempt_at",
            postgresql_where=text("status = 'queued'"),
        ),
        Index(
            "ix_delivery_job_lease",
            "lease_expires_at",
            postgresql_where=text("status = 'processing'"),
        ),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
    )
    channel: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
    )
    entity_type: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
    )
    entity_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
    )
    idempotency_key: Mapped[str] = mapped_column(
        Text,
        nullable=False,
    )
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="queued",
        server_default=text("'queued'"),
    )
    attempt_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    last_error: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    next_attempt_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=text("now()"),
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    claim_token: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        nullable=True,
    )
    request_jsonb: Mapped[dict | None] = mapped_column(
        JSONB,
        nullable=True,
    )
    payload_hash: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        server_default=text("''"),
    )
    suppression_reason: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
    )
    attempts: Mapped[List["DeliveryJobAttempt"]] = relationship(
        "DeliveryJobAttempt",
        back_populates="job",
        foreign_keys="DeliveryJobAttempt.delivery_job_id",
        primaryjoin="and_(DeliveryJob.id==DeliveryJobAttempt.delivery_job_id, DeliveryJob.workspace_id==DeliveryJobAttempt.workspace_id)",
        order_by="DeliveryJobAttempt.attempt_number",
        cascade="all, delete-orphan",
    )


class DeliveryJobAttempt(UUIDPrimaryKeyMixin, Base):
    """Per-attempt history for a delivery job (RC-4)."""

    __tablename__ = "delivery_job_attempts"

    __table_args__ = (
        CheckConstraint(
            "attempt_number BETWEEN 1 AND 5",
            name="chk_delivery_attempt_number",
        ),
        CheckConstraint(
            "status IN ('started','succeeded','failed','suppressed')",
            name="chk_delivery_attempt_status",
        ),
        UniqueConstraint(
            "workspace_id", "delivery_job_id", "attempt_number",
            name="uq_delivery_attempt_ws_job_num",
        ),
        ForeignKeyConstraint(
            ["workspace_id", "delivery_job_id"],
            ["delivery_jobs.workspace_id", "delivery_jobs.id"],
            name="fk_delivery_attempts_ws_job",
            ondelete="CASCADE",
        ),
        Index("ix_delivery_attempt_job", "delivery_job_id"),
    )

    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
    )
    delivery_job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        nullable=False,
    )
    attempt_number: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=utc_now,
        server_default=text("now()"),
    )
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
    )
    error_text: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    job: Mapped["DeliveryJob"] = relationship(
        "DeliveryJob",
        back_populates="attempts",
        foreign_keys=[delivery_job_id, workspace_id],
        primaryjoin="and_(DeliveryJobAttempt.delivery_job_id==DeliveryJob.id, DeliveryJobAttempt.workspace_id==DeliveryJob.workspace_id)",
    )
