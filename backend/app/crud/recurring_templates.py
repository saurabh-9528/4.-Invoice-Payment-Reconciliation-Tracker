from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.recurring_templates import RecurringTemplate


def get_template_by_id(db: Session, template_id: str):
    """Get a recurring template by its UUID string primary key."""
    return db.get(RecurringTemplate, uuid.UUID(template_id))


def get_templates_by_workspace(
    db: Session, workspace_id: str, customer_id: str | None = None
):
    """Get recurring templates for a workspace, optionally filtered by customer."""
    stmt = select(RecurringTemplate).where(
        RecurringTemplate.workspace_id == workspace_id
    )
    if customer_id is not None:
        stmt = stmt.where(RecurringTemplate.customer_id == customer_id)
    return db.scalars(stmt).all()


def count_templates_by_workspace(db: Session, workspace_id: str):
    """Count recurring templates in a workspace."""
    stmt = select(func.count()).select_from(
        RecurringTemplate).where(RecurringTemplate.workspace_id == workspace_id)
    return db.scalar(stmt)


def soft_delete_template(db: Session, template_id: str):
    """Soft-delete by archiving/archiving - mark as archived."""
    template = db.get(RecurringTemplate, uuid.UUID(template_id))
    if template:
        template.is_archived = True
        db.add(template)
        db.flush()
    return template