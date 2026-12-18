# API and Integration Design

## 1. API Conventions (**Proposed**)

- **Authentication & CSRF (`DEC-11`):** Workspace routes authenticate solely via an `HttpOnly`, `SameSite=Lax`, `Secure` (prod) `session_token` cookie (`POST /v1/auth/login`, `POST /v1/auth/logout`, `GET /v1/auth/me`). Login returns user metadata only (no raw session ID or Bearer token). State-changing requests require an explicit trusted `Origin` (or `Referer` origin). Client Portal token authentication (`/v1/portal/...`) remains in its planned phase.
- **Base Path:** `/v1/auth/...`, `/v1/workspaces/{id}/...` (authenticated workspace routes), `/v1/webhooks/{provider}` (signed provider callbacks), and `/v1/portal/...` (token-scoped client portal routes).
- **Workspace Scoping:** Passed explicitly in the `/v1/workspaces/{id}/...` path. Every handler validates active membership and role/permission grants before touching data.
- **Pagination & Filtering:** Cursor-based pagination (`?cursor=...&limit=50`, max `100`) on large lists (`bank-transactions`, `invoices`, `audit-events`), returning `{ "items": [...], "next_cursor": "..." }`.
- **Idempotency:** All financial `POST` endpoints require or accept `Idempotency-Key: <uuid>` (stored per `(workspace_id, route, key)` for 24h; replay returns cached response, mismatched payload returns `422`).
- **Error Envelope:**
  ```json
  {
    "error": {
      "code": "CONFLICT_STALE_BALANCE",
      "message": "Invoice INV-2026-0042 outstanding balance changed since suggestion was loaded.",
      "details": { "expected_outstanding_minor": 800000, "actual_outstanding_minor": 0 }
    }
  }
  ```

---

## 2. Core Endpoints (**Proposed**)

| Journey | Method & Path | Roles | Key Behavior & Conflict Handling |
|---|---|---|---|
| **Customers** | `GET / POST /customers`, `GET / PATCH /customers/{id}`, `POST /customers/{id}/archive` | Staff+ (write), Auditor+ (read) | Search by name/GSTIN/email; archive preserves historical issued invoice snapshots. |
| **Invoices** | `GET / POST /invoices`, `GET / PATCH /invoices/{id}`, `POST /invoices/{id}/issue`, `POST /invoices/{id}/void` | Staff+ (drafts); Accountant / granted Staff (`issue`/`void`) | Ordinary commercial invoices (`DEC-05`, `tax_total_minor = 0`); server-side `ROUND_HALF_UP` paise totals. `PATCH` allowed only in `draft` (`409` if issued/void). `issue` locks invoice & workspace (`FOR UPDATE`), assigns `PREFIX-FY-SEQ`, freezes `supplier_snapshot` & `customer_snapshot`, and rejects repeat issue (`409`). `void` requires `reason` and fails (`409`) if credit notes/payments exist. |
| **Quotes (T3.7)** | `POST /quotes`, `GET /quotes`, `GET /quotes/{id}`, `PATCH /quotes/{id}`, `POST /quotes/{id}/accept`, `POST /quotes/{id}/convert` | Auditor+ (read), Staff+ (write/convert) | Workspace-scoped quote lifecycle (`draft` \| `sent` \| `accepted` \| `declined` \| `converted`) with `ROUND_HALF_UP` paise line totals (`tax_total_minor = 0`), trusted-origin checks on writes, `PATCH` `expected_version` guard (`409` stale edit), and atomic `FOR UPDATE` conversion (`201` initial, `200` repeat with original `draft_invoice_id` and persisted totals). See §3.6. |
| **Recurring Templates (T3.9-B)** | `POST /recurring-templates`, `GET /recurring-templates` | Staff+ (create), Auditor+ (list) | JSON create with an active same-workspace customer, interval/count, first scheduled date, and line items; server derives `anchor_day` from the first scheduled date and creates the template, lines, initial pending occurrence, and `recurring_template.created` audit event atomically. List is workspace-scoped, newest first. See §5. |
| **Credit Notes** | `POST /invoices/{id}/credit-notes` | Accountant / granted Staff (`can_issue_invoice`) | Validates `0 < amount_minor <= total_minor - prior_credits` under `FOR UPDATE` lock (`409` on over-credit); sets `payment_status = 'paid'` when collectible reaches `0`. |
| **Manual Receipts & Allocations** | `POST /receipts`, `POST /receipts/{id}/allocations` | Accountant+ | Validates same `customer_id`, `amount_minor <= payment_available`, and `amount_minor <= invoice_outstanding`. Returns `409` on over-allocation or stale version. |
| **Preview Statement (Step 1)** | `POST /imports` | Accountant+ | Multipart CSV upload; returns `batch_id`, `processing_status`, column mapping preview, row validation errors, and `possible_duplicate` candidates. |
| **Commit Statement (Step 2)** | `POST /imports/{batchId}/commit` | Accountant+ | Commits reviewed rows once (with duplicate decisions); returns `accepted`, `skipped`, and `rejected` counts. |
| **Opening Balance Preview (T3.10-P)** | `POST /opening-balance-imports`, `GET /opening-balance-imports/{batchId}`, `GET /opening-balance-imports/{batchId}/error-csv` | Owner / Accountant | Multipart CSV upload with an explicit column mapping; persists a draft batch and its rows only (no invoice, receipt, allocation, balance change, or audit event). Classifies identical file replay, committed duplicates, changed-payload conflicts, and duplicate source-row references inside one file. See §3.3. |
| **Opening Balance Commit (T3.10-C)** | `POST /opening-balance-imports/{batchId}/commit` | Owner / Accountant | Re-checks the locked batch, source-row identity, customer eligibility and effective-date period status, then creates issued synthetic opening invoices (separate `OB-...` identifier, regular invoice sequence unchanged) and unapplied `opening_balance` receipts, with row links, batch counts, one financial audit event per committed record and the idempotency result in one transaction. See §3.4. |
| **Opening Balance Reporting (T3.10-R)** | `GET /reports/aging?as_of=YYYY-MM-DD`, `GET /invoices`, `GET /receipts`, `POST /receipts/{id}/allocations`, `POST /reconciliations` | Auditor+ (read), Accountant+ (write) | Opening balances enter the balance sheet on their `effective_date`, never on the original invoice dates: an opening receivable is absent from outstanding/aging before that date and is bucketed on its preserved original due date from that date onward; an opening credit is available funds from that date onward and never carries bank cash. Opening invoices are excluded from new invoiced-revenue KPIs; ordinary invoices and cash receipts are unchanged. See §3.5. |
| **Reconciliation Workbench** | `GET /bank-transactions/{transactionId}/suggestions`, `POST /reconciliations` | Auditor+ (read), Accountant+ (match) | `POST /reconciliations` accepts `bank_transaction_id`, `target_type` (`invoice` \| `receipt` \| `payout`), allocations, and `expected_version`. Returns `409` on stale state. |
| **Exceptions & Reversals** | `POST /bank-transactions/{id}/exception`, `POST /reconciliations/{matchId}/reverse` | Accountant+ | Reversal requires non-empty `reason`; returns `422` if effective date is in a `closed` period. |
| **Period Close** | `POST /periods/{ym}/close`, `POST /periods/{ym}/reopen` | Owner, Accountant (`close`); Owner (`reopen`) | `reopen` requires `reason` and emits high-severity audit event. |
| **Reports & Exports** | `GET /reports/aging?as_of=YYYY-MM-DD`, `GET /reports/reconciliation`, `GET /reports/aging/export.csv` | Auditor (with export grant)+ | Streaming CSV export; historical `as_of` reconstructed from immutable dates with drill-down identifiers. |
| **Client Portal** | `GET /v1/portal/invoices/{token}`, `POST /v1/portal/invoices/{token}/pay` | Public (Scoped Token) | Returns sanitized invoice summary and PDF download URL; `POST /pay` (T4.1) initiates or replays a pending local `sandbox` payment for the full live outstanding. See §6.2. |
| **Sandbox Payments (T4.1)** | `POST /v1/workspaces/{workspace_id}/sandbox-payments/{payment_id}/simulate` | Accountant+ (`RECONCILIATION_WRITE`); trusted origin required | Simulates local `sandbox` success/failure events. Authorization, origin, sandbox gate, and payment workspace are checked before event lookup; matching stored events replay verbatim before state rechecks; conflicting event IDs return generic `409 EVENT_ID_CONFLICT`; rejected successes atomically supersede the payment and store the error result with zero receipt/allocation writes; passing success creates one confirmed `gateway` receipt and one active allocation. See §6.1. |

### Example: Confirm Direct Bank Match (`POST /v1/workspaces/{id}/reconciliations`)
**Request:**
```json
{
  "bank_transaction_id": "9f1c2e40-8b1a-4c3d-9e2a-111111111111",
  "mode": "direct_invoice",
  "allocations": [
    { "invoice_id": "2a3b4c5d-0001-0001-0001-222222222222", "amount_minor": 600000 },
    { "invoice_id": "2a3b4c5d-0002-0002-0002-333333333333", "amount_minor": 900000 }
  ],
  "expected_bank_txn_version": 1
}
```
**Response (`201 Created`):**
```json
{
  "match_id": "77777777-1111-2222-3333-444444444444",
  "receipt_id": "88888888-1111-2222-3333-444444444444",
  "bank_transaction_status": "matched",
  "updated_invoices": [
    { "invoice_id": "2a3b4c5d-0001-0001-0001-222222222222", "payment_status": "paid", "outstanding_minor": 0 },
    { "invoice_id": "2a3b4c5d-0002-0002-0002-333333333333", "payment_status": "paid", "outstanding_minor": 0 }
  ]
}
```

---

## 3. Initial Bank CSV Contract (**Proposed**)

### 3.1 Synthetic CSV Example
```csv
txn_date,description,reference_no,debit_inr,credit_inr,balance_inr
2026-11-15,NEFT-CR-ACME STUDIO-INV2026001,UTR982341120,,15000.00,245000.00
2026-11-16,UPI/432198765/RAZORPAY SETTLEMENT,RZPSET9912,,9800.00,254800.00
2026-11-16,UPI/998877665/CLIENT A,,8000.00,262800.00
```

### 3.2 Column Mapping, Validation & Duplicate Rules
- **Mapping UI:** User maps CSV headers to canonical fields: `txn_date` (required), `description` (required), `reference_no` (optional), `credit` / `debit` or signed `amount` (required), `running_balance` (optional).
- **Invalid-Row Handling:** Rows with unparseable dates, non-numeric amounts, or both `debit > 0` and `credit > 0` are rejected into an error report downloadable as CSV; valid rows in the same batch still import (partial success).
- **Duplicate Handling:** Evaluated per rules in [Workflows & Financial Rules §6.1](./02-workflows-and-financial-rules.md#61-overlapping-csv-imports-established).

### 3.3 Opening-Balance CSV Preview Contract (**Implemented — T3.10-P**)

Base path: `/v1/workspaces/{workspace_id}/opening-balance-imports`. Authorization is the existing workspace context plus `reconciliation:write` (Owner and Accountant; Staff and Auditor receive `403`). The preview write additionally requires a trusted `Origin`/`Referer` header. The contract follows `DEC-06` Option A (`docs/13` §8.6) on schema head `t310a1b2c3d4e`.

#### `POST /opening-balance-imports` — preview

- **Request:** `multipart/form-data` with `file` (UTF-8 CSV) and `column_mapping` (JSON object mapping canonical field names to CSV header names).
- **Required mappings:** `source`, `source_row_reference`, `row_type`, `customer_ref`, `effective_date`, `amount`. Optional mappings: `original_issue_date`, `original_due_date` (required only for receivable rows), `original_invoice_number`, `description`. An unsupported canonical key, an unmapped required field, or a mapped column absent from the header returns `422`.
- **File rules:** one file represents exactly one logical `source`; a file with no source value or with more than one distinct source returns `422`.
- **Row rules:** `effective_date` is required for both row types; original invoice dates are preserved separately with `original_issue_date <= effective_date` and `original_due_date >= original_issue_date` (an original due date after the effective date is allowed); credit rows carry no original dates; `amount` is a positive INR value with at most two decimals parsed exactly into paise; `customer_ref` resolves to exactly one customer in the active workspace by UUID or by email.
- **Response (`201 Created`):** `batch_id`, `status`, `source`, `filename`, `file_sha256`, counts (`total_rows`, `eligible_rows`, `imported_rows`, `duplicate_rows`, `conflict_rows`, `error_rows`), the parsed `header` and `column_mapping`, and every row with `status` (`eligible` | `invalid` | `duplicate` | `conflict`) and its row-level `errors`.
- **Classification:** identical file replay returns the existing batch with `200 OK` and `replayed: true`; a row whose source-row reference is already committed with the same canonical payload is a `duplicate`; a changed canonical payload for a committed reference is a `conflict`; inside one file, a source-row reference that occurs more than once forms a conflict group — every row in that group is reported as a `conflict` even when the payloads are identical, so no row in the group may be committed.
- **Side effects:** a draft `opening_balance_imports` batch and its `opening_balance_import_rows` only. No invoice, receipt, allocation, balance change, or audit event is created. The period-close guard for `effective_date` remains a commit-time rule (`422 Period Closed`).
- **Idempotency:** an optional `Idempotency-Key` header returns the cached response for the same request and rejects the same key with a changed payload (`409`).

#### `GET /opening-balance-imports/{batch_id}` — batch detail

Returns the batch metadata, counts, and every classified row with its row-level errors. A batch outside the caller's workspace returns `404`.

#### `GET /opening-balance-imports/{batch_id}/error-csv` — downloadable error CSV

Returns `text/csv` (attachment `opening-balance-{batch_id}-errors.csv`) with every row that is not eligible to commit (invalid, duplicate, conflicting) and its reasons, so reviewers can correct and re-upload the source file.

### 3.4 Opening-Balance CSV Commit Contract (**Implemented — T3.10-C**)

Base path: `/v1/workspaces/{workspace_id}/opening-balance-imports/{batch_id}/commit`. Same authorization as the preview: workspace context plus `reconciliation:write` (Owner and Accountant; Staff and Auditor receive `403`), and a trusted `Origin`/`Referer` header. The contract follows `DEC-06` Option A (`docs/13` §8.6) on schema head `t310a1b2c3d4e`.

#### `POST /opening-balance-imports/{batch_id}/commit` — commit

- **Request:** no body. An optional `Idempotency-Key` header is accepted; its scope is the commit route template, so reusing one key for a different batch is rejected as a changed payload (`409`).
- **Locking and re-checks:** the workspace row is locked first (unified lock order), then the batch and its rows. Commit re-checks, at commit time only: the source-row identity against rows committed by another import, the customer eligibility (an active customer of the active workspace), and the closed-period status of every effective date. A closed period rejects the whole commit with `422 PERIOD_CLOSED` and zero financial records or financial audit events; an ineligible customer rejects the whole commit with `422 CUSTOMER_NOT_ELIGIBLE`.
- **Row handling:** a row that became a duplicate after the preview is skipped, and a row that became a conflict is rejected. Neither creates a financial record or a financial audit event. Rows that were invalid or conflicting at preview time are never committed.
- **Opening receivable:** an issued synthetic invoice with `is_opening_balance = true`, `opening_balance_effective_date` set to the row's effective date, `issue_date`/`due_date` set to the **original** invoice dates, the imported amount in paise, one invoice line for the imported amount, and a separate `OB-<batch>-<row>` identifier. The regular `PREFIX-FY-SEQ` invoice sequence is **not** advanced.
- **Opening credit:** a confirmed `opening_balance` receipt dated on the row's effective date, with the imported amount in paise and the source-row reference as its reference. It carries no allocation, so it is unapplied.
- **Response (`201 Created`):** `batch_id`, `status`, `source`, counts (`total_rows`, `committed_rows`, `duplicate_rows`, `conflict_rows`, `error_rows`), the created `invoice_ids` and `receipt_ids`, and every row with its final `status` (`committed` | `duplicate` | `conflict` | `invalid`) and errors. Committing an already-committed batch is a no-op that returns `200 OK` with `replayed: true` and creates zero new financial records or financial audit events.
- **Atomicity:** the financial records, the row links, the batch counts, one financial audit event per committed record (`opening_balance.invoice_committed` / `opening_balance.receipt_committed`, carrying the batch ID, row ID, source, source-row reference, effective date, amount and target record ID), and the idempotency result are written in one transaction. A failure rolls all of them back together and leaves the draft batch retryable.
- **Excluded surfaces:** an opening invoice cannot receive a client portal link and cannot be rendered as a client-facing PDF (`409` on both routes).

### 3.5 Opening-Balance Reporting & Balance Rules (**Implemented — T3.10-R**)

Opening balances are visible from their `effective_date`, never from the original invoice dates. The rules below are implemented in `backend/app/domain/opening_balance.py` and applied by the aging report, the invoice list, the receipt balances, the allocation caps and the bank-match route. Ordinary invoices and cash receipts keep their previous behaviour.

#### `GET /reports/aging?as_of=YYYY-MM-DD` — aging & outstanding

- An ordinary issued invoice joins the report when `issue_date <= as_of`.
- An opening invoice joins the report only when `opening_balance_effective_date <= as_of`. For any earlier `as_of` it is absent, even though its original invoice dates are earlier.
- Once visible, the aging item uses the preserved original dates: `issue_date` and `due_date` are the original invoice dates, `days_past_due` and the bucket (`current`, `days_1_30`, `days_31_60`, `days_61_90`, `days_90_plus`) are derived from the **original due date**, never from the effective date.
- `total_outstanding_minor` and the bucket amounts include visible opening invoices; allocations are still netted at the requested `as_of`.

#### `GET /invoices` — invoice balances and KPI inputs

- `is_opening_balance` and `opening_balance_effective_date` are returned for every invoice so reporting surfaces can separate opening receivables from ordinary revenue.
- `outstanding_minor` is `0` and `overdue_status` is `not_applicable` for an opening invoice whose effective date is in the future; from its effective date onward the invoice behaves like any other issued receivable (original due date drives `overdue_status`).
- The dashboard "Invoiced (Issued)" tile sums `total_minor` over issued invoices **excluding** `is_opening_balance` invoices; the "Outstanding" and "Overdue" tiles keep them (aging semantics).

#### `GET /receipts`, `GET /receipts/{id}` — available funds

- `payment_available_minor` is the available funds of the receipt. An opening credit (`source_type = 'opening_balance'`) is available only from its effective date (`receipt_date`) onward; before that date it is `0`.
- `bank_coverage_remaining_minor` is `0` for an opening credit: it is pre-system funds with no bank cash behind it, so it can never become a current cash collection. Ordinary receipts keep their previous values.

#### `POST /receipts/{id}/allocations` — allocating an opening credit

- An opening credit can be allocated under the existing same-customer and no-over-allocation rules once it is effective. Allocating it reduces `payment_available_minor` / `receipt_available_minor` and the target invoice's outstanding.
- An allocation never creates a cash collection: the allocation carries no `reconciliation_match_id`, the receipt keeps `bank_transaction_id = null`, and no `reconciliation_matches` row is written.
- Before its effective date the opening credit has no availability, so the allocation is rejected with `409` (availability `0` paise). A not-yet-effective opening invoice has no outstanding, so allocating to it is rejected with `409` as well.

#### `POST /reconciliations` — bank-match guard

- Linking an opening credit to a bank transaction is rejected with `409 CONFLICT_RECEIPT_INELIGIBLE`. An opening credit is pre-system funds and must never appear as a current cash collection.
- A bank credit may still be matched to an opening invoice from its effective date onward: the opening invoice is a real receivable and is not a cash collection by itself.

### 3.6 Quotes & Quote-to-Draft Conversion Contract (**Implemented — T3.7**)

Base path: `/v1/workspaces/{workspace_id}/quotes` (`backend/app/api/quotes.py`, registered in `backend/app/main.py`). All routes authenticate via `session_token` cookie (`401` unauthenticated) and resolve `WorkspaceContext` (`403` for non-members/suspended memberships; cross-workspace `quote_id` or `customer_id` returns `404`). Read routes require `Permission.WORKSPACE_READ` (`owner`, `accountant`, `staff`, `auditor`). All `POST` and `PATCH` write routes require `Permission.BILLING_WRITE_DRAFT` (`owner`, `accountant`, `staff`; `auditor` denied `403`) plus `verify_trusted_origin` (`403` on missing or untrusted `Origin`/`Referer`).

- **Supported schema fields (`quotes` + `quote_lines`):** `id`, `workspace_id`, `customer_id`, `reference_number` (`<= 32` chars, unique per workspace), `status` (`draft` | `sent` | `accepted` | `declined` | `converted`), `quoted_amount_minor` (`> 0`), `quoted_date` (defaults to `workspace_today(workspace.timezone)`), `valid_until` (`>= quoted_date`), `converted_invoice_id`, `version`, `created_at`, `updated_at`, and `lines` (`line_order`, `description`, `sac_hsn_code`, `quantity_milli > 0`, `unit_price_minor >= 0`, `tax_rate_bps = 0`, `tax_amount_minor = 0`, `line_total_minor = round_half_up_line_subtotal(quantity_milli, unit_price_minor)`).
- **`POST /quotes` (`201 Created`):** Locks the workspace, validates active same-workspace customer (`404` otherwise) and `>= 1` lines with `quoted_amount_minor > 0` (`422` otherwise; duplicate `reference_number` returns `409`), creates the `draft` quote + lines, records `quote.created` in `audit_events`, and returns `QuoteOut`.
- **`GET /quotes` & `GET /quotes/{quote_id}` (`200 OK`):** Lists workspace quotes with optional `?status=` (`422` invalid status) and `?customer_id=` filters, or returns a single workspace quote (`404` if missing or belongs to another workspace).
- **`PATCH /quotes/{quote_id}` (`200 OK`):** Acquires `lock_financial_workspace` and `Quote ... FOR UPDATE`; requires `expected_version` (`409` on mismatch); allows edits only when `status` is `draft` or `sent` (`409` on `accepted`/`declined`/`converted`); supports valid transitions (`draft` → `sent` | `declined`, `sent` → `declined`; `409` for `accepted`/`converted` or backward transitions; `422` for unknown status), line replacement (`quoted_amount_minor > 0`), and `valid_until >= quoted_date`; bumps `version`, records `quote.updated`, and returns `QuoteOut`.
- **`POST /quotes/{quote_id}/accept` (`200 OK`):** Locks workspace + quote `FOR UPDATE`; validates optional `expected_version` (`409` on mismatch) and `status in ('draft', 'sent')` (`409` otherwise); transitions `status` to `accepted`, bumps `version`, records `quote.accepted` in `audit_events`, and returns `QuoteOut`.
- **`POST /quotes/{quote_id}/convert` (`201 Created` initial / `200 OK` repeat):**
  - Acquires `lock_financial_workspace` then `Quote ... FOR UPDATE` scoped to `ctx.workspace.id` (`404` if missing or cross-workspace).
  - Requires `status == 'accepted'` (`409` for `draft`, `sent`, `declined`) and existing same-workspace customer (`409` otherwise).
  - In **one transaction**: inserts draft `Invoice` (`lifecycle_status='draft'`, `payment_status='unpaid'`, `currency_code=ws.base_currency`) and copied `InvoiceLine`s (`round_half_up_line_subtotal`, `tax_total_minor=0`), sets `quote.status = 'converted'`, `quote.converted_invoice_id = draft.id`, increments `quote.version`, and writes one `quote.converted` `AuditEvent`. Returns **`201 Created`** with `QuoteConvertOut` (`quote_id`, `draft_invoice_id`, `status="converted"`, `replayed=false`, `subtotal_minor`, `tax_total_minor`, `total_minor`, `line_count`).
  - **Repeat conversion:** If `converted_invoice_id` is already set, loads the original `Invoice` and persisted `InvoiceLine` count and returns **`200 OK`** with `replayed=true`, original `draft_invoice_id`, and persisted `subtotal_minor`, `tax_total_minor`, `total_minor`, and `line_count` (returns `409` if `converted_invoice_id` is missing/orphaned).

---

## 4. Payment Gateway Adapter (Razorpay) (**Proposed** / **Established**)

- **Raw-Body Signature Verification (**Established**):** Per Razorpay official documentation, webhooks include `X-Razorpay-Signature` computed as `HMAC-SHA256` over the **unparsed raw request body bytes** using the Dashboard Webhook Secret (distinct from API Key Secret), verified via constant-time `hmac.compare_digest` ([Razorpay Webhook Docs](./11-decisions-and-sources.md)).
- **Deduplication & Async Processing:** Store `(provider='razorpay', provider_event_id)` in `gateway_events` with a unique constraint. Duplicate deliveries return `200 OK` immediately with zero side effects.
- **Out-of-Order & Failed Event Recovery:** If `settlement.processed` arrives before `payment.captured`, the worker places the event in `retry_pending` with exponential backoff and triggers an on-demand Razorpay API fetch (`GET /payments/{id}`) if retries exhaust.
- **Sandbox vs. Production:** Sandbox uses Razorpay Test Mode keys, test webhook secret, and `zrok`/staging HTTPS tunnel; production requires Live KYC-approved keys, rotated webhook secrets, and HTTPS endpoints with IP/rate-limit monitoring.

## 5. Recurring-Template API Contract (**Implemented — T3.9-B**)

Base path: `/v1/workspaces/{workspace_id}/recurring-templates` (`backend/app/api/recurring_templates.py`, registered in `backend/app/main.py`). Both routes authenticate via the `session_token` cookie and resolve `WorkspaceContext`; unauthenticated requests return `401`, non-members and suspended memberships return `403`, and a workspace path outside the caller's membership returns `403`. The request and response bodies are JSON (not multipart).

### 5.1 `POST /v1/workspaces/{workspace_id}/recurring-templates` — create

- **Permissions:** `Permission.BILLING_WRITE_DRAFT` (`owner`, `accountant`, `staff`); `auditor` receives `403`. The write additionally requires `verify_trusted_origin` (`403` on a missing or untrusted `Origin`/`Referer`).
- **Request body:**
  - `customer_id` (UUID, required): must be an active, non-archived customer of the same workspace, otherwise `404`.
  - `template_name` (string, required): trimmed; `1..128` characters.
  - `description` (string, optional): trimmed; an empty string is stored as `null`.
  - `interval` (string, required): one of `daily`, `weekly`, `monthly`, `quarterly`, `yearly` (trimmed, case-insensitive).
  - `interval_count` (integer, default `1`): `1..2,147,483,647`.
  - `initial_scheduled_date` (date, required): on or after the workspace-local today (`workspace_today(workspace.timezone)`), otherwise `422`; this is also the first occurrence date.
  - `lines` (array, required, non-empty): each line carries `description` (`1..128` chars), `quantity_milli` (`1..2,147,483,647`), `unit_price_minor` (`0..2,147,483,647`), and `tax_rate_bps` (must be `0` under `DEC-05`). Line subtotals use `round_half_up_line_subtotal`; the template total must be greater than zero.
- **Transaction:** locks the workspace (`lock_financial_workspace`), then creates the template, its lines, one initial `pending` occurrence keyed by `initial_scheduled_date.isoformat()`, and one `recurring_template.created` audit event in a single transaction.
- **Server-derived `anchor_day`:** the request schema has no `anchor_day` field, so a client-supplied value is ignored. The server stores `anchor_day = initial_scheduled_date.day`, sets `next_run_date = initial_scheduled_date`, and preserves the stored anchor across later schedule advances (month-end clamping), so a template created on Jan 31 continues on Feb 28 and Mar 31. Legacy rows with `anchor_day IS NULL` are not backfilled and keep the existing fallback (current base day clamped to the target month).
- **Response (`201 Created`):** `RecurringTemplateOut` — `id`, `workspace_id`, `customer_id`, `template_name`, `description`, `interval`, `interval_count`, `next_run_date`, `anchor_day`, `lines[]` (`id`, `line_order`, `description`, `quantity_milli`, `unit_price_minor`, `tax_rate_bps`, `is_active`), `created_at`, `updated_at`.
- **Error responses:** `401` unauthenticated; `403` insufficient permission, suspended membership, or missing/untrusted origin; `404` active customer not found in the workspace (including archived or cross-workspace customers); `422` any validation failure above, with zero template, line, or occurrence rows persisted.

### 5.2 `GET /v1/workspaces/{workspace_id}/recurring-templates` — list

- **Permissions:** `Permission.WORKSPACE_READ` (`owner`, `accountant`, `staff`, `auditor`); unauthenticated `401`; non-members and suspended memberships `403`.
- **Behavior:** returns a JSON array of `RecurringTemplateOut` for the active workspace, newest `created_at` first, each with its ordered `lines`. No pagination, status filter, or detail route is implemented in this slice.
- **Error responses:** `401` unauthenticated; `403` insufficient permission or non-member.

**Scope note:** this contract covers creation and listing only. Pausing, editing, deleting, manual generation, and a `GET /recurring-templates/{id}` detail route remain unimplemented; generation itself is covered by `T3.9` (`docs/13` §8.23) and the creation/UI closure by `T3.9-B`/`T3.9-UI` (`docs/13` §8.5).

## 6. In-House Sandbox Payments Contract (**Implemented — T4.1**)

Approved Phase 4 start scope uses only the local in-house `sandbox` provider (`payment_provider = "sandbox"`): no external gateway calls or credentials. When the provider is not `sandbox`, both endpoints fail closed with `403 SANDBOX_DISABLED` and `Cache-Control: no-store`. The external Razorpay adapter remains deferred (§4).

### 6.1 `POST /v1/workspaces/{workspace_id}/sandbox-payments/{payment_id}/simulate`

- **Auth & permissions:** session cookie + `Permission.RECONCILIATION_WRITE`; writes require trusted `Origin`/`Referer`. Unauthenticated `401`; wrong/insufficient permission, non-member, or untrusted origin `403`; unknown or cross-workspace payment `404` — all checked before any gateway-event lookup.
- **Request:** `{ "event_id": "<1..255 chars, trimmed>", "outcome": "success" | "failure", "failure_reason": "<optional, <=500 chars>" }`.
- **Replay/conflict:** Events are keyed by `(provider='sandbox', provider_event_id=event_id)`. A matching stored event returns its stored HTTP status/body verbatim before rechecking current invoice/period state. A mismatched workspace, payment, outcome, or incomplete claim returns generic `409 {"detail":{"code":"EVENT_ID_CONFLICT","message":"Event ID conflicts with an existing event."}}` with zero side effects.
- **Lock order:** `workspaces -> invoices -> sandbox_payments -> gateway_events claim -> receipts -> payment_allocations`.
- **New success event:** computes the workspace-local receipt date and rechecks closed periods, invoice eligibility (`issued`, non-opening-balance), and live outstanding. Rejections atomically supersede the pending payment and store the error result:
  - closed period -> `422` with `detail.code="PERIOD_CLOSED"` (plus period/effective-date details);
  - invoice not `issued` or opening balance -> `409 INVOICE_INELIGIBLE`;
  - live outstanding differs from payment amount -> `409 CONFLICT_STALE_BALANCE` (plus `outstanding_minor`).
  - All rejection paths write zero gateway receipts/allocations and audit `sandbox_payment.superseded`; replaying the same event returns the stored error.
  - Passing success returns `200` and atomically marks the payment `succeeded`, creates exactly one confirmed `gateway` receipt (`reference="sandbox:<payment_id>"`, `gateway_payment_id=<payment_id>`, partial unique index), one active allocation, updates invoice `payment_status`, and writes `sandbox_payment.succeeded`.
  - Success response fields: `payment_id`, `invoice_id`, `status`, `outcome`, `event_id`, `amount_minor`, `currency_code`, `receipt_id`, `receipt_date`, `invoice_payment_status`. A new event ID for an already-succeeded payment returns the existing receipt (`200`) with no extra receipt/allocation rows.
- **New failure event:** a pending payment becomes `failed` with `failure_reason`, records one `sandbox_payment.failed` audit event, writes no receipt/allocation, and returns `200` with `failure_reason` and `receipt_id=null`. Invalid state transitions return `409 PAYMENT_STATE_CONFLICT`.

### 6.2 `POST /v1/portal/invoices/{token}/pay`

- **Auth:** public scoped portal token (no staff session or CSRF header); all responses use `Cache-Control: no-store`. Invalid/expired/void/opening invoices return generic `404`; sandbox-disabled returns `403 SANDBOX_DISABLED`.
- **Behavior:** locks `workspaces -> invoices -> sandbox_payments`, then rechecks token/expiry and eligibility. If a pending payment matches live outstanding and invoice currency, returns `200` with `replayed=true`. Otherwise a stale pending payment is marked `superseded` (reason `outstanding_changed` or `INVOICE_INELIGIBLE`) with audit, and a new pending payment for the full live outstanding is created (`201`, `replayed=false`) with `sandbox_payment.initiated` audit. Zero live outstanding returns `409 INVOICE_INELIGIBLE` (superseding any pending payment).
- **Response (`201`/`200`):** `payment_id`, `invoice_id`, `provider="sandbox"`, `status="pending"`, `amount_minor`, `currency_code`, `replayed`.

### 6.3 Schema & Migration (**Implemented — `t41a1b2c3d4e`**)

- Revision `t41a1b2c3d4e` (down `t313a1b2c3d4`) adds `sandbox_payments` (with partial unique pending-per-invoice index `uq_sandbox_payments_pending_invoice`), `gateway_events` (unique `(provider, provider_event_id)`), and `receipts.gateway_payment_id` with partial unique index `uq_receipts_ws_gateway_payment`.
- **T4.1 verification:** `backend/tests/test_t41_sandbox_payments_api.py` — 18 passed on disposable port `55432` at head `t41a1b2c3d4e` (`docs/10` §5).

**Scope boundary:** UI, settlement/payout items (`DEC-07`), chargebacks (`DEC-08`), and frozen month-end snapshots (`DEC-14`) are not part of T4.1.
