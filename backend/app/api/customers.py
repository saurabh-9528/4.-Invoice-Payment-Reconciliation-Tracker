import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import WorkspaceContext, require_permission, verify_trusted_origin
from app.core.permissions import Permission
from app.domain.audit import record_audit_event
from app.models.core import Customer

router = APIRouter(prefix="/v1/workspaces/{workspace_id}/customers", tags=["customers"])


class CustomerCreate(BaseModel):
    name: str
    email: str | None = None
    phone: str | None = None
    gstin: str | None = None
    billing_address: dict | None = None


class CustomerUpdate(BaseModel):
    name: str | None = None
    email: str | None = None
    phone: str | None = None
    gstin: str | None = None
    billing_address: dict | None = None


class CustomerOut(BaseModel):
    id: uuid.UUID
    workspace_id: uuid.UUID
    name: str
    email: str | None
    phone: str | None
    gstin: str | None
    billing_address: dict | None
    is_archived: bool


def _to_out(c: Customer) -> CustomerOut:
    return CustomerOut(
        id=c.id,
        workspace_id=c.workspace_id,
        name=c.name,
        email=c.email,
        phone=c.phone,
        gstin=c.gstin,
        billing_address=c.billing_address,
        is_archived=c.is_archived,
    )


@router.get("", response_model=list[CustomerOut])
def list_customers(
    q: str | None = Query(default=None),
    include_archived: bool = Query(default=False),
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_READ)),
    db: Session = Depends(get_db),
) -> list[CustomerOut]:
    stmt = select(Customer).where(Customer.workspace_id == ctx.workspace.id)
    if not include_archived:
        stmt = stmt.where(Customer.is_archived.is_(False))
    if q:
        pattern = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                Customer.name.ilike(pattern),
                Customer.email.ilike(pattern),
                Customer.gstin.ilike(pattern),
            )
        )
    rows = db.scalars(stmt.order_by(Customer.name.asc())).all()
    return [_to_out(c) for c in rows]


@router.post(
    "",
    response_model=CustomerOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(verify_trusted_origin)],
)
def create_customer(
    payload: CustomerCreate,
    ctx: WorkspaceContext = Depends(require_permission(Permission.BILLING_WRITE_DRAFT)),
    db: Session = Depends(get_db),
) -> CustomerOut:
    name = payload.name.strip()
    if not name:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Customer name is required.",
        )
    c = Customer(
        workspace_id=ctx.workspace.id,
        name=name,
        email=payload.email,
        phone=payload.phone,
        gstin=payload.gstin,
        billing_address=payload.billing_address,
    )
    db.add(c)
    db.flush()
    record_audit_event(
        db,
        workspace_id=ctx.workspace.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="customer.created",
        resource_type="customer",
        resource_id=c.id,
        payload={"name": c.name},
    )
    db.commit()
    db.refresh(c)
    return _to_out(c)


@router.get("/{customer_id}", response_model=CustomerOut)
def get_customer(
    customer_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(require_permission(Permission.WORKSPACE_READ)),
    db: Session = Depends(get_db),
) -> CustomerOut:
    c = db.scalar(
        select(Customer).where(
            Customer.workspace_id == ctx.workspace.id,
            Customer.id == customer_id,
        )
    )
    if not c:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Customer not found in workspace.",
        )
    return _to_out(c)


@router.patch(
    "/{customer_id}",
    response_model=CustomerOut,
    dependencies=[Depends(verify_trusted_origin)],
)
def update_customer(
    customer_id: uuid.UUID,
    payload: CustomerUpdate,
    ctx: WorkspaceContext = Depends(require_permission(Permission.BILLING_WRITE_DRAFT)),
    db: Session = Depends(get_db),
) -> CustomerOut:
    c = db.scalar(
        select(Customer).where(
            Customer.workspace_id == ctx.workspace.id,
            Customer.id == customer_id,
        )
    )
    if not c:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Customer not found in workspace.",
        )
    changes: dict[str, object] = {}
    if payload.name is not None:
        trimmed = payload.name.strip()
        if not trimmed:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Customer name cannot be empty.",
            )
        c.name = trimmed
        changes["name"] = trimmed
    for field in ("email", "phone", "gstin", "billing_address"):
        val = getattr(payload, field)
        if val is not None:
            setattr(c, field, val)
            changes[field] = val

    record_audit_event(
        db,
        workspace_id=ctx.workspace.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="customer.updated",
        resource_type="customer",
        resource_id=c.id,
        payload={"changes": changes},
    )
    db.commit()
    db.refresh(c)
    return _to_out(c)


@router.post(
    "/{customer_id}/archive",
    response_model=CustomerOut,
    dependencies=[Depends(verify_trusted_origin)],
)
def archive_customer(
    customer_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(require_permission(Permission.BILLING_WRITE_DRAFT)),
    db: Session = Depends(get_db),
) -> CustomerOut:
    c = db.scalar(
        select(Customer).where(
            Customer.workspace_id == ctx.workspace.id,
            Customer.id == customer_id,
        )
    )
    if not c:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Customer not found in workspace.",
        )
    c.is_archived = True
    record_audit_event(
        db,
        workspace_id=ctx.workspace.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="customer.archived",
        resource_type="customer",
        resource_id=c.id,
        payload={"is_archived": True},
    )
    db.commit()
    db.refresh(c)
    return _to_out(c)
