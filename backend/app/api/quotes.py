import uuid

from fastapi import APIRouter, Body, Depends, Path, Query, Response, status
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import WorkspaceContext, require_permission, verify_trusted_origin
from app.core.permissions import Permission
from app.crud.quotes import (
    accept_quote,
    convert_quote_to_draft,
    create_quote,
    edit_quote,
    get_quote,
    get_quotes,
)
from app.schemas.quote import (
    QuoteAccept,
    QuoteConvertOut,
    QuoteCreate,
    QuoteOut,
    QuoteUpdate,
)

router = APIRouter(prefix="/v1/workspaces/{workspace_id}/quotes", tags=["quotes"])


@router.post(
    "",
    response_model=QuoteOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(verify_trusted_origin)],
    summary="Create a draft quote",
)
def quote_create(
    quote_in: QuoteCreate,
    ctx: WorkspaceContext = Depends(require_permission(Permission.BILLING_WRITE_DRAFT)),
    db: Session = Depends(get_db),
) -> QuoteOut:
    """Create a workspace-scoped draft quote and its lines."""
    return create_quote(
        db,
        workspace=ctx.workspace,
        quote_in=quote_in,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
    )


@router.get("", response_model=list[QuoteOut], summary="List workspace quotes")
def quote_list(
    quote_status: str | None = Query(default=None, alias="status"),
    customer_id: uuid.UUID | None = Query(default=None),
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_READ)),
    db: Session = Depends(get_db),
) -> list[QuoteOut]:
    """List quotes in the active workspace."""
    return get_quotes(
        db,
        ctx.workspace.id,
        quote_status=quote_status,
        customer_id=customer_id,
    )


@router.get("/{quote_id}", response_model=QuoteOut, summary="Get quote detail")
def quote_detail(
    quote_id: uuid.UUID = Path(...),
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_READ)),
    db: Session = Depends(get_db),
) -> QuoteOut:
    """Return a single quote in the active workspace."""
    return get_quote(db, ctx.workspace.id, quote_id)


@router.patch(
    "/{quote_id}",
    response_model=QuoteOut,
    dependencies=[Depends(verify_trusted_origin)],
    summary="Update an editable quote",
)
def quote_edit(
    quote_in: QuoteUpdate,
    quote_id: uuid.UUID = Path(...),
    ctx: WorkspaceContext = Depends(require_permission(Permission.BILLING_WRITE_DRAFT)),
    db: Session = Depends(get_db),
) -> QuoteOut:
    """Update draft/sent quote fields, lines, or allowed status transition."""
    return edit_quote(
        db,
        workspace_id=ctx.workspace.id,
        quote_id=quote_id,
        quote_in=quote_in,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
    )


@router.post(
    "/{quote_id}/accept",
    response_model=QuoteOut,
    dependencies=[Depends(verify_trusted_origin)],
    summary="Accept a quote",
)
def quote_accept(
    quote_id: uuid.UUID = Path(...),
    acceptance: QuoteAccept | None = Body(default=None),
    ctx: WorkspaceContext = Depends(require_permission(Permission.BILLING_WRITE_DRAFT)),
    db: Session = Depends(get_db),
) -> QuoteOut:
    """Transition a draft or sent quote to accepted."""
    return accept_quote(
        db,
        workspace_id=ctx.workspace.id,
        quote_id=quote_id,
        acceptance=acceptance,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
    )


@router.post(
    "/{quote_id}/convert",
    response_model=QuoteConvertOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(verify_trusted_origin)],
    summary="Convert accepted quote to draft invoice",
)
def quote_convert(
    response: Response,
    quote_id: uuid.UUID = Path(...),
    ctx: WorkspaceContext = Depends(require_permission(Permission.BILLING_WRITE_DRAFT)),
    db: Session = Depends(get_db),
) -> QuoteConvertOut:
    """Atomically convert an accepted quote into one draft invoice (201 initial, 200 replay)."""
    result = convert_quote_to_draft(
        db,
        quote_id,
        workspace_id=ctx.workspace.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
    )
    if result["replayed"]:
        response.status_code = status.HTTP_200_OK
    return QuoteConvertOut(**result)
