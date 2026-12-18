import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.models.core import AuditEvent

_SENSITIVE_KEYS = frozenset(
    {"password", "password_hash", "token", "secret", "session_secret", "authorization"}
)


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: ("[REDACTED]" if k.lower() in _SENSITIVE_KEYS else _redact(v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_redact(v) for v in value]
    return value


def record_audit_event(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    actor_id: uuid.UUID | None,
    actor_role: str | None,
    action: str,
    resource_type: str,
    resource_id: uuid.UUID,
    payload: dict[str, Any],
) -> AuditEvent:
    """Append an immutable, redacted audit_events row inside the caller's transaction."""
    event = AuditEvent(
        workspace_id=workspace_id,
        actor_id=actor_id,
        actor_role=actor_role,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        payload=_redact(payload),
    )
    db.add(event)
    return event
