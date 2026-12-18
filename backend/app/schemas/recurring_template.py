import uuid
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict


class RecurringTemplateLineInput(BaseModel):
    description: str
    quantity_milli: int
    unit_price_minor: int
    tax_rate_bps: int = 0


class RecurringTemplateCreate(BaseModel):
    customer_id: uuid.UUID
    template_name: str
    description: str | None = None
    interval: str
    interval_count: int = 1
    initial_scheduled_date: date
    lines: list[RecurringTemplateLineInput]


class RecurringTemplateLineOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    line_order: int
    description: str
    quantity_milli: int
    unit_price_minor: int
    tax_rate_bps: int | None
    is_active: bool


class RecurringTemplateOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workspace_id: uuid.UUID
    customer_id: uuid.UUID | None
    template_name: str | None
    description: str | None
    interval: str
    interval_count: int
    next_run_date: date | None
    anchor_day: int | None
    lines: list[RecurringTemplateLineOut]
    created_at: datetime
    updated_at: datetime
