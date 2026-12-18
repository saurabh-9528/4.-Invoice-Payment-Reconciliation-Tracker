"""Shared reporting builders for live aging (DEC-13) and frozen snapshots (DEC-14)."""

from __future__ import annotations

import calendar
import csv
import hashlib
import io
import json
import uuid
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.domain.billing import aging_bucket_for_days
from app.domain.opening_balance import (
    invoice_balance_effective_date,
    invoice_visible_on_filter,
)
from app.domain.payments import compute_net_applied_minor
from app.models.core import (
    BankTransaction,
    ChargebackDebit,
    CreditNote,
    Customer,
    ImportBatch,
    Invoice,
    PaymentAllocation,
    Payout,
    PayoutItem,
    Receipt,
    ReconciliationMatch,
    Refund,
    Workspace,
)

SNAPSHOT_SCHEMA_VERSION = 1
SNAPSHOT_REPORT_TYPE = "month_end"


def month_bounds(period_ym: str) -> tuple[date, date]:
    """Return (first_day, last_day) for a validated YYYY-MM calendar month."""
    year_str, month_str = period_ym.split("-")
    year = int(year_str)
    month = int(month_str)
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, 1), date(year, month, last_day)


def canonical_json_bytes(payload: dict[str, Any]) -> bytes:
    """Serialize a JSON-compatible dict into canonical UTF-8 bytes."""
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def compute_content_hash(payload: dict[str, Any]) -> str:
    """Return lowercase hex SHA-256 over the canonical JSON serialization."""
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def _cutoff_bounds(
    timezone_name: str, period_start: date, as_of_date: date
) -> tuple[datetime, datetime]:
    tz = ZoneInfo(timezone_name)
    start_ts = datetime.combine(period_start, time.min, tz)
    cutoff = datetime.combine(as_of_date + timedelta(days=1), time.min, tz)
    return start_ts, cutoff


def build_aging_report(
    db: Session,
    *,
    workspace: Workspace,
    as_of_date: date,
    customer_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Compute workspace-local as-of aging from immutable dates and debits.

    Shared by live ``GET /reports/aging`` (DEC-13) and frozen month-end
    snapshots (DEC-14).
    """
    cutoff = datetime.combine(
        as_of_date + timedelta(days=1),
        time.min,
        ZoneInfo(workspace.timezone),
    )

    inv_stmt = select(Invoice).where(
        Invoice.workspace_id == workspace.id,
        or_(
            Invoice.lifecycle_status == "issued",
            and_(Invoice.lifecycle_status == "void", Invoice.voided_at >= cutoff),
        ),
        Invoice.issue_date.is_not(None),
        Invoice.due_date.is_not(None),
        invoice_visible_on_filter(as_of_date),
    )
    if customer_id is not None:
        inv_stmt = inv_stmt.where(Invoice.customer_id == customer_id)

    invoices = db.scalars(
        inv_stmt.order_by(Invoice.due_date.asc(), Invoice.id.asc())
    ).all()
    if not invoices:
        return {
            "workspace_id": str(workspace.id),
            "as_of": as_of_date.isoformat(),
            "currency_code": workspace.base_currency,
            "total_outstanding_minor": 0,
            "buckets": {
                "current": 0,
                "days_1_30": 0,
                "days_31_60": 0,
                "days_61_90": 0,
                "days_90_plus": 0,
            },
            "items": [],
        }

    inv_ids = [inv.id for inv in invoices]
    cn_rows = db.execute(
        select(
            CreditNote.invoice_id,
            func.coalesce(func.sum(CreditNote.amount_minor), 0),
        )
        .where(
            CreditNote.workspace_id == workspace.id,
            CreditNote.invoice_id.in_(inv_ids),
            CreditNote.status == "issued",
            CreditNote.issue_date <= as_of_date,
        )
        .group_by(CreditNote.invoice_id)
    ).all()
    cn_by_invoice = {row[0]: int(row[1]) for row in cn_rows}

    alloc_rows = db.execute(
        select(
            PaymentAllocation.invoice_id,
            func.coalesce(func.sum(PaymentAllocation.amount_minor), 0),
        )
        .where(
            PaymentAllocation.workspace_id == workspace.id,
            PaymentAllocation.invoice_id.in_(inv_ids),
            PaymentAllocation.allocated_at < cutoff,
            or_(
                PaymentAllocation.status == "active",
                and_(
                    PaymentAllocation.status == "reversed",
                    PaymentAllocation.reversed_at >= cutoff,
                ),
            ),
        )
        .group_by(PaymentAllocation.invoice_id)
    ).all()
    alloc_by_invoice = {row[0]: int(row[1]) for row in alloc_rows}

    debit_rows = db.execute(
        select(
            ChargebackDebit.invoice_id,
            func.coalesce(func.sum(ChargebackDebit.amount_minor), 0),
        )
        .where(
            ChargebackDebit.workspace_id == workspace.id,
            ChargebackDebit.invoice_id.in_(inv_ids),
            ChargebackDebit.effective_date <= as_of_date,
        )
        .group_by(ChargebackDebit.invoice_id)
    ).all()
    debit_by_invoice = {row[0]: int(row[1]) for row in debit_rows}

    refund_rows = db.execute(
        select(
            Refund.invoice_id,
            func.coalesce(func.sum(Refund.amount_minor), 0),
        )
        .where(
            Refund.workspace_id == workspace.id,
            Refund.invoice_id.in_(inv_ids),
            Refund.status == "processed",
            Refund.refund_date <= as_of_date,
        )
        .group_by(Refund.invoice_id)
    ).all()
    refund_by_invoice = {row[0]: int(row[1]) for row in refund_rows}

    buckets_dict = {
        "current": 0,
        "days_1_30": 0,
        "days_31_60": 0,
        "days_61_90": 0,
        "days_90_plus": 0,
    }
    items: list[dict[str, Any]] = []
    total_outstanding = 0

    for inv in invoices:
        assert inv.issue_date is not None and inv.due_date is not None
        cn_applied = cn_by_invoice.get(inv.id, 0)
        alloc_applied = alloc_by_invoice.get(inv.id, 0)
        debit_applied = debit_by_invoice.get(inv.id, 0)
        refund_applied = refund_by_invoice.get(inv.id, 0)
        net_applied = compute_net_applied_minor(
            allocated_minor=alloc_applied,
            chargeback_debits_minor=debit_applied,
            refund_debits_minor=refund_applied,
        )
        outstanding = max(0, inv.total_minor - cn_applied - net_applied)
        if outstanding == 0:
            continue
        days_past_due = (as_of_date - inv.due_date).days
        bucket = aging_bucket_for_days(days_past_due)
        buckets_dict[bucket] += outstanding
        total_outstanding += outstanding
        items.append(
            {
                "invoice_id": str(inv.id),
                "invoice_number": inv.invoice_number,
                "customer_id": str(inv.customer_id),
                "issue_date": inv.issue_date.isoformat(),
                "due_date": inv.due_date.isoformat(),
                "days_past_due": days_past_due,
                "bucket": bucket,
                "total_minor": inv.total_minor,
                "credit_notes_applied_minor": cn_applied,
                "outstanding_minor": outstanding,
            }
        )

    return {
        "workspace_id": str(workspace.id),
        "as_of": as_of_date.isoformat(),
        "currency_code": workspace.base_currency,
        "total_outstanding_minor": total_outstanding,
        "buckets": buckets_dict,
        "items": items,
    }


def _active_match_filter(cutoff: datetime):
    return and_(
        ReconciliationMatch.confirmed_at < cutoff,
        or_(
            ReconciliationMatch.status == "active",
            and_(
                ReconciliationMatch.status == "reversed",
                ReconciliationMatch.reversed_at >= cutoff,
            ),
        ),
    )


def _receipt_confirmed_at_cutoff(
    db: Session,
    *,
    workspace_id: uuid.UUID,
    receipts: list[Receipt],
    cutoff: datetime,
) -> list[Receipt]:
    """Keep receipts active at ``cutoff`` (accounting for bank_direct reversals)."""
    bank_direct_ids = [r.id for r in receipts if r.source_type == "bank_direct"]
    match_by_receipt: dict[uuid.UUID, list[ReconciliationMatch]] = {}
    if bank_direct_ids:
        matches = db.scalars(
            select(ReconciliationMatch).where(
                ReconciliationMatch.workspace_id == workspace_id,
                ReconciliationMatch.target_type == "receipt",
                ReconciliationMatch.target_id.in_(bank_direct_ids),
                ReconciliationMatch.receipt_provenance == "created",
            )
        ).all()
        for m in matches:
            match_by_receipt.setdefault(m.target_id, []).append(m)

    confirmed: list[Receipt] = []
    for r in receipts:
        if r.source_type == "bank_direct":
            creating_matches = match_by_receipt.get(r.id, [])
            if creating_matches:
                if any(
                    m.confirmed_at < cutoff
                    and (
                        m.status == "active"
                        or (m.status == "reversed" and m.reversed_at is not None and m.reversed_at >= cutoff)
                    )
                    for m in creating_matches
                ):
                    confirmed.append(r)
            elif r.status == "confirmed":
                confirmed.append(r)
        elif r.status == "confirmed":
            confirmed.append(r)
    return confirmed


def build_period_summary(
    db: Session,
    *,
    workspace: Workspace,
    period_start: date,
    as_of_date: date,
    aging: dict[str, Any],
) -> dict[str, Any]:
    """Build the Collection & Reconciliation Summary for [period_start, as_of_date]."""
    ws_id = workspace.id
    start_ts, cutoff = _cutoff_bounds(workspace.timezone, period_start, as_of_date)

    # 1. Invoiced (Issued) in period — excludes opening-balance receivables (DEC-06).
    invoiced_rows = db.execute(
        select(
            func.count(Invoice.id),
            func.coalesce(func.sum(Invoice.total_minor), 0),
        ).where(
            Invoice.workspace_id == ws_id,
            Invoice.is_opening_balance.is_(False),
            Invoice.issue_date >= period_start,
            Invoice.issue_date <= as_of_date,
            or_(
                Invoice.lifecycle_status == "issued",
                and_(Invoice.lifecycle_status == "void", Invoice.voided_at >= cutoff),
            ),
        )
    ).one()
    invoiced_count = int(invoiced_rows[0] or 0)
    invoiced_minor = int(invoiced_rows[1] or 0)

    # 2. Credit notes issued in period.
    credit_notes_issued_minor = int(
        db.scalar(
            select(func.coalesce(func.sum(CreditNote.amount_minor), 0)).where(
                CreditNote.workspace_id == ws_id,
                CreditNote.status == "issued",
                CreditNote.issue_date >= period_start,
                CreditNote.issue_date <= as_of_date,
            )
        )
        or 0
    )

    # 3. Cash collections in period (excludes opening_balance credits per DEC-06).
    period_receipts = list(
        db.scalars(
            select(Receipt).where(
                Receipt.workspace_id == ws_id,
                Receipt.source_type != "opening_balance",
                Receipt.receipt_date >= period_start,
                Receipt.receipt_date <= as_of_date,
            )
        ).all()
    )
    confirmed_period_receipts = _receipt_confirmed_at_cutoff(
        db, workspace_id=ws_id, receipts=period_receipts, cutoff=cutoff
    )
    cash_collected_minor = sum(r.amount_minor for r in confirmed_period_receipts)

    # 4. Allocations and chargeback debits in period (net applied per DEC-08).
    gross_allocated_minor = int(
        db.scalar(
            select(func.coalesce(func.sum(PaymentAllocation.amount_minor), 0)).where(
                PaymentAllocation.workspace_id == ws_id,
                PaymentAllocation.allocated_at >= start_ts,
                PaymentAllocation.allocated_at < cutoff,
                or_(
                    PaymentAllocation.status == "active",
                    and_(
                        PaymentAllocation.status == "reversed",
                        PaymentAllocation.reversed_at >= cutoff,
                    ),
                ),
            )
        )
        or 0
    )
    chargeback_debits_minor = int(
        db.scalar(
            select(func.coalesce(func.sum(ChargebackDebit.amount_minor), 0)).where(
                ChargebackDebit.workspace_id == ws_id,
                ChargebackDebit.effective_date >= period_start,
                ChargebackDebit.effective_date <= as_of_date,
            )
        )
        or 0
    )
    refund_debits_minor = int(
        db.scalar(
            select(func.coalesce(func.sum(Refund.amount_minor), 0)).where(
                Refund.workspace_id == ws_id,
                Refund.status == "processed",
                Refund.refund_date >= period_start,
                Refund.refund_date <= as_of_date,
            )
        )
        or 0
    )
    net_applied_minor = (
        gross_allocated_minor - chargeback_debits_minor - refund_debits_minor
    )

    # 5. Month-end AR and unapplied receipt funds as of as_of_date.
    month_end_outstanding_minor = int(aging["total_outstanding_minor"])
    month_end_overdue_minor = sum(
        int(aging["buckets"][key])
        for key in ("days_1_30", "days_31_60", "days_61_90", "days_90_plus")
    )

    cumulative_receipts = list(
        db.scalars(
            select(Receipt).where(
                Receipt.workspace_id == ws_id,
                Receipt.receipt_date <= as_of_date,
            )
        ).all()
    )
    confirmed_cum_receipts = _receipt_confirmed_at_cutoff(
        db, workspace_id=ws_id, receipts=cumulative_receipts, cutoff=cutoff
    )
    unapplied_receipt_funds_minor = 0
    if confirmed_cum_receipts:
        rec_ids = [r.id for r in confirmed_cum_receipts]
        rec_alloc_rows = db.execute(
            select(
                PaymentAllocation.receipt_id,
                func.coalesce(func.sum(PaymentAllocation.amount_minor), 0),
            )
            .where(
                PaymentAllocation.workspace_id == ws_id,
                PaymentAllocation.receipt_id.in_(rec_ids),
                PaymentAllocation.allocated_at < cutoff,
                or_(
                    PaymentAllocation.status == "active",
                    and_(
                        PaymentAllocation.status == "reversed",
                        PaymentAllocation.reversed_at >= cutoff,
                    ),
                ),
            )
            .group_by(PaymentAllocation.receipt_id)
        ).all()
        alloc_by_receipt = {row[0]: int(row[1]) for row in rec_alloc_rows}
        for r in confirmed_cum_receipts:
            unapplied_receipt_funds_minor += max(
                0, r.amount_minor - alloc_by_receipt.get(r.id, 0)
            )

    # 6. Reconciliation metrics (bank credits, matches, payouts, pending CB debits).
    bank_imported_row = db.execute(
        select(
            func.count(BankTransaction.id),
            func.coalesce(func.sum(BankTransaction.amount_minor), 0),
        )
        .join(
            ImportBatch,
            and_(
                ImportBatch.id == BankTransaction.import_batch_id,
                ImportBatch.workspace_id == BankTransaction.workspace_id,
            ),
        )
        .where(
            BankTransaction.workspace_id == ws_id,
            ImportBatch.status == "committed",
            BankTransaction.direction == "credit",
            BankTransaction.txn_date >= period_start,
            BankTransaction.txn_date <= as_of_date,
            BankTransaction.duplicate_review_status.notin_(
                ("confirmed_duplicate", "skipped_duplicate")
            ),
        )
    ).one()
    bank_credits_imported_count = int(bank_imported_row[0] or 0)
    bank_credits_imported_minor = int(bank_imported_row[1] or 0)

    match_rows = db.execute(
        select(
            ReconciliationMatch.target_type,
            func.coalesce(func.sum(ReconciliationMatch.matched_amount_minor), 0),
        )
        .where(
            ReconciliationMatch.workspace_id == ws_id,
            ReconciliationMatch.confirmed_at >= start_ts,
            ReconciliationMatch.confirmed_at < cutoff,
            or_(
                ReconciliationMatch.status == "active",
                and_(
                    ReconciliationMatch.status == "reversed",
                    ReconciliationMatch.reversed_at >= cutoff,
                ),
            ),
        )
        .group_by(ReconciliationMatch.target_type)
    ).all()
    matched_by_type = {row[0]: int(row[1]) for row in match_rows}
    direct_receipt_matched_minor = matched_by_type.get("receipt", 0)
    payout_matched_minor = matched_by_type.get("payout", 0)
    matched_in_period_minor = direct_receipt_matched_minor + payout_matched_minor

    # Cumulative unmatched bank credits as of as_of_date / cutoff.
    matchable_credits = db.execute(
        select(BankTransaction.id, BankTransaction.amount_minor)
        .join(
            ImportBatch,
            and_(
                ImportBatch.id == BankTransaction.import_batch_id,
                ImportBatch.workspace_id == BankTransaction.workspace_id,
            ),
        )
        .where(
            BankTransaction.workspace_id == ws_id,
            ImportBatch.status == "committed",
            BankTransaction.direction == "credit",
            BankTransaction.txn_date <= as_of_date,
            BankTransaction.reconciliation_status.notin_(("ignored", "exception")),
            BankTransaction.duplicate_review_status.notin_(
                ("confirmed_duplicate", "skipped_duplicate")
            ),
        )
    ).all()
    unmatched_bank_credits_at_cutoff_minor = 0
    unmatched_bank_credits_at_cutoff_count = 0
    if matchable_credits:
        credit_ids = [row[0] for row in matchable_credits]
        cov_rows = db.execute(
            select(
                ReconciliationMatch.bank_transaction_id,
                func.coalesce(func.sum(ReconciliationMatch.matched_amount_minor), 0),
            )
            .where(
                ReconciliationMatch.workspace_id == ws_id,
                ReconciliationMatch.bank_transaction_id.in_(credit_ids),
                _active_match_filter(cutoff),
            )
            .group_by(ReconciliationMatch.bank_transaction_id)
        ).all()
        cov_by_txn = {row[0]: int(row[1]) for row in cov_rows}
        for txn_id, amount_minor in matchable_credits:
            remaining = max(0, int(amount_minor) - cov_by_txn.get(txn_id, 0))
            if remaining > 0:
                unmatched_bank_credits_at_cutoff_minor += remaining
                unmatched_bank_credits_at_cutoff_count += 1

    # Payouts settled in period (T4.2/T4.4).
    payout_period_row = db.execute(
        select(
            func.coalesce(func.sum(Payout.gross_minor), 0),
            func.coalesce(func.sum(Payout.fee_minor), 0),
            func.coalesce(func.sum(Payout.tax_on_fee_minor), 0),
            func.coalesce(func.sum(Payout.chargeback_minor), 0),
            func.coalesce(func.sum(Payout.net_minor), 0),
        ).where(
            Payout.workspace_id == ws_id,
            Payout.settlement_date >= period_start,
            Payout.settlement_date <= as_of_date,
        )
    ).one()

    # Unmatched settled payouts as of cutoff (T4.3).
    cum_payouts = db.execute(
        select(Payout.id, Payout.net_minor).where(
            Payout.workspace_id == ws_id,
            Payout.settlement_date <= as_of_date,
        )
    ).all()
    payouts_unmatched_at_cutoff_minor = 0
    payouts_unmatched_at_cutoff_count = 0
    if cum_payouts:
        payout_ids = [row[0] for row in cum_payouts]
        matched_payout_ids = set(
            db.scalars(
                select(ReconciliationMatch.target_id).where(
                    ReconciliationMatch.workspace_id == ws_id,
                    ReconciliationMatch.target_type == "payout",
                    ReconciliationMatch.target_id.in_(payout_ids),
                    _active_match_filter(cutoff),
                )
            ).all()
        )
        for pid, net_minor in cum_payouts:
            if pid not in matched_payout_ids:
                payouts_unmatched_at_cutoff_count += 1
                payouts_unmatched_at_cutoff_minor += int(net_minor)

    # Pending lost chargeback debits as of as_of_date (T4.4).
    settled_before_cutoff = (
        select(PayoutItem.id)
        .join(
            Payout,
            and_(
                Payout.workspace_id == PayoutItem.workspace_id,
                Payout.id == PayoutItem.payout_id,
            ),
        )
        .where(
            PayoutItem.workspace_id == ChargebackDebit.workspace_id,
            PayoutItem.chargeback_debit_id == ChargebackDebit.id,
            Payout.settlement_date <= as_of_date,
        )
        .exists()
    )
    pending_chargeback_debits_at_cutoff_minor = int(
        db.scalar(
            select(func.coalesce(func.sum(ChargebackDebit.amount_minor), 0)).where(
                ChargebackDebit.workspace_id == ws_id,
                ChargebackDebit.effective_date <= as_of_date,
                ~settled_before_cutoff,
            )
        )
        or 0
    )

    return {
        "period_start": period_start.isoformat(),
        "as_of_date": as_of_date.isoformat(),
        "currency_code": workspace.base_currency,
        "collection": {
            "invoiced_minor": invoiced_minor,
            "invoiced_count": invoiced_count,
            "credit_notes_issued_minor": credit_notes_issued_minor,
            "cash_collected_minor": cash_collected_minor,
            "gross_allocated_minor": gross_allocated_minor,
            "chargeback_debits_minor": chargeback_debits_minor,
            "net_applied_minor": net_applied_minor,
            "month_end_outstanding_minor": month_end_outstanding_minor,
            "month_end_overdue_minor": month_end_overdue_minor,
            "unapplied_receipt_funds_minor": unapplied_receipt_funds_minor,
        },
        "reconciliation": {
            "bank_credits_imported_minor": bank_credits_imported_minor,
            "bank_credits_imported_count": bank_credits_imported_count,
            "matched_in_period_minor": matched_in_period_minor,
            "direct_receipt_matched_minor": direct_receipt_matched_minor,
            "payout_matched_minor": payout_matched_minor,
            "unmatched_bank_credits_at_cutoff_minor": unmatched_bank_credits_at_cutoff_minor,
            "unmatched_bank_credits_at_cutoff_count": unmatched_bank_credits_at_cutoff_count,
            "payouts_settled_gross_minor": int(payout_period_row[0] or 0),
            "payouts_settled_fee_minor": int(payout_period_row[1] or 0),
            "payouts_settled_tax_minor": int(payout_period_row[2] or 0),
            "payouts_settled_chargeback_minor": int(payout_period_row[3] or 0),
            "payouts_settled_net_minor": int(payout_period_row[4] or 0),
            "payouts_unmatched_at_cutoff_minor": payouts_unmatched_at_cutoff_minor,
            "payouts_unmatched_at_cutoff_count": payouts_unmatched_at_cutoff_count,
            "pending_chargeback_debits_at_cutoff_minor": pending_chargeback_debits_at_cutoff_minor,
        },
    }


def build_month_end_snapshot_payload(
    db: Session,
    *,
    workspace: Workspace,
    period_ym: str,
) -> tuple[date, int, dict[str, Any], str]:
    """Compute canonical month-end snapshot payload and SHA-256 content hash."""
    period_start, as_of_date = month_bounds(period_ym)
    aging = build_aging_report(db, workspace=workspace, as_of_date=as_of_date)
    summary = build_period_summary(
        db,
        workspace=workspace,
        period_start=period_start,
        as_of_date=as_of_date,
        aging=aging,
    )
    payload: dict[str, Any] = {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "report_type": SNAPSHOT_REPORT_TYPE,
        "workspace_id": str(workspace.id),
        "period_ym": period_ym,
        "period_start": period_start.isoformat(),
        "as_of_date": as_of_date.isoformat(),
        "currency_code": workspace.base_currency,
        "aging": aging,
        "summary": summary,
    }
    content_hash = compute_content_hash(payload)
    return as_of_date, int(aging["total_outstanding_minor"]), payload, content_hash


# ---------------------------------------------------------------------------
# FR-14: CSV formula safety, exact paise formatting & reporting builders
# ---------------------------------------------------------------------------

_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def sanitize_csv_text(value: Any) -> str:
    """Neutralize spreadsheet formula injection on exported text cells (docs/07)."""
    if value is None:
        return ""
    text = str(value)
    if text.startswith(_CSV_FORMULA_PREFIXES):
        return f"'{text}"
    return text


def format_minor_inr(minor: int) -> str:
    """Format signed integer paise into exact 2-decimal INR string without float."""
    sign = "-" if minor < 0 else ""
    abs_val = abs(int(minor))
    return f"{sign}{abs_val // 100}.{abs_val % 100:02d}"


def render_csv_bytes(headers: list[str], rows: list[list[Any]]) -> bytes:
    """Render deterministic UTF-8 CSV bytes."""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(headers)
    for row in rows:
        writer.writerow(row)
    return buf.getvalue().encode("utf-8")


def build_aging_export_csv(
    db: Session,
    *,
    workspace: Workspace,
    as_of_date: date,
    customer_id: uuid.UUID | None = None,
) -> tuple[dict[str, Any], bytes]:
    """Build live as-of aging report and formula-safe CSV bytes."""
    report = build_aging_report(
        db,
        workspace=workspace,
        as_of_date=as_of_date,
        customer_id=customer_id,
    )
    items = report["items"]
    customer_ids = {uuid.UUID(item["customer_id"]) for item in items}
    customer_names: dict[str, str] = {}
    if customer_ids:
        rows = db.execute(
            select(Customer.id, Customer.name).where(
                Customer.workspace_id == workspace.id,
                Customer.id.in_(customer_ids),
            )
        ).all()
        customer_names = {str(cid): name for cid, name in rows}

    headers = [
        "as_of",
        "invoice_id",
        "invoice_number",
        "customer_id",
        "customer_name",
        "issue_date",
        "due_date",
        "days_past_due",
        "bucket",
        "currency_code",
        "total_inr",
        "credit_notes_applied_inr",
        "outstanding_inr",
        "total_minor",
        "credit_notes_applied_minor",
        "outstanding_minor",
    ]
    csv_rows: list[list[Any]] = []
    for item in items:
        cid = item["customer_id"]
        csv_rows.append(
            [
                report["as_of"],
                item["invoice_id"],
                sanitize_csv_text(item["invoice_number"] or ""),
                cid,
                sanitize_csv_text(customer_names.get(cid, "")),
                item["issue_date"],
                item["due_date"],
                item["days_past_due"],
                sanitize_csv_text(item["bucket"]),
                sanitize_csv_text(report["currency_code"]),
                format_minor_inr(item["total_minor"]),
                format_minor_inr(item["credit_notes_applied_minor"]),
                format_minor_inr(item["outstanding_minor"]),
                item["total_minor"],
                item["credit_notes_applied_minor"],
                item["outstanding_minor"],
            ]
        )
    return report, render_csv_bytes(headers, csv_rows)


def build_reconciliation_report(
    db: Session,
    *,
    workspace: Workspace,
    from_date: date,
    to_date: date,
) -> dict[str, Any]:
    """Build live reconciliation & collection report over [from_date, to_date]."""
    ws_id = workspace.id
    _start_ts, cutoff = _cutoff_bounds(workspace.timezone, from_date, to_date)
    aging = build_aging_report(db, workspace=workspace, as_of_date=to_date)
    summary = build_period_summary(
        db,
        workspace=workspace,
        period_start=from_date,
        as_of_date=to_date,
        aging=aging,
    )

    # T4.6 processed refund metrics over [from_date, to_date] and at cutoff.
    refund_debits_minor = int(
        db.scalar(
            select(func.coalesce(func.sum(Refund.amount_minor), 0)).where(
                Refund.workspace_id == ws_id,
                Refund.status == "processed",
                Refund.refund_date >= from_date,
                Refund.refund_date <= to_date,
            )
        )
        or 0
    )
    payouts_settled_refund_minor = int(
        db.scalar(
            select(func.coalesce(func.sum(Payout.refund_minor), 0)).where(
                Payout.workspace_id == ws_id,
                Payout.settlement_date >= from_date,
                Payout.settlement_date <= to_date,
            )
        )
        or 0
    )

    # Unmatched bank credits as of to_date / cutoff.
    matchable_credits = db.execute(
        select(
            BankTransaction.id,
            BankTransaction.bank_account_id,
            BankTransaction.txn_date,
            BankTransaction.amount_minor,
            BankTransaction.external_txn_ref,
            BankTransaction.raw_description,
            BankTransaction.reconciliation_status,
            BankTransaction.duplicate_review_status,
        )
        .join(
            ImportBatch,
            and_(
                ImportBatch.id == BankTransaction.import_batch_id,
                ImportBatch.workspace_id == BankTransaction.workspace_id,
            ),
        )
        .where(
            BankTransaction.workspace_id == ws_id,
            ImportBatch.status == "committed",
            BankTransaction.direction == "credit",
            BankTransaction.txn_date <= to_date,
            BankTransaction.reconciliation_status.notin_(("ignored", "exception")),
            BankTransaction.duplicate_review_status.notin_(
                ("confirmed_duplicate", "skipped_duplicate")
            ),
        )
        .order_by(BankTransaction.txn_date.asc(), BankTransaction.id.asc())
    ).all()

    cov_by_txn: dict[uuid.UUID, int] = {}
    if matchable_credits:
        credit_ids = [row[0] for row in matchable_credits]
        cov_rows = db.execute(
            select(
                ReconciliationMatch.bank_transaction_id,
                func.coalesce(func.sum(ReconciliationMatch.matched_amount_minor), 0),
            )
            .where(
                ReconciliationMatch.workspace_id == ws_id,
                ReconciliationMatch.bank_transaction_id.in_(credit_ids),
                _active_match_filter(cutoff),
            )
            .group_by(ReconciliationMatch.bank_transaction_id)
        ).all()
        cov_by_txn = {row[0]: int(row[1]) for row in cov_rows}

    unmatched_bank_credits: list[dict[str, Any]] = []
    for (
        txn_id,
        bank_account_id,
        txn_date,
        amount_minor,
        external_txn_ref,
        raw_description,
        reconciliation_status,
        duplicate_review_status,
    ) in matchable_credits:
        matched_minor = cov_by_txn.get(txn_id, 0)
        remaining_minor = max(0, int(amount_minor) - matched_minor)
        if remaining_minor > 0:
            unmatched_bank_credits.append(
                {
                    "bank_transaction_id": str(txn_id),
                    "bank_account_id": str(bank_account_id),
                    "txn_date": txn_date.isoformat(),
                    "external_txn_ref": external_txn_ref,
                    "raw_description": raw_description,
                    "amount_minor": int(amount_minor),
                    "matched_minor": matched_minor,
                    "remaining_minor": remaining_minor,
                    "reconciliation_status": reconciliation_status,
                    "duplicate_review_status": duplicate_review_status,
                }
            )

    # Exception / duplicate review queue bank credits at cutoff.
    exception_rows = db.execute(
        select(
            BankTransaction.id,
            BankTransaction.bank_account_id,
            BankTransaction.txn_date,
            BankTransaction.amount_minor,
            BankTransaction.external_txn_ref,
            BankTransaction.raw_description,
            BankTransaction.reconciliation_status,
            BankTransaction.duplicate_review_status,
        )
        .join(
            ImportBatch,
            and_(
                ImportBatch.id == BankTransaction.import_batch_id,
                ImportBatch.workspace_id == BankTransaction.workspace_id,
            ),
        )
        .where(
            BankTransaction.workspace_id == ws_id,
            ImportBatch.status == "committed",
            BankTransaction.direction == "credit",
            BankTransaction.txn_date <= to_date,
            or_(
                BankTransaction.reconciliation_status == "exception",
                BankTransaction.duplicate_review_status == "possible_duplicate",
            ),
        )
        .order_by(BankTransaction.txn_date.asc(), BankTransaction.id.asc())
    ).all()
    exception_bank_credits = [
        {
            "bank_transaction_id": str(row[0]),
            "bank_account_id": str(row[1]),
            "txn_date": row[2].isoformat(),
            "external_txn_ref": row[4],
            "raw_description": row[5],
            "amount_minor": int(row[3]),
            "reconciliation_status": row[6],
            "duplicate_review_status": row[7],
        }
        for row in exception_rows
    ]

    # Unmatched settled payouts as of to_date / cutoff.
    cum_payouts = db.scalars(
        select(Payout)
        .where(
            Payout.workspace_id == ws_id,
            Payout.settlement_date <= to_date,
        )
        .order_by(Payout.settlement_date.asc(), Payout.id.asc())
    ).all()
    matched_payout_ids: set[uuid.UUID] = set()
    if cum_payouts:
        payout_ids = [p.id for p in cum_payouts]
        matched_payout_ids = set(
            db.scalars(
                select(ReconciliationMatch.target_id).where(
                    ReconciliationMatch.workspace_id == ws_id,
                    ReconciliationMatch.target_type == "payout",
                    ReconciliationMatch.target_id.in_(payout_ids),
                    _active_match_filter(cutoff),
                )
            ).all()
        )
    unmatched_payouts = [
        {
            "payout_id": str(p.id),
            "provider_payout_id": p.provider_payout_id,
            "settlement_date": p.settlement_date.isoformat(),
            "currency_code": p.currency_code,
            "gross_minor": p.gross_minor,
            "fee_minor": p.fee_minor,
            "tax_on_fee_minor": p.tax_on_fee_minor,
            "chargeback_minor": p.chargeback_minor,
            "refund_minor": p.refund_minor,
            "net_minor": p.net_minor,
        }
        for p in cum_payouts
        if p.id not in matched_payout_ids
    ]

    # Pending lost chargeback debits unsettled as of to_date.
    cb_settled = (
        select(PayoutItem.id)
        .join(
            Payout,
            and_(
                Payout.workspace_id == PayoutItem.workspace_id,
                Payout.id == PayoutItem.payout_id,
            ),
        )
        .where(
            PayoutItem.workspace_id == ChargebackDebit.workspace_id,
            PayoutItem.chargeback_debit_id == ChargebackDebit.id,
            Payout.settlement_date <= to_date,
        )
        .exists()
    )
    pending_cb_rows = db.scalars(
        select(ChargebackDebit)
        .where(
            ChargebackDebit.workspace_id == ws_id,
            ChargebackDebit.effective_date <= to_date,
            ~cb_settled,
        )
        .order_by(ChargebackDebit.effective_date.asc(), ChargebackDebit.id.asc())
    ).all()
    pending_chargeback_debits = [
        {
            "debit_id": str(d.id),
            "chargeback_id": str(d.chargeback_id),
            "invoice_id": str(d.invoice_id),
            "effective_date": d.effective_date.isoformat(),
            "currency_code": d.currency_code,
            "amount_minor": d.amount_minor,
        }
        for d in pending_cb_rows
    ]

    # Pending processed refunds unsettled as of to_date.
    refund_settled = (
        select(PayoutItem.id)
        .join(
            Payout,
            and_(
                Payout.workspace_id == PayoutItem.workspace_id,
                Payout.id == PayoutItem.payout_id,
            ),
        )
        .where(
            PayoutItem.workspace_id == Refund.workspace_id,
            PayoutItem.refund_id == Refund.id,
            Payout.settlement_date <= to_date,
        )
        .exists()
    )
    pending_ref_rows = db.scalars(
        select(Refund)
        .where(
            Refund.workspace_id == ws_id,
            Refund.status == "processed",
            Refund.refund_date <= to_date,
            ~refund_settled,
        )
        .order_by(Refund.refund_date.asc(), Refund.id.asc())
    ).all()
    pending_refunds = [
        {
            "refund_id": str(r.id),
            "provider_refund_id": r.provider_refund_id,
            "invoice_id": str(r.invoice_id),
            "refund_date": r.refund_date.isoformat(),
            "currency_code": r.currency_code,
            "amount_minor": r.amount_minor,
        }
        for r in pending_ref_rows
    ]
    pending_refunds_at_cutoff_minor = sum(r.amount_minor for r in pending_ref_rows)

    collection = {
        **summary["collection"],
        "refund_debits_minor": refund_debits_minor,
    }
    reconciliation = {
        **summary["reconciliation"],
        "payouts_settled_refund_minor": payouts_settled_refund_minor,
        "pending_refunds_at_cutoff_minor": pending_refunds_at_cutoff_minor,
    }

    return {
        "workspace_id": str(ws_id),
        "from_date": from_date.isoformat(),
        "to_date": to_date.isoformat(),
        "currency_code": workspace.base_currency,
        "collection": collection,
        "reconciliation": reconciliation,
        "aging_buckets": aging["buckets"],
        "unmatched_bank_credits": unmatched_bank_credits,
        "exception_bank_credits": exception_bank_credits,
        "unmatched_payouts": unmatched_payouts,
        "pending_chargeback_debits": pending_chargeback_debits,
        "pending_refunds": pending_refunds,
    }


def build_reconciliation_export_csv(
    db: Session,
    *,
    workspace: Workspace,
    from_date: date,
    to_date: date,
) -> tuple[dict[str, Any], bytes]:
    """Build reconciliation report and formula-safe CSV export."""
    report = build_reconciliation_report(
        db,
        workspace=workspace,
        from_date=from_date,
        to_date=to_date,
    )
    headers = [
        "section",
        "key_or_id",
        "date",
        "reference",
        "description",
        "status",
        "currency_code",
        "amount_inr",
        "remaining_inr",
        "amount_minor",
        "remaining_minor",
    ]
    rows: list[list[Any]] = []
    currency = report["currency_code"]

    for group_name in ("collection", "reconciliation"):
        for k, v in report[group_name].items():
            is_count = k.endswith("_count")
            rows.append(
                [
                    f"summary_{group_name}",
                    sanitize_csv_text(k),
                    f"{report['from_date']}..{report['to_date']}",
                    "",
                    sanitize_csv_text(k),
                    "metric",
                    sanitize_csv_text(currency if not is_count else "COUNT"),
                    "" if is_count else format_minor_inr(int(v)),
                    "",
                    int(v),
                    "",
                ]
            )

    for c in report["unmatched_bank_credits"]:
        rows.append(
            [
                "unmatched_bank_credit",
                c["bank_transaction_id"],
                c["txn_date"],
                sanitize_csv_text(c["external_txn_ref"] or ""),
                sanitize_csv_text(c["raw_description"] or ""),
                sanitize_csv_text(c["reconciliation_status"]),
                sanitize_csv_text(currency),
                format_minor_inr(c["amount_minor"]),
                format_minor_inr(c["remaining_minor"]),
                c["amount_minor"],
                c["remaining_minor"],
            ]
        )

    for e in report["exception_bank_credits"]:
        rows.append(
            [
                "exception_bank_credit",
                e["bank_transaction_id"],
                e["txn_date"],
                sanitize_csv_text(e["external_txn_ref"] or ""),
                sanitize_csv_text(e["raw_description"] or ""),
                sanitize_csv_text(
                    f"{e['reconciliation_status']}:{e['duplicate_review_status']}"
                ),
                sanitize_csv_text(currency),
                format_minor_inr(e["amount_minor"]),
                "",
                e["amount_minor"],
                "",
            ]
        )

    for p in report["unmatched_payouts"]:
        rows.append(
            [
                "unmatched_payout",
                p["payout_id"],
                p["settlement_date"],
                sanitize_csv_text(p["provider_payout_id"]),
                "Unmatched settled payout",
                "settled",
                sanitize_csv_text(p["currency_code"]),
                format_minor_inr(p["net_minor"]),
                format_minor_inr(p["net_minor"]),
                p["net_minor"],
                p["net_minor"],
            ]
        )

    for d in report["pending_chargeback_debits"]:
        rows.append(
            [
                "pending_chargeback_debit",
                d["debit_id"],
                d["effective_date"],
                d["chargeback_id"],
                f"Unsettled lost chargeback on invoice {d['invoice_id']}",
                "pending_settlement",
                sanitize_csv_text(d["currency_code"]),
                format_minor_inr(d["amount_minor"]),
                format_minor_inr(d["amount_minor"]),
                d["amount_minor"],
                d["amount_minor"],
            ]
        )

    for r in report["pending_refunds"]:
        rows.append(
            [
                "pending_refund",
                r["refund_id"],
                r["refund_date"],
                sanitize_csv_text(r["provider_refund_id"]),
                f"Unsettled processed refund on invoice {r['invoice_id']}",
                "pending_settlement",
                sanitize_csv_text(r["currency_code"]),
                format_minor_inr(r["amount_minor"]),
                format_minor_inr(r["amount_minor"]),
                r["amount_minor"],
                r["amount_minor"],
            ]
        )

    return report, render_csv_bytes(headers, rows)


_STATEMENT_ENTRY_ORDER = {
    "invoice_issued": 0,
    "credit_note_issued": 1,
    "payment_applied": 2,
    "allocation_reversed": 3,
    "chargeback_debit": 4,
    "refund_processed": 5,
    "invoice_voided": 6,
}


def _customer_receipts_snapshot(
    db: Session,
    *,
    workspace: Workspace,
    customer_id: uuid.UUID,
    as_of_date: date,
) -> tuple[list[Receipt], dict[uuid.UUID, int], dict[uuid.UUID, int]]:
    """Return customer receipts confirmed at ``as_of_date``, allocations, and processed refunds."""
    ws_id = workspace.id
    cutoff = datetime.combine(
        as_of_date + timedelta(days=1),
        time.min,
        ZoneInfo(workspace.timezone),
    )
    all_receipts = list(
        db.scalars(
            select(Receipt)
            .where(
                Receipt.workspace_id == ws_id,
                Receipt.customer_id == customer_id,
                Receipt.receipt_date <= as_of_date,
            )
            .order_by(Receipt.receipt_date.asc(), Receipt.id.asc())
        ).all()
    )
    confirmed = _receipt_confirmed_at_cutoff(
        db, workspace_id=ws_id, receipts=all_receipts, cutoff=cutoff
    )
    alloc_by_rcpt: dict[uuid.UUID, int] = {}
    refund_by_rcpt: dict[uuid.UUID, int] = {}
    if confirmed:
        rec_ids = [r.id for r in confirmed]
        alloc_rows = db.execute(
            select(
                PaymentAllocation.receipt_id,
                func.coalesce(func.sum(PaymentAllocation.amount_minor), 0),
            )
            .where(
                PaymentAllocation.workspace_id == ws_id,
                PaymentAllocation.receipt_id.in_(rec_ids),
                PaymentAllocation.allocated_at < cutoff,
                or_(
                    PaymentAllocation.status == "active",
                    and_(
                        PaymentAllocation.status == "reversed",
                        PaymentAllocation.reversed_at >= cutoff,
                    ),
                ),
            )
            .group_by(PaymentAllocation.receipt_id)
        ).all()
        alloc_by_rcpt = {row[0]: int(row[1]) for row in alloc_rows}

        refund_rows = db.execute(
            select(
                Refund.receipt_id,
                func.coalesce(func.sum(Refund.amount_minor), 0),
            )
            .where(
                Refund.workspace_id == ws_id,
                Refund.receipt_id.in_(rec_ids),
                Refund.status == "processed",
                Refund.refund_date <= as_of_date,
            )
            .group_by(Refund.receipt_id)
        ).all()
        refund_by_rcpt = {row[0]: int(row[1]) for row in refund_rows}

    return confirmed, alloc_by_rcpt, refund_by_rcpt


def build_customer_statement(
    db: Session,
    *,
    workspace: Workspace,
    customer: Customer,
    from_date: date,
    to_date: date,
) -> dict[str, Any]:
    """Build reconciled customer statement with separated receipts & receivable ledger."""
    ws_id = workspace.id
    cust_id = customer.id
    tz = ZoneInfo(workspace.timezone)
    day_before = from_date - timedelta(days=1)
    start_ts = datetime.combine(from_date, time.min, tz)
    end_cutoff = datetime.combine(to_date + timedelta(days=1), time.min, tz)

    # Opening & closing receivable balances match shared as-of aging exactly.
    aging_open = build_aging_report(
        db,
        workspace=workspace,
        as_of_date=day_before,
        customer_id=cust_id,
    )
    aging_close = build_aging_report(
        db,
        workspace=workspace,
        as_of_date=to_date,
        customer_id=cust_id,
    )
    opening_balance_minor = int(aging_open["total_outstanding_minor"])
    closing_balance_minor = int(aging_close["total_outstanding_minor"])

    # Fetch all non-draft customer invoices that could appear on or before to_date.
    invoices = list(
        db.scalars(
            select(Invoice)
            .where(
                Invoice.workspace_id == ws_id,
                Invoice.customer_id == cust_id,
                Invoice.lifecycle_status.in_(("issued", "void")),
            )
            .order_by(Invoice.issue_date.asc(), Invoice.id.asc())
        ).all()
    )
    inv_map: dict[uuid.UUID, Invoice] = {inv.id: inv for inv in invoices}
    eligible_inv_ids: list[uuid.UUID] = []

    movements: list[dict[str, Any]] = []
    invoiced_minor = 0
    voided_minor = 0
    credit_notes_minor = 0
    payments_applied_minor = 0
    allocations_reversed_minor = 0
    chargebacks_minor = 0
    refunds_minor = 0

    for inv in invoices:
        vis_date = invoice_balance_effective_date(inv)
        if vis_date is None or vis_date > to_date:
            continue
        void_local_date: date | None = None
        if inv.lifecycle_status == "void" and inv.voided_at is not None:
            void_local_date = inv.voided_at.astimezone(tz).date()
            if void_local_date < from_date:
                # Voided strictly before period start; absent from opening and window.
                continue

        eligible_inv_ids.append(inv.id)
        if from_date <= vis_date <= to_date:
            # DEC-06: opening receivables are not new invoiced revenue, even
            # when their effective date falls inside the statement period.
            if not inv.is_opening_balance:
                invoiced_minor += int(inv.total_minor)
            movements.append(
                {
                    "entry_id": f"inv-{inv.id}",
                    "entry_type": "invoice_issued",
                    "entry_date": vis_date.isoformat(),
                    "invoice_id": str(inv.id),
                    "invoice_number": inv.invoice_number,
                    "receipt_id": None,
                    "reference": inv.invoice_number or str(inv.id),
                    "description": (
                        "Opening receivable invoice"
                        if inv.is_opening_balance
                        else "Issued invoice"
                    ),
                    "amount_minor": int(inv.total_minor),
                    "receivable_delta_minor": int(inv.total_minor),
                }
            )
        if void_local_date is not None and from_date <= void_local_date <= to_date:
            voided_minor += int(inv.total_minor)
            movements.append(
                {
                    "entry_id": f"void-{inv.id}",
                    "entry_type": "invoice_voided",
                    "entry_date": void_local_date.isoformat(),
                    "invoice_id": str(inv.id),
                    "invoice_number": inv.invoice_number,
                    "receipt_id": None,
                    "reference": inv.invoice_number or str(inv.id),
                    "description": inv.void_reason or "Invoice voided",
                    "amount_minor": int(inv.total_minor),
                    "receivable_delta_minor": -int(inv.total_minor),
                }
            )

    if eligible_inv_ids:
        # Credit notes in [from_date, to_date]
        cns = db.scalars(
            select(CreditNote)
            .where(
                CreditNote.workspace_id == ws_id,
                CreditNote.invoice_id.in_(eligible_inv_ids),
                CreditNote.status == "issued",
                CreditNote.issue_date >= from_date,
                CreditNote.issue_date <= to_date,
            )
            .order_by(CreditNote.issue_date.asc(), CreditNote.id.asc())
        ).all()
        for cn in cns:
            inv = inv_map[cn.invoice_id]
            credit_notes_minor += int(cn.amount_minor)
            movements.append(
                {
                    "entry_id": f"cn-{cn.id}",
                    "entry_type": "credit_note_issued",
                    "entry_date": cn.issue_date.isoformat(),
                    "invoice_id": str(inv.id),
                    "invoice_number": inv.invoice_number,
                    "receipt_id": None,
                    "reference": cn.credit_note_number,
                    "description": cn.reason or "Credit note issued",
                    "amount_minor": int(cn.amount_minor),
                    "receivable_delta_minor": -int(cn.amount_minor),
                }
            )

        # Allocations applied & reversed (each application counted once on allocated_at).
        alloc_rows = db.execute(
            select(PaymentAllocation, Receipt.reference)
            .join(
                Receipt,
                and_(
                    Receipt.workspace_id == PaymentAllocation.workspace_id,
                    Receipt.id == PaymentAllocation.receipt_id,
                ),
            )
            .where(
                PaymentAllocation.workspace_id == ws_id,
                PaymentAllocation.invoice_id.in_(eligible_inv_ids),
                PaymentAllocation.allocated_at < end_cutoff,
            )
            .order_by(PaymentAllocation.allocated_at.asc(), PaymentAllocation.id.asc())
        ).all()
        for alloc, receipt_ref in alloc_rows:
            inv = inv_map[alloc.invoice_id]
            alloc_local_date = alloc.allocated_at.astimezone(tz).date()
            if from_date <= alloc_local_date <= to_date:
                payments_applied_minor += int(alloc.amount_minor)
                movements.append(
                    {
                        "entry_id": f"alloc-{alloc.id}",
                        "entry_type": "payment_applied",
                        "entry_date": alloc_local_date.isoformat(),
                        "invoice_id": str(inv.id),
                        "invoice_number": inv.invoice_number,
                        "receipt_id": str(alloc.receipt_id),
                        "reference": receipt_ref or str(alloc.receipt_id),
                        "description": f"Payment applied to {inv.invoice_number or inv.id}",
                        "amount_minor": int(alloc.amount_minor),
                        "receivable_delta_minor": -int(alloc.amount_minor),
                    }
                )
            if (
                alloc.status == "reversed"
                and alloc.reversed_at is not None
                and start_ts <= alloc.reversed_at < end_cutoff
            ):
                rev_local_date = alloc.reversed_at.astimezone(tz).date()
                allocations_reversed_minor += int(alloc.amount_minor)
                movements.append(
                    {
                        "entry_id": f"alloc-rev-{alloc.id}",
                        "entry_type": "allocation_reversed",
                        "entry_date": rev_local_date.isoformat(),
                        "invoice_id": str(inv.id),
                        "invoice_number": inv.invoice_number,
                        "receipt_id": str(alloc.receipt_id),
                        "reference": receipt_ref or str(alloc.receipt_id),
                        "description": f"Allocation reversed on {inv.invoice_number or inv.id}",
                        "amount_minor": int(alloc.amount_minor),
                        "receivable_delta_minor": int(alloc.amount_minor),
                    }
                )

        # Lost chargeback debits effective in [from_date, to_date]
        debits = db.scalars(
            select(ChargebackDebit)
            .where(
                ChargebackDebit.workspace_id == ws_id,
                ChargebackDebit.invoice_id.in_(eligible_inv_ids),
                ChargebackDebit.effective_date >= from_date,
                ChargebackDebit.effective_date <= to_date,
            )
            .order_by(ChargebackDebit.effective_date.asc(), ChargebackDebit.id.asc())
        ).all()
        for debit in debits:
            inv = inv_map[debit.invoice_id]
            chargebacks_minor += int(debit.amount_minor)
            movements.append(
                {
                    "entry_id": f"cb-{debit.id}",
                    "entry_type": "chargeback_debit",
                    "entry_date": debit.effective_date.isoformat(),
                    "invoice_id": str(inv.id),
                    "invoice_number": inv.invoice_number,
                    "receipt_id": str(debit.receipt_id),
                    "reference": str(debit.chargeback_id),
                    "description": f"Lost chargeback debit on {inv.invoice_number or inv.id}",
                    "amount_minor": int(debit.amount_minor),
                    "receivable_delta_minor": int(debit.amount_minor),
                }
            )

        # Processed refunds effective in [from_date, to_date]
        refunds = db.scalars(
            select(Refund)
            .where(
                Refund.workspace_id == ws_id,
                Refund.invoice_id.in_(eligible_inv_ids),
                Refund.status == "processed",
                Refund.refund_date >= from_date,
                Refund.refund_date <= to_date,
            )
            .order_by(Refund.refund_date.asc(), Refund.id.asc())
        ).all()
        for ref in refunds:
            inv = inv_map[ref.invoice_id]
            refunds_minor += int(ref.amount_minor)
            movements.append(
                {
                    "entry_id": f"rfnd-{ref.id}",
                    "entry_type": "refund_processed",
                    "entry_date": ref.refund_date.isoformat(),
                    "invoice_id": str(inv.id),
                    "invoice_number": inv.invoice_number,
                    "receipt_id": str(ref.receipt_id),
                    "reference": ref.provider_refund_id,
                    "description": ref.reason or f"Processed refund on {inv.invoice_number or inv.id}",
                    "amount_minor": int(ref.amount_minor),
                    "receivable_delta_minor": int(ref.amount_minor),
                }
            )

    movements.sort(
        key=lambda row: (
            row["entry_date"],
            _STATEMENT_ENTRY_ORDER.get(row["entry_type"], 99),
            row["reference"] or "",
            row["entry_id"],
        )
    )
    running = opening_balance_minor
    for row in movements:
        running += int(row["receivable_delta_minor"])
        row["running_balance_minor"] = running

    # Separate receipts & unapplied funds summary/table.
    open_rcpts, open_allocs, open_refunds = _customer_receipts_snapshot(
        db, workspace=workspace, customer_id=cust_id, as_of_date=day_before
    )
    unapplied_opening_minor = sum(
        max(
            0,
            int(r.amount_minor)
            - open_allocs.get(r.id, 0)
            - open_refunds.get(r.id, 0),
        )
        for r in open_rcpts
    )

    close_rcpts, close_allocs, close_refunds = _customer_receipts_snapshot(
        db, workspace=workspace, customer_id=cust_id, as_of_date=to_date
    )
    receipts_collected_in_period_minor = sum(
        int(r.amount_minor)
        for r in close_rcpts
        if from_date <= r.receipt_date <= to_date
    )
    receipts_payload: list[dict[str, Any]] = []
    unapplied_closing_minor = 0
    for r in close_rcpts:
        allocated_minor = close_allocs.get(r.id, 0)
        refunded_minor = close_refunds.get(r.id, 0)
        unapplied_minor = max(0, int(r.amount_minor) - allocated_minor - refunded_minor)
        unapplied_closing_minor += unapplied_minor
        receipts_payload.append(
            {
                "receipt_id": str(r.id),
                "receipt_date": r.receipt_date.isoformat(),
                "source_type": r.source_type,
                "reference": r.reference,
                "currency_code": r.currency_code,
                "amount_minor": int(r.amount_minor),
                "allocated_as_of_to_minor": allocated_minor,
                "refunded_as_of_to_minor": refunded_minor,
                "unapplied_minor": unapplied_minor,
                "in_period": from_date <= r.receipt_date <= to_date,
            }
        )

    return {
        "workspace_id": str(ws_id),
        "customer_id": str(cust_id),
        "customer_name": customer.name,
        "from_date": from_date.isoformat(),
        "to_date": to_date.isoformat(),
        "currency_code": workspace.base_currency,
        "summary": {
            "opening_balance_minor": opening_balance_minor,
            "invoiced_minor": invoiced_minor,
            "voided_minor": voided_minor,
            "credit_notes_minor": credit_notes_minor,
            "payments_applied_minor": payments_applied_minor,
            "allocations_reversed_minor": allocations_reversed_minor,
            "chargebacks_minor": chargebacks_minor,
            "refunds_minor": refunds_minor,
            "closing_balance_minor": closing_balance_minor,
            "aging_closing_balance_minor": int(aging_close["total_outstanding_minor"]),
            "ledger_closing_balance_minor": running,
        },
        "receivable_movements": movements,
        "receipts_summary": {
            "unapplied_opening_minor": unapplied_opening_minor,
            "receipts_collected_in_period_minor": receipts_collected_in_period_minor,
            "net_allocations_in_period_minor": payments_applied_minor - allocations_reversed_minor,
            "unapplied_closing_minor": unapplied_closing_minor,
        },
        "receipts": receipts_payload,
    }


def build_customer_statement_export_csv(
    db: Session,
    *,
    workspace: Workspace,
    customer: Customer,
    from_date: date,
    to_date: date,
) -> tuple[dict[str, Any], bytes]:
    """Build customer statement and formula-safe CSV export."""
    statement = build_customer_statement(
        db,
        workspace=workspace,
        customer=customer,
        from_date=from_date,
        to_date=to_date,
    )
    currency = statement["currency_code"]
    headers = [
        "section",
        "date",
        "entry_type",
        "reference",
        "invoice_number",
        "description",
        "currency_code",
        "amount_inr",
        "signed_impact_inr",
        "running_balance_or_unapplied_inr",
        "amount_minor",
        "signed_impact_minor",
        "running_balance_or_unapplied_minor",
    ]
    rows: list[list[Any]] = []
    s = statement["summary"]
    rows.append(
        [
            "summary_opening",
            statement["from_date"],
            "opening_balance",
            sanitize_csv_text(customer.name),
            "",
            "Opening receivable balance",
            sanitize_csv_text(currency),
            format_minor_inr(s["opening_balance_minor"]),
            "",
            format_minor_inr(s["opening_balance_minor"]),
            s["opening_balance_minor"],
            "",
            s["opening_balance_minor"],
        ]
    )
    for m in statement["receivable_movements"]:
        rows.append(
            [
                "receivable_movement",
                m["entry_date"],
                sanitize_csv_text(m["entry_type"]),
                sanitize_csv_text(m["reference"]),
                sanitize_csv_text(m["invoice_number"] or ""),
                sanitize_csv_text(m["description"]),
                sanitize_csv_text(currency),
                format_minor_inr(m["amount_minor"]),
                format_minor_inr(m["receivable_delta_minor"]),
                format_minor_inr(m["running_balance_minor"]),
                m["amount_minor"],
                m["receivable_delta_minor"],
                m["running_balance_minor"],
            ]
        )
    rows.append(
        [
            "summary_closing",
            statement["to_date"],
            "closing_balance",
            sanitize_csv_text(customer.name),
            "",
            "Closing receivable balance",
            sanitize_csv_text(currency),
            format_minor_inr(s["closing_balance_minor"]),
            "",
            format_minor_inr(s["closing_balance_minor"]),
            s["closing_balance_minor"],
            "",
            s["closing_balance_minor"],
        ]
    )
    for r in statement["receipts"]:
        rows.append(
            [
                "receipt",
                r["receipt_date"],
                sanitize_csv_text(r["source_type"]),
                sanitize_csv_text(r["reference"] or r["receipt_id"]),
                "",
                "Customer receipt (unapplied balance tracked separately)",
                sanitize_csv_text(r["currency_code"]),
                format_minor_inr(r["amount_minor"]),
                format_minor_inr(r["allocated_as_of_to_minor"]),
                format_minor_inr(r["unapplied_minor"]),
                r["amount_minor"],
                r["allocated_as_of_to_minor"],
                r["unapplied_minor"],
            ]
        )
    rs = statement["receipts_summary"]
    rows.append(
        [
            "summary_unapplied",
            statement["to_date"],
            "unapplied_receipt_funds",
            sanitize_csv_text(customer.name),
            "",
            "Unapplied customer receipt funds as of closing date",
            sanitize_csv_text(currency),
            format_minor_inr(rs["unapplied_closing_minor"]),
            "",
            format_minor_inr(rs["unapplied_closing_minor"]),
            rs["unapplied_closing_minor"],
            "",
            rs["unapplied_closing_minor"],
        ]
    )
    return statement, render_csv_bytes(headers, rows)
