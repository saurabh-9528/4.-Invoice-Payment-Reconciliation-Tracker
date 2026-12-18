# Phase 2: Core Reconciliation — Readiness Verdict and Plan

**Status:** Phase 2 **VERIFIED — CLOSED (2026-12-12)** for the authorized scope. The planning, authorization, and task records below are retained as the historical implementation log; T2.10 closure evidence and the founder-approved live `as_of` aging decision are recorded in §9. Phase 3 requires separate authorization.

Source docs reviewed: `01-product-requirements.md`, `02-workflows-and-financial-rules.md`, `04-data-model-and-erd.md`, `05-api-and-integrations.md`, `06-ui-ux-and-design-system.md`, `08-testing-and-acceptance.md`, `10-roadmap-and-release-gates.md`, `11-decisions-and-sources.md`.

---

## 1. Phase 2 Readiness Verdict

**Verdict: READY TO PLAN (conditional go).**

Phase 1 closure evidence is verified and recorded in `docs/10-roadmap-and-release-gates.md` §3:
- 8 backend tests passed (`test_auth_rbac_isolation.py` × 3, `test_customer_invoice_aging.py` × 4, `test_pdf.py` × 1)
- Alembic head `43b7c6c551d6` (`down_revision = 380a58e266c6`); Phase 1 schema = users, workspaces, sessions, audit_events, customers, memberships, invoices, invoice_lines, credit_notes
- Production browser billing flow passed (frontend `.next` build present)
- Zero `axe-core` violations across 10 screen/viewport combinations — **Login, Dashboard, Customers, Invoice Editor and Invoice Detail at 1440 px and 375 px**

**Phase 2 may proceed to planning, but implementation is gated on two open decisions** (must be resolved before the first implementation task that depends on them):

| # | Decision | Blocks |
|---|---|---|
| D1 | `DEC-12` Direct-transfer receipt reversal rule (match-created receipt `Reversed` vs retained as unapplied) | Match confirmation receipt-creation path (T2.5) and match reversal (T2.8). **Does not block T2.1 or T2.2** (manual receipts/allocations only). |
| D2 | Initial Indian bank CSV column profiles (NEFT/UPI/RTGS/Razorpay settlement) | CSV parser/fingerprint rules (T2.3/T2.5 area). |

Carry-overs from Phase 1 (not blockers): Windows `&`-path build workaround (`docs/09` §1.1 — invoke Next.js via `node node_modules/next/dist/bin/next ...`); pending manual screen-reader/keyboard walkthrough; scratch-only evidence paths (re-attest from CI before release gates).

---

## 2. Current State vs Phase 2 Scope

Phase 2 scope (per `docs/10` §1 and PRD `FR-07`–`FR-10`, `FR-12`): **manual receipts, split/partial allocations, bank CSV preview & commit, duplicate/possible-duplicate review, matching engine, workbench UI, exceptions, auditable reversals.**

### 2.1 Schema gap (read-only inspection)

Present (Phase 1, alembic `380a58e266c6` + `43b7c6c551d6`): `users`, `workspaces`, `sessions`, `audit_events`, `customers`, `memberships`, `invoices`, `invoice_lines`, `credit_notes`.

Missing for Phase 2 (to be added by forward-only Alembic expand migrations — **not applied in this session**): `bank_accounts`, `import_batches`, `bank_transactions`, `receipts`, `payment_allocations`, `reconciliation_matches`, `review_cases`, `closed_periods`, `payouts`, `payout_items`, `refunds`.

Per `docs/04` §2, all Phase 2 tables already have a proposed data dictionary. The ORM models (`app/models/core.py`) do **not** yet include Phase 2 entities.

### 2.2 API gap

Implemented: `auth`, `customers`, `invoices` (draft/issue/void/credit-notes/pdf), `workspaces`, `reports/aging`.

Missing: `POST /receipts`, `POST /receipts/{id}/allocations`, `POST /imports`, `POST /imports/{id}/commit`, `GET /bank-transactions/{id}/suggestions`, `POST /reconciliations`, `POST /reconciliations/{id}/reverse`, `POST /bank-transactions/{id}/exception`, `POST /periods/{ym}/close`, `POST /periods/{ym}/reopen`, gateway webhook routes. `Permission.RECONCILIATION_WRITE` and `PERIOD_CLOSE`/`PERIOD_REOPEN` exist in `app/core/permissions.py` but have no route consumers yet.

### 2.3 Financial-rule alignment

Current domain layer (`app/domain/billing.py`) implements ROUND_HALF_UP paise, Indian financial year, workspace-tz overdue status, and aging buckets — directly reusable for Phase 2. Key rules Phase 2 code must enforce:

- **Independent dimensions** (`docs/02` §2): invoice `payment_status` and bank `reconciliation_status` never implicitly move each other; a net gateway payout match does not alter invoice paid status.
- **No amount-only auto-pay**: amount equality alone never marks an invoice `paid` ("Review needed" guard).
- **Same-customer constraint**: allocation may only link receipt and invoice of same `workspace_id` + `customer_id`.
- **No over-allocation**: `Σ active allocations ≤ receipt.amount` and `≤ invoice.outstanding`.
- **Atomic writes**: `SELECT ... FOR UPDATE` on bank txn, receipt, invoice(s); version check; idempotency keys on financial POSTs; one ACID transaction including `audit_events`.
- **Period close**: mutations with effective date in a closed period return `422 Period Closed`.

### 2.4 Mockup alignment (DEC-10 approved, visual design only)

High-fidelity mockups exist in `design-mockups/previews/` (19 exported previews; `index.html` review shell): Dashboard, Reconciliation (1440 split pane + 375 queue/detail/reverse/stale/unlink states), Invoice Detail & Editor, CSV Import (1440/375), Client Portal (1440/375/pending). Written specs: `docs/06` §3 & §6.

**Gap:** No Phase 2 frontend routes exist yet (`src/app` has `login`, `customers`, `invoices` only; `AppShell` nav has no Reconciliation/Import/Exceptions entries). Mockups are visual-design approved; component implementation remains Phase 2 work.

---

## 3. Decision Brief: Direct-Transfer Reversals (`DEC-12`)

This section records the earlier options. The T2.8 authorization superseded the retain-as-unapplied proposal. See the T2.8 contract below.

**Status: APPROVED (2026-12-11).** A match-created receipt and its allocations are reversed atomically with the match when no dependent activity prevents it; original records and audit history are preserved. A pre-existing receipt and its independent allocations are preserved; only actions created by the reversed match are eligible for reversal. Conflicting dependent activity requires explicit review.

### 3.1 Question and allocation distinction

There are **two kinds of allocations**, and the reversal rule must treat them distinctly:

- **Independently recorded allocation** (T2.2 scope): created when a user manually records a receipt (`POST /receipts`) and allocates it to invoices (`POST /receipts/{id}/allocations`). The receipt exists independently of any bank match.
- **Match-created allocation** (T2.5 scope, governed by `DEC-12`): created atomically when confirming a direct-transfer bank match where no manual receipt exists — the match creates exactly one `Receipt` (with `bank_transaction_id` set) and one `PaymentAllocation` inside the same transaction.

`DEC-12` governs only the **match-created** case. Independently recorded allocations are reversed through the general reversal path (allocation status → `reversed`, receipt availability restored, receipt itself untouched).

### 3.2 Cases and before/after state

| Element | Case A — Match-created receipt<br>(match created `Receipt` + `PaymentAllocation` atomically) | Case B — Independently recorded receipt<br>(manual receipt recorded first; allocations made against it) | Case C — Payout target<br>(bank txn matched to gateway `Payout`; no invoice effect) |
|---|---|---|---|
| Bank txn status before → after | `matched` → `unmatched` | `matched` → `unmatched` | `matched` → prior payout status |
| Match status before → after | `active` → `reversed` | `active` → `reversed` | `active` → `reversed` |
| Receipt status before → after | `confirmed` → **`confirmed`** (retained); `payment_available` restored to pre-match | `confirmed` → `confirmed` (allocations reversed only; receipt itself untouched) | N/A |
| Invoice balance before → after | `paid`/outstanding `₹0` → `unpaid` / pre-match outstanding | recalculated downward (`paid` → `partial`/`unpaid`) | N/A |
| Audit events | `match.reversed`, `allocation.reversed` × n | `match.reversed`, `allocation.reversed` × n | `match.reversed` |

### 3.3 Behavioral rules (apply to all cases)

1. Only `status = 'active'` matches reversible; a `reversed` match cannot be re-reversed (`409 MATCH_ALREADY_REVERSED`). A new match may later be confirmed on the same (now `unmatched`) bank transaction.
2. Repeat reversal with the same `Idempotency-Key` returns the cached response.
3. Period guard: reversal effective date inside a closed period → `422 PERIOD_CLOSED`; requires authorized reopen first.
4. Locking: single transaction; `SELECT ... FOR UPDATE` on bank transaction, receipt, and affected invoices in the unified lock order (§5); version check on bank transaction (stale → `409 CONFLICT_STALE_BALANCE`).
5. Atomic failure: any constraint violation → full rollback; no partial match/receipt/allocation/audit state; `409`/`422` with expected vs actual values.
6. Dependent activity: reversal does not cascade to other matches/allocations. Aging and statements recompute deterministically from immutable dates (`docs/02` §4.2). Reversal of a match whose invoice lies in a closed period is blocked by the period guard.

### 3.4 Recommendation (PROPOSED, not approved)

**Retain-as-unapplied for Case A:** reverse only the match's `PaymentAllocation(s)` (`status='reversed'`); keep the match-created `Receipt` as `status='confirmed'` with `payment_available` restored; keep `bank_transaction_id` on the receipt as immutable cash evidence; return the bank transaction to `unmatched`.

**Rationale:** preserves evidence that cash was actually received (audit-friendly), avoids destroying a receipt that may carry other allocations, lets finance reallocate freed availability to the correct invoice, and matches worked example `EX-06` ("receipt availability recalculate to pre-match values"). The alternative (mark match-created receipt `reversed`) destroys cash evidence and complicates reallocation; rejected unless the founder directs otherwise.

Cases B and C are not decision-dependent: allocations reversed only, receipt/payout untouched.

---

## 4. Ordered Phase 2 Task Plan

Conventions: each task lists exact scope (in/out of scope), dependencies, and acceptance checks. Tasks are sequenced so no task begins before its dependencies merge. **All tasks are planned only; nothing is implemented in this session.**

### Phase 2A — Data Foundation

| Task | Type | Scope | Dependencies | Acceptance checks |
|---|---|---|---|---|
| **T2.1** Receipts & allocations schema migration | Schema only | Forward Alembic revision from `43b7c6c551d6` adding `receipts` and `payment_allocations` tables plus ORM models (`Receipt`, `PaymentAllocation`). Columns/constraints per `docs/04` §2 limited to what T2.2 needs (manual receipts): `receipts` (`id`, `workspace_id`, `customer_id`, `source_type`, `receipt_date`, `currency_code`, `amount_minor`, `reference`, `status`, `version`); `payment_allocations` (`id`, `workspace_id`, `receipt_id`, `invoice_id`, `amount_minor`, `allocated_at`, `status`, `reversed_at`, `reversed_by`, `reversal_reason`, `version`). Composite FKs `(workspace_id, id)` on receipts/invoices for cross-workspace prevention. `CHECK amount_minor > 0`, status enums, `version >= 1`. Indexes `(workspace_id, invoice_id, status)` and `(workspace_id, receipt_id, status)` on allocations. **Out of scope:** `bank_accounts`, `import_batches`, `bank_transactions`, `reconciliation_matches`, `review_cases`, `closed_periods`, `payouts`, `payout_items`, `refunds`, `gateway_payment_id`, `payout_id` (deferred to bank/matching tasks). | Phase 1 closure verified; PostgreSQL provisioned | `alembic upgrade head` clean; second upgrade is a no-op; ORM/migration alignment (autogenerate diff empty); representative `CHECK`/`FK` constraints verified with rolled-back inserts; Phase 1 backend suite still passes |
| **T2.2** Manual receipts & payment allocations API | API only | New `backend/app/api/receipts.py` + `backend/app/domain/payments.py`: `POST /receipts` (`amount_minor > 0`, `source_type='manual'`, same workspace/customer, idempotency key), `GET /receipts`, `POST /receipts/{id}/allocations` (same-customer rule; `amount_minor > 0`; `Σ active allocations ≤ receipt.amount` and `≤ invoice.outstanding` under `FOR UPDATE`; stale version → `409`), `403`/`404` workspace isolation, audit events `receipt.created`/`allocation.created`, version increment. **Out of scope:** CSV import, matching, reversals, GST math (ordinary invoices only, DEC-05). Independently recorded allocations only — bank-match-created allocations are T2.5 and governed by `DEC-12`. | T2.1 merged. **No open decisions block this task** (`DEC-12` affects reversal/match logic only). | QA-01 Partial Payments (`₹12,000` then `₹8,000` → `partial` outstanding `₹8,000` → `paid` `₹0`; 2 allocation audit events); QA-02 Split & Over-allocation (`₹15,000` → `₹6,000`+`₹9,000` both `paid`; `+₹1` or concurrent double-submit → `409`; `payment_available = ₹0`; no negative availability) |

### Phase 2B — Bank CSV Import & Deduplication

| Task | Scope | Dependencies | Acceptance checks |
|---|---|---|---|
| **T2.3** CSV import preview & commit | `POST /imports` (multipart CSV, column mapping per `docs/05` §3, row validation, dedup fingerprint, `confirmed_duplicate` vs `possible_duplicate` classification per `docs/02` §6.1), partial success + downloadable error CSV; `POST /imports/{id}/commit` (reviewer duplicate decisions, once-only commit). **Out of scope:** bank account parsing beyond configured column profiles. | T2.1; **D2** bank CSV column profiles finalized | QA-05 Duplicate CSV (re-upload → all rows `confirmed_duplicate`, skipped, `0` financial effect, idempotent `200`; two same-date `₹8,000` distinct-UTR rows → both import as `possible_duplicate`, reviewer decision); QA-08 Malformed CSV (3 valid + 2 malformed → partial success, error CSV with row numbers/reasons) |

### Phase 2C — Matching Engine & Workbench UI

| Task | Scope | Dependencies | Acceptance checks |
|---|---|---|---|
| **T2.4** Match suggestions | `GET /bank-transactions/{id}/suggestions`: rank candidates by amount, UTR/reference, name similarity, date proximity, open balance; amount alone never auto-pays; `"Review needed"` guard when ambiguous; suggestions invalidated/recomputed when an invoice's outstanding changes. | T2.3 (bank_transactions populated) | Suggestions carry the 5 evidence items from `docs/02` §6.2; ambiguous `₹8,000` case shows both candidates with evidence and confirmation disabled until selection |
| **T2.5** Match confirmation | `POST /reconciliations`: `direct_invoice` mode — link an existing unlinked receipt **or** atomically create `Receipt` + `PaymentAllocation` (FR-10, one transaction); `expected_version` → `409` on stale; applies `DEC-12` receipt treatment on creation (receipt carries `bank_transaction_id`). Match-created allocations are distinct from independently recorded allocations (T2.2). | T2.4; **D1 (`DEC-12`) approved** | QA-04 Ambiguous `₹8,000` (evidence shown, neither invoice auto-paid, confirm INV-015 → `paid`, INV-019 stays `unpaid`) |
| **T2.6** Reconciliation workbench UI | Split-screen queue + review pane (1440px), queue→detail flow with persistent Back (375px), Applied/Remaining breakdown, stale `409` banner with `Refresh Suggestions`. Visual design per DEC-10 mockups (already approved). | T2.5; DEC-10 | Visual review at `1440px` & `375px` against approved mockups; zero horizontal scroll; ambiguous-match usability check per `docs/06` §7 |

### Phase 2D — Exceptions & Reversals

| Task | Scope | Dependencies | Acceptance checks |
|---|---|---|---|
| **T2.7** Exceptions & review cases | `POST /bank-transactions/{id}/exception` (case types: `duplicate`, `ambiguous`, `missing_reference`, `amount_difference`); resolve/reopen with resolution note; `review_cases` table. | T2.3, T2.4 | Exception queue filters and ownership/age/reason display work; resolved cases clear from queue |
| **T2.8** Match reversal | `POST /reconciliations/{id}/reverse` reverses the selected receipt match and its allocations. A bank-created receipt is reversed if there are no active dependents. Linked receipts are preserved. | T2.5 and DEC-12. Period guard integration pending T2.9. | QA-06 Reversal & Recalculation and historical aging. |

### Phase 2E — Period Close & Hardening

| Task | Scope | Dependencies | Acceptance checks |
|---|---|---|---|
| **T2.9** Period close & reopen | `POST /periods/{ym}/close` (Owner/Accountant), `POST /periods/{ym}/reopen` (Owner + reason); block all mutations with effective date in closed period (`422`); high-severity audit on reopen. | T2.8 (reversal honors closed period) | QA-10 Period Close & Historical Aging (mutation dated in closed period blocked; `as_of` aging matches pre-December snapshot; authorized reopen permits backdated adjustment + audit) |
| **T2.10** Concurrency & QA hardening | Concurrency acceptance test (§5 below), historical as-of aging verification, full Phase 2 gate run: `FR-07`–`FR-10`, `FR-12`, `QA-02`, `QA-04`–`QA-06`, `QA-08`, `QA-10`. | All of 2A–2D | Phase 2 acceptance gate passes on ephemeral PostgreSQL; concurrency test deterministic |

### 4.1 Recommended first implementation task

**T2.1 (schema)**, then **T2.2 (API)** — in that order. T2.1 has no feature behavior and no open decision dependencies. T2.2 is the first feature task and also depends on no open decisions (`DEC-12` affects reversal/match logic only, not manual allocation creation).

---

## 5. Active-Allocation Void Guard and Unified Lock Order

### 5.1 Guard rule (void)

An issued invoice may be voided only when `lifecycle_status = 'issued'`, `payment_status = 'unpaid'`, `active_allocations == 0` (`Σ payment_allocations WHERE invoice_id AND status='active' = 0`), `applied_credit_notes == 0`, and the period is open. (`backend/app/api/invoices.py` `void_invoice` already enforces credit notes and `payment_status != 'unpaid'`; the `active_allocations == 0` check is the Phase 2 dependency flagged at that source line.)

### 5.2 One unified lock order for void, allocate, confirm, reverse

To make void and allocation (and match confirm/reverse) unable to race, **every financial mutation acquires row locks in one global, deterministic order** and **rechecks state under the lock before committing**:

1. `workspaces` row `FOR UPDATE` (tenant-level serialization; already used by invoice issue for numbering).
2. `invoices` row(s) `FOR UPDATE`, ordered by `id` — **the invoice lock is shared by void and allocation**.
3. `receipts` row(s) `FOR UPDATE`, ordered by `id`.
4. `bank_transactions` row(s) `FOR UPDATE`, ordered by `id` (confirm/reverse only).
5. `payment_allocations` rows `FOR UPDATE` (those being inserted/reversed).
6. `reconciliation_matches` row(s) `FOR UPDATE` (confirm/reverse only).

Each operation locks only the rows it touches, but always in this order. Because void and allocation both lock the **same invoice row** `FOR UPDATE`, they serialize: the second transaction blocks until the first commits, then re-reads the changed state and fails with `409` rather than committing contradictory state.

**State recheck under the lock (shared by void and allocation):**
- Void rechecks: `active_allocations == 0` and `payment_status = 'unpaid'` and period open. If another transaction allocated between suggestion and lock acquisition, the void now sees `active_allocations > 0` → `409 INVOICE_HAS_ACTIVE_ALLOCATIONS`.
- Allocate rechecks: receipt `payment_available ≥ amount`, invoice `outstanding ≥ amount`, same `customer_id`, period open, receipt/invoice `version` unchanged. If stale → `409 CONFLICT_STALE_BALANCE`.

**Why deadlocks cannot occur:** a single global lock order means no two transactions ever acquire locks in opposite order. **Why cross-workspace links cannot occur:** every foreign key is composite `(workspace_id, id)` and every query is scoped by `workspace_id`, so a transaction can only lock rows in its own workspace.

### 5.3 Concurrency acceptance test

Test to add in `backend/tests/` (run against real PostgreSQL — row locks required; **not SQLite**):

> **`test_void_allocation_race_guard`:** Seed an issued, unpaid invoice (`₹10,000`) and a `₹10,000` receipt with no allocations. Launch concurrently: (A) `POST /invoices/{id}/void` with reason; (B) `POST /receipts/{id}/allocations` allocating `₹10,000` to the invoice. Assert exactly one response is `200`/`201` and the other is `409`. Assert the final committed state is one of:
> - invoice `void`, `0` active allocations, or
> - invoice `paid`/`partial`, exactly `1` active allocation of `₹10,000`,
> 
> and **never** (`void`, `1` allocation). Also: concurrent identical-allocation double-submit (same `Idempotency-Key`) → one `201`, the other `409`/cached; no duplicate allocation rows.

---

## 6. Overlapping CSV Uploads — Identical-File Replay vs Overlapping-Row Deduplication

These are **two different concerns** and must not be conflated:

- **Identical-file replay** (idempotency): re-uploading the exact same file (same `file_sha256`) must be detected as a repeat import. All rows are `confirmed_duplicate` (match prior batch fingerprints / UTRs), auto-skipped, `0` financial effect, idempotent `200`. This protects against accidental double-upload of the same statement.
- **Overlapping-row deduplication** (within/between different files): rows sharing `(bank_account_id, txn_date, direction, amount_minor)` where `external_txn_ref` is missing or differs — e.g., two legitimate `₹8,000` UPI credits on the same day — are **not** identical-file replays. They are flagged `possible_duplicate` and sent to reviewer review (`Keep as New` vs `Skip as Duplicate`); **never silently dropped**. Conflicting reference evidence (same amount/date, different UTRs, or same UTR claimed by two different invoices) likewise goes to review.

Rules (established in `docs/02` §6.1 and `docs/05` §3.2; no change proposed):

| Signal | Confirmed duplicate | Legitimate same-date/same-amount payment |
|---|---|---|
| `external_txn_ref` (UTR) | Same UTR re-seen | Different UTR, or UTR absent on both |
| Normalized fingerprint | Identical (date + direction + amount + description + running balance) | Date + amount match; description/running balance differ |
| Disposition | Auto-skipped, `0` financial effect | Flagged `possible_duplicate` for human decision |

Expected import results:

| Scenario | Preview result | Commit result |
|---|---|---|
| **Re-upload of identical CSV** (N rows) | Every row `confirmed_duplicate` | `accepted = 0`, `skipped = N`, `possible_duplicate = 0`, `0` financial effect; idempotent `200` |
| **Two legitimate `₹8,000` credits, same date, distinct UTRs** | Both rows `possible_duplicate` | Reviewer keeps both → 2 unmatched `suggested` candidates; or skips one → 1 `skipped_duplicate`, 1 imported |
| **Two legitimate `₹8,000` credits, same date, no UTRs** | Both rows `possible_duplicate` | Reviewer decision required before either is matchable; nothing auto-skipped |
| **Mixed batch (2 repeats + 1 new)** | 2 × `confirmed_duplicate`, 1 × new | `accepted = 1`, `skipped = 2` |

Ambiguous rows or conflicting reference evidence are **sent to review**, not auto-resolved.

---

## 7. Authorization Blocks

### 7.1 Authorization Block A — T2.1 Schema Foundation (schema only, no API)

```
===============================================================================
PHASE 2 AUTHORIZATION BLOCK A — TASK 2.1 (SCHEMA FOUNDATION)
===============================================================================

Task ID:     T2.1 — Receipts & Allocations Schema Migration
Type:        Database schema + ORM models only (no API endpoints, no behavior)
Status:      PROPOSED — founder sign-off REQUIRED before running alembic upgrade.

EXACT SCOPE (in scope):
  Forward Alembic revision from 43b7c6c551d6 adding:
    - receipts table: id, workspace_id, customer_id, source_type,
      receipt_date, currency_code, amount_minor, reference, status, version
    - payment_allocations table: id, workspace_id, receipt_id, invoice_id,
      amount_minor, allocated_at, status, reversed_at, reversed_by,
      reversal_reason, version
    - Composite FKs (workspace_id, id) for cross-workspace prevention
    - CHECK amount_minor > 0; status enums; version >= 1
    - Indexes (workspace_id, invoice_id, status) and
      (workspace_id, receipt_id, status) on allocations
    - ORM models Receipt, PaymentAllocation in app/models/core.py,
      registered in app/models/__init__.py

EXPLICITLY OUT OF SCOPE: bank_accounts, import_batches, bank_transactions,
  reconciliation_matches, review_cases, closed_periods, payouts, payout_items,
  refunds, gateway_payment_id, payout_id columns, API endpoints (T2.2),
  any migration downgrade (forward-only).

DEPENDENCIES:
  [x] Done: Phase 1 closure verified — 8 backend tests passed; alembic head
        43b7c6c551d6; production browser billing flow passed; 0 axe violations
  [ ] Required before start: PostgreSQL provisioned (invoice_tracker,
        role invoice_app) verified

ACCEPTANCE CHECKS (gate to mark T2.1 complete):
  - alembic upgrade head clean; second upgrade is a no-op
  - ORM/migration alignment: autogenerate diff empty
  - CHECK/FK constraints verified with rolled-back inserts
  - Phase 1 backend suite (8 tests) still passes

===============================================================================
APPROVAL (founder sign-off required before running migration):
  Name / Role: __________________________
  Signature:   __________________________   Date: __________
  Scope as written above approved:  [ ] YES      [ ] NO — return with comments
===============================================================================
```

### 7.2 Authorization Block B — T2.2 API Implementation (receipts & allocations)

```
===============================================================================
PHASE 2 AUTHORIZATION BLOCK B — TASK 2.2 (MANUAL RECEIPTS & ALLOCATIONS API)
===============================================================================

Task ID:     T2.2 — Manual Receipts & Payment Allocations API
Recommended order: T2.1 (schema) merged first → T2.2 → T2.3 …
Status:      PROPOSED — founder sign-off REQUIRED before implementing.

EXACT SCOPE (in scope):
  New backend/app/api/receipts.py + backend/app/domain/payments.py:
    POST   /v1/workspaces/{workspace_id}/receipts
      - amount_minor > 0 (BIGINT paise), INR, source_type='manual',
        same workspace/customer, Idempotency-Key support
    GET    /v1/workspaces/{workspace_id}/receipts
    POST   /v1/workspaces/{workspace_id}/receipts/{receipt_id}/allocations
      - amount_minor > 0; receipt.customer_id == invoice.customer_id (same
        workspace)
      - sum(active allocations) <= receipt.amount_minor AND <=
        invoice.outstanding (checked under FOR UPDATE lock)
      - stale version / changed balance -> 409 CONFLICT_STALE_BALANCE
  Transaction discipline: single ACID transaction; SELECT ... FOR UPDATE on
    receipt row and target invoice(s) in unified lock order (§5); version
    increment; audit events receipt.created / allocation.created in same
    transaction
  Errors: 409 over-allocation / stale conflict; 422 invalid amounts;
    403/404 workspace isolation (no cross-workspace data)

EXPLICITLY OUT OF SCOPE: bank CSV import (T2.3), matching engine (T2.4/5),
  workbench UI (T2.6), exceptions (T2.7), reversals (T2.8), period close
  (T2.9), GST tax calculations (DEC-05: ordinary invoices, tax_total_minor =
  0), DEC-12 reversal rule (affects T2.5/T2.8 only, not allocation creation),
  bank-match-created allocations (T2.5; governed by DEC-12).
  Independently recorded allocations only.

DEPENDENCIES:
  [x] Done: Phase 1 closure verified — 8 backend tests passed; alembic head
        43b7c6c551d6; production browser billing flow passed; 0 axe violations
  [ ] Required before start: T2.1 schema migration reviewed and merged;
        PostgreSQL provisioned
  [ ] Decisions that did not block T2.2 (historical status): DEC-12
        (direct-transfer receipt reversal) and DEC-06 (opening balances,
        Phase 3) were open when T2.2 was planned; both were later approved
        (DEC-12 during T2.8; DEC-06 on 2026-12-15).

ACCEPTANCE CHECKS (gate to mark T2.2 complete):
  - QA-01 Partial Payments: ₹12,000 then ₹8,000 → partial (outstanding ₹8,000)
    → paid (₹0); two allocation audit events visible
  - QA-02 Split & Over-allocation Block: ₹15,000 receipt → ₹6,000 + ₹9,000
    both paid; +₹1 more or concurrent double-submit → 409; payment_available =
    ₹0; no negative availability
  - Concurrency test (void vs allocation race — see docs/12 §5): exactly one of
    {void, allocate} succeeds 200/201, the other 409; never (void, 1 allocation)

===============================================================================
APPROVAL (founder sign-off required before any implementation):
  Name / Role: __________________________
  Signature:   __________________________   Date: __________
  Scope as written above approved:  [ ] YES      [ ] NO — return with comments
  Conditions / changes: ______________________________________________________
===============================================================================
```

---

## 8. T2.5 Direct Bank Match Confirmation Contract (implemented)

`POST /v1/workspaces/{workspace_id}/reconciliations` confirms one bank credit
against explicitly selected invoices. Suggestion rank never selects an invoice.

### 8.1 Request

```json
{
  "bank_transaction_id": "<uuid>",
  "mode": "direct_invoice",
  "allocations": [
    {"invoice_id": "<uuid>", "amount_minor": 600000, "expected_invoice_version": 1}
  ],
  "existing_receipt_id": "<uuid or omitted>",
  "expected_bank_txn_version": 1,
  "expected_receipt_version": 1
}
```

- `allocations` is required and must name each invoice explicitly. Duplicate
  invoice IDs are rejected. Amounts are positive paise.
- `expected_bank_txn_version` is required. `expected_invoice_version` and
  `expected_receipt_version` are optional stale guards.
- `existing_receipt_id` selects the linked-receipt path. Omit it to create a
  receipt.

### 8.2 Receipt paths and provenance

| Path | `receipt_provenance` | Receipt | Allocation |
|---|---|---|---|
| Create | `created` | One `bank_direct` receipt for the full bank credit, `bank_transaction_id` set, `reference` = bank reference | Requested allocations are inserted and carry `reconciliation_match_id` |
| Link | `linked` | Independently recorded receipt is preserved and version-bumped | Exactly one new allocation per selected invoice; an existing active allocation to the same invoice is rejected (`409 CONFLICT_DUPLICATE_ALLOCATION`) |

Linking alone only associates cash with the bank credit; it never marks an
invoice paid. Confirmation always creates a new allocation for each selected
invoice. The match record stores `target_type='receipt'`, `target_id`, the
`matched_amount_minor`, and `receipt_provenance`.

### 8.3 Residual amount and field meaning

`bank_transaction_remaining_minor` is **unmatched bank cash**, not unapplied
receipt funds (`docs/02` §2: `partially_matched` means the rest of the credit is
still available for matching). The create and link paths differ:

| Path | Bank cash covered by this match | Bank status | `bank_transaction_remaining_minor` |
|---|---|---|---|
| Create | Full credit (the new receipt holds all of it) | `matched` | `0` |
| Link | The allocated part only | `matched` if the credit is fully covered, else `partially_matched` | credit minus linked amount |

Field contract:

- `matched_amount_minor` = bank cash covered by this match. The match record
  stores the same value, so `Σ active matches + remaining == bank amount`.
- `allocated_amount_minor` = invoice-applied part of this confirmation.
- `receipt_available_minor` = `receipt.amount_minor - Σ active allocations`
  (`docs/02` §4.2 formula 3). On the create path the difference between
  `matched_amount_minor` and `allocated_amount_minor` sits here as unapplied
  cash. The reviewer applies it with `POST /receipts/{id}/allocations`, which
  also allows a top-up to the same invoice.

No overpayment allocation is forced onto an invoice. A later confirmation on
the same bank transaction is rejected while an active match exists.

### 8.4 Locks, stale checks and atomicity

Lock order is `workspaces → invoices (by id) → receipts → bank_transactions →
payment_allocations → reconciliation_matches`. Under the locks the endpoint
rechecks: bank transaction version, direction `credit`, matchable
`reconciliation_status`, duplicate review status, active match absence,
available credit, invoice version/lifecycle/currency/outstanding, and receipt
status/currency/version/availability. Any stale or ineligible state returns
`409` before financial writes. Receipt, match, allocations, invoice updates,
bank transaction update, audit events and the idempotency result commit in one
transaction; a failure rolls all of them back.

### 8.5 Response (201)

```json
{
  "match_id": "<uuid>",
  "match_status": "active",
  "match_mode": "manual",
  "receipt_provenance": "created",
  "matched_amount_minor": 1000000,
  "allocated_amount_minor": 800000,
  "bank_transaction_id": "<uuid>",
  "bank_transaction_status": "matched",
  "bank_transaction_version": 2,
  "bank_transaction_amount_minor": 1000000,
  "bank_transaction_matched_minor": 1000000,
  "bank_transaction_remaining_minor": 0,
  "receipt_id": "<uuid>",
  "receipt_source_type": "bank_direct",
  "receipt_amount_minor": 1000000,
  "receipt_available_minor": 200000,
  "receipt_version": 2,
  "allocations": [
    {"id": "<uuid>", "invoice_id": "<uuid>", "amount_minor": 800000,
     "status": "active", "reconciliation_match_id": "<uuid>"}
  ],
  "updated_invoices": [
    {"invoice_id": "<uuid>", "invoice_number": "INV-2026-27-0015",
     "payment_status": "paid", "outstanding_minor": 0, "version": 2}
  ]
}
```

Audit events in the same transaction: `receipt.created` (create path only),
`allocation.created`, `reconciliation.match_confirmed`,
`bank_transaction.matched`. The match-created allocation carries
`reconciliation_match_id`, and the linked-receipt allocation does too, so T2.8
can reverse exactly the allocations created by the match while preserving the
pre-existing receipt.

**Stop here.** T2.5 confirmation is implemented. T2.6 Workbench UI and T2.8
match reversal remain out of scope.

### 8.6 T2.5A Workbench contract verification (2026-12-11)

Verified against the local `invoice_tracker` database at Alembic head
`d3e5f7a9b1c2`. Regression tests: `backend/tests/test_workbench_contract_t25a.py`.

**Defects found and fixed:**

1. **Misleading bank remainder (create path).** A ₹10,000 credit with a ₹8,000
   allocation was reported as `partially_matched` with remaining ₹2,000, although
   the receipt held the full credit. The credit is now fully matched
   (`matched`, remaining ₹0) and ₹2,000 is `receipt_available_minor`.
2. **Top-up allocation blocked.** The partial unique index
   `uq_payment_allocations_active_receipt_invoice` rejected a second allocation
   from the same receipt to the same invoice with a raw `IntegrityError` (500).
   Applying the ₹2,000 remainder through `POST /receipts/{id}/allocations` now
   works. The index is dropped by migration `d3e5f7a9b1c2` (forward) and replaced
   with a non-unique lookup index; the receipt and invoice caps under `FOR UPDATE`
   keep over-allocation impossible (`docs/02` §5).
3. **Stale invoice balance in reads.** `GET /invoices/{id}` ignored active
   allocations (`outstanding = total - credit notes`). It now uses the same
   formula as aging and suggestions (`docs/02` §4.2 formula 2).

**Allowed existing-receipt cardinality:** one receipt may link to many bank
credits. Each confirmation creates one allocation and the sum of active linked
amounts can never exceed the receipt amount (availability cap). A third link
that would exceed the receipt amount returns `409 CONFLICT_STALE_BALANCE` and
changes nothing.

**Logged steps for the ₹10,000 example:** confirm with ₹8,000 → bank `matched`,
remaining ₹0, receipt available ₹2,000, invoice `partial` outstanding ₹2,000;
then allocate ₹2,000 → receipt available ₹0, invoice `paid`, bank unchanged
(`matched`, version 2).

### T2.5B approved Workbench contract

- **G1.** Link a confirmed existing receipt by sending `existing_receipt_id`,
  a positive `matched_amount_minor`, and an empty or omitted `allocations`
  list. Bank coverage is measured against receipt face value minus active
  matches across all credits. Invoice allocation availability is measured
  against face value minus active allocations. A fully allocated receipt can
  still have unused bank coverage. Link-only confirmation creates zero
  allocations and preserves the receipt's financial fields, its independent
  allocations, and invoice balances. The receipt version advances for coverage.
  Under DEC-12 this match records `linked` provenance and owns no allocations.
- **G2.** Multiple active matches can cover one credit, up to its original
  amount. Each distinct receipt has at most one active association to that
  credit under the existing partial unique index. Confirmation locks the
  workspace, selected invoices in ID order, existing receipt if supplied, and
  bank transaction in that order before rechecking coverage and allocations.
  Remaining credit is original amount minus all active matches. Positive
  coverage below face value yields `partially_matched`. Full coverage yields
  `matched`. A bank-created receipt takes only the current unmatched amount,
  with any unallocated portion available for later invoice allocation. Its
  match records `created` provenance and owns only the allocations identified
  by `payment_allocations.reconciliation_match_id`.
- An identical successful confirmation retried with the same
  `Idempotency-Key` and request body returns the original response, including
  the original versions. Read the affected resources to obtain current versions.

All paths below are relative to `/v1/workspaces/{workspace_id}`. Money is in
integer paise. Reads require workspace read permission.

| Request | Workbench data |
|---|---|
| `GET /bank-transactions?limit=25&offset=0&direction=credit` | Queue ordered newest transaction date first, then descending ID. Use `next_offset` for the next page. Rows include original, matched and remaining amounts, status, narration and version. Omit direction to see both credits and debits. |
| `GET /bank-transactions/{id}` | Current queue row and active match IDs and versions. |
| `GET /bank-transactions/{id}/suggestions` | Current bank version and remainder, plus invoice candidates with current versions, outstanding amounts and ranking evidence. Amount fit uses the remainder. |
| `GET /reconciliations/{id}` | Match version, target, covered amount, receipt provenance, confirmation and reversal metadata, and allocations created by this match with current invoice versions. |
| `GET /receipts?customer_id={id}` or `GET /receipts/{id}` | Receipt version and origin, `payment_available_minor`, `bank_covered_minor`, and `bank_coverage_remaining_minor`. |
| `GET /invoices/{id}` | Current invoice version and outstanding amount. |

For a stale `409 CONFLICT_STALE_BALANCE`, refresh the queue row and selected
bank detail, fetch new suggestions, and reread the selected receipt and
invoices. Replace the displayed balances and versions, then have the reviewer
confirm valid amounts again. Use a new idempotency key for the revised request.
Keep the original key and body together for retries after an uncertain response.

For a credit of 1,000,000 paise, a link-only match for 800,000 paise leaves
200,000 paise and returns `partially_matched`. A new receipt created by
confirming the remaining 200,000 paise brings the bank credit to `matched`
with zero remaining. The two matches keep their own provenance.


### T2.6 Workbench QA

The Workbench at `/reconciliation` uses T2.5B reads and DEC-11 cookie
authentication. The AppShell shows the workspace and role. The selected credit
is preserved in the URL and reloaded from the API. The cookie-authenticated
browser sends `Idempotency-Key` through the application's trusted-origin CORS
configuration. An uncertain response retains the original body and key in the
tab. A stale balance clears the selection and presents refreshed balances for a
new review.

Browser verification used Microsoft Edge and isolated local PostgreSQL
fixtures at 1440 px and 375 px. Both ambiguous ?8,000 candidates and their
evidence appeared before confirmation. Confirm remained disabled until the
reviewer selected invoice A. Invoice A reached zero outstanding while invoice
B's record stayed unchanged. The ?10,000 credit showed ?2,000 remaining after
an ?8,000 link-only confirmation, then zero after the second confirmation.
Reloading both stages preserved the server state. The independently paid
invoice stayed unchanged.

Keyboard verification covered Enter to open the credit, focus moving to the
review heading, and the mobile Back action returning focus to the selected row.
The browser verified cross-workspace access denial, foreign bank ID rejection,
and read-only auditor behavior. An injected lost response after a successful
write was recovered by repeating the original key and body. A competing
confirmation triggered a real stale 409, refreshed the bank remainder and
invoice record, and required a fresh selection and key.

axe reported zero violations and zero incomplete checks in 11 states. The
desktop checks covered the queue, ambiguous review, confirmed reload, link-only
partial match, stale conflict, foreign ID, auditor view, and an injected denied
queue response. The mobile checks covered the queue, ambiguous review, and
confirmed reload. Document and viewport widths matched in every scan.

| Viewport | Ambiguous review | Confirmed after reload |
|---|---|---|
| 1440 px | [Desktop ambiguous](qa/t26/desktop-ambiguous.png) | [Desktop confirmed](qa/t26/desktop-confirmed.png) |
| 375 px | [Mobile ambiguous](qa/t26/mobile-ambiguous.png) | [Mobile confirmed](qa/t26/mobile-confirmed.png) |

The backend suite passed all 94 tests and the Next.js production build passed.
Alembic current and head both reported `d3e5f7a9b1c2`. The backend suite
retains the widened date window in `test_aging_before_and_after_allocation`
for database session timezone variation. Report SQL compares allocation
timestamps to a date boundary and could omit late-day allocations before the T2.8 fix.
The suite reported 250 warnings, including 242 from per-request TestClient
cookies, which have ambiguous persistence, and one from the deprecated
Starlette TestClient/httpx integration. These two sources affect future test
reliability. The remaining warnings were six deprecated HTTP 422 constants
and one legacy multipart import. Counts by cause for the earlier
901-warning run remain unverified.


### T2.7 Exceptions and review cases

Review status lives on `review_cases`. Flagging, assigning, resolving and
reopening preserve the bank transaction status and version, coverage, receipts,
allocations and invoice balances. Matching continues through
`POST /reconciliations`. This follows the T2.7 authorization where it differs
from the older financial state chart in docs/02.

Owner and Accountant roles create and update cases using the existing
reconciliation write permission. Workspace readers, including Auditors, can
read the queue, case details and case audit history. An Owner or Accountant may
assign or reassign an active case to any active member of the same workspace,
or clear the assignment. Assignment does not grant mutation permission.
Creation, assignment, resolution and reopening all require a nonblank reason
of at most 2,000 characters.

The queue treats both `open` and `reopened` as active. There is one active case
per bank transaction across case types. A resolved case leaves the default
queue but remains visible under the Resolved or All cases filter. A later issue
can create a new case after resolution. Reopening is available for a resolved
case when another active case does not already exist. Assignment carries
forward when a case resolves or reopens, and the prior resolution remains
available in history.

A workspace row lock serializes the active-case check with creation and
reopening. Updates also lock the case and check its expected version. The
partial unique index independently enforces one active case per bank
transaction and workspace. Successful writes append the actor, role, reason,
time and state changes to the existing audit trail in the same transaction.

The workspace prefix is `/v1/workspaces/{workspace_id}`. Writes use cookie
authentication and trusted-origin validation.

| Method and path | Contract |
|---|---|
| `POST /bank-transactions/{id}/exception` | `case_type`, `reason`, optional `assigned_to` user ID. Returns 201 for an open case. An existing active case yields 409 with `detail.code=ACTIVE_REVIEW_CASE` and `detail.case_id`. |
| `GET /review-cases` | Paginated `items` and `next_offset`. Filters include `status` (defaults to active), `case_type`, and `bank_transaction_id`. |
| `GET /review-cases/assignees` | Active workspace member user IDs, display names and roles for writers. |
| `GET /review-cases/{id}` | The current case, including bank transaction reference, timestamps, assignee and version, plus actor-attributed decision history. |
| `POST /review-cases/{id}/assign` | `expected_version`, `reason`, and `assigned_to` user ID or null. |
| `POST /review-cases/{id}/resolve` | `expected_version` and `reason`. The reason becomes the resolution note. |
| `POST /review-cases/{id}/reopen` | `expected_version` and `reason`. Returns the case to the active queue. |

Case types are `duplicate`, `ambiguous`, `missing_reference` and
`amount_difference`. Stale versions and invalid transitions return 409.
Inaccessible workspace resources return 403 or 404. The UI refreshes the
record and clears the proposed action after a conflict, so the reviewer can
make a fresh decision.

Migration `e4f6a8b0c2d7` adds the table, lifecycle checks, queue index and
partial unique index. It was applied locally after verifying database
`invoice_tracker`, role `invoice_app` and revision `d3e5f7a9b1c2`.
A repeated upgrade was a no-op, with current and head both reporting
`e4f6a8b0c2d7`.


#### T2.7 QA evidence

The backend suite reported **98 passed, 250 warnings in 67.73 seconds**.
The frontend production build passed with Next.js 15.5.29. Backend coverage
includes the full lifecycle with financial row snapshots, scope and role
checks, a trusted-origin rejection, invalid transitions, stale versions,
competing reopen and new-case behavior, and concurrent creation.

Edge at 1440 and 375 pixels verified that flagging an ambiguous ?8,000 credit,
assigning, resolving and reopening left the bank detail, receipts and both
invoice records unchanged. The audit history showed the decision, actor,
timestamp and reason. Keyboard checks covered opening with Enter, initial
dialog focus, Escape, and restoring focus to the queue row. A real stale 409
from a concurrent reassignment blocked submission until refresh.

axe found zero violations and zero incomplete checks across 11 scans. Both
widths covered the flag form, reopened detail, active queue and empty queue.
Desktop additionally covered the stale conflict, auditor detail and an injected
403 queue response. Document and viewport widths matched in those scans.

| Viewport | Active queue | Reopened case |
|---|---|---|
| 1440 px | [Desktop queue](qa/t27/desktop-active-queue.png) | [Desktop detail](qa/t27/desktop-reopened-detail.png) |
| 375 px | [Mobile queue](qa/t27/mobile-active-queue.png) | [Mobile detail](qa/t27/mobile-reopened-detail.png) |

The aging boundary fixture still uses a widened date window to accommodate
database session timezone. T2.8 corrects the report boundary using workspace-local days. Of the 250 warnings, 242 concern TestClient cookie persistence
and one concerns the deprecated Starlette/httpx combination. Both remain test
reliability considerations. The other seven warnings are six deprecated 422
constant references and one legacy multipart import.


### T2.8 Match reversal

`POST /v1/workspaces/{workspace_id}/reconciliations/{match_id}/reverse`
requires workspace reconciliation write permission, cookie authentication,
trusted origin and an `Idempotency-Key`. The JSON body requires a nonblank
`reason` (up to 2,000 characters) and the match `expected_version`. The
Workbench also sends `expected_bank_txn_version`, `expected_receipt_version`
and `expected_invoice_versions` (an invoice-ID-to-version map) from the
preview.

The workspace lock serializes confirmation, allocation and reversal. Reversal
locks affected invoices in ID order, the receipt, the bank row, allocations and
matches. It reverses only active allocations with the selected match's
`reconciliation_match_id`. For created provenance it sets the original
receipt to `reversed` with zero availability and preserves the source bank
reference. Linked receipts stay confirmed. A link-only reversal changes bank
coverage without changing invoice balances. Bank coverage is summed from
surviving active matches and affected invoices are recalculated from surviving
allocations and issued credit notes.

A 200 response returns reversal actor, time and reason, current match,
bank and receipt versions and status, remaining bank cash, reversed allocation
IDs and updated invoices. Identical key and body replay the original 200
during the existing 24-hour idempotency window. The match state, even after
that window, prevents duplicate reversal. A different key on a reversed match
returns `409 MATCH_ALREADY_REVERSED`. Other structured conflicts include
`CONFLICT_STALE_BALANCE` and `MATCH_DEPENDENT_ACTIVITY`. Dependency conflicts
include the receipt ID and blocking allocation or match IDs. The Workbench
refreshes stale previews and keeps reversal history visible after reload.

Historical aging includes the whole as-of date in the workspace timezone.
An allocation effective before the next local midnight counts unless reversed
before that cutoff. Reversals at the next midnight affect that next date.
The earlier aging test's widened date window remains, alongside a fixed-time
allocation and reversal boundary test.

The forward migration `f7a9c1e3b5d8` narrows receipt uniqueness to confirmed
bank-created receipts. It retains historical receipts and allows rematching
the credit with a new receipt. It ran on the verified local `invoice_tracker`
database as `invoice_app` after checking revision `e4f6a8b0c2d7` and the
confirmed-receipt uniqueness invariant.

**T2.9 integration requirement (verified below).** T2.8 left the closed-period guard pending. T2.9 tests that a reversal effective in a closed workspace
period, or blocked by a closed affected invoice period under the final guard,
returns `422 PERIOD_CLOSED` without changing any receipt, allocation, match,
bank row, invoice, audit or idempotency record. Verify authorized reopen allows
the permitted reversal and historical aging follows the workspace date
boundary. The pre-existing TestClient dependency warnings remain a QA item.


#### T2.8 QA evidence

The backend suite reported **103 passed, 258 warnings in 116.76 seconds**.
Tests cover rematching after reversal, link-only reversal with an independent
allocation, surviving matches, independent allocation and active match
dependencies, stale and repeated requests, cross-workspace denial, a real
allocation race, and rollback after a forced late failure. The local index
predicate was verified and a second upgrade was a no-op. Alembic current and
head both report `f7a9c1e3b5d8`.

| Scenario | Before reversal | After reversal |
|---|---|---|
| INR 10,000 credit with an INR 8,000 allocation | Bank remainder 0, invoice outstanding 2,000, confirmed receipt available 2,000 | Bank remainder 10,000, invoice outstanding 10,000, reversed receipt available 0 |
| INR 8,000 link removed from two active matches | Bank remainder 0; invoice paid from independent and surviving allocations | Bank remainder 8,000 with 2,000 still covered; invoice stays paid |
| Separate INR 2,000 top-up on the bank-created receipt | Invoice paid and receipt fully allocated | Dependency conflict; all records unchanged |

The Asia/Kolkata fixed-time fixture shows invoice outstanding of INR 10,000
on November 17, INR 2,000 on November 18, and INR 10,000 on November 19.
The allocation occurred at 23:59 local time on November 18 and the reversal
at midnight on November 19.

Of the 258 warnings, 250 concern per-request TestClient cookie persistence,
one concerns the deprecated Starlette/httpx integration, six concern
deprecated 422 constants, and one concerns the legacy multipart import.
The TestClient warnings remain pending reliability work.


The Next.js 15.5.29 production build passed. In Edge at 1440 and 375 pixels,
the keyboard opened the preview and moved focus to the reason. Cancel
restored focus to the action button. A real stale conflict after an independent
allocation and credit note refreshed the desktop preview to INR 7,000
outstanding after reversal. Mobile verified the unadjusted INR 10,000 case.
Both widths verified the unmatched bank cash, receipt status and match
history after reload. axe found zero violations and zero incomplete checks in
five states (preview and reversed reload at both widths, plus the refreshed
desktop preview). Document widths matched their viewports in all scans.

| Viewport | Reversal preview | Reversed after reload |
|---|---|---|
| 1440 px | [Desktop preview](qa/t28/desktop-reversal-preview.png) | [Desktop reversed](qa/t28/desktop-reversed.png) |
| 375 px | [Mobile preview](qa/t28/mobile-reversal-preview.png) | [Mobile reversed](qa/t28/mobile-reversed.png) |


### T2.9 Period close and reopen

Period close uses the workspace calendar month. Owner and Accountant may
close. Only Owner may reopen, with a nonblank reason. The existing read
permission exposes the month status and close/reopen history. A never-closed
month is `open`. A reopened month accepts effective dates again. A reclose
preserves previous transitions in the audit log. The workspace row serializes
financial writes and period transitions.

The source rules do not assign an effective date to every write. This task
adopts the following mapping. An older date is guarded where the operation
changes the posting or reconciliation state of that original record.
Allocations and credit notes use their own recognition dates when the
existing receipt or invoice is only a reference.

| Operation | Dates checked |
|---|---|
| Bank CSV commit | Statement date of every row that will be inserted. Invalid and skipped rows are excluded. Preview is staging. |
| Manual receipt creation | Submitted receipt date. |
| Receipt allocation | Workspace day of `allocated_at`. The receipt and invoice dates are references. |
| Match confirmation | Bank transaction date and workspace day of confirmation. A generated receipt inherits the bank date. A linked receipt and selected invoices are references. |
| Match reversal | Workspace day of reversal, bank transaction date, issue dates of invoices with allocations reversed by this match, and the bank-created receipt date when that receipt is reversed. A linked receipt's date is a reference. |
| Draft creation | Proposed issue date, or current workspace day for an undated draft. |
| Draft edit | Existing and proposed issue dates, using the current workspace day for either undated side. |
| Invoice issuance | Recorded issue date. |
| Invoice void | Original issue date and workspace day of void. |
| Credit note | Submitted credit-note issue date. The referenced invoice's date is not a guard date. |

Due dates, staging, review cases, and workspace settings do not post money.
A close conflict returns `422` with `detail.code=PERIOD_CLOSED`,
`detail.periods`, and `detail.effective_dates`. Existing successful
idempotency replays return their original responses. Reopening and financial
writes with prior effective dates in a reopened month are marked high
severity in audit history.

Historical reports use the documented live as-of calculation. Close does
not store a separate aging snapshot. Later-dated transactions and reversals
preserve the prior day's aging, and authorized backdated changes can adjust
the as-of result once reopened. The workspace-local next-midnight cutoff
applies to allocations, reversals and voids. There is no Accountant reopen
override or automatic closing schedule in T2.9.


The API uses `GET /v1/workspaces/{workspace_id}/periods/{ym}` for status and
history. `POST .../{ym}/close` and `POST .../{ym}/reopen` return updated
status and history. Reopen takes `{"reason":"..."}`. Writes require the
existing trusted-origin check. An already-closed close or reopening an
open/reopened month returns 409. Invalid months and blank reasons return 422.

#### T2.9 QA evidence

The final backend suite reported **108 passed, 262 warnings in 139.28
seconds**. The warnings include 254 per-request TestClient cookie warnings,
one Starlette/httpx integration warning, six deprecated 422 constants, and
one legacy multipart import warning.

Migration `a8c2e4f6b0d9` adds `closed_periods` with one row per workspace
and calendar month. The upgrade ran on verified local PostgreSQL 19.0,
database `invoice_tracker`, role `invoice_app`, from `f7a9c1e3b5d8`.
The repeated upgrade was a no-op and current and head both report
`a8c2e4f6b0d9`.

QA-10 verifies that November close blocks the reversal with no ledger, audit
or idempotency mutation. Owner reopen requires a reason and allows a permitted
reversal. The late-November allocation remains in November 30 aging after a
reversal at December 1 midnight in Asia/Kolkata. The same workspace cutoff
preserves an issued invoice in historical aging through the day before its
void. An allocation and credit note effective in December can reference old
records without rewriting November aging. A mixed-month CSV batch had zero
rows committed when an otherwise valid row fell in a closed month. The race
test holds the close transaction open and verifies a competing receipt write
waits, then receives PERIOD_CLOSED.

The Next.js 15.5.29 production build passed. Edge at 1440 and 375 pixels
verified keyboard close/reopen, required reopen reason, status/history,
blocked-reversal feedback, and a successful reversal after reopening. axe
reported zero violations over six states with no document overflow. The
mobile dashboard scans flagged an incomplete color-contrast evaluation on
a partially clipped existing invoice table cell. Its computed text and
background contrast was checked separately at 15.85:1.

| Viewport | Closed controls | Blocked reversal | Reopened controls |
|---|---|---|---|
| 1440 px | [Desktop closed](qa/t29/desktop-closed.png) | [Desktop blocked](qa/t29/desktop-blocked.png) | [Desktop reopened](qa/t29/desktop-reopened.png) |
| 375 px | [Mobile closed](qa/t29/mobile-closed.png) | [Mobile blocked](qa/t29/mobile-blocked.png) | [Mobile reopened](qa/t29/mobile-reopened.png) |

T2.10 carried the unverified CSV import browser flow and TestClient cookie
persistence and Starlette/httpx reliability warnings. The browser flow and CSV
atomicity are now verified in §9; the remaining warnings are test-stack
dependency items with no observed runtime impact.


## 9. Phase 2 Closure Record — T2.10 QA Hardening (Verified 2026-12-12)

**Verdict: PASS — Phase 2 VERIFIED — CLOSED (2026-12-12).** All authorized T2.10
implementation, browser, production-build, migration, axe and keyboard checks
pass. The founder approved reproducible live, workspace-local `as_of` aging for
Phase 2 (`DEC-13`) and accepted this evidence for closure. Frozen month-end
snapshots are not a Phase 2 requirement; they are tracked as Phase 4 reporting
decision `DEC-14`. This approval covers Phase 2 closure documentation only.

T2.10 stayed inside the authorized scope. No Phase 3, gateway, commit, push or
deployment work was performed. All data below is synthetic.

### 9.1 Confirmed gaps fixed

| Gap | Fix | Regression evidence |
|---|---|---|
| Equal-due aging rows could reorder between reads, breaking snapshot equality after reload. | `backend/app/api/reports.py` now orders by `due_date`, then `id`. | `test_t210_qa.py` repeats the November 30 aging read and asserts stable order. |
| Seven UI separators rendered as a literal `?` instead of `·`. | Replaced three in `reconciliation/page.tsx` and four in `reconciliation/exceptions/page.tsx` with `&middot;`. | Production build plus final desktop/mobile screenshots. |
| Browser harness selected duplicate hidden/visible mobile controls and asserted hidden malformed rows. | Scoped decisions to the active viewport and filtered text to visible nodes. Harness-only correction. | Final runs pass at both widths. |
| T2.10 replay/overlap imports lacked regression coverage. | Retained the two staged tests in `backend/tests/test_imports.py`: repeated preview of an identical reference-free file commits once; an overlap after preview requires a fresh duplicate decision. | Both pass in the full suite. |

No other confirmed application gaps were found. The CSV import page already
covered account selection, upload, remapping, preview, duplicate decisions,
error-CSV download, commit/retry and imported-credit hand-off.

### 9.2 Backend, migration and build

The final backend run reported **111 passed, 278 warnings in 71.24 seconds**.
The previous recorded baseline was 108 passed / 262 warnings. The delta is the
two import regression tests above plus the deterministic-aging test: +3 tests
and +16 warnings.

| Warning group | Count | Reliability impact |
|---|---:|---|
| Per-request `TestClient` cookies (`starlette/testclient.py:518`) | 270 | Test-only. Cookie persistence semantics are deprecated and may change in a future Starlette release; pin versions and migrate to client-level cookies before upgrading. This could otherwise mask session-cookie behavior in tests. |
| Starlette/httpx integration | 1 | Test-stack dependency warning; plan the `httpx2` migration. No runtime impact observed. |
| Deprecated `HTTP_422_UNPROCESSABLE_ENTITY` constants | 6 | Cosmetic/dependency hygiene in tests and `app/api/invoices.py`; no behavior change. |
| Legacy `multipart` import | 1 | Use `python_multipart` before the package removes the alias. No runtime impact observed. |

Alembic `current` and `heads` both report **`a8c2e4f6b0d9 (head)`**. T2.10 adds
no migration. The Next.js **15.5.29** production build passed with no type or
lint errors and generated all 11 routes.

### 9.3 Production browser acceptance — desktop and mobile

The Playwright flow ran against the production build at **1440×900** and
**375×812** with two fresh workspaces. Each workspace issued two ₹8,000
invoices, uploaded the synthetic statement, committed it, resolved the
ambiguous ₹8,000 credit, flagged a review case, replayed the identical file,
closed November 2026, attempted a closed-period commit and reversal, reopened
as Owner, reversed the match, reloaded, and checked balances and audit history.

| Acceptance step | Result at both widths |
|---|---|
| Issue two invoices | Both issued, ₹8,000 outstanding each. |
| Import mapping and preview | Account selected, Description remapped to Narration; preview disabled while Description was unmapped; no bank or invoice balance changed on preview. |
| Malformed rows and error CSV | 2 rejected rows downloaded with row reasons (`QA INVALID DATE`, `QA INVALID AMOUNT`). |
| Possible duplicates | 2 same-day ₹8,000 credits required decisions; one kept, one skipped. Commit summary: **3 imported, 1 skipped, 2 rejected**. |
| Import commit | 3 bank credits created; both invoices remained unpaid until matching. |
| Open imported credit in Workbench | “Open QA CLIENT A UPI” hand-off opened the bank credit and both ₹8,000 invoice candidates. |
| Ambiguous suggestions | Both invoices showed “Exact amount match” and “Review needed”; Confirm Match stayed disabled until a candidate was selected. |
| Confirm one match | INV-2026-27-0001 became `paid` with ₹0 outstanding; INV-2026-27-0002 was unchanged; bank remaining became ₹0. |
| Flag exception | Review case created `open`; bank transaction and paid invoice were unchanged. |
| Identical-file replay | “Identical file already imported” shown; no Commit button; queue stayed at 3 rows. |
| Close 2026-11 | Period closed; `as_of=2026-11-30` aging total was ₹16,000.00. |
| Closed-period CSV commit | Browser showed the `PERIOD_CLOSED` message; bank queue and paid invoice were unchanged. The staged batch remained `preview` with **0 imported rows**. |
| Closed-period reversal | Reversal blocked with `PERIOD_CLOSED`; match stayed `active`; bank record unchanged. |
| Owner reopen and reversal | Reopen required the owner reason; reversal then succeeded. Invoice returned to `unpaid`/₹8,000 outstanding, bank remaining returned to ₹8,000 and `unmatched`; match and match-created receipt became `reversed`. |
| Reload, balances and audit | After reload, the UI still showed “Reversed bank coverage”; November 30 aging remained ₹16,000.00; audit contained invoice issue, import commit, review case, period close, period reopen and match reversal with actors. Import commit and match reversal each appeared once. |

Post-run PostgreSQL checks for both workspaces show one committed import batch
(6 rows: 3 imported, 2 errors, 0 confirmed duplicates, 2 possible duplicates)
and one closed-period batch still in `preview` (2 rows, 0 imported). Each
workspace has 3 bank credits, 2 issued/unpaid invoices after reversal, 1 open
ambiguous review case and a `reopened` November period. No partial rows exist
for the blocked commit.

### 9.4 Period-close gate: live as-of versus persisted snapshot

T2.9 documents, and this run confirms, that close stores no separate aging
snapshot. Historical reports are recomputed from immutable dates and the
workspace timezone. The browser asserted deep equality between the November 30
aging before close and after the authorized reversal, including the ₹16,000.00
total. The T2.10 ordering fix also makes repeated reads deterministic when
invoices share a due date.

`docs/08` QA-10 says the `as_of` aging “matches snapshot prior to any December
activity”; that is a behavioral baseline, not an explicit requirement to
persist a month-end report artifact. `docs/10` places period close/reopening in
Phase 4, while T2.9 and T2.10 pulled the relevant guard and QA checks forward.
**Founder approval (2026-12-12):** live, workspace-local `as_of` aging is the
Phase 2/`QA-10` interpretation (`DEC-13`). Period close stores no separate aging
snapshot. An authorized reopen permits backdated corrections, and those
corrections **can change a report recalculated for the prior month** — the prior
report is not frozen at close. Frozen month-end snapshots are tracked for Phase 4
reporting (`DEC-14`). No code change was requested for this approval.

### 9.5 Accessibility and keyboard

- **axe-core:** 14 state/viewport scans (7 per width), **0 violations**, no
  document overflow. One `incomplete` result appeared on the mobile
  “period closed” dashboard: two right-aligned invoice cells were partially
  clipped by the horizontally scrollable table, so axe could not determine the
  background. Manual computation gives **15.85:1** contrast; the region is in
  the tab order and scrolls with ArrowRight. This is an axe limitation, not a
  contrast failure.
- **Keyboard:** login completed with Tab/Enter (1 Tab to email; visible 2 px
  blue focus ring). On the import page, 16 Tabs reached the bank account,
  ArrowDown changed the selection, and the next Tab reached the file input. On
  mobile, 1 Tab reached Menu, Enter opened it, and 2 Tabs reached the first
  navigation link. The “Recent invoices” region was reached in 11 Tabs and
  ArrowRight scrolled it from 0 to 40 px.
- **Manual finding fixed:** the literal `?` separators were visible in the
  Workbench and Exceptions screens and are now `·`.
- **Carry-over:** a screen-reader walkthrough remains the Phase 1 manual
  accessibility carry-over. It was not re-performed in T2.10 and is not an
  automated Phase 2 gate.

### 9.6 Synthetic data and screenshots

| File | Purpose |
|---|---|
| [`docs/qa/t210/synthetic-statement.csv`](qa/t210/synthetic-statement.csv) | 6 rows: 3 valid credits, 2 distinct-reference ₹8,000 possible duplicates, 2 malformed rows. |
| [`docs/qa/t210/synthetic-closed-period.csv`](qa/t210/synthetic-closed-period.csv) | 2 rows: one December credit and one November credit blocked by the closed period. |

| State | Desktop (1440 px) | Mobile (375 px) |
|---|---|---|
| Mapped preview | [Desktop](qa/t210/desktop-csv-preview.png) | [Mobile](qa/t210/mobile-csv-preview.png) |
| Committed summary | [Desktop](qa/t210/desktop-csv-committed.png) | [Mobile](qa/t210/mobile-csv-committed.png) |
| Ambiguous suggestions | [Desktop](qa/t210/desktop-ambiguous.png) | [Mobile](qa/t210/mobile-ambiguous.png) |
| Period closed | [Desktop](qa/t210/desktop-closed.png) | [Mobile](qa/t210/mobile-closed.png) |
| Closed-period commit blocked | [Desktop](qa/t210/desktop-csv-blocked.png) | [Mobile](qa/t210/mobile-csv-blocked.png) |
| Reversed after reload | [Desktop](qa/t210/desktop-reversed.png) | [Mobile](qa/t210/mobile-reversed.png) |

### 9.7 Changed files

Application and tests:

- `backend/app/api/reports.py` — deterministic aging ordering.
- `backend/tests/test_t210_qa.py` — equal-due aging-order regression.
- `backend/tests/test_imports.py` — two T2.10 replay/overlap regressions.
- `frontend/src/app/reconciliation/page.tsx` — separator fixes.
- `frontend/src/app/reconciliation/exceptions/page.tsx` — separator fixes.

QA harness and evidence:

- `.t210-qa/browser.cjs` — viewport-scoped controls, visible assertions, extra screenshots and balance checks.
- `.t210-qa/keyboard.cjs` — targeted keyboard checks.
- `.t210-qa/contrast.cjs` — manual contrast measurement.
- `docs/qa/t210/*.png` — 12 screenshots listed above.
- `docs/qa/t210/*.csv` — synthetic statements listed above.

### 9.8 Closure status and carry-overs

**Phase 2 is VERIFIED — CLOSED (2026-12-12) for the authorized scope.** Founder
approval accepted live, workspace-local `as_of` aging as the Phase 2/`QA-10`
interpretation (`DEC-13`) and deferred frozen month-end snapshots to Phase 4
reporting (`DEC-14`). This approval covers Phase 2 closure documentation only.

Carry-overs:

1. **Dependency hygiene (non-blocking):** migrate tests away from per-request
   `TestClient` cookies and the deprecated 422 constants; adopt `httpx2` and
   `python_multipart` during planned maintenance.
2. **Manual accessibility carry-over (non-blocking):** complete the
   screen-reader walkthrough before production readiness.

Phase 3 must not start without separate authorization.
