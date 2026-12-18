# Business Workflows and Financial Rules

This document is the **authoritative source** for domain terminology, state machines, monetary formulas, invariants, and worked financial examples across the entire documentation pack.

---

## 1. Domain Glossary (**Established**)

| Term | Authoritative Definition |
|---|---|
| **Invoice** | A formal request for payment issued by a workspace to a customer. Once issued, its billing details, line items, tax breakdown, and total are an immutable snapshot. |
| **Receipt** | A record of money received from a customer (via manual entry, direct bank transfer, or payment gateway capture). A receipt has a gross amount and may be unapplied, partially applied, or fully applied to invoices. |
| **Payment Allocation** | A link assigning a specific portion (or all) of a **Receipt** to a specific **Invoice** of the same customer. An invoice's paid amount is the sum of its active allocations (net of reversals). |
| **Credit Note** | An issued adjustment document reducing the net amount collectible on an issued invoice (e.g., for scope reduction, billing error, or post-issue discount) without mutating the original invoice snapshot. |
| **Bank Transaction** | A single imported line item (credit or debit) from a workspace's bank statement CSV, representing actual cash movement on a bank account. |
| **Payout** | A net settlement batch transferred by a payment gateway to the business's bank account (sum of gross captures minus gateway fees, taxes on fees, refunds, and chargeback adjustments). |
| **Reconciliation Match** | An auditable link connecting a **Bank Transaction** to one or more **Receipts** (direct bank payments) or to a gateway **Payout** (grouped settlement). |
| **Reversal** | An explicit, auditable compensating action that nullifies the financial effect of a prior **Payment Allocation**, **Receipt**, or **Reconciliation Match** while preserving both the original record and the reversal record in history. |

---

## 2. Independent State Machines (**Established**)

Invoice payment status and bank reconciliation are **strictly independent** dimensions. An invoice can be `paid` (via a verified gateway capture or manual receipt) before the corresponding bank settlement arrives, and a bank transaction can be `matched` to a payout without altering any invoice's payment status.

### 2.1 Invoice Lifecycle (`lifecycle_status`)

| From | To | Trigger | Authorized Actors | Preconditions & Balance Effects |
|---|---|---|---|---|
| *(new)* | `draft` | Create draft | Owner, Accountant, Staff | Editable line items and customer; no invoice number required yet; balance = `0` collectible. |
| `draft` | `issued` | Issue invoice | Owner, Accountant, Staff (with grant) | Valid customer, `>= 1` line item, total `> 0`, unique `invoice_number` in workspace/FY. Freezes snapshot; `invoice_outstanding` becomes `total`. |
| `draft` | *(deleted)* | Delete draft | Owner, Accountant, Staff | Allowed only while `draft`; hard-delete or soft-delete permitted. |
| `issued` | `void` | Void invoice | Owner, Accountant, Staff (with grant) | Period not closed; `active_allocations == 0` and `applied_credit_notes == 0`. Sets collectible amount to `0`; number remains reserved. |

### 2.2 Invoice Payment Status (`payment_status`)

Evaluated automatically inside the same transaction whenever an allocation, credit note, or reversal changes on an `issued` invoice:

| State | Condition (`effective_due = invoice_total - credit_notes_applied`) |
|---|---|
| `unpaid` | `allocated_net == 0` and `effective_due > 0` |
| `partial` | `0 < allocated_net < effective_due` |
| `paid` | `allocated_net >= effective_due` (if `allocated_net > effective_due`, e.g., post-payment credit note, excess is tracked as unapplied/overpayment credit for refund or reallocation) |

### 2.3 Overdue Status (`overdue_status`)

Derived dynamically from `due_date`, **workspace time zone** (e.g., `Asia/Kolkata`), `lifecycle_status`, `payment_status`, and the evaluation date:

| State | Condition |
|---|---|
| `not_applicable` | `lifecycle_status` is `draft` or `void`, OR `payment_status` is `paid`. |
| `not_overdue` | `lifecycle_status == 'issued'`, `payment_status` in `{unpaid, partial}`, and `as_of_date_in_workspace_tz <= due_date`. |
| `overdue` | `lifecycle_status == 'issued'`, `payment_status` in `{unpaid, partial}`, and `as_of_date_in_workspace_tz > due_date`. |

### 2.4 Bank Transaction Reconciliation (`reconciliation_status`)

| From | To | Trigger | Authorized Actors | Preconditions & Effects |
|---|---|---|---|---|
| *(import)* | `unmatched` | CSV row imported | Owner, Accountant | Not a confirmed duplicate; stored immutably. |
| `unmatched` | `suggested` | Matching engine runs | System | `>= 1` candidate invoice, receipt, or payout meets suggestion threshold. No balance changes. |
| `unmatched` / `suggested` / `partially_matched` | `partially_matched` | Partial match confirmed | Owner, Accountant | Period open; part of the bank credit is linked to a receipt/payout while remaining amount stays available for matching. |
| `unmatched` / `suggested` / `partially_matched` | `matched` | Full match confirmed | Owner, Accountant | Period open; selected target balances valid (not stale); full bank credit is reconciled (`remaining == 0`). |
| `unmatched` / `suggested` | `exception` | Flag exception | Owner, Accountant | Missing invoice, unknown sender, or discrepancy; creates a review case optionally assigned to a team member. |
| `unmatched` / `suggested` / `exception` | `ignored` | Ignore transaction | Owner, Accountant | Non-receivable item (e.g., bank interest, owner transfer) with mandatory reason. |
| `matched` / `partially_matched` | `unmatched` | Reverse match | Owner, Accountant | Period open; creates reversal record (`reconciliation_matches.status = 'reversed'`), recalculates receipt/invoice balances, and returns bank transaction to `unmatched` (or `partially_matched` if other active matches remain). |

---

## 3. Core Financial Workflows

### 3.1 Direct Bank Payment Without Double-Posting

```mermaid
flowchart TD
    BT["Bank Credit Imported (unmatched)"] --> Q{"Existing unlinked Receipt?"}
    Q -- "Yes (Manual receipt already recorded)" --> L["Link Bank Txn to Existing Receipt"]
    Q -- "No (Direct bank transfer)" --> C["Create Receipt + Allocation atomically"]
    L --> M["Mark Bank Txn = matched (No new receipt created)"]
    C --> M2["Mark Bank Txn = matched, Update Invoice payment_status"]
```

**Rule:** A bank transaction matched to an invoice **must check** whether an unlinked manual receipt already exists for that payment. If linked to an existing receipt, no new receipt is created. If no receipt exists, confirming the match creates exactly one `Receipt` (with `bank_transaction_id` set) and one `PaymentAllocation` inside the same database transaction.

### 3.2 Gateway Capture & Net Payout Settlement

```mermaid
sequenceDiagram
    participant C as Client Portal
    participant GW as Payment Gateway
    participant API as Backend API
    participant Bank as Bank CSV Import

    C->>GW: Pays ₹10,000 against INV-001
    GW->>API: Webhook payment.captured (₹10,000 gross)
    API->>API: Verify HMAC-SHA256 raw bytes & deduplicate event_id
    API->>API: Create Receipt (₹10,000) + Allocation (₹10,000 to INV-001)
    Note right of API: INV-001 payment_status = paid (Outstanding = ₹0)
    GW->>API: Webhook settlement.processed (Gross ₹10,000 - Fee ₹200 = Net ₹9,800)
    API->>API: Create Payout record (net = ₹9,800)
    Bank->>API: Upload Bank CSV showing +₹9,800 credit
    API->>API: Suggest & Confirm Match: Bank Txn (₹9,800) <-> Payout (₹9,800)
    Note right of API: Invoice stays ₹10,000 paid; Bank Txn = matched
```

---

## 4. Monetary Representation, Rounding & Formulas (**Established** / **Proposed**)

### 4.1 Storage & Validation
- **Minor Units (**Established**):** All monetary amounts are stored as `BIGINT` minor units (`paise` for `INR`, where `100 paise = ₹1.00`) paired with an ISO 4217 `currency_code` (`INR`).
- **Rounding (**Proposed**):** Line-item totals (`quantity * unit_price`), discounts, and per-line GST (`CGST`, `SGST`, `IGST`) are rounded to the nearest integer paisa using **round half-up** (`ROUND_HALF_UP`). Invoice totals are the exact integer sum of rounded line subtotals and rounded line taxes—never re-rounded at the grand total.
- **Validation (**Established**):**
  - Receipt `amount > 0`
  - Allocation `amount > 0`
  - Invoice `total > 0` on issue
  - Credit note `amount > 0` and `<= invoice_total - prior_credit_notes` (unless overpayment handling is triggered)

### 4.2 Authoritative Formulas

Let all sums exclude records whose `status == 'reversed'` or `lifecycle_status == 'void'`:

1. **Invoice Effective Total:**
   $$\text{effective\_total} = \text{invoice\_total} - \sum \text{applied\_credit\_notes}$$
2. **Invoice Outstanding:**
   $$\text{invoice\_outstanding} = \max\left(0,\ \text{effective\_total} - \sum \text{active\_allocations} + \sum \text{refunded\_allocations}\right)$$
3. **Payment Availability (Unapplied Balance):**
   $$\text{payment\_available} = \text{receipt\_amount} - \sum \text{active\_allocations\_from\_receipt} - \sum \text{refunded\_unapplied\_amount}$$
4. **Net Gateway Payout:**
   $$\text{net\_payout} = \sum \text{gross\_captures} - \sum \text{gateway\_fees} - \sum \text{fee\_taxes} - \sum \text{deducted\_refunds} - \sum \text{chargeback\_debits}$$
5. **Historical Aging (As-Of Date $D$):**
   For any `issued` invoice with `issue_date <= D` (and not voided on or before $D$):
   $$\text{outstanding}(D) = \max\left(0,\ \text{invoice\_total} - \sum_{\text{date} \le D} \text{credit\_notes} - \sum_{\text{date} \le D} \text{allocations\_net\_of\_reversals\_by\_D}\right)$$
   Buckets (`Current`, `1–30`, `31–60`, `61–90`, `90+` days) are computed from `(D - due_date)` in days.

---

## 5. Integrity Invariants & Concurrency Controls (**Established**)

1. **No Over-Allocation:** For every receipt, $\sum \text{active\_allocations} \le \text{receipt\_amount}$. For every invoice, $\sum \text{active\_allocations}$ cannot exceed $\text{invoice\_outstanding}$ at confirmation time unless explicitly flagged as an overpayment.
2. **Same-Customer Constraint:** A `PaymentAllocation` may only link a `Receipt` and an `Invoice` belonging to the **same `workspace_id` and `customer_id`**.
3. **No Cross-Workspace Linking:** Every foreign key and service query is scoped by `workspace_id`.
4. **Atomic Writes & Stale Confirmation Guard:** Confirming a match or allocation acquires row-level locks (`SELECT ... FOR UPDATE`) on the target bank transaction, receipt, and invoice(s), verifies `version` / expected outstanding balance, and commits all updates in one ACID transaction. Stale confirmations return `409 Conflict` and refresh suggestions.
5. **Idempotency:** Write endpoints (`POST /receipts`, `POST /allocations`, `POST /reconciliation/matches`) accept an `Idempotency-Key` header. Gateway webhooks deduplicate on `(provider, provider_event_id)`.

---

## 6. CSV Deduplication & Matching Rules

### 6.1 Overlapping CSV Imports (**Established**)
- **Confirmed Duplicate:** Exact match on `(bank_account_id, external_txn_ref)` when `external_txn_ref` (e.g., bank UTR/reference) is present, OR exact match on normalized `(bank_account_id, txn_date, direction, amount_minor, normalized_description, running_balance_minor)`. Confirmed duplicates are automatically skipped with `0` financial effect.
- **Possible Duplicate:** Same `(bank_account_id, txn_date, direction, amount_minor)` where `external_txn_ref` is missing or differs (e.g., two legitimate ₹8,000 UPI receipts on the same day). Flagged for reviewer confirmation (`Keep as New` vs `Skip as Duplicate`)—never silently dropped.

### 6.2 Matching Rules & Suggestion Refresh (**Established**)
- **Allocated Refund Coordination (**Established**):** An allocated refund requires a coordinated adjustment to `payment_allocations` inside the same database transaction so both `invoice_outstanding` and `payment_available` remain valid.
- **No Amount-Only Auto-Pay:** Amount equality alone is **never** sufficient to mark an invoice `paid`. When two invoices share an identical outstanding amount without a strong reference match, the UI displays `"Review needed"` and keeps confirmation disabled until a reviewer selects the target invoice and enters an allocation.
- **Visible Evidence:** Every suggestion displays: (1) amount delta, (2) reference/UTR match, (3) customer name similarity in narration, (4) date proximity to `due_date`/`issue_date`, and (5) current open balance.
- **Suggestion Refresh:** Whenever an invoice's outstanding balance changes (via manual receipt, another match, credit note, or reversal), pending suggestions referencing that invoice are invalidated or recomputed before display.

---

## 7. Period Close, Reversals & Unresolved Rules

- **Period Close (**Proposed**):** A workspace-level calendar month (e.g., `2026-11`) marked `closed` by an `Owner` or `Accountant`. While closed, creating/editing/voiding invoices, recording receipts, confirming matches, or reversing transactions with an effective date inside the closed period is blocked (`422 Period Closed`).
- **Authorized Reopening (**Proposed**):** Only an `Owner` (or explicitly authorized `Accountant`) may reopen a closed period with a mandatory `reason`. Reopening and any subsequent backdated adjustment emit high-severity audit events; historical reports as of that period's end date reflect the adjusted state once re-closed.

### Unresolved Rules (**Open**)

| Rule | Open Question | Target Phase |
|---|---|---|
| **Gateway Fee Discrepancies** | How to handle minor rounding or unexpected gateway fee adjustments between webhook estimate and final settlement CSV. | Phase 4 (Gateway & Month-End) |
| **Chargeback Resolution** | Whether a disputed/lost chargeback reverses the original invoice allocation (reopening `invoice_outstanding`) or books a separate bad-debt/dispute adjustment. | Phase 4 (Gateway & Month-End) |
| **Statutory Invoice Fields** | Exact mandatory GST/SAC/Place-of-Supply validation rules for unregistered vs. GST-registered workspaces. | Phase 1 (Billing Foundation) |

**Resolved rule — Opening Balances:** `DEC-06` was approved on 2026-12-15. Opening receivables use synthetic opening-balance invoices; opening credits use unapplied opening-credit receipts. Both preserve source-row provenance and require a financial `effective_date`. Original invoice dates remain separate and drive aging after the effective date becomes visible. Opening receivables are included in outstanding and aging but excluded from new invoiced revenue; opening credits are included in available funds but excluded from current cash collections. Opening invoices are excluded from portal and PDF surfaces.

---

## 8. Worked Examples (Authoritative Test Fixtures) (**Established**)

| # | Scenario | Expected Result |
|---|---|---|
| **EX-01** | `₹20,000` (`2,000,000` paise) issued invoice; confirmed receipts of `₹12,000` then `₹8,000`. | Outstanding becomes `₹8,000` (`partial`), then `₹0` (`paid`). |
| **EX-02** | One `₹15,000` receipt applied to `₹6,000` and `₹9,000` invoices for the same customer. | Both invoices become `paid` (`₹0` outstanding); `payment_available` becomes `₹0`; further allocation of that receipt is blocked (`409 Conflict`). |
| **EX-03** | `₹10,000` gateway capture with `₹200` fee and `₹9,800` bank credit. | Invoice shows `₹10,000` `paid`. Payout record shows `₹9,800` net. Bank credit of `₹9,800` matches the payout (`matched`). |
| **EX-04** | Two open invoices each have `₹8,000` outstanding; bank CSV shows `+₹8,000`. | Both invoices appear as `suggested` with evidence. Neither changes from `unpaid` until a reviewer confirms the correct match. |
| **EX-05** | Same bank CSV uploaded twice, or same verified webhook event delivered twice. | Zero duplicate bank transactions, receipts, or allocations; idempotent `200`/`409` handling. |
| **EX-06** | Confirmed match is reversed with reason `"Matched to wrong customer invoice"`. | Invoice outstanding and receipt availability recalculate to pre-match values; bank transaction returns to `unmatched`; both original match and reversal remain visible in audit history. |
