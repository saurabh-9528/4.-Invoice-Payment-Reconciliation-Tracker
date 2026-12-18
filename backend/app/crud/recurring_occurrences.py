import uuid

from sqlalchemy import (
    func,
    select,
    insert,
    update,
)
from sqlalchemy.orm import Session

from app.models.recurring_occurrences import RecurringOccurrence


def create_occurrence(
    db: Session,
    *,
    id: str,
    workspace_id: str,
    template_id: str,
    scheduled_date: date,
    occurrence_key: str,
    status: str = "pending",
) -> RecurringOccurrence:
    """Create a recurring occurrence; returns the existing row if unique
    constraint (workspace_id, template_id, occurrence_key) already exists.

    IntegrityError from the unique constraint is caught and the existing
    row is returned after rollback.
    """
    try:
        new_occ = RecurringOccurrence(
            id=uuid.UUID(id) if isinstance(id, str) else id,
            workspace_id=uuid.UUID(workspace_id) if isinstance(workspace_id, str) else workspace_id,
            template_id=uuid.UUID(template_id) if isinstance(template_id, str) else template_id,
            scheduled_date=scheduled_date,
            occurrence_key=occurrence_key,
            status=status,
        )
        db.add(new_occ)
        db.flush()
        return new_occ
    except IntegrityError:
        db.rollback()
        # Return the existing occurrence with the same key
        existing = (
            db.execute(
                select(RecurringOccurrence)
                .where(
                    RecurringOccurrence.workspace_id
                    == uuid.UUID(workspace_id),
                    RecurringOccurrence.template_id
                    == uuid.UUID(template_id),
                    RecurringOccurrence.occurrence_key == occurrence_key,
                )
            )
            .scalar_one()
        )
        return existing


def get_occurrence_by_key(
    db: Session, workspace_id: str, template_id: str, occurrence_key: str
):
    """Get an occurrence by the triple (workspace_id, template_id, occurrence_key)."""
    return (
        db.execute(
            select(RecurringOccurrence).where(
                RecurringOccurrence.workspace_id
                == uuid.UUID(workspace_id),
                RecurringOccurrence.template_id
                == uuid.UUID(template_id),
                RecurringOccurrence.occurrence_key == occurrence_key,
            )
        )
        .scalar_one_or_none()
    )


def count_occurrences_by_template(
    db: Session, workspace_id: str, template_id: str
):
    """Count occurrences for a given template in a workspace."""
    stmt = select(func.count()).select_from(
        RecurringOccurrence
    ).where(
        RecurringOccurrence.workspace_id == uuid.UUID(workspace_id),
        RecurringOccurrence.template_id == uuid.UUID(template_id),
    )
    return db.scalar(stmt)


def get_pending_occurrences(
    db: Session, workspace_id: str, limit: int | None = None
):
    """Get pending occurrences ordered oldest-first for scheduled_date."""
    stmt = (
        select(RecurringOccurrence)
        .where(
            RecurringOccurrence.workspace_id == uuid.UUID(workspace_id),
            RecurringOccurrence.status == "pending",
        )
        .order_by(RecurringOccurrence.scheduled_date.asc(), RecurringOccurrence.id.asc())
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    return db.scalars(stmt).all()