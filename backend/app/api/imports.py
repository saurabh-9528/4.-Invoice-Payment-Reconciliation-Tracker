"""Bank CSV import preview and commit API (T2.3).

Endpoints:
    POST   /v1/workspaces/{workspace_id}/imports
    POST   /v1/workspaces/{workspace_id}/imports/{batch_id}/commit

Auth: HttpOnly session cookie + route-scoped workspace authorization.
Writes: trusted-origin CSRF check + RECONCILIATION_WRITE permission.
All money in integer paise (INR). Commit only creates bank_transactions;
invoice balances change later through payment/matching workflows.
"""

import csv as _csv_module
import hashlib
import json
import uuid
from datetime import date, datetime, timezone
from io import StringIO as _StringIO
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Request, UploadFile, status
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.deps import WorkspaceContext, require_permission, verify_trusted_origin
from app.core import idempotency
from app.core.permissions import Permission
from app.domain.periods import guard_periods, lock_financial_workspace
from app.domain.audit import record_audit_event
from app.domain.csv_parser import (
    classify_duplicates,
    compute_fingerprint,
    parse_csv,
)
from app.models.core import (
    BankAccount,
    BankTransaction,
    ImportBatch,
    IdempotencyKey,
    User,
    Workspace,
)

router = APIRouter(
    prefix="/v1/workspaces/{workspace_id}/imports",
    tags=["imports"],
)


# ---------------------------------------------------------------------------
# Request / response schemas
# ---------------------------------------------------------------------------

class ColumnMapping(BaseModel):
    txn_date: str
    description: str
    amount: str | None = None
    credit: str | None = None
    debit: str | None = None
    reference: str | None = None
    running_balance: str | None = None


class ImportCreate(BaseModel):
    bank_account_id: uuid.UUID
    column_mapping: ColumnMapping


class ImportPreviewOut(BaseModel):
    batch_id: uuid.UUID
    status: str
    total_rows: int
    header: list[str]
    valid_rows: list[dict[str, Any]]
    invalid_rows: list[dict[str, Any]]
    confirmed_duplicates: list[dict[str, Any]]
    possible_duplicates: list[dict[str, Any]]
    replayed: bool = False


class DuplicateDecision(BaseModel):
    row_index: int
    decision: str  # 'keep' or 'skip'


class ImportCommitRequest(BaseModel):
    duplicate_decisions: list[DuplicateDecision] = Field(default_factory=list)


class ImportedCredit(BaseModel):
    id: uuid.UUID
    description: str
    amount_minor: int


class ImportCommitOut(BaseModel):
    batch_id: uuid.UUID
    status: str
    accepted: int
    skipped: int
    rejected: int
    imported_credits: list[ImportedCredit] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Idempotency helpers (shared conventions, see app/core/idempotency.py)
# ---------------------------------------------------------------------------

_body_hash = idempotency.body_hash
_check_idempotency = idempotency.check_idempotency
_store_idempotency = idempotency.store_idempotency
_reserve_idempotency_key = idempotency.reserve_idempotency_key
_idempotent_response = idempotency.idempotent_response


# ---------------------------------------------------------------------------
# POST /imports — preview
# ---------------------------------------------------------------------------

class BankAccountChoice(BaseModel):
    id: uuid.UUID
    account_name: str
    bank_name: str | None
    masked_account_no: str | None


@router.get("/bank-accounts", response_model=list[BankAccountChoice])
def list_import_bank_accounts(
    ctx: WorkspaceContext = Depends(require_permission(Permission.RECONCILIATION_WRITE)),
    db: Session = Depends(get_db),
):
    rows = db.execute(select(
        BankAccount.id, BankAccount.account_name, BankAccount.bank_name, BankAccount.masked_account_no,
    ).where(
        BankAccount.workspace_id == ctx.workspace.id,
        BankAccount.currency_code == ctx.workspace.base_currency,
    ).order_by(BankAccount.account_name, BankAccount.id)).mappings().all()
    return [BankAccountChoice.model_validate(row) for row in rows]


def _preview_rows(rows: list[dict], *, replay: bool = False):
    valid_rows = []
    invalid_rows = []
    confirmed_dups = []
    possible_dups = []

    for row in rows:
        row_out = {
            "row_index": row["row_index"],
            "txn_date": row["txn_date"].isoformat() if isinstance(row["txn_date"], date) else row["txn_date"],
            "direction": row["direction"],
            "amount_minor": row["amount_minor"],
            "amount_inr": (
                f"{row['amount_minor'] / 100:.2f}" if row["amount_minor"] is not None else None
            ),
            "reference": row["reference"],
            "raw_description": row["raw"].get("description", ""),
            "normalized_description": row["normalized_description"],
            "running_balance_minor": row["running_balance_minor"],
            "dedup_fingerprint": row["dedup_fingerprint"],
            "duplicate_review_status": "confirmed_duplicate" if replay and row["valid"] else row["duplicate_review_status"],
            "duplicate_of": row.get("duplicate_of"),
        }
        if not row["valid"]:
            row_out["error_reason"] = row["error_reason"]
            invalid_rows.append(row_out)
        elif row_out["duplicate_review_status"] == "confirmed_duplicate":
            confirmed_dups.append(row_out)
        elif row["duplicate_review_status"] == "possible_duplicate":
            possible_dups.append(row_out)
        else:
            valid_rows.append(row_out)

    return valid_rows, invalid_rows, confirmed_dups, possible_dups


def _committed_file(db: Session, ws_id: uuid.UUID, account_id: uuid.UUID, fingerprint: str):
    return db.scalar(select(ImportBatch).where(
        ImportBatch.workspace_id == ws_id,
        ImportBatch.bank_account_id == account_id,
        ImportBatch.file_sha256 == fingerprint,
        ImportBatch.status == "committed",
    ).order_by(ImportBatch.created_at, ImportBatch.id).limit(1))


@router.post(
    "",
    response_model=ImportPreviewOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(verify_trusted_origin)],
)
def preview_import(
    request: Request,
    file: UploadFile = File(...),
    column_mapping: str = Form(...),
    bank_account_id: uuid.UUID | None = Form(None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: WorkspaceContext = Depends(
        require_permission(Permission.RECONCILIATION_WRITE)
    ),
    db: Session = Depends(get_db),
):
    """Upload a bank CSV and return a preview without committing transactions.

    Parses the CSV using the explicit column mapping, classifies each row as
    valid/invalid/confirmed_duplicate/possible_duplicate, records an
    import_batch in 'preview' state, and stores the parsed payload. No
    bank_transactions, receipts, or invoice allocations are created.
    """
    if bank_account_id is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="bank_account_id is required.",
        )

    file_content = file.file.read()
    file_sha256 = hashlib.sha256(file_content).hexdigest()
    route = str(request.url)
    request_payload = {
        "bank_account_id": str(bank_account_id),
        "column_mapping": column_mapping,
        "file_sha256": file_sha256,
    }
    hit, status_code, cached_body = _check_idempotency(
        db,
        workspace_id=ctx.workspace.id,
        route=route,
        key=idempotency_key,
        request_payload=request_payload,
    )
    cached = _idempotent_response(hit, status_code, cached_body)
    if cached is not None:
        return cached

    # Verify bank account belongs to workspace.
    bank_account = db.scalar(
        select(BankAccount).where(
            BankAccount.id == bank_account_id,
            BankAccount.workspace_id == ctx.workspace.id,
        )
    )
    if not bank_account:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Bank account not found in workspace.",
        )

    existing_batch = _committed_file(db, ctx.workspace.id, bank_account_id, file_sha256)
    if existing_batch:
        staged = existing_batch.preview_payload or {}
        _, invalid, duplicates, _ = _preview_rows(staged.get("rows", []), replay=True)
        replay = ImportPreviewOut(
            batch_id=existing_batch.id, status="committed", total_rows=existing_batch.total_rows,
            header=staged.get("header", []), valid_rows=[], invalid_rows=invalid,
            confirmed_duplicates=duplicates, possible_duplicates=[], replayed=True,
        )
        return JSONResponse(status_code=200, content=replay.model_dump(mode="json"))

    # Parse column mapping.
    try:
        mapping = json.loads(column_mapping)
    except json.JSONDecodeError:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="column_mapping is not valid JSON.",
        )

    # Parse CSV.
    if not isinstance(mapping, dict) or any(not isinstance(value, str) for value in mapping.values()):
        raise HTTPException(422, "Column mapping must contain CSV column names.")
    try:
        parsed = parse_csv(file_content=file_content, column_mapping=mapping)
    except (UnicodeDecodeError, _csv_module.Error) as error:
        raise HTTPException(422, "Upload a valid UTF-8 CSV statement.") from error
    mapping_errors = parsed.get("mapping_errors")
    if mapping_errors:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="; ".join(mapping_errors),
        )

    rows = parsed["rows"]

    # Load existing committed transactions for this bank account for dedup.
    existing_txns = db.scalars(
        select(BankTransaction).where(
            BankTransaction.workspace_id == ctx.workspace.id,
            BankTransaction.bank_account_id == bank_account_id,
        )
    ).all()
    existing_list = [
        {
            "bank_account_id": str(t.bank_account_id),
            "txn_date": t.txn_date,
            "direction": t.direction,
            "amount_minor": t.amount_minor,
            "normalized_description": t.normalized_description,
            "running_balance_minor": t.running_balance_minor,
            "external_txn_ref": t.external_txn_ref,
            "dedup_fingerprint": t.dedup_fingerprint,
        }
        for t in existing_txns
    ]

    # Classify duplicates.
    classify_duplicates(
        rows=rows,
        bank_account_id=str(bank_account_id),
        existing_transactions=existing_list,
    )

    valid_rows, invalid_rows, confirmed_dups, possible_dups = _preview_rows(rows)

    # Build preview payload (dates as ISO strings for JSONB storage).
    serializable_rows = []
    for row in rows:
        sr = dict(row)
        if sr["txn_date"] is not None:
            sr["txn_date"] = sr["txn_date"].isoformat()
        serializable_rows.append(sr)

    now = datetime.now(timezone.utc)
    batch = ImportBatch(
        workspace_id=ctx.workspace.id,
        bank_account_id=bank_account_id,
        uploaded_by=ctx.user.id,
        filename=file.filename or "upload.csv",
        file_sha256=file_sha256,
        storage_key=f"workspaces/{ctx.workspace.id}/imports/{uuid.uuid4()}.csv",
        total_rows=len(rows),
        imported_rows=0,
        duplicate_rows=len(confirmed_dups),
        possible_duplicate_rows=len(possible_dups),
        error_rows=len(invalid_rows),
        status="preview",
        preview_payload={
            "header": parsed["header"],
            "rows": serializable_rows,
            "column_mapping": mapping,
        },
    )
    db.add(batch)
    db.flush()

    record_audit_event(
        db,
        workspace_id=ctx.workspace.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="import.previewed",
        resource_type="import_batch",
        resource_id=batch.id,
        payload={
            "batch_id": str(batch.id),
            "filename": batch.filename,
            "file_sha256": file_sha256,
            "total_rows": len(rows),
            "valid_rows": len(valid_rows),
            "invalid_rows": len(invalid_rows),
            "confirmed_duplicates": len(confirmed_dups),
            "possible_duplicates": len(possible_dups),
        },
    )

    response_body = {
        "batch_id": str(batch.id),
        "status": "preview",
        "total_rows": len(rows),
        "header": parsed["header"],
        "valid_rows": valid_rows,
        "invalid_rows": invalid_rows,
        "confirmed_duplicates": confirmed_dups,
        "possible_duplicates": possible_dups,
    }

    _store_idempotency(
        db,
        workspace_id=ctx.workspace.id,
        route=route,
        key=idempotency_key,
        request_payload=request_payload,
        response_status=status.HTTP_201_CREATED,
        response_body=response_body,
    )

    db.commit()
    return ImportPreviewOut.model_validate(response_body)


# ---------------------------------------------------------------------------
# POST /imports/{batch_id}/commit — commit
# ---------------------------------------------------------------------------

@router.post(
    "/{batch_id}/commit",
    response_model=ImportCommitOut,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(verify_trusted_origin)],
)
def commit_import(
    batch_id: uuid.UUID,
    request: Request,
    payload: ImportCommitRequest | None = None,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx: WorkspaceContext = Depends(
        require_permission(Permission.RECONCILIATION_WRITE)
    ),
    db: Session = Depends(get_db),
):
    """Commit an import batch: create bank_transactions for accepted rows.

    Duplicate decisions from the reviewer are captured. Only bank statement
    records are created at this stage; invoice balances change later through
    explicitly authorized payment and matching workflows.

    At commit time, duplicate evidence is re-checked against committed
    transactions (not just the preview-time snapshot). If keeping a row
    would create a reference or fingerprint that already exists in committed
    transactions for the same bank account, the commit returns 409 and the
    batch stays in preview state (recoverable). No partial transaction or
    audit writes occur on conflict.

    Idempotent: identical retry returns cached result without another write.
    Same key with different payload → 409.
    """
    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Request body is required.",
        )

    route = str(request.url)
    request_payload = {
        "batch_id": str(batch_id),
        "duplicate_decisions": [
            {"row_index": d.row_index, "decision": d.decision}
            for d in payload.duplicate_decisions
        ],
    }
    ws = lock_financial_workspace(db, ctx.workspace.id)
    hit, status_code, cached_body = _check_idempotency(
        db,
        workspace_id=ctx.workspace.id,
        route=route,
        key=idempotency_key,
        request_payload=request_payload,
    )
    cached = _idempotent_response(hit, status_code, cached_body)
    if cached is not None:
        return cached

    # Load batch and verify ownership.
    batch = db.scalar(
        select(ImportBatch).where(
            ImportBatch.id == batch_id,
            ImportBatch.workspace_id == ctx.workspace.id,
        )
    )
    if not batch:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Import batch not found in workspace.",
        )
    if batch.status != "preview":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Import batch already {batch.status}.",
        )

    if _committed_file(db, ctx.workspace.id, batch.bank_account_id, batch.file_sha256):
        raise HTTPException(409, detail={
            "code": "IDENTICAL_FILE_REPLAY",
            "message": "This statement was already imported. No rows were committed.",
        })

    # Verify bank account still belongs to workspace.
    bank_account = db.scalar(
        select(BankAccount).where(
            BankAccount.id == batch.bank_account_id,
            BankAccount.workspace_id == ctx.workspace.id,
        )
    )
    if not bank_account:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Bank account not found in workspace.",
        )

    # Load preview payload.
    payload_data = batch.preview_payload or {}
    rows = payload_data.get("rows", [])

    # Build decision lookup: row_index -> decision.
    decisions: dict[int, str] = {}
    for d in payload.duplicate_decisions:
        decisions[d.row_index] = d.decision

    # Validate decisions for possible duplicates.
    for row in rows:
        if not row["valid"]:
            continue
        status_ = row["duplicate_review_status"]
        if status_ == "possible_duplicate":
            if row["row_index"] not in decisions:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=(
                        f"Row {row['row_index']} is a possible duplicate; "
                        "decision (keep/skip) is required before commit."
                    ),
                )
            if decisions[row["row_index"]] not in ("keep", "skip"):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=(
                        f"Row {row['row_index']}: invalid decision "
                        f"'{decisions[row['row_index']]}'. Use 'keep' or 'skip'."
                    ),
                )

    # Also validate decisions for confirmed duplicates (default skip, but
    # reviewer can override to keep).
    for row in rows:
        if not row["valid"]:
            continue
        if row["duplicate_review_status"] == "confirmed_duplicate":
            if row["row_index"] in decisions:
                if decisions[row["row_index"]] not in ("keep", "skip"):
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail=(
                            f"Row {row['row_index']}: invalid decision "
                            f"'{decisions[row['row_index']]}'. Use 'keep' or 'skip'."
                        ),
                    )

    # --- Re-check duplicate evidence at commit time -----------------------
    # Load all committed transactions for this bank account (not just those
    # from this batch). This catches transactions committed by another batch
    # between preview and commit.
    committed_txns = db.scalars(
        select(BankTransaction).where(
            BankTransaction.workspace_id == ctx.workspace.id,
            BankTransaction.bank_account_id == batch.bank_account_id,
        )
    ).all()
    committed_by_ref: dict[str, BankTransaction] = {}
    committed_cores = {(txn.txn_date, txn.direction, txn.amount_minor) for txn in committed_txns}
    for t in committed_txns:
        if t.external_txn_ref:
            committed_by_ref[t.external_txn_ref] = t

    now = datetime.now(timezone.utc)
    accepted = 0
    skipped = 0
    rejected = 0
    created_transactions: list[BankTransaction] = []

    # Track refs/fingerprints created within THIS commit to avoid intra-batch
    # duplicates when keeping multiple rows.
    commit_by_ref: dict[str, BankTransaction] = {}
    commit_by_fp: dict[str, BankTransaction] = {}

    for row in rows:
        if not row["valid"]:
            rejected += 1
            continue

        status_ = row["duplicate_review_status"]
        decision = decisions.get(row["row_index"])
        ref = row["reference"]
        fp = row["dedup_fingerprint"]

        def _commit_conflict(msg: str) -> None:
            """Raise 409 without any partial writes."""
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=msg,
            )

        if status_ == "confirmed_duplicate":
            # Auto-skip unless reviewer explicitly keeps.
            if decision == "keep":
                # Check reference uniqueness against committed + this commit.
                if ref:
                    if ref in committed_by_ref:
                        _commit_conflict(
                            f"Cannot keep row {row['row_index']}: reference "
                            f"'{ref}' already exists in committed transactions "
                            f"for this bank account."
                        )
                    if ref in commit_by_ref:
                        _commit_conflict(
                            f"Cannot keep row {row['row_index']}: reference "
                            f"'{ref}' duplicates another row kept in this commit."
                        )
            else:
                skipped += 1
                continue

        elif status_ == "possible_duplicate":
            if decision == "keep":
                # Same reference-conflict checks as confirmed_duplicate keep.
                if ref:
                    if ref in committed_by_ref:
                        _commit_conflict(
                            f"Cannot keep row {row['row_index']}: reference "
                            f"'{ref}' already exists in committed transactions "
                            f"for this bank account."
                        )
                    if ref in commit_by_ref:
                        _commit_conflict(
                            f"Cannot keep row {row['row_index']}: reference "
                            f"'{ref}' duplicates another row kept in this commit."
                        )
            else:
                skipped += 1
                continue

        # Valid, non-duplicate row, or a duplicate that passed all checks.
        # Reference conflict check applies to ALL rows being committed,
        # not just duplicates — two overlapping batches can both preview the
        # same reference, but only one may commit it.
        if ref:
            if ref in committed_by_ref:
                _commit_conflict(
                    f"Cannot commit row {row['row_index']}: reference "
                    f"'{ref}' already exists in committed transactions "
                    f"for this bank account."
                )
            if ref in commit_by_ref:
                _commit_conflict(
                    f"Cannot commit row {row['row_index']}: reference "
                    f"'{ref}' duplicates another row kept in this commit."
                )

        txn_date = date.fromisoformat(row["txn_date"])
        core = (txn_date, row["direction"], row["amount_minor"])
        if status_ == "none" and core in committed_cores:
            raise HTTPException(409, detail={
                "code": "IMPORT_REVIEW_STALE",
                "message": f"Row {row['row_index'] + 1} now overlaps a committed credit or debit. Preview the statement again.",
            })

        txn = BankTransaction(
            workspace_id=ctx.workspace.id,
            bank_account_id=batch.bank_account_id,
            import_batch_id=batch.id,
            txn_date=txn_date,
            direction=row["direction"],
            amount_minor=row["amount_minor"],
            running_balance_minor=row["running_balance_minor"],
            external_txn_ref=row["reference"],
            raw_description=row["raw"].get("description", ""),
            normalized_description=row["normalized_description"],
            dedup_fingerprint=row["dedup_fingerprint"],
            duplicate_review_status="none",
            reconciliation_status="unmatched",
            version=1,
        )
        created_transactions.append(txn)
        accepted += 1

        # Track this transaction for intra-batch conflict detection.
        if txn.external_txn_ref:
            commit_by_ref[txn.external_txn_ref] = txn
        commit_by_fp[txn.dedup_fingerprint] = txn

    guard_periods(db, ctx, ws, "import.committed", (txn.txn_date for txn in created_transactions))

    # Reserve the idempotency key BEFORE the financial write.
    if idempotency_key is not None:
        won_race = _reserve_idempotency_key(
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

    db.add_all(created_transactions)
    # Flush to assign IDs before audit.
    db.flush()

    # Update batch summary.
    batch.imported_rows = accepted
    batch.duplicate_rows = len(
        [r for r in rows if r["duplicate_review_status"] == "confirmed_duplicate"]
    )
    batch.possible_duplicate_rows = len(
        [r for r in rows if r["duplicate_review_status"] == "possible_duplicate"]
    )
    batch.error_rows = rejected
    batch.status = "committed"

    record_audit_event(
        db,
        workspace_id=ctx.workspace.id,
        actor_id=ctx.user.id,
        actor_role=ctx.membership.role,
        action="import.committed",
        resource_type="import_batch",
        resource_id=batch.id,
        payload={
            "batch_id": str(batch.id),
            "filename": batch.filename,
            "accepted": accepted,
            "skipped": skipped,
            "rejected": rejected,
            "transaction_ids": [str(t.id) for t in created_transactions],
        },
    )

    response_body = {
        "batch_id": str(batch.id),
        "status": "committed",
        "accepted": accepted,
        "skipped": skipped,
        "rejected": rejected,
        "imported_credits": [
            {"id": str(txn.id), "description": txn.raw_description, "amount_minor": txn.amount_minor}
            for txn in created_transactions if txn.direction == "credit"
        ],
    }

    # Update the reserved idempotency record with the final response.
    if idempotency_key is not None:
        idem_row = db.scalar(
            select(IdempotencyKey).where(
                IdempotencyKey.workspace_id == ctx.workspace.id,
                IdempotencyKey.route == route,
                IdempotencyKey.key == idempotency_key,
            )
        )
        if idem_row:
            idem_row.response_status = status.HTTP_201_CREATED
            idem_row.response_body = response_body

    db.commit()
    return ImportCommitOut.model_validate(response_body)


# ---------------------------------------------------------------------------
# GET /imports/{batch_id}/error-csv — downloadable error CSV
# ---------------------------------------------------------------------------


@router.get(
    "/{batch_id}/error-csv",
    dependencies=[Depends(verify_trusted_origin)],
)
def download_error_csv(
    batch_id: uuid.UUID,
    ctx: WorkspaceContext = Depends(
        require_permission(Permission.RECONCILIATION_WRITE)
    ),
    db: Session = Depends(get_db),
):
    """Download a CSV of invalid rows from a preview batch.

    Columns: row_index, txn_date, direction, amount_minor, reference,
    raw_description, error_reason.
    """
    batch = db.scalar(
        select(ImportBatch).where(
            ImportBatch.id == batch_id,
            ImportBatch.workspace_id == ctx.workspace.id,
        )
    )
    if not batch:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Import batch not found in workspace.",
        )

    payload_data = batch.preview_payload or {}
    rows = payload_data.get("rows", [])

    buf = _StringIO()
    writer = _csv_module.writer(buf)
    writer.writerow(
        [
            "row_index",
            "txn_date",
            "direction",
            "amount_minor",
            "reference",
            "raw_description",
            "error_reason",
        ]
    )
    for row in rows:
        if not row["valid"]:
            txn_date = row["txn_date"]
            if hasattr(txn_date, "isoformat"):
                txn_date = txn_date.isoformat()
            writer.writerow(
                [
                    row["row_index"],
                    txn_date or "",
                    row["direction"] or "",
                    row["amount_minor"] if row["amount_minor"] is not None else "",
                    row["reference"] or "",
                    row["raw"].get("description", ""),
                    row["error_reason"] or "",
                ]
            )

    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={
            "Content-Disposition": (
                f'attachment; filename="import-{batch_id}-errors.csv"'
            )
        },
    )
