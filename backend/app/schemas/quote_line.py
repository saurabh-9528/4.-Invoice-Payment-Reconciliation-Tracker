import uuid

from pydantic import BaseModel, ConfigDict


class QuoteLineInput(BaseModel):
    description: str
    sac_hsn_code: str | None = None
    quantity_milli: int
    unit_price_minor: int


class QuoteLineOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    line_order: int
    description: str
    sac_hsn_code: str | None
    quantity_milli: int
    unit_price_minor: int
    tax_rate_bps: int
    tax_amount_minor: int
    line_total_minor: int
