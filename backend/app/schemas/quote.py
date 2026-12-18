import uuid
from datetime import date, datetime

from pydantic import BaseModel, ConfigDict

from app.schemas.quote_line import QuoteLineInput, QuoteLineOut


class QuoteCreate(BaseModel):
    customer_id: uuid.UUID
    reference_number: str | None = None
    quoted_date: date | None = None
    valid_until: date | None = None
    lines: list[QuoteLineInput] = []


class QuoteUpdate(BaseModel):
    expected_version: int
    customer_id: uuid.UUID | None = None
    status: str | None = None
    quoted_date: date | None = None
    valid_until: date | None = None
    lines: list[QuoteLineInput] | None = None


class QuoteAccept(BaseModel):
    expected_version: int | None = None


class QuoteOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workspace_id: uuid.UUID
    customer_id: uuid.UUID | None
    reference_number: str
    status: str
    quoted_amount_minor: int
    quoted_date: date
    valid_until: date | None
    converted_invoice_id: uuid.UUID | None
    version: int
    created_at: datetime
    updated_at: datetime
    lines: list[QuoteLineOut]


class QuoteConvertOut(BaseModel):
    quote_id: uuid.UUID
    draft_invoice_id: uuid.UUID
    status: str
    replayed: bool
    subtotal_minor: int
    tax_total_minor: int
    total_minor: int
    line_count: int
