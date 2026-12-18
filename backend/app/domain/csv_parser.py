"""Bank CSV parsing and duplicate detection for T2.3.

Parses uploaded bank statement CSVs using an explicit column mapping,
normalises money to integer paise, classifies each row as valid/invalid/
confirmed_duplicate/possible_duplicate, and computes a dedup fingerprint.

All amounts are integer paise (INR). Debit/credit direction is explicit.
"""

import csv
import hashlib
import io
import json
import re
from datetime import date, datetime
from typing import Any

DATE_FORMAT = "%Y-%m-%d"

# Canonical column keys the mapping can reference.
_CANONICAL_KEYS = (
    "txn_date",
    "description",
    "amount",
    "credit",
    "debit",
    "reference",
    "running_balance",
)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _parse_date(value: str | None) -> date | None:
    """Parse a YYYY-MM-DD date string. Returns None if empty/invalid."""
    if value is None:
        return None
    v = value.strip()
    if not v:
        return None
    try:
        return datetime.strptime(v, DATE_FORMAT).date()
    except ValueError:
        return None


def _parse_paise(value: str | None) -> int | None:
    """Parse a decimal amount string into integer paise."""
    if value is None:
        return None
    v = value.strip()
    if not v:
        return None
    v = v.replace(",", "")
    if not re.fullmatch(r"-?\d+(\.\d{1,2})?", v):
        return None
    return int(round(float(v) * 100))


def _normalize_description(value: str | None) -> str:
    """Normalise a description for dedup fingerprinting."""
    if value is None:
        return ""
    v = value.strip().lower()
    v = re.sub(r"\s+", " ", v)
    return v


def compute_fingerprint(
    *,
    bank_account_id: str,
    txn_date: date,
    direction: str,
    amount_minor: int,
    normalized_description: str,
    running_balance_minor: int | None,
) -> str:
    """Compute a deterministic dedup fingerprint for a bank transaction."""
    parts = [
        str(bank_account_id),
        txn_date.isoformat(),
        direction,
        str(amount_minor),
        normalized_description,
        str(running_balance_minor if running_balance_minor is not None else ""),
    ]
    return _sha256("|".join(parts))


def parse_csv(
    *,
    file_content: bytes,
    column_mapping: dict[str, str],
) -> dict[str, Any]:
    """Parse a bank CSV file with explicit column mapping."""
    text = file_content.decode("utf-8-sig")
    reader = csv.reader(io.StringIO(text))
    rows = list(reader)
    if not rows:
        return {"header": [], "rows": []}

    header = [c.strip() for c in rows[0]]

    col_index: dict[str, int] = {}
    for canon_key, header_name in column_mapping.items():
        if canon_key not in _CANONICAL_KEYS:
            continue
        try:
            col_index[canon_key] = header.index(header_name)
        except ValueError:
            col_index[canon_key] = -1

    errors: list[str] = []
    if "txn_date" not in col_index or col_index["txn_date"] < 0:
        errors.append("txn_date column not mapped or not found in header")
    if "description" not in col_index or col_index["description"] < 0:
        errors.append("description column not mapped or not found in header")
    has_amount = "amount" in col_index and col_index["amount"] >= 0
    has_credit_debit = (
        ("credit" in col_index and col_index["credit"] >= 0)
        or ("debit" in col_index and col_index["debit"] >= 0)
    )
    if not has_amount and not has_credit_debit:
        errors.append("No amount mapping: provide either 'amount' or 'credit'/'debit' columns")
    if errors:
        return {"header": header, "rows": [], "mapping_errors": errors}

    parsed_rows: list[dict[str, Any]] = []
    for row_index, raw_row in enumerate(rows[1:], start=0):
        row: dict[str, Any] = {
            "row_index": row_index,
            "raw": {},
            "txn_date": None,
            "direction": None,
            "amount_minor": None,
            "reference": None,
            "running_balance_minor": None,
            "normalized_description": "",
            "valid": False,
            "error_reason": None,
            "duplicate_review_status": "none",
            "dedup_fingerprint": "",
        }

        for canon_key, idx in col_index.items():
            if idx >= 0 and idx < len(raw_row):
                row["raw"][canon_key] = raw_row[idx]

        txn_date = _parse_date(row["raw"].get("txn_date"))
        if txn_date is None:
            row["error_reason"] = "Invalid or missing transaction date"
            parsed_rows.append(row)
            continue
        row["txn_date"] = txn_date

        description = row["raw"].get("description", "").strip()
        if not description:
            row["error_reason"] = "Missing description"
            parsed_rows.append(row)
            continue
        row["normalized_description"] = _normalize_description(description)

        amount_minor: int | None = None
        direction: str | None = None

        if has_amount:
            signed = _parse_paise(row["raw"].get("amount"))
            if signed is None:
                row["error_reason"] = "Invalid amount"
                parsed_rows.append(row)
                continue
            if signed > 0:
                direction = "credit"
                amount_minor = signed
            elif signed < 0:
                direction = "debit"
                amount_minor = -signed
            else:
                row["error_reason"] = "Amount must be non-zero"
                parsed_rows.append(row)
                continue
        else:
            credit = _parse_paise(row["raw"].get("credit"))
            debit = _parse_paise(row["raw"].get("debit"))
            if credit is None and debit is None:
                row["error_reason"] = "Missing amount in credit/debit columns"
                parsed_rows.append(row)
                continue
            if credit is not None and debit is not None:
                row["error_reason"] = "Both credit and debit present on same row"
                parsed_rows.append(row)
                continue
            if credit is not None:
                direction = "credit"
                amount_minor = credit
                if amount_minor == 0:
                    row["error_reason"] = "Amount must be non-zero"
                    parsed_rows.append(row)
                    continue
            else:
                direction = "debit"
                amount_minor = debit
                if amount_minor == 0:
                    row["error_reason"] = "Amount must be non-zero"
                    parsed_rows.append(row)
                    continue

        row["direction"] = direction
        row["amount_minor"] = amount_minor

        ref = row["raw"].get("reference")
        if ref:
            row["reference"] = ref.strip()

        rb = _parse_paise(row["raw"].get("running_balance"))
        if rb is not None:
            row["running_balance_minor"] = rb

        row["valid"] = True
        parsed_rows.append(row)

    return {"header": header, "rows": parsed_rows}


def classify_duplicates(
    *,
    rows: list[dict[str, Any]],
    bank_account_id: str,
    existing_transactions: list[dict[str, Any]],
) -> None:
    """Classify duplicate/review status for parsed rows in place.

    Rules:
      1. Reference match against committed AND core fields agree -> confirmed_duplicate.
      2. Fingerprint match against committed:
         - references agree -> confirmed_duplicate
         - references differ or missing -> possible_duplicate
      3. Same ref within batch:
         - core fields agree -> confirmed_duplicate
         - core fields differ -> possible_duplicate (both rows)
      4. Same fingerprint within batch:
         - references agree -> confirmed_duplicate
         - references differ or missing -> possible_duplicate (both rows)
      5. Same (date, direction, amount) as another row with missing or
         conflicting reference -> possible_duplicate.

    A fingerprint match alone is never sufficient to auto-skip; reference
    agreement is required.
    """
    existing_by_ref: dict[str, dict[str, Any]] = {}
    existing_by_fp: dict[str, dict[str, Any]] = {}
    existing_cores = {
        (txn["txn_date"], txn["direction"], txn["amount_minor"])
        for txn in existing_transactions
    }
    for txn in existing_transactions:
        if txn.get("external_txn_ref"):
            existing_by_ref[txn["external_txn_ref"]] = txn
        existing_by_fp[txn["dedup_fingerprint"]] = txn

    rows_by_idx: dict[int, dict[str, Any]] = {
        r["row_index"]: r for r in rows if r["valid"]
    }

    batch_by_ref: dict[str, dict] = {}
    batch_by_fp: dict[str, dict] = {}
    batch_by_date_amount: dict[tuple, list[int]] = {}

    for row in rows:
        if not row["valid"]:
            continue

        bank_account_id_str = str(bank_account_id)
        row["dedup_fingerprint"] = compute_fingerprint(
            bank_account_id=bank_account_id_str,
            txn_date=row["txn_date"],
            direction=row["direction"],
            amount_minor=row["amount_minor"],
            normalized_description=row["normalized_description"],
            running_balance_minor=row["running_balance_minor"],
        )
        fp = row["dedup_fingerprint"]
        ref = row["reference"]
        core = (row["txn_date"], row["direction"], row["amount_minor"])

        # Rule 1: ref match against committed AND core fields agree.
        if ref and ref in existing_by_ref:
            committed = existing_by_ref[ref]
            committed_core = (
                committed["txn_date"],
                committed["direction"],
                committed["amount_minor"],
            )
            if committed_core == core:
                row["duplicate_review_status"] = "confirmed_duplicate"
                row["duplicate_of"] = "existing_txn:" + ref
                continue
            else:
                row["duplicate_review_status"] = "possible_duplicate"
                continue

        # Rule 2: fingerprint match against committed.
        if fp in existing_by_fp:
            committed = existing_by_fp[fp]
            committed_ref = committed.get("external_txn_ref")
            if ref and committed_ref and ref == committed_ref:
                row["duplicate_review_status"] = "confirmed_duplicate"
                row["duplicate_of"] = "existing_txn:fingerprint+ref"
                continue
            else:
                row["duplicate_review_status"] = "possible_duplicate"
                continue

        # Rule 3: same ref within this batch.
        if ref and ref in batch_by_ref:
            first = batch_by_ref[ref]
            if first["core"] == core:
                row["duplicate_review_status"] = "confirmed_duplicate"
                row["duplicate_of"] = "batch_row:" + str(first["row_index"])
                continue
            else:
                row["duplicate_review_status"] = "possible_duplicate"
                first_row = rows_by_idx[first["row_index"]]
                if first_row["duplicate_review_status"] == "none":
                    first_row["duplicate_review_status"] = "possible_duplicate"
                continue

        # Rule 4: same fingerprint within this batch.
        if fp in batch_by_fp:
            first = batch_by_fp[fp]
            first_row = rows_by_idx[first["row_index"]]
            first_ref = first_row.get("reference")
            if ref and first_ref and ref == first_ref:
                row["duplicate_review_status"] = "confirmed_duplicate"
                row["duplicate_of"] = "batch_row:" + str(first["row_index"])
                continue
            else:
                row["duplicate_review_status"] = "possible_duplicate"
                if first_row["duplicate_review_status"] == "none":
                    first_row["duplicate_review_status"] = "possible_duplicate"
                continue

        # Overlaps with a committed statement also need review when the
        # reference or fingerprint alone did not establish a duplicate.
        if core in existing_cores:
            row["duplicate_review_status"] = "possible_duplicate"

        # Record for batch-level dedup.
        if ref:
            batch_by_ref[ref] = {"row_index": row["row_index"], "core": core}
        batch_by_fp[fp] = {"row_index": row["row_index"], "ref": ref}

        # Rule 5: same date+amount+direction as another row.
        da_key = (row["txn_date"], row["direction"], row["amount_minor"])
        batch_by_date_amount.setdefault(da_key, []).append(row["row_index"])

    # Flag possible duplicates from date+amount+direction grouping.
    for da_key, indices in batch_by_date_amount.items():
        if len(indices) < 2:
            continue
        refs = {rows[i].get("reference") for i in indices}
        non_none_refs = {r for r in refs if r is not None}
        if len(non_none_refs) <= 1:
            for i in indices:
                row = rows[i]
                if row["duplicate_review_status"] == "none" and not row.get("reference"):
                    row["duplicate_review_status"] = "possible_duplicate"
        else:
            for i in indices:
                row = rows[i]
                if row["duplicate_review_status"] == "none":
                    row["duplicate_review_status"] = "possible_duplicate"


def build_fingerprint_for_existing(txn: dict[str, Any]) -> str:
    """Build a fingerprint from an existing bank transaction row."""
    return compute_fingerprint(
        bank_account_id=str(txn["bank_account_id"]),
        txn_date=txn["txn_date"],
        direction=txn["direction"],
        amount_minor=txn["amount_minor"],
        normalized_description=txn["normalized_description"],
        running_balance_minor=txn.get("running_balance_minor"),
    )
