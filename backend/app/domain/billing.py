from datetime import date, datetime
from zoneinfo import ZoneInfo


def round_half_up_line_subtotal(quantity_milli: int, unit_price_minor: int) -> int:
    """Compute line subtotal in integer paise using ROUND_HALF_UP from milli-units."""
    if quantity_milli <= 0:
        raise ValueError("quantity_milli must be > 0")
    if unit_price_minor < 0:
        raise ValueError("unit_price_minor must be >= 0")
    return (quantity_milli * unit_price_minor + 500) // 1000


def financial_year_for_date(d: date) -> str:
    """Return Indian Financial Year string (e.g. '2026-27') for a given date."""
    start_year = d.year if d.month >= 4 else d.year - 1
    end_suffix = str((start_year + 1) % 100).zfill(2)
    return f"{start_year}-{end_suffix}"


def workspace_today(timezone_name: str) -> date:
    """Return current calendar date in the workspace timezone."""
    return datetime.now(ZoneInfo(timezone_name)).date()


def compute_overdue_status(
    *,
    lifecycle_status: str,
    payment_status: str,
    due_date: date | None,
    as_of_date: date,
) -> str:
    """Derive overdue_status per 02-workflows-and-financial-rules.md §2.3."""
    if lifecycle_status != "issued" or payment_status == "paid":
        return "not_applicable"
    if due_date is not None and as_of_date > due_date:
        return "overdue"
    return "not_overdue"


def aging_bucket_for_days(days_past_due: int) -> str:
    """Map (as_of_date - due_date).days to standard aging bucket."""
    if days_past_due <= 0:
        return "current"
    if days_past_due <= 30:
        return "days_1_30"
    if days_past_due <= 60:
        return "days_31_60"
    if days_past_due <= 90:
        return "days_61_90"
    return "days_90_plus"
