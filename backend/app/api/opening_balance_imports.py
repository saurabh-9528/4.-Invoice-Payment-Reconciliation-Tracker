"""Opening-balance CSV preview and commit API (T3.10-P, T3.10-C).

Endpoints:
    POST /v1/workspaces/{workspace_id}/opening-balance-imports
    GET  /v1/workspaces/{workspace_id}/opening-balance-imports/{batch_id}
    GET  /v1/workspaces/{workspace_id}/opening-balance-imports/{batch_id}/error-csv
    POST /v1/workspaces/{workspace_id}/opening-balance-imports/{batch_id}/commit

Auth: HttpOnly session cookie + route-scoped workspace authorization.
Writes: trusted-origin CSRF check + RECONCILIATION_WRITE permission
(Owner and Accountant; Staff and Auditor are rejected).

The preview follows the DEC-06 Option A contract in `docs/13` §8.6 and the
schema at Alembic head `t310a1b2c3d4e`:

* one file represents exactly one logical `source`;
* `effective_date` is required for both row types, and original invoice dates
  are kept separately (`original_issue_date <= effective_date`,
  `original_due_date >= original_issue_date`; a due date after the effective
  date is allowed);
* every row keeps its source values and row-level validation errors;
* identical file replay, committed duplicates, changed-payload conflicts and
  duplicate source-row references inside one file are classified;
* preview persists only a draft import batch and its rows. It creates no
  invoice, receipt, allocation, balance change, or audit event.

Commit (T3.10-C) turns the eligible rows of a preview batch into financial
records in one transaction:

* an opening receivable becomes an issued synthetic opening invoice that
  keeps the original invoice dates, carries a separate `OB-...` identifier,
  and never advances the regular invoice sequence;
* an opening credit becomes an unapplied `opening_balance` receipt dated on
  the row's effective date;
* the batch, its rows, the financial records, the row links, one financial
  audit event per committed record, and the idempotency result are written
  atomically.

All money is integer paise (INR).
"""

import csv as _csv_module
import hashlib
import json
import uuid
from datetime import date, datetime, timezone
from io import StringIO as _StringIO

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Header,
    HTTPException,
    Request,
    UploadFile,
    status,
)
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import WorkspaceContext, require_permission, verify_trusted_origin
from app.core import idempotency
from app.core.permissions import Permission
from app.domain.audit import record_audit_event
from app.domain.billing import financial_year_for_date
from app.domain.opening_balance_import import (
    CANONICAL_FIELDS,
    ROW_TYPE_CREDIT,
    ROW_TYPE_RECEIVABLE,
    STATUS_COMMITTED,
    STATUS_CONFLICT,
    STATUS_DUPLICATE,
    STATUS_ELIGIBLE,
    STATUS_INVALID,
    canonical_payload_from_record,
    classify_rows,
    normalize_rows,
    validate_mapping,
)
from app.domain.periods import guard_periods, lock_financial_workspace
from app.models.core import Customer, IdempotencyKey, Invoice, InvoiceLine, Receipt
from app.models.opening_balance_import_rows import OpeningBalanceImportRow
from app.models.opening_balance_imports import OpeningBalanceImport

router = APIRouter(
    prefix="/v1/workspaces/{workspace_id}/opening-balance-imports",
    tags=["opening-balance-imports"],
)


# ---------------------------------------------------------------------------
# Request / response schemas
# ---------------------------------------------------------------------------

class OpeningBalanceRowOut(BaseModel):
    row_index: int
    status: str
    source: str
    source_row_reference: str | None = None
    row_type: str | None = None
    customer_ref: str | None = None
    customer_id: uuid.UUID | None = None
    effective_date: date | None = None
    amount_minor: int | None = None
    amount_inr: str | None = None
    original_issue_date: date | None = None
    original_due_date: date | None = None
    original_invoice_number: str | None = None
    description: str | None = None
    errors: list[str] = Field(default_factory=list)
    invoice_id: uuid.UUID | None = None
    receipt_id: uuid.UUID | None = None


class OpeningBalanceBatchOut(BaseModel):
    batch_id: uuid.UUID
    status: str
    source: str
    filename: str
    file_sha256: str
    uploaded_by: uuid.UUID
    created_at: datetime
    updated_at: datetime
    total_rows: int
    eligible_rows: int
    imported_rows: int
    duplicate_rows: int
    conflict_rows: int
    error_rows: int
    header: list[str] = Field(default_factory=list)
    column_mapping: dict[str, str] = Field(default_factory=dict)
    rows: list[OpeningBalanceRowOut] = Field(default_factory=list)
    replayed: bool = False


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _read_csv(file_content: bytes) -> tuple[list[str], list[dict[str, str]]]:
    """Decode the uploaded CSV and return (header, raw data rows)."""
    try:
        text = file_content.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Upload a valid UTF-8 CSV file.",
        ) from error
    try:
        parsed = list(_csv_module.reader(_StringIO(text)))
    except _csv_module.Error as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Upload a valid UTF-8 CSV file.",
        ) from error
    if not parsed:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Upload a CSV file with a header row.",
        )
    header = [column.strip() for column in parsed[0]]
    raw_rows: list[dict[str, str]] = []
    for raw_row in parsed[1:]:
        if not any((cell or "").strip() for cell in raw_row):
            continue
        raw_rows.append({column: (raw_row[idx] if idx < len(raw_row) else "") for idx, column in enumerate(header)})
    return header, raw_rows


def _extract_mapped_values(
    raw_rows: list[dict[str, str]],
    header: list[str],
    mapping: dict[str, str],
) -> list[dict[str, str]]:
    """Project uploaded rows onto the canonical field names."""
    column_indexes: dict[str, int] = {}
    for canonical, column in mapping.items():
        column = (column or "").strip()
        if not column:
            continue
        try:
            column_indexes[canonical] = header.index(column)
        except ValueError:
            continue

    projected: list[dict[str, str]] = []
    for raw_row in raw_rows:
        values: dict[str, str] = {}
        for canonical in CANONICAL_FIELDS:
            index = column_indexes.get(canonical)
            if index is None:
                values[canonical] = ""
                continue
            value = raw_row.get(header[index], "")
            values[canonical] = value if isinstance(value, str) else str(value)
        projected.append(values)
    return projected


def _resolve_file_source(projected_rows: list[dict[str, str]]) -> str:
    """Derive the single logical source represented by the uploaded file."""
    sources = {
        (row.get("source") or "").strip()
        for row in projected_rows
        if (row.get("source") or "").strip()
    }
    if not sources:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="'source' is required: every row must carry the same source.",
        )
    if len(sources) > 1:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="One file must represent exactly one logical source.",
        )
    source = sources.pop()
    if len(source) > 64:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="'source' must be at most 64 characters.",
        )
    return source


class _CustomerResolver:
    """Resolve customer references inside the active workspace only."""

    def __init__(self, db: Session, workspace_id: uuid.UUID) -> None:
        self._db = db
        self._workspace_id = workspace_id
        self._by_id: dict[str, uuid.UUID | None] = {}
        self._by_email: dict[str, list[uuid.UUID]] = {}

    def resolve(self, reference: str) -> tuple[uuid.UUID | None, str | None]:
        raw = (reference or "").strip()
        if not raw:
            return None, "customer_ref is required"
        try:
            candidate = uuid.UUID(raw)
        except (ValueError, AttributeError, TypeError):
            candidate = None

        if candidate is not None:
            key = str(candidate)
            if key not in self._by_id:
                self._by_id[key] = self._db.scalar(
                    select(Customer.id).where(
                        Customer.workspace_id == self._workspace_id,
                        Customer.id == candidate,
                    )
                )
            found = self._by_id[key]
            if found is None:
                return None, "customer not found in workspace"
            return found, None

        email_key = raw.lower()
        if email_key not in self._by_email:
            self._by_email[email_key] = list(
                self._db.scalars(
                    select(Customer.id).where(
                        Customer.workspace_id == self._workspace_id,
                        func.lower(Customer.email) == email_key,
                    )
                ).all()
            )
        matches = self._by_email[email_key]
        if not matches:
            return None, "customer not found in workspace"
        if len(matches) > 1:
            return None, "customer_ref is ambiguous; use the customer UUID"
        return matches[0], None


def _committed_reference_hashes(
    db: Session, workspace_id: uuid.UUID, source: str
) -> dict[str, str]:
    """Map committed source-row references to their canonical payload hash."""
    rows = db.execute(
        select(
            OpeningBalanceImportRow.source_row_reference,
            OpeningBalanceImportRow.canonical_payload_hash,
        ).where(
            OpeningBalanceImportRow.workspace_id == workspace_id,
            OpeningBalanceImportRow.source == source,
            OpeningBalanceImportRow.status == STATUS_COMMITTED,
            OpeningBalanceImportRow.source_row_reference.is_not(None),
        )
    ).all()
    return {
        reference: payload_hash
        for reference, payload_hash in rows
        if reference is not None and payload_hash is not None
    }


def _row_out(row: OpeningBalanceImportRow) -> OpeningBalanceRowOut:
    raw_values = row.raw_values or {}
    amount_inr = (
        f"{row.amount_minor // 100}.{row.amount_minor % 100:02d}"
        if row.amount_minor is not None
        else None
    )
    return OpeningBalanceRowOut(
        row_index=row.row_index,
        status=row.status,
        source=row.source,
        source_row_reference=row.source_row_reference,
        row_type=row.row_type,
        customer_ref=raw_values.get("customer_ref") or None,
        customer_id=row.customer_id,
        effective_date=row.effective_date,
        amount_minor=row.amount_minor,
        amount_inr=amount_inr,
        original_issue_date=row.original_issue_date,
        original_due_date=row.original_due_date,
        original_invoice_number=row.original_invoice_number,
        description=row.description,
        errors=list(row.validation_errors or []),
        invoice_id=row.invoice_id,
        receipt_id=row.receipt_id,
    )


def _batch_out(
    batch: OpeningBalanceImport,
    rows: list[OpeningBalanceImportRow],
    *,
    header: list[str] | None = None,
    column_mapping: dict[str, str] | None = None,
    replayed: bool = False,
) -> OpeningBalanceBatchOut:
    counts = {
        STATUS_ELIGIBLE: 0,
        STATUS_INVALID: 0,
        STATUS_DUPLICATE: 0,
        STATUS_CONFLICT: 0,
        STATUS_COMMITTED: 0,
    }
    for row in rows:
        counts[row.status] = counts.get(row.status, 0) + 1
    return OpeningBalanceBatchOut(
        batch_id=batch.id,
        status=batch.status,
        source=batch.source,
        filename=batch.filename,
        file_sha256=batch.file_sha256,
        uploaded_by=batch.uploaded_by,
        created_at=batch.created_at,
        updated_at=batch.updated_at,
        total_rows=batch.total_rows or len(rows),
        eligible_rows=counts.get(STATUS_ELIGIBLE, 0),
        imported_rows=batch.imported_rows or 0,
        duplicate_rows=counts.get(STATUS_DUPLICATE, 0),
        conflict_rows=counts.get(STATUS_CONFLICT, 0),
        error_rows=counts.get(STATUS_INVALID, 0),
        header=header or [],
        column_mapping=column_mapping or {},
        rows=[_row_out(row) for row in rows],
        replayed=replayed,
    )


def _load_batch(
    db: Session, workspace_id: uuid.UUID, batch_id: uuid.UUID
) -> OpeningBalanceImport:
    batch = db.scalar(
        select(OpeningBalanceImport).where(
            OpeningBalanceImport.id == batch_id,
            OpeningBalanceImport.workspace_id == workspace_id,
        )
    )
    if not batch:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Opening-balance import batch not found in workspace.",
        )
    return batch


def _load_rows(
    db: Session, batch_id: uuid.UUID
) -> list[OpeningBalanceImportRow]:
    return list(
        db.scalars(
            select(OpeningBalanceImportRow)
            .where(OpeningBalanceImportRow.batch_id == batch_id)
            .order_by(OpeningBalanceImportRow.row_index)
        ).all()
    )


# ---------------------------------------------------------------------------
# POST /opening-balance-imports — preview
# ---------------------------------------------------------------------------

@router.post(
    "",
    response_model=OpeningBalanceBatchOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(verify_trusted_origin)],
)
def preview_opening_balance_import(
    request: Request,
    file: UploadFile = File(...),
    column_mapping: str = Form(...),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: WorkspaceContext = Depends(
        require_permission(Permission.RECONCILIATION_WRITE)
    ),
    db: Session = Depends(get_db),
):
    """Upload an opening-balance CSV and return a classified preview.

    The upload is parsed with the explicit column mapping, validated, and
    classified. A draft import batch and its rows are persisted for review.
    No invoice, receipt, allocation, balance change, or audit event is
    created by this endpoint.
    """
    file_content = file.file.read()
    file_sha256 = hashlib.sha256(file_content).hexdigest()
    route = str(request.url)
    request_payload = {
        "file_sha256": file_sha256,
        "column_mapping": column_mapping,
    }
    hit, cached_status, cached_body = idempotency.check_idempotency(
        db,
        workspace_id=ctx.workspace.id,
        route=route,
        key=idempotency_key,
        request_payload=request_payload,
    )
    cached = idempotency.idempotent_response(hit, cached_status, cached_body)
    if cached is not None:
        return cached

    try:
        mapping = json.loads(column_mapping)
    except json.JSONDecodeError as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="column_mapping is not valid JSON.",
        ) from error
    if not isinstance(mapping, dict) or any(
        not isinstance(value, str) for value in mapping.values()
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="column_mapping must map canonical fields to CSV column names.",
        )

    header, raw_rows = _read_csv(file_content)
    mapping_errors = validate_mapping(mapping, header)
    if mapping_errors:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="; ".join(mapping_errors),
        )
    if not raw_rows:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Upload a CSV file with at least one data row.",
        )

    projected_rows = _extract_mapped_values(raw_rows, header, mapping)
    file_source = _resolve_file_source(projected_rows)

    # Identical file replay: return the existing draft or committed batch.
    existing_batch = db.scalar(
        select(OpeningBalanceImport).where(
            OpeningBalanceImport.workspace_id == ctx.workspace.id,
            OpeningBalanceImport.source == file_source,
            OpeningBalanceImport.file_sha256 == file_sha256,
        )
    )
    if existing_batch:
        existing_rows = _load_rows(db, existing_batch.id)
        body = _batch_out(
            existing_batch,
            existing_rows,
            header=header,
            column_mapping=mapping,
            replayed=True,
        ).model_dump(mode="json")
        return JSONResponse(status_code=status.HTTP_200_OK, content=body)

    resolver = _CustomerResolver(db, ctx.workspace.id)
    rows = normalize_rows(
        projected_rows,
        file_source=file_source,
        resolve_customer=resolver.resolve,
    )
    classify_rows(rows, _committed_reference_hashes(db, ctx.workspace.id, file_source))

    batch = OpeningBalanceImport(
        workspace_id=ctx.workspace.id,
        source=file_source,
        filename=file.filename or "opening-balances.csv",
        file_sha256=file_sha256,
        storage_key=(
            f"workspaces/{ctx.workspace.id}/opening-balance-imports/{uuid.uuid4()}.csv"
        ),
        uploaded_by=ctx.user.id,
        status="preview",
        total_rows=len(rows),
        eligible_rows=sum(1 for row in rows if row.status == STATUS_ELIGIBLE),
        imported_rows=0,
        duplicate_rows=sum(1 for row in rows if row.status == STATUS_DUPLICATE),
        conflict_rows=sum(1 for row in rows if row.status == STATUS_CONFLICT),
        error_rows=sum(1 for row in rows if row.status == STATUS_INVALID),
    )
    db.add(batch)
    db.flush()

    for row in rows:
        db.add(
            OpeningBalanceImportRow(
                workspace_id=ctx.workspace.id,
                batch_id=batch.id,
                row_index=row.row_index,
                source=file_source,
                source_row_reference=row.source_row_reference,
                row_type=row.row_type,
                customer_id=row.customer_id,
                effective_date=row.effective_date,
                amount_minor=row.amount_minor,
                original_issue_date=row.original_issue_date,
                original_due_date=row.original_due_date,
                original_invoice_number=row.original_invoice_number,
                description=row.description,
                canonical_payload_hash=row.canonical_hash,
                status=row.status,
                validation_errors=row.errors or None,
                raw_values=row.raw_values,
            )
        )

    db.flush()
    stored_rows = _load_rows(db, batch.id)
    body = _batch_out(
        batch,
        stored_rows,
        header=header,
        column_mapping=mapping,
    ).model_dump(mode="json")

    idempotency.upsert_idempotency(
        db,
        workspace_id=ctx.workspace.id,
        route=route,
        key=idempotency_key,
        request_payload=request_payload,
        response_status=status.HTTP_201_CREATED,
        response_body=body,
    )

    db.commit()
    return OpeningBalanceBatchOut.model_validate(body)


# ---------------------------------------------------------------------------
# GET /opening-balance-imports/{batch_id} — batch detail
# ---------------------------------------------------------------------------

@router.get("/{batch_id}", response_model=OpeningBalanceBatchOut)
def get_opening_balance_import(
    batch_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(
        require_permission(Permission.RECONCILIATION_WRITE)
    ),
    db: Session = Depends(get_db),
):
    """Return the batch and its classified rows for review."""
    batch = _load_batch(db, ctx.workspace.id, batch_id)
    rows = _load_rows(db, batch.id)
    return _batch_out(batch, rows)


# ---------------------------------------------------------------------------
# GET /opening-balance-imports/{batch_id}/error-csv — downloadable error CSV
# ---------------------------------------------------------------------------

@router.get("/{batch_id}/error-csv")
def download_opening_balance_error_csv(
    batch_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(
        require_permission(Permission.RECONCILIATION_WRITE)
    ),
    db: Session = Depends(get_db),
):
    """Download the rows of a batch that cannot be committed.

    The CSV contains every row that is not eligible to commit (invalid,
    duplicate, or conflicting) with its row-level reasons.
    """
    batch = _load_batch(db, ctx.workspace.id, batch_id)
    rows = _load_rows(db, batch.id)

    buffer = _StringIO()
    writer = _csv_module.writer(buffer)
    writer.writerow(
        [
            "row_index",
            "status",
            "source",
            "source_row_reference",
            "row_type",
            "customer_ref",
            "effective_date",
            "amount_minor",
            "original_issue_date",
            "original_due_date",
            "original_invoice_number",
            "description",
            "errors",
        ]
    )
    for row in rows:
        if row.status == STATUS_ELIGIBLE:
            continue
        raw_values = row.raw_values or {}
        writer.writerow(
            [
                row.row_index,
                row.status,
                row.source,
                row.source_row_reference or "",
                row.row_type or "",
                raw_values.get("customer_ref") or "",
                row.effective_date.isoformat() if row.effective_date else "",
                row.amount_minor if row.amount_minor is not None else "",
                row.original_issue_date.isoformat() if row.original_issue_date else "",
                row.original_due_date.isoformat() if row.original_due_date else "",
                row.original_invoice_number or "",
                row.description or "",
                "; ".join(row.validation_errors or []),
            ]
        )

    return StreamingResponse(
        iter([buffer.getvalue()]),
        media_type="text/csv",
        headers={
            "Content-Disposition": (
                f'attachment; filename="opening-balance-{batch_id}-errors.csv"'
            )
        },
    )


# ---------------------------------------------------------------------------
# POST /opening-balance-imports/{batch_id}/commit — commit (T3.10-C)
# ---------------------------------------------------------------------------

# The idempotency scope of the commit route is the route template, not the
# concrete URL, so reusing one key for a different batch is rejected as a
# changed payload instead of silently creating a second idempotency record.
_COMMIT_ROUTE_TEMPLATE = (
    "/v1/workspaces/{workspace_id}/opening-balance-imports/{batch_id}/commit"
)


class OpeningBalanceCommitRowOut(BaseModel):
    row_index: int
    status: str
    row_type: str | None = None
    source_row_reference: str | None = None
    customer_id: uuid.UUID | None = None
    effective_date: date | None = None
    amount_minor: int | None = None
    invoice_id: uuid.UUID | None = None
    receipt_id: uuid.UUID | None = None
    errors: list[str] = Field(default_factory=list)


class OpeningBalanceCommitOut(BaseModel):
    batch_id: uuid.UUID
    status: str
    source: str
    total_rows: int
    committed_rows: int
    duplicate_rows: int
    conflict_rows: int
    error_rows: int
    invoice_ids: list[uuid.UUID] = Field(default_factory=list)
    receipt_ids: list[uuid.UUID] = Field(default_factory=list)
    rows: list[OpeningBalanceCommitRowOut] = Field(default_factory=list)
    replayed: bool = False


def _commit_row_out(row: OpeningBalanceImportRow) -> OpeningBalanceCommitRowOut:
    return OpeningBalanceCommitRowOut(
        row_index=row.row_index,
        status=row.status,
        row_type=row.row_type,
        source_row_reference=row.source_row_reference,
        customer_id=row.customer_id,
        effective_date=row.effective_date,
        amount_minor=row.amount_minor,
        invoice_id=row.invoice_id,
        receipt_id=row.receipt_id,
        errors=list(row.validation_errors or []),
    )


def _commit_summary(
    batch: OpeningBalanceImport,
    rows: list[OpeningBalanceImportRow],
    *,
    replayed: bool = False,
) -> OpeningBalanceCommitOut:
    counts: dict[str, int] = {
        STATUS_COMMITTED: 0,
        STATUS_DUPLICATE: 0,
        STATUS_CONFLICT: 0,
        STATUS_INVALID: 0,
    }
    invoice_ids: list[uuid.UUID] = []
    receipt_ids: list[uuid.UUID] = []
    for row in rows:
        counts[row.status] = counts.get(row.status, 0) + 1
        if row.invoice_id is not None:
            invoice_ids.append(row.invoice_id)
        if row.receipt_id is not None:
            receipt_ids.append(row.receipt_id)
    return OpeningBalanceCommitOut(
        batch_id=batch.id,
        status=batch.status,
        source=batch.source,
        total_rows=batch.total_rows or len(rows),
        committed_rows=counts.get(STATUS_COMMITTED, 0),
        duplicate_rows=counts.get(STATUS_DUPLICATE, 0),
        conflict_rows=counts.get(STATUS_CONFLICT, 0),
        error_rows=counts.get(STATUS_INVALID, 0),
        invoice_ids=invoice_ids,
        receipt_ids=receipt_ids,
        rows=[_commit_row_out(row) for row in rows],
        replayed=replayed,
    )


def _opening_invoice_number(batch: OpeningBalanceImport, row: OpeningBalanceImportRow) -> str:
    """Return the separate OB identifier of a synthetic opening invoice.

    The identifier is derived from the batch and row so it never collides
    with the regular `PREFIX-FY-SEQ` invoice sequence, which is left
    unchanged by an opening-balance commit.
    """
    return f"OB-{batch.id.hex[:12].upper()}-{row.row_index:04d}"


def _opening_line_description(row: OpeningBalanceImportRow) -> str:
    parts: list[str] = []
    if row.description:
        parts.append(row.description)
    if row.original_invoice_number:
        parts.append(f"source invoice {row.original_invoice_number}")
    return "; ".join(parts) or "Opening balance"


@router.post(
    "/{batch_id}/commit",
    response_model=OpeningBalanceCommitOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(verify_trusted_origin)],
)
def commit_opening_balance_import(
    batch_id: uuid.UUID,
    request: Request,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: WorkspaceContext = Depends(
        require_permission(Permission.RECONCILIATION_WRITE)
    ),
    db: Session = Depends(get_db),
):
    """Commit a previewed opening-balance batch into financial records.

    The batch is locked and re-checked at commit time: source-row identity
    against rows committed by other imports, customer eligibility, and the
    closed-period status of every effective date. Rows that became duplicates
    or conflicts after the preview are skipped or rejected without creating a
    financial record or a financial audit event.

    Eligible receivables become issued synthetic opening invoices that keep
    the original invoice dates and use a separate `OB-...` identifier; the
    regular invoice sequence is not advanced. Eligible credits become
    unapplied `opening_balance` receipts dated on the effective date.

    The financial records, the row links, the batch counts, one financial
    audit event per committed record, and the idempotency result are written
    in a single transaction. Any failure rolls all of them back together and
    leaves the draft batch retryable.
    """
    route = _COMMIT_ROUTE_TEMPLATE
    request_payload = {"batch_id": str(batch_id)}

    # Lock the workspace row first (unified lock order step 1).
    ws = lock_financial_workspace(db, ctx.workspace.id)

    hit, cached_status, cached_body = idempotency.check_idempotency(
        db,
        workspace_id=ctx.workspace.id,
        route=route,
        key=idempotency_key,
        request_payload=request_payload,
    )
    cached = idempotency.idempotent_response(hit, cached_status, cached_body)
    if cached is not None:
        return cached

    batch = db.scalar(
        select(OpeningBalanceImport)
        .where(
            OpeningBalanceImport.id == batch_id,
            OpeningBalanceImport.workspace_id == ctx.workspace.id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not batch:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Opening-balance import batch not found in workspace.",
        )

    rows = list(
        db.scalars(
            select(OpeningBalanceImportRow)
            .where(
                OpeningBalanceImportRow.batch_id == batch.id,
                OpeningBalanceImportRow.workspace_id == ctx.workspace.id,
            )
            .order_by(OpeningBalanceImportRow.row_index)
            .with_for_update()
        ).all()
    )

    if batch.status == "committed":
        # Identical committed file replay: a no-op with zero new financial
        # records and zero new financial audit events.
        body = _commit_summary(batch, rows, replayed=True).model_dump(mode="json")
        idempotency.upsert_idempotency(
            db,
            workspace_id=ctx.workspace.id,
            route=route,
            key=idempotency_key,
            request_payload=request_payload,
            response_status=status.HTTP_200_OK,
            response_body=body,
        )
        db.commit()
        return JSONResponse(status_code=status.HTTP_200_OK, content=body)
    if batch.status != "preview":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Opening-balance import batch is '{batch.status}' and cannot be committed.",
        )

    # ------------------------------------------------------------------
    # Commit-time re-checks. Nothing is written until every check passes.
    # ------------------------------------------------------------------
    planned_status: dict[uuid.UUID, str] = {}
    planned_errors: dict[uuid.UUID, list[str]] = {}

    def _plan(row: OpeningBalanceImportRow, new_status: str, message: str) -> None:
        planned_status[row.id] = new_status
        planned_errors[row.id] = list(row.validation_errors or []) + [message]

    # 1. Source-row identity against rows committed by another import.
    committed_rows = db.scalars(
        select(OpeningBalanceImportRow).where(
            OpeningBalanceImportRow.workspace_id == ctx.workspace.id,
            OpeningBalanceImportRow.source == batch.source,
            OpeningBalanceImportRow.status == STATUS_COMMITTED,
            OpeningBalanceImportRow.source_row_reference.is_not(None),
            OpeningBalanceImportRow.batch_id != batch.id,
        )
    ).all()
    committed_by_reference = {
        row.source_row_reference: row
        for row in committed_rows
        if row.source_row_reference
    }

    eligible_rows = [row for row in rows if row.status == STATUS_ELIGIBLE]

    # 2. A source-row reference may not repeat inside the committed set.
    reference_counts: dict[str, int] = {}
    for row in eligible_rows:
        reference = row.source_row_reference
        if reference:
            reference_counts[reference] = reference_counts.get(reference, 0) + 1
    repeated_references = {
        reference for reference, count in reference_counts.items() if count > 1
    }
    for row in eligible_rows:
        if row.source_row_reference in repeated_references:
            _plan(
                row,
                STATUS_CONFLICT,
                "conflict: repeated source-row reference within this file",
            )

    # 3. Compare each remaining row with the row already committed for the
    #    same source-row reference (canonical values, not only the hash).
    for row in eligible_rows:
        if row.id in planned_status:
            continue
        reference = row.source_row_reference
        if not reference:
            continue
        committed_row = committed_by_reference.get(reference)
        if committed_row is None:
            continue
        if canonical_payload_from_record(row) == canonical_payload_from_record(
            committed_row
        ):
            _plan(
                row,
                STATUS_DUPLICATE,
                "duplicate: identical payload for a committed source-row reference",
            )
        else:
            _plan(
                row,
                STATUS_CONFLICT,
                "conflict: changed payload for a committed source-row reference",
            )

    # 4. Customer eligibility: an opening row needs an active customer of the
    #    active workspace.
    customer_ids = {
        row.customer_id for row in eligible_rows if row.customer_id is not None
    }
    customers: dict[uuid.UUID, Customer] = {}
    if customer_ids:
        customers = {
            customer.id: customer
            for customer in db.scalars(
                select(Customer).where(
                    Customer.workspace_id == ctx.workspace.id,
                    Customer.id.in_(customer_ids),
                )
            ).all()
        }
    ineligible_rows = [
        row
        for row in eligible_rows
        if row.customer_id is None
        or row.customer_id not in customers
        or customers[row.customer_id].is_archived
    ]
    if ineligible_rows:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "CUSTOMER_NOT_ELIGIBLE",
                "message": (
                    "Every row to commit must belong to an active customer of this "
                    "workspace. No rows were committed."
                ),
                "rows": [row.row_index for row in ineligible_rows],
            },
        )

    to_commit = [
        row for row in eligible_rows if row.id not in planned_status
    ]

    # 5. Effective-date period guard. A closed period rejects the whole
    #    commit with zero financial records and zero financial audit events.
    guard_periods(
        db,
        ctx,
        ws,
        "opening_balance.committed",
        [row.effective_date for row in to_commit],
    )

    # Reserve the idempotency key BEFORE the financial write so concurrent
    # same-key requests serialize.
    if idempotency_key is not None:
        won_race = idempotency.reserve_idempotency_key(
            db,
            workspace_id=ctx.workspace.id,
            route=route,
            key=idempotency_key,
            request_payload=request_payload,
        )
        if not won_race:
            existing = db.scalar(
                select(IdempotencyKey).where(
                    IdempotencyKey.workspace_id == ctx.workspace.id,
                    IdempotencyKey.route == route,
                    IdempotencyKey.key == idempotency_key,
                    IdempotencyKey.expires_at > datetime.now(timezone.utc),
                )
            )
            if existing:
                return JSONResponse(
                    content=existing.response_body,
                    status_code=existing.response_status,
                )

    supplier_snapshot = {
        "name": ws.name,
        "base_currency": ws.base_currency,
        "timezone": ws.timezone,
        "billing_address": ws.billing_address,
    }

    for row in to_commit:
        customer = customers[row.customer_id]
        if row.row_type == ROW_TYPE_RECEIVABLE:
            if (
                row.original_issue_date is None
                or row.original_due_date is None
                or row.amount_minor is None
                or row.effective_date is None
            ):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=(
                        f"Row {row.row_index} no longer carries the original invoice "
                        "dates and amount required to create an opening invoice."
                    ),
                )
            invoice = Invoice(
                workspace_id=ws.id,
                customer_id=customer.id,
                invoice_number=_opening_invoice_number(batch, row),
                financial_year=financial_year_for_date(row.original_issue_date),
                lifecycle_status="issued",
                payment_status="unpaid",
                issue_date=row.original_issue_date,
                due_date=row.original_due_date,
                currency_code="INR",
                subtotal_minor=row.amount_minor,
                tax_total_minor=0,
                total_minor=row.amount_minor,
                supplier_snapshot=supplier_snapshot,
                customer_snapshot={
                    "id": str(customer.id),
                    "name": customer.name,
                    "email": customer.email,
                    "phone": customer.phone,
                    "billing_address": customer.billing_address,
                },
                is_opening_balance=True,
                opening_balance_effective_date=row.effective_date,
                version=1,
            )
            db.add(invoice)
            db.flush()
            db.add(
                InvoiceLine(
                    workspace_id=ws.id,
                    invoice_id=invoice.id,
                    line_order=1,
                    description=_opening_line_description(row),
                    quantity_milli=1000,
                    unit_price_minor=row.amount_minor,
                    tax_rate_bps=0,
                    tax_amount_minor=0,
                    line_total_minor=row.amount_minor,
                )
            )
            row.invoice_id = invoice.id
            record_audit_event(
                db,
                workspace_id=ws.id,
                actor_id=ctx.user.id,
                actor_role=ctx.membership.role,
                action="opening_balance.invoice_committed",
                resource_type="invoice",
                resource_id=invoice.id,
                payload={
                    "batch_id": str(batch.id),
                    "row_id": str(row.id),
                    "row_index": row.row_index,
                    "row_type": row.row_type,
                    "source": batch.source,
                    "source_row_reference": row.source_row_reference,
                    "effective_date": row.effective_date.isoformat(),
                    "amount_minor": row.amount_minor,
                    "customer_id": str(customer.id),
                    "invoice_id": str(invoice.id),
                    "target_record_id": str(invoice.id),
                    "invoice_number": invoice.invoice_number,
                    "issue_date": invoice.issue_date.isoformat(),
                    "due_date": invoice.due_date.isoformat(),
                    "is_opening_balance": True,
                },
            )
        elif row.row_type == ROW_TYPE_CREDIT:
            if row.amount_minor is None or row.effective_date is None:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=(
                        f"Row {row.row_index} no longer carries the amount and "
                        "effective date required to create an opening receipt."
                    ),
                )
            receipt = Receipt(
                workspace_id=ws.id,
                customer_id=customer.id,
                source_type="opening_balance",
                receipt_date=row.effective_date,
                currency_code="INR",
                amount_minor=row.amount_minor,
                reference=row.source_row_reference,
                status="confirmed",
                version=1,
            )
            db.add(receipt)
            db.flush()
            row.receipt_id = receipt.id
            record_audit_event(
                db,
                workspace_id=ws.id,
                actor_id=ctx.user.id,
                actor_role=ctx.membership.role,
                action="opening_balance.receipt_committed",
                resource_type="receipt",
                resource_id=receipt.id,
                payload={
                    "batch_id": str(batch.id),
                    "row_id": str(row.id),
                    "row_index": row.row_index,
                    "row_type": row.row_type,
                    "source": batch.source,
                    "source_row_reference": row.source_row_reference,
                    "effective_date": row.effective_date.isoformat(),
                    "amount_minor": row.amount_minor,
                    "customer_id": str(customer.id),
                    "receipt_id": str(receipt.id),
                    "target_record_id": str(receipt.id),
                    "receipt_date": receipt.receipt_date.isoformat(),
                    "is_opening_balance": True,
                },
            )
        else:  # pragma: no cover - guarded by the preview validation
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Row {row.row_index} has an unsupported row_type.",
            )

    # Apply the commit-time classifications and the committed status.
    for row in rows:
        new_status = planned_status.get(row.id)
        if new_status is not None:
            row.status = new_status
            row.validation_errors = planned_errors.get(row.id) or None
    for row in to_commit:
        row.status = STATUS_COMMITTED
        row.validation_errors = None

    counts = {
        STATUS_COMMITTED: 0,
        STATUS_DUPLICATE: 0,
        STATUS_CONFLICT: 0,
        STATUS_INVALID: 0,
    }
    for row in rows:
        counts[row.status] = counts.get(row.status, 0) + 1

    batch.status = "committed"
    batch.total_rows = len(rows)
    batch.eligible_rows = 0
    batch.imported_rows = counts.get(STATUS_COMMITTED, 0)
    batch.duplicate_rows = counts.get(STATUS_DUPLICATE, 0)
    batch.conflict_rows = counts.get(STATUS_CONFLICT, 0)
    batch.error_rows = counts.get(STATUS_INVALID, 0)

    try:
        db.flush()
    except IntegrityError as error:
        # The committed-row source identity is protected by a partial unique
        # index. Losing that race rolls the whole transaction back.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "OPENING_BALANCE_CONFLICT",
                "message": (
                    "Another opening-balance import committed the same source-row "
                    "reference first. No rows were committed."
                ),
            },
        ) from error
    body = _commit_summary(batch, rows).model_dump(mode="json")

    if idempotency_key is not None:
        idempotency.upsert_idempotency(
            db,
            workspace_id=ctx.workspace.id,
            route=route,
            key=idempotency_key,
            request_payload=request_payload,
            response_status=status.HTTP_201_CREATED,
            response_body=body,
        )

    db.commit()
    return OpeningBalanceCommitOut.model_validate(body)
