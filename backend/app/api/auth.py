import uuid
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, EmailStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.deps import get_current_user, verify_trusted_origin
from app.core.security import (
    SESSION_COOKIE_NAME,
    generate_session_token,
    hash_session_token,
    verify_password,
)
from app.models.base import utc_now
from app.models.core import Membership, User, UserSession

router = APIRouter(prefix="/v1/auth", tags=["auth"])


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class UserSummary(BaseModel):
    id: uuid.UUID
    email: str
    full_name: str
    is_active: bool


class MembershipSummary(BaseModel):
    workspace_id: uuid.UUID
    role: str
    status: str
    can_issue_invoice: bool
    can_refund: bool
    can_export: bool


class LoginResponse(BaseModel):
    user: UserSummary


class MeResponse(BaseModel):
    user: UserSummary
    memberships: list[MembershipSummary]


@router.post(
    "/login",
    response_model=LoginResponse,
    dependencies=[Depends(verify_trusted_origin)],
)
def login(
    payload: LoginRequest,
    response: Response,
    db: Session = Depends(get_db),
) -> LoginResponse:
    """Authenticate user, persist opaque session digest, and set HttpOnly cookie."""
    user = db.scalar(select(User).where(User.email == payload.email.lower()))
    if not user or not user.is_active or not verify_password(payload.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )

    raw_token, token_digest = generate_session_token()
    now = utc_now()
    session_row = UserSession(
        user_id=user.id,
        token_digest=token_digest,
        expires_at=now + timedelta(minutes=settings.session_ttl_minutes),
    )
    db.add(session_row)
    db.commit()

    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=raw_token,
        httponly=True,
        secure=settings.effective_cookie_secure,
        samesite="lax",
        max_age=settings.session_ttl_minutes * 60,
    )
    return LoginResponse(
        user=UserSummary(
            id=user.id,
            email=user.email,
            full_name=user.full_name,
            is_active=user.is_active,
        )
    )


@router.post("/logout", dependencies=[Depends(verify_trusted_origin)])
def logout(
    request: Request,
    response: Response,
    db: Session = Depends(get_db),
) -> dict[str, str]:
    """Revoke current server-side session and clear HttpOnly cookie."""
    raw_token = request.cookies.get(SESSION_COOKIE_NAME)
    if raw_token:
        digest = hash_session_token(raw_token)
        session_row = db.scalar(
            select(UserSession).where(
                UserSession.token_digest == digest,
                UserSession.revoked_at.is_(None),
            )
        )
        if session_row:
            session_row.revoked_at = utc_now()
            db.commit()

    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        httponly=True,
        secure=settings.effective_cookie_secure,
        samesite="lax",
    )
    return {"status": "logged_out"}


@router.get("/me", response_model=MeResponse)
def me(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> MeResponse:
    """Return authenticated user profile and memberships without sensitive fields."""
    rows = db.scalars(
        select(Membership).where(Membership.user_id == current_user.id)
    ).all()
    return MeResponse(
        user=UserSummary(
            id=current_user.id,
            email=current_user.email,
            full_name=current_user.full_name,
            is_active=current_user.is_active,
        ),
        memberships=[
            MembershipSummary(
                workspace_id=m.workspace_id,
                role=m.role,
                status=m.status,
                can_issue_invoice=m.can_issue_invoice,
                can_refund=m.can_refund,
                can_export=m.can_export,
            )
            for m in rows
        ],
    )
