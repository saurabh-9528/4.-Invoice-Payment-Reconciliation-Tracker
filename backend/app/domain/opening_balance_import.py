"""Opening-balance CSV normalization and row classification (T3.10-P).

Implements the DEC-06 Option A CSV contract recorded in `docs/13` §8.6:

* strict column-mapping validation;
* paise-exact amount parsing (integer minor units, no floating point);
* strict ISO date parsing;
* customer identity resolution inside the active workspace only;
* row-level validation errors that are preserved for review;
* classification of committed duplicates, changed-payload conflicts, and
  repeated source-row references inside one uploaded file (a repeated
  reference makes every row in the group a conflict).

Identical-file replay is resolved by the API layer, which owns the
`(workspace_id, source, file_sha256)` batch identity.

All money is integer paise (INR).
"""

import hashlib
import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import date
from typing import Callable

# Canonical CSV fields of the DEC-06 contract.
CANONICAL_FIELDS = (
    "source",
    "source_row_reference",
    "row_type",
    "customer_ref",
    "effective_date",
    "amount",
    "original_issue_date",
    "original_due_date",
    "original_invoice_number",
    "description",
)

# Columns that must be mapped for every uploaded file.
REQUIRED_MAPPED_FIELDS = (
    "source",
    "source_row_reference",
    "row_type",
    "customer_ref",
    "effective_date",
    "amount",
)

# Columns that are only meaningful for opening receivables.
RECEIVABLE_ONLY_FIELDS = ("original_issue_date", "original_due_date")

ROW_TYPE_RECEIVABLE = "opening_receivable"
ROW_TYPE_CREDIT = "opening_credit"
ROW_TYPES = (ROW_TYPE_RECEIVABLE, ROW_TYPE_CREDIT)

STATUS_ELIGIBLE = "eligible"
STATUS_INVALID = "invalid"
STATUS_DUPLICATE = "duplicate"
STATUS_CONFLICT = "conflict"
STATUS_COMMITTED = "committed"

MAX_SOURCE_LENGTH = 64
MAX_SOURCE_ROW_REFERENCE_LENGTH = 128

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_AMOUNT_RE = re.compile(r"^\d+(\.\d+)?$")
_NEGATIVE_AMOUNT_RE = re.compile(r"^-\d+(\.\d+)?$")

CustomerResolver = Callable[[str], "tuple[uuid.UUID | None, str | None]"]


@dataclass
class NormalizedRow:
    """One uploaded source row after normalization and validation."""

    row_index: int
    raw_values: dict[str, str] = field(default_factory=dict)
    source: str | None = None
    source_row_reference: str | None = None
    row_type: str | None = None
    customer_ref: str | None = None
    customer_id: uuid.UUID | None = None
    effective_date: date | None = None
    amount_minor: int | None = None
    original_issue_date: date | None = None
    original_due_date: date | None = None
    original_invoice_number: str | None = None
    description: str | None = None
    errors: list[str] = field(default_factory=list)
    status: str = STATUS_ELIGIBLE
    canonical_hash: str | None = None

    @property
    def is_valid(self) -> bool:
        return not self.errors


# ---------------------------------------------------------------------------
# Mapping validation
# ---------------------------------------------------------------------------

def validate_mapping(mapping: dict[str, str], header: list[str]) -> list[str]:
    """Return mapping problems for the requested column mapping.

    Required canonical fields must be mapped to a column that exists in the
    uploaded header. The original invoice date columns are optional in the
    mapping (a credit-only file needs neither) but must exist in the header
    when they are mapped.
    """
    errors: list[str] = []
    for key in mapping:
        if key not in CANONICAL_FIELDS:
            errors.append(f"Unsupported canonical field '{key}'.")
    for key in REQUIRED_MAPPED_FIELDS:
        column = (mapping.get(key) or "").strip()
        if not column:
            errors.append(f"'{key}' column is not mapped.")
        elif column not in header:
            errors.append(
                f"'{key}' column '{column}' was not found in the CSV header."
            )
    for key in RECEIVABLE_ONLY_FIELDS:
        column = (mapping.get(key) or "").strip()
        if column and column not in header:
            errors.append(
                f"'{key}' column '{column}' was not found in the CSV header."
            )
    return errors


# ---------------------------------------------------------------------------
# Value parsing
# ---------------------------------------------------------------------------

def parse_amount_to_paise(value: str | None) -> tuple[int | None, str | None]:
    """Parse a positive INR amount into integer paise.

    Returns (amount_minor, error). Amounts with more than two decimal places
    are rejected instead of being rounded.
    """
    if value is None or not value.strip():
        return None, "amount is required"
    raw = value.strip().replace(",", "")
    if _NEGATIVE_AMOUNT_RE.match(raw):
        return None, "amount must be greater than zero"
    if not _AMOUNT_RE.match(raw):
        return None, "amount must be a number with at most two decimal places"
    if "." in raw:
        whole, frac = raw.split(".", 1)
        if len(frac) > 2:
            return None, "amount must have at most two decimal places"
    else:
        whole, frac = raw, ""
    frac = (frac + "00")[:2]
    amount_minor = int(whole) * 100 + int(frac)
    if amount_minor <= 0:
        return None, "amount must be greater than zero"
    return amount_minor, None


def parse_iso_date(
    value: str | None,
    field_name: str,
    *,
    required: bool = True,
) -> tuple[date | None, str | None]:
    """Parse a strict ISO (YYYY-MM-DD) date. Returns (date, error)."""
    if value is None or not value.strip():
        return None, (f"{field_name} is required" if required else None)
    raw = value.strip()
    if not _ISO_DATE_RE.match(raw):
        return None, f"{field_name} must be an ISO date (YYYY-MM-DD)"
    try:
        return date.fromisoformat(raw), None
    except ValueError:
        return None, f"{field_name} must be a valid calendar date"


# ---------------------------------------------------------------------------
# Canonical payload
# ---------------------------------------------------------------------------

def canonical_payload_values(
    *,
    row_type: str | None,
    customer_id: uuid.UUID | None,
    effective_date: date | None,
    amount_minor: int | None,
    original_issue_date: date | None,
    original_due_date: date | None,
    original_invoice_number: str | None,
    description: str | None,
) -> dict:
    """Return the canonical comparable payload of one source row.

    The canonical payload decides whether two rows carrying the same
    source-row reference are identical (duplicate) or changed (conflict).
    """
    return {
        "row_type": row_type,
        "customer_id": str(customer_id) if customer_id else None,
        "effective_date": effective_date.isoformat() if effective_date else None,
        "amount_minor": amount_minor,
        "original_issue_date": (
            original_issue_date.isoformat() if original_issue_date else None
        ),
        "original_due_date": (
            original_due_date.isoformat() if original_due_date else None
        ),
        "original_invoice_number": original_invoice_number,
        "description": description,
    }


def canonical_payload(row: NormalizedRow) -> dict:
    """Return the canonical comparable payload of a normalized row."""
    return canonical_payload_values(
        row_type=row.row_type,
        customer_id=row.customer_id,
        effective_date=row.effective_date,
        amount_minor=row.amount_minor,
        original_issue_date=row.original_issue_date,
        original_due_date=row.original_due_date,
        original_invoice_number=row.original_invoice_number,
        description=row.description,
    )


def canonical_payload_from_record(record) -> dict:
    """Return the canonical payload of a persisted import row.

    `record` is any object exposing the normalized row columns (an ORM
    `OpeningBalanceImportRow`, for example). Commit-time comparisons use the
    canonical values rather than the stored hash, as required by DEC-06.
    """
    return canonical_payload_values(
        row_type=record.row_type,
        customer_id=record.customer_id,
        effective_date=record.effective_date,
        amount_minor=record.amount_minor,
        original_issue_date=record.original_issue_date,
        original_due_date=record.original_due_date,
        original_invoice_number=record.original_invoice_number,
        description=record.description,
    )


def canonical_hash(row: NormalizedRow) -> str:
    """Return the SHA-256 digest of a row's canonical payload."""
    return hashlib.sha256(
        json.dumps(canonical_payload(row), sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------

def normalize_rows(
    raw_rows: list[dict[str, str]],
    *,
    file_source: str,
    resolve_customer: CustomerResolver,
) -> list[NormalizedRow]:
    """Normalize and validate uploaded rows.

    `raw_rows` holds one dictionary per data row with the canonical field
    names as keys and the raw uploaded strings as values. Rows keep every
    row-level problem in `errors`; a row with at least one error is invalid
    and can never be committed.
    """
    normalized: list[NormalizedRow] = []
    for index, raw_row in enumerate(raw_rows, start=1):
        row = NormalizedRow(row_index=index, raw_values=dict(raw_row))

        row.source = (raw_row.get("source") or "").strip()
        if not row.source:
            row.errors.append("source is required")
        elif len(row.source) > MAX_SOURCE_LENGTH:
            row.errors.append(
                f"source must be at most {MAX_SOURCE_LENGTH} characters"
            )
        elif row.source != file_source:
            row.errors.append("source must be identical for every row in the file")

        row.source_row_reference = (raw_row.get("source_row_reference") or "").strip()
        if not row.source_row_reference:
            row.errors.append("source_row_reference is required")
        elif len(row.source_row_reference) > MAX_SOURCE_ROW_REFERENCE_LENGTH:
            row.errors.append(
                "source_row_reference must be at most "
                f"{MAX_SOURCE_ROW_REFERENCE_LENGTH} characters"
            )

        row.row_type = (raw_row.get("row_type") or "").strip()
        if not row.row_type:
            row.errors.append("row_type is required")
        elif row.row_type not in ROW_TYPES:
            row.errors.append(
                "row_type must be 'opening_receivable' or 'opening_credit'"
            )

        row.customer_ref = (raw_row.get("customer_ref") or "").strip()
        if not row.customer_ref:
            row.errors.append("customer_ref is required")
        else:
            customer_id, customer_error = resolve_customer(row.customer_ref)
            row.customer_id = customer_id
            if customer_error:
                row.errors.append(customer_error)

        effective_date, effective_error = parse_iso_date(
            raw_row.get("effective_date"), "effective_date"
        )
        row.effective_date = effective_date
        if effective_error:
            row.errors.append(effective_error)

        amount_minor, amount_error = parse_amount_to_paise(raw_row.get("amount"))
        row.amount_minor = amount_minor
        if amount_error:
            row.errors.append(amount_error)

        is_receivable = row.row_type == ROW_TYPE_RECEIVABLE
        issue_value = raw_row.get("original_issue_date")
        due_value = raw_row.get("original_due_date")
        if row.row_type in ROW_TYPES:
            if is_receivable:
                issue_date, issue_error = parse_iso_date(
                    issue_value, "original_issue_date"
                )
                due_date, due_error = parse_iso_date(due_value, "original_due_date")
                row.original_issue_date = issue_date
                row.original_due_date = due_date
                for message in (issue_error, due_error):
                    if message:
                        row.errors.append(message)
            else:
                if (issue_value or "").strip():
                    row.errors.append(
                        "original_issue_date must be blank for opening credits"
                    )
                if (due_value or "").strip():
                    row.errors.append(
                        "original_due_date must be blank for opening credits"
                    )

        if (
            row.original_issue_date is not None
            and row.effective_date is not None
            and row.original_issue_date > row.effective_date
        ):
            row.errors.append("original_issue_date must not be after effective_date")
        if (
            row.original_issue_date is not None
            and row.original_due_date is not None
            and row.original_due_date < row.original_issue_date
        ):
            row.errors.append(
                "original_due_date must not be before original_issue_date"
            )

        row.original_invoice_number = (
            raw_row.get("original_invoice_number") or ""
        ).strip() or None
        row.description = (raw_row.get("description") or "").strip() or None

        if row.errors:
            row.status = STATUS_INVALID
        else:
            row.canonical_hash = canonical_hash(row)
        normalized.append(row)
    return normalized


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------

def classify_rows(
    rows: list[NormalizedRow],
    committed_by_reference: dict[str, str],
) -> None:
    """Classify valid rows as eligible, duplicate, or conflict.

    `committed_by_reference` maps a source-row reference to the canonical hash
    of the committed row for the same workspace and source.

    * inside one uploaded file, a source-row reference that occurs more than
      once forms a conflict group: every row in that group is a `conflict`,
      even when the payloads are identical, so no row in the group can be
      eligible for commit;
    * a row whose reference is already committed with the same canonical
      payload is a `duplicate`;
    * a row whose reference is already committed with a different canonical
      payload is a `conflict`.
    """
    groups: dict[str, list[NormalizedRow]] = {}
    for row in rows:
        if not row.source_row_reference:
            continue
        groups.setdefault(row.source_row_reference, []).append(row)

    for reference, group in groups.items():
        committed_hash = committed_by_reference.get(reference)
        repeated = len(group) > 1

        for row in group:
            if row.status == STATUS_INVALID:
                if repeated:
                    row.errors.append(
                        "conflict: repeated source-row reference within this file"
                    )
                continue

            if repeated:
                # A repeated reference inside one file is ambiguous, so every
                # row in the group is a conflict and none may be eligible.
                row.status = STATUS_CONFLICT
                if committed_hash is not None and committed_hash == row.canonical_hash:
                    row.errors.append(
                        "conflict: repeated source-row reference within this file "
                        "(the reference is already committed)"
                    )
                else:
                    row.errors.append(
                        "conflict: repeated source-row reference within this file"
                    )
                continue

            if committed_hash is None:
                continue
            if committed_hash == row.canonical_hash:
                row.status = STATUS_DUPLICATE
                row.errors.append(
                    "duplicate: identical payload for a committed source-row reference"
                )
            else:
                row.status = STATUS_CONFLICT
                row.errors.append(
                    "conflict: changed payload for a committed source-row reference"
                )
