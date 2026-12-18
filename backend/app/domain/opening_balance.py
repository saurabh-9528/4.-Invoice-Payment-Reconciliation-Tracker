"""DEC-06 opening-balance visibility and classification rules (T3.10-R).

Opening balances enter the workspace on their `effective_date`, never on the
original invoice dates:

* An opening receivable (a synthetic opening invoice, `is_opening_balance =
  true`) contributes to outstanding and aging only for `as_of >=
  effective_date`. Before that date it is absent from every balance even when
  its original invoice dates are earlier. Once visible, aging keeps using the
  preserved original invoice dates, including the original due date for the
  aging bucket.
* An opening credit (a receipt with `source_type = 'opening_balance'`) is
  stored with `receipt_date = effective_date`. It contributes to available
  funds only for `as_of >= effective_date`.
* An opening credit is pre-system funds: it has no bank cash behind it, so it
  is never a current cash collection and can never be linked to a bank
  transaction.

Ordinary invoices and cash receipts are deliberately unaffected: they keep the
visibility rules they had before this module existed.

The SQL expression returned by `invoice_visible_on_filter` mirrors
`invoice_visible_on` so that report queries and single-record balance
helpers cannot drift apart.
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import and_, or_

from app.models.core import Invoice, Receipt

OPENING_RECEIPT_SOURCE_TYPE = "opening_balance"


# ---------------------------------------------------------------------------
# Invoices
# ---------------------------------------------------------------------------

def is_opening_invoice(invoice: Invoice) -> bool:
    """True when the invoice is a synthetic opening-balance receivable."""
    return bool(invoice.is_opening_balance)


def invoice_balance_effective_date(invoice: Invoice) -> date | None:
    """Financial date from which the invoice may contribute to balances.

    Ordinary invoices become visible on their issue date; opening invoices
    become visible on their effective date, never on the original issue date.
    """
    if invoice.is_opening_balance:
        return invoice.opening_balance_effective_date
    return invoice.issue_date


def invoice_visible_on(invoice: Invoice, as_of: date | None) -> bool:
    """True when the invoice may contribute to balances on `as_of`.

    `as_of=None` means "no as-of bound" and every invoice is visible.
    """
    if not invoice.is_opening_balance:
        return True
    effective = invoice.opening_balance_effective_date
    if effective is None:
        return False
    if as_of is None:
        return True
    return effective <= as_of


def invoice_visible_on_filter(as_of: date):
    """SQL filter equivalent to `invoice_visible_on` for report queries."""
    return or_(
        and_(
            Invoice.is_opening_balance.is_(False),
            Invoice.issue_date.is_not(None),
            Invoice.issue_date <= as_of,
        ),
        and_(
            Invoice.is_opening_balance.is_(True),
            Invoice.opening_balance_effective_date.is_not(None),
            Invoice.opening_balance_effective_date <= as_of,
        ),
    )


# ---------------------------------------------------------------------------
# Receipts
# ---------------------------------------------------------------------------

def is_opening_receipt(receipt: Receipt) -> bool:
    """True when the receipt is an imported opening credit."""
    return receipt.source_type == OPENING_RECEIPT_SOURCE_TYPE


def receipt_balance_effective_date(receipt: Receipt) -> date | None:
    """Financial date from which the receipt may contribute to available funds.

    Opening credits store their effective date in `receipt_date`; ordinary
    receipts keep their own receipt date.
    """
    return receipt.receipt_date


def receipt_visible_on(receipt: Receipt, as_of: date | None) -> bool:
    """True when the receipt may contribute to available funds on `as_of`.

    `as_of=None` means "no as-of bound" and every receipt is visible.
    Ordinary cash receipts are never date-gated by this rule.
    """
    if not is_opening_receipt(receipt):
        return True
    if as_of is None:
        return True
    return receipt.receipt_date <= as_of


def receipt_has_bank_cash(receipt: Receipt) -> bool:
    """True when the receipt may be covered by / matched to bank cash.

    Opening credits are pre-system funds: they have no bank cash behind them,
    so they never count as a current cash collection.
    """
    return not is_opening_receipt(receipt)
