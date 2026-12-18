# Database Design and Entity-Relationship Model

All monetary columns use `BIGINT` minor units (`paise` for `INR`). All tenant-owned tables include `workspace_id` (`UUID`, `NOT NULL`) and `created_at` / `updated_at` (`TIMESTAMPTZ`).

---

## 1. Entity-Relationship Diagram

```mermaid
erDiagram
    WORKSPACES ||--o{ MEMBERSHIPS : has
    WORKSPACES ||--o{ CUSTOMERS : owns
    WORKSPACES ||--o{ BANK_ACCOUNTS : owns
    WORKSPACES ||--o{ CLOSED_PERIODS : locks
    WORKSPACES ||--o{ AUDIT_EVENTS : logs

    CUSTOMERS ||--o{ QUOTES : receives
    CUSTOMERS ||--o{ RECURRING_TEMPLATES : billed_by
    CUSTOMERS ||--o{ INVOICES : receives
    CUSTOMERS ||--o{ RECEIPTS : sends

    INVOICES ||--o{ INVOICE_LINES : contains
    INVOICES ||--o{ CREDIT_NOTES : adjusted_by
    INVOICES ||--o{ PAYMENT_ALLOCATIONS : settled_by

    RECEIPTS ||--o{ PAYMENT_ALLOCATIONS : allocates
    RECEIPTS ||--o{ REFUNDS : refunded_via
    PAYOUTS ||--o{ PAYOUT_ITEMS : itemizes
    PAYOUTS ||--o{ RECEIPTS : settles

    BANK_ACCOUNTS ||--o{ IMPORT_BATCHES : receives
    IMPORT_BATCHES ||--o{ BANK_TRANSACTIONS : produces
    BANK_TRANSACTIONS ||--o{ RECONCILIATION_MATCHES : linked_in
    BANK_TRANSACTIONS ||--o{ REVIEW_CASES : escalates_to
    RECEIPTS ||--o{ RECONCILIATION_MATCHES : matched_to
    PAYOUTS ||--o{ RECONCILIATION_MATCHES : matched_to

    WORKSPACES ||--o{ OPENING_BALANCE_IMPORTS : owns
    OPENING_BALANCE_IMPORTS ||--o{ OPENING_BALANCE_IMPORT_ROWS : contains
    OPENING_BALANCE_IMPORT_ROWS |o--o| INVOICES : creates
    OPENING_BALANCE_IMPORT_ROWS |o--o| RECEIPTS : creates
```

---

## 2. Core Data Dictionary (**Proposed** Schema)

### 2.1 `workspaces` & `memberships`
- **`workspaces`**: `id` (`UUID PK`), `name` (`TEXT NOT NULL`), `base_currency` (`CHAR(3) DEFAULT 'INR'`), `timezone` (`VARCHAR(64) NOT NULL DEFAULT 'Asia/Kolkata'`), `gstin` (`VARCHAR(15)`), `invoice_prefix` (`VARCHAR(16)`), `next_invoice_seq` (`INTEGER`), `created_at`.
- **`memberships`**: `id` (`UUID PK`), `workspace_id` (`UUID FK`), `user_id` (`UUID NOT NULL`), `role` (`VARCHAR(20) CHECK IN ('owner','accountant','staff','auditor')`), `can_issue_invoice` (`BOOLEAN DEFAULT false`), `can_refund` (`BOOLEAN DEFAULT false`), `can_export` (`BOOLEAN DEFAULT false`), `status` (`VARCHAR(20)`). **Unique:** `(workspace_id, user_id)`.

### 2.2 `customers`
- **Purpose:** Workspace-scoped customer directory (and linked client portal identities).
- **Fields:** `id` (`UUID PK`), `workspace_id` (`UUID FK`), `name` (`TEXT NOT NULL`), `email` (`TEXT`), `phone` (`VARCHAR(20)`), `gstin` (`VARCHAR(15)`), `billing_address` (`JSONB`), `is_archived` (`BOOLEAN DEFAULT false`).
- **Indexes:** `(workspace_id, is_archived, name)`.

### 2.2a `quotes` & `recurring_templates`
- **`quotes`**: `id` (`UUID PK`), `workspace_id` (`UUID FK`), `customer_id` (`UUID FK`), `quote_number` (`VARCHAR(32)`), `status` (`VARCHAR(16)` `'draft' | 'sent' | 'accepted' | 'declined' | 'converted'`), `valid_until` (`DATE`), `total_minor` (`BIGINT NOT NULL`), `converted_invoice_id` (`UUID FK NULL`).
- **`recurring_templates`**: `id` (`UUID PK`), `workspace_id` (`UUID FK`), `customer_id` (`UUID FK`), `frequency` (`VARCHAR(16)` `'monthly' | 'quarterly' | 'yearly'`), `next_run_date` (`DATE NOT NULL`), `last_generated_period` (`VARCHAR(16)`), `auto_issue` (`BOOLEAN DEFAULT false`), `status` (`VARCHAR(16)` `'active' | 'paused'`). **Unique:** `(id, last_generated_period)` guard prevents duplicate generation per period.

### 2.3 `invoices` & `invoice_lines`
- **Purpose:** Draft and immutable issued invoices with billing snapshots.
- **`invoices` Fields:** `id` (`UUID PK`), `workspace_id` (`UUID FK`), `customer_id` (`UUID FK`), `invoice_number` (`VARCHAR(32)`), `financial_year` (`VARCHAR(9)` e.g. `'2026-27'`), `lifecycle_status` (`VARCHAR(16)`), `payment_status` (`VARCHAR(20)`), `issue_date` (`DATE`), `due_date` (`DATE`), `currency_code` (`CHAR(3) DEFAULT 'INR'`), `subtotal_minor` (`BIGINT NOT NULL`), `tax_total_minor` (`BIGINT NOT NULL`), `total_minor` (`BIGINT NOT NULL`), `customer_snapshot` (`JSONB` frozen on issue), `portal_token_hash` (`VARCHAR(64)`), `pdf_storage_key` (`TEXT`), `is_opening_balance` (`BOOLEAN NOT NULL DEFAULT false`), `opening_balance_effective_date` (`DATE NULL`), `version` (`INTEGER NOT NULL DEFAULT 1`).
  - **Opening balances (`DEC-06` Option A):** `is_opening_balance = true` marks a synthetic opening receivable; `opening_balance_effective_date` holds the financial effective date and is required when the flag is set. The original invoice dates remain on `issue_date`/`due_date` and drive aging once the record is visible.
- **Uniqueness:** `UNIQUE (workspace_id, financial_year, invoice_number) WHERE invoice_number IS NOT NULL`.
- **`invoice_lines` Fields:** `id` (`UUID PK`), `workspace_id` (`UUID FK`), `invoice_id` (`UUID FK`), `line_order` (`INTEGER`), `description` (`TEXT NOT NULL`), `sac_hsn_code` (`VARCHAR(12)`), `quantity_milli` (`BIGINT NOT NULL`), `unit_price_minor` (`BIGINT NOT NULL`), `tax_rate_bps` (`INTEGER NOT NULL DEFAULT 0`), `tax_amount_minor` (`BIGINT NOT NULL`), `line_total_minor` (`BIGINT NOT NULL`).

### 2.4 `credit_notes`
- **Purpose:** Auditable reductions against issued invoices.
- **Fields:** `id` (`UUID PK`), `workspace_id` (`UUID FK`), `invoice_id` (`UUID FK`), `credit_note_number` (`VARCHAR(32) NOT NULL`), `issue_date` (`DATE NOT NULL`), `amount_minor` (`BIGINT NOT NULL CHECK (amount_minor > 0)`), `reason` (`TEXT NOT NULL`), `status` (`VARCHAR(16)` `'issued' | 'void'`).
- **Uniqueness:** `UNIQUE (workspace_id, credit_note_number)`.

### 2.5 `receipts` (Payments) & `payment_allocations`
- **`receipts`:** `id` (`UUID PK`), `workspace_id` (`UUID FK`), `customer_id` (`UUID FK`), `source_type` (`VARCHAR(20)` `'manual' | 'bank_direct' | 'gateway' | 'opening_balance'`), `receipt_date` (`DATE NOT NULL`), `currency_code` (`CHAR(3) DEFAULT 'INR'`), `amount_minor` (`BIGINT NOT NULL CHECK (amount_minor > 0)`), `reference` (`TEXT`), `gateway_payment_id` (`TEXT`), `payout_id` (`UUID FK NULL`), `status` (`VARCHAR(16)` `'confirmed' | 'reversed'`), `version` (`INTEGER DEFAULT 1`).
  - **Uniqueness:** `UNIQUE (workspace_id, gateway_payment_id) WHERE gateway_payment_id IS NOT NULL`.
- **`payment_allocations`:** `id` (`UUID PK`), `workspace_id` (`UUID FK`), `receipt_id` (`UUID FK`), `invoice_id` (`UUID FK`), `amount_minor` (`BIGINT NOT NULL CHECK (amount_minor > 0)`), `allocated_at` (`TIMESTAMPTZ NOT NULL`), `status` (`VARCHAR(16)` `'active' | 'reversed'`), `reversed_at` (`TIMESTAMPTZ`), `reversed_by` (`UUID`), `reversal_reason` (`TEXT`).
  - **Indexes:** `(workspace_id, invoice_id, status)`, `(workspace_id, receipt_id, status)`.

### 2.6 `refunds`, `payouts` & `payout_items` (Settlements)
- **`refunds`:** `id` (`UUID PK`), `workspace_id` (`UUID FK`), `receipt_id` (`UUID FK`), `amount_minor` (`BIGINT NOT NULL CHECK (amount_minor > 0)`), `refund_date` (`DATE NOT NULL`), `provider_refund_id` (`TEXT`), `reason` (`TEXT`), `status` (`VARCHAR(16)`).
- **`payouts`:** `id` (`UUID PK`), `workspace_id` (`UUID FK`), `provider` (`VARCHAR(32)` `'razorpay'`), `provider_payout_id` (`TEXT NOT NULL`), `settlement_date` (`DATE NOT NULL`), `gross_minor` (`BIGINT NOT NULL`), `fee_minor` (`BIGINT NOT NULL`), `tax_on_fee_minor` (`BIGINT NOT NULL DEFAULT 0`), `net_minor` (`BIGINT NOT NULL`), `status` (`VARCHAR(20)` `'pending' | 'settled' | 'reconciled'`).
  - **Uniqueness:** `UNIQUE (workspace_id, provider, provider_payout_id)`.
- **`payout_items`:** `id` (`UUID PK`), `workspace_id` (`UUID FK`), `payout_id` (`UUID FK`), `item_type` (`VARCHAR(20)` `'capture' | 'refund' | 'fee' | 'tax' | 'chargeback' | 'adjustment'`), `provider_ref_id` (`TEXT NOT NULL`), `amount_minor` (`BIGINT NOT NULL`). Preserves itemized gateway payout components separately.

### 2.7 `bank_accounts`, `import_batches`, `bank_transactions`
- **`bank_accounts`:** `id` (`UUID PK`), `workspace_id` (`UUID FK`), `account_name` (`TEXT NOT NULL`), `bank_name` (`TEXT`), `masked_account_no` (`VARCHAR(24)`), `currency_code` (`CHAR(3) DEFAULT 'INR'`).
- **`import_batches`:** `id` (`UUID PK`), `workspace_id` (`UUID FK`), `bank_account_id` (`UUID FK`), `filename` (`TEXT NOT NULL`), `file_sha256` (`CHAR(64) NOT NULL`), `storage_key` (`TEXT NOT NULL`), `total_rows` (`INTEGER`), `imported_rows` (`INTEGER`), `duplicate_rows` (`INTEGER`), `possible_duplicate_rows` (`INTEGER`), `error_rows` (`INTEGER`), `uploaded_by` (`UUID NOT NULL`), `created_at`.
- **`bank_transactions`:** `id` (`UUID PK`), `workspace_id` (`UUID FK`), `bank_account_id` (`UUID FK`), `import_batch_id` (`UUID FK`), `txn_date` (`DATE NOT NULL`), `direction` (`VARCHAR(10)` `'credit' | 'debit'`), `amount_minor` (`BIGINT NOT NULL CHECK (amount_minor > 0)`), `running_balance_minor` (`BIGINT`), `external_txn_ref` (`TEXT`), `raw_description` (`TEXT NOT NULL`), `normalized_description` (`TEXT NOT NULL`), `dedup_fingerprint` (`CHAR(64) NOT NULL`), `duplicate_review_status` (`VARCHAR(24)` `'none' | 'possible_duplicate' | 'confirmed_unique' | 'skipped_duplicate'`), `reconciliation_status` (`VARCHAR(20)` `'unmatched' | 'suggested' | 'partially_matched' | 'matched' | 'exception' | 'ignored'`), `assigned_to` (`UUID`), `version` (`INTEGER DEFAULT 1`).
  - **Indexes:** `(workspace_id, bank_account_id, external_txn_ref)`, `(workspace_id, bank_account_id, dedup_fingerprint)`, `(workspace_id, reconciliation_status, txn_date)`.

### 2.7b `opening_balance_imports` & `opening_balance_import_rows` (T3.10-S, `DEC-06` Option A)
- **Purpose:** Provenance-carrying import batches and source rows for opening balances. Preview may persist these rows; only committed rows produce financial records (synthetic opening invoices, unapplied opening-credit receipts).
- **`opening_balance_imports`:** `id` (`UUID PK`), `workspace_id` (`UUID FK`), `source` (`VARCHAR(64) NOT NULL`), `filename` (`TEXT NOT NULL`), `file_sha256` (`VARCHAR(64) NOT NULL`), `storage_key` (`TEXT NOT NULL`), `uploaded_by` (`UUID FK`), `status` (`VARCHAR(16)` `'preview' | 'committed' | 'failed'`), `total_rows` / `eligible_rows` / `imported_rows` / `duplicate_rows` / `conflict_rows` / `error_rows` (`INTEGER`), `created_at`, `updated_at`.
  - **Uniqueness:** `UNIQUE (workspace_id, source, file_sha256)` — an identical file replay for the same workspace and source resolves to the existing batch.
- **`opening_balance_import_rows`:** `id` (`UUID PK`), `workspace_id` (`UUID FK`), `batch_id` (`UUID FK`), `row_index` (`INTEGER NOT NULL`), `source` (`VARCHAR(64) NOT NULL`), `source_row_reference` (`VARCHAR(128) NULL`), `row_type` (`VARCHAR(32) NULL` `'opening_receivable' | 'opening_credit'`), `customer_id` (`UUID FK NULL`), `effective_date` (`DATE NULL`), `amount_minor` (`BIGINT NULL`), `original_issue_date` (`DATE NULL`), `original_due_date` (`DATE NULL`), `original_invoice_number` (`TEXT NULL`), `description` (`TEXT NULL`), `canonical_payload_hash` (`VARCHAR(64) NULL`), `status` (`VARCHAR(16)` `'eligible' | 'invalid' | 'duplicate' | 'conflict' | 'committed'`), `validation_errors` (`JSONB NULL`), `raw_values` (`JSONB NOT NULL`), `invoice_id` (`UUID FK NULL`), `receipt_id` (`UUID FK NULL`), `created_at`, `updated_at`.
  - **Uniqueness:** `UNIQUE (batch_id, row_index)` (batch-scoped preview identity, so invalid/duplicate/conflicting preview rows are preserved for review); partial `UNIQUE (workspace_id, source, source_row_reference) WHERE status = 'committed'`; partial `UNIQUE (invoice_id)` and `UNIQUE (receipt_id)` where not null (one-to-one provenance to the created financial record).
  - **Conditional checks:** financial requirements apply only to rows eligible to commit (`status IN ('eligible','committed')`): source-row reference present, allowed `row_type`, resolved customer, `effective_date`, `amount_minor > 0`, `original_issue_date <= effective_date`, and `original_due_date >= original_issue_date` — an original due date after the effective date is allowed. Credit rows carry no original dates. A committed row additionally requires one type-consistent invoice/receipt target.
  - **Indexes:** `(workspace_id, batch_id, status)`, `(workspace_id, customer_id)`, `(workspace_id, effective_date)`.

### 2.8 `reconciliation_matches`, `review_cases`, `closed_periods`, `provider_events`, `delivery_jobs` & `audit_events`
- **`reconciliation_matches`:** `id` (`UUID PK`), `workspace_id` (`UUID FK`), `bank_transaction_id` (`UUID FK`), `target_type` (`VARCHAR(16)` `'receipt' | 'payout'`), `target_id` (`UUID NOT NULL`), `matched_amount_minor` (`BIGINT NOT NULL CHECK (matched_amount_minor > 0)`), `match_mode` (`VARCHAR(20)` `'suggested' | 'manual' | 'grouped'`), `status` (`VARCHAR(16)` `'active' | 'reversed'`), `confirmed_by` (`UUID NOT NULL`), `confirmed_at` (`TIMESTAMPTZ NOT NULL`), `reversed_by` (`UUID`), `reversed_at` (`TIMESTAMPTZ`), `reversal_reason` (`TEXT`).
  - **Partial Unique Index:** `UNIQUE (bank_transaction_id, target_type, target_id) WHERE status = 'active'`.
- **`review_cases`:** `id` (`UUID PK`), `workspace_id` (`UUID FK`), `bank_transaction_id` (`UUID FK`), `case_type` (`VARCHAR(24)` `'duplicate' | 'ambiguous' | 'missing_reference' | 'amount_difference'`), `assigned_to` (`UUID`), `status` (`VARCHAR(16)` `'open' | 'resolved' | 'reopened'`), `resolution_note` (`TEXT`), `created_at`, `resolved_at`.
- **`closed_periods`:** `id` (`UUID PK`), `workspace_id` (`UUID FK`), `period_ym` (`CHAR(7) NOT NULL` e.g. `'2026-11'`), `status` (`VARCHAR(16)` `'closed' | 'reopened'`), `closed_by` (`UUID`), `closed_at` (`TIMESTAMPTZ`), `reopened_by` (`UUID`), `reopened_at` (`TIMESTAMPTZ`), `reopen_reason` (`TEXT`).
  - **Uniqueness:** `UNIQUE (workspace_id, period_ym)`.
- **`provider_events`:** `id` (`UUID PK`), `workspace_id` (`UUID FK NULL`), `provider` (`VARCHAR(32)`), `provider_event_id` (`TEXT NOT NULL`), `event_type` (`VARCHAR(64)`), `raw_payload` (`JSONB`), `status` (`VARCHAR(20)` `'pending' | 'processed' | 'retry_pending' | 'failed'`), `retry_count` (`INTEGER DEFAULT 0`), `received_at`. **Unique:** `(provider, provider_event_id)`.
- **`delivery_jobs`:** `id` (`UUID PK`), `workspace_id` (`UUID FK`), `channel` (`VARCHAR(16)` `'email' | 'webhook'`), `entity_type` (`VARCHAR(32)`), `entity_id` (`UUID`), `idempotency_key` (`TEXT NOT NULL`), `status` (`VARCHAR(16)` `'queued' | 'sent' | 'failed'`), `attempt_count` (`INTEGER DEFAULT 0`), `last_error` (`TEXT`). **Unique:** `(workspace_id, idempotency_key)`.
- **`audit_events`:** `id` (`UUID PK`), `workspace_id` (`UUID FK`), `actor_id` (`UUID`), `actor_role` (`VARCHAR(20)`), `action` (`VARCHAR(64) NOT NULL`), `resource_type` (`VARCHAR(32) NOT NULL`), `resource_id` (`UUID NOT NULL`), `payload` (`JSONB NOT NULL`), `created_at` (`TIMESTAMPTZ NOT NULL DEFAULT now()`). **Append-only** (no `UPDATE`/`DELETE` granted to application role).

---

## 3. Database Enforcement vs. Service-Level Validation

| Rule | Enforced By |
|---|---|
| Positive amounts (`amount_minor > 0`), valid enum states, unique invoice numbers, unique active matches | **PostgreSQL** (`CHECK`, `UNIQUE`, partial unique indexes) |
| Opening-balance batch identity, batch-scoped preview row identity, committed source-row uniqueness, and opening-row financial requirements | **PostgreSQL** (`CHECK`, partial unique indexes) |
| Cross-workspace foreign key isolation | **PostgreSQL** (composite FKs `(workspace_id, id)`) + **Service** (scoped queries) |
| Same-customer rule (`receipt.customer_id == invoice.customer_id`) | **Service** (inside `FOR UPDATE` transaction) |
| Over-allocation guard ($\sum \text{allocations} \le \text{receipt.amount}$ and $\le \text{outstanding}$) | **Service** (inside `FOR UPDATE` transaction) |
| Period-close mutation blocking | **Service** (checks `closed_periods` for effective date before commit) |

---

## 4. Historical Reporting, Migrations & Retention (**Proposed**)

- **Historical Reporting:** As-of-date aging and statements query `invoices`, `credit_notes`, and `payment_allocations` filtered by `issue_date <= D` and `allocated_at <= D` (excluding reversals completed on or before `D`). Because issued invoices and allocations are never silently mutated, historical reports are deterministically reproducible.
- **Safe Schema Migrations:** Forward-only Alembic migrations using expand-and-contract (add nullable column -> backfill -> add `NOT NULL`/index `CONCURRENTLY` -> drop deprecated column in later release).
- **Data Retention (**Open — Unverified**):** From an engineering standpoint, append-only `audit_events`, source CSVs, and immutable financial records should not be hard-deleted while active. Any specific statutory retention period (such as 8 years) is **unverified** against official Indian tax/corporate statutes in this pack and must be confirmed by legal/CA review (`DEC-09`) before implementing automated archival or purge policies.
