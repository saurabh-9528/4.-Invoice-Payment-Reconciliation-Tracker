import uuid
from dataclasses import dataclass
from urllib.parse import urlparse

from fastapi import Depends, HTTPException, Path, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.permissions import Permission, has_permission
from app.core.security import SESSION_COOKIE_NAME, hash_session_token
from app.models.base import utc_now
from app.models.core import Membership, User, UserSession, Workspace


@dataclass(frozen=True)
class WorkspaceContext:
    """Authenticated caller + verified active workspace membership."""

    user: User
    workspace: Workspace
    membership: Membership


def verify_trusted_origin(request: Request) -> None:
    """Enforce explicit trusted-origin CSRF check on browser write requests."""
    if request.method in {"GET", "HEAD", "OPTIONS"}:
        return

    origin = request.headers.get("Origin")
    if origin:
        candidate = origin.strip().rstrip("/")
    else:
        referer = request.headers.get("Referer")
        if not referer:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Missing Origin header for state-changing request.",
            )
        parsed = urlparse(referer)
        if not parsed.scheme or not parsed.netloc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid Referer header.",
            )
        candidate = f"{parsed.scheme}://{parsed.netloc}".rstrip("/")

    if candidate not in settings.trusted_origin_set:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Untrusted request origin.",
        )


def get_current_user(
    request: Request,
    db: Session = Depends(get_db),
) -> User:
    """Resolve authenticated, active User strictly from HttpOnly session cookie."""
    raw_token = request.cookies.get(SESSION_COOKIE_NAME)
    if not raw_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
        )

    digest = hash_session_token(raw_token)
    now = utc_now()
    row = db.execute(
        select(UserSession, User)
        .join(User, User.id == UserSession.user_id)
        .where(
            UserSession.token_digest == digest,
            UserSession.revoked_at.is_(None),
            UserSession.expires_at > now,
            User.is_active.is_(True),
        )
    ).first()
    if not row:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid, expired, or revoked session.",
        )
    _, user = row
    return user


def get_workspace_context(
    workspace_id: uuid.UUID = Path(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> WorkspaceContext:
    """Authorize caller against route workspace_id; ignores body/header workspace IDs."""
    row = db.execute(
        select(Workspace, Membership)
        .join(Membership, Membership.workspace_id == Workspace.id)
        .where(
            Workspace.id == workspace_id,
            Membership.user_id == current_user.id,
            Membership.status == "active",
        )
    ).first()
    if not row:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied for this workspace.",
        )
    workspace, membership = row
    return WorkspaceContext(user=current_user, workspace=workspace, membership=membership)


def require_permission(permission: Permission):
    """Build a FastAPI dependency enforcing a specific workspace permission."""

    def _dependency(ctx: WorkspaceContext = Depends(get_workspace_context)) -> WorkspaceContext:
        if not has_permission(ctx.membership, permission):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Missing required permission: {permission.value}",
            )
        return ctx

    return _dependency
