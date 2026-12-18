# QA Strategy, Test Scenarios, and Acceptance Gates

**Verification Note:** Phase 0 authorizes documentation only. **No code or tests have been executed yet.** All scenarios below are planned acceptance gates using synthetic fixtures.

---

## 1. Test Pyramid & Coverage Scope

- **Unit Tests (`pytest` / `vitest`):** Minor-unit rounding, state machine guards, aging formulas, CSV parser/deduplication, HMAC signature verification, currency formatting.
- **Integration & Concurrency Tests (`pytest` + PostgreSQL):** ACID transaction rollbacks, `FOR UPDATE` locking under concurrent requests, idempotency replay, period-close enforcement, cross-workspace isolation.
- **Browser E2E & Accessibility Tests (`Playwright` + `axe-core`):** Primary user journeys at `1440x900` and `375x812`, keyboard-only navigation, WCAG 2.2 AA automated checks, and visual screenshot baselines.
- **Recovery & Chaos Checks:** Webhook out-of-order delivery, worker retry after simulated email/API failure, and PostgreSQL backup restore verification.

---

## 2. Requirement-to-Test Traceability Matrix

| Req ID | Scenario IDs | Release Gate |
|---|---|---|
| `FR-01`, `NFR-04` | `QA-07` (Cross-workspace isolation), `QA-12` (Webhook sig) | Phase 1 / Phase 4 |
| `FR-03`, `FR-04` | `QA-01` (Partial payments), `QA-06` (Credit note / Void guard) | Phase 1 |
| `FR-07`, `NFR-01` | `QA-02` (Split allocation & over-allocation block) | Phase 2 |
| `FR-08`, `FR-09`, `FR-10` | `QA-04` (Ambiguous `₹8,000` match), `QA-05` (Overlapping CSV), `QA-08` (Malformed CSV) | Phase 2 |
| `FR-11`, `NFR-02` | `QA-03` (Gateway `₹10,000` / `₹200` fee / `₹9,800` payout), `QA-05` (Duplicate webhook) | Phase 4 |
| `FR-12`, `FR-13`, `FR-14` | `QA-06` (Reversal), `QA-09` (Partial refund), `QA-10` (Period close & historical aging) | Phase 2 / Phase 4 |
| `NFR-05`, `NFR-06` | `QA-11` (Backup restore), `QA-13` (Visual & WCAG 2.2 AA) | Phase 5 |

---

## 3. Critical Acceptance Scenarios (Synthetic Fixtures)

### `QA-01`: Partial Payments (`EX-01`)
- **Preconditions:** Issued `INV-2026-001` for `₹20,000` (`2,000,000` paise), `unpaid`.
- **Steps:** Record `₹12,000` receipt & allocate; then record `₹8,000` receipt & allocate.
- **Expected:** After step 1: `partial`, outstanding `₹8,000`. After step 2: `paid`, outstanding `₹0`. Audit log shows 2 allocations.

### `QA-02`: Split Allocation & Over-Allocation Block (`EX-02`)
- **Preconditions:** Customer A has `INV-002` (`₹6,000`) and `INV-003` (`₹9,000`). Receipt `RCP-01` (`₹15,000`).
- **Steps:** Allocate `₹6,000` to `INV-002` and `₹9,000` to `INV-003`; then attempt to allocate `₹1` more from `RCP-01` or concurrently double-submit `POST /allocations`.
- **Expected:** Both invoices `paid`; `payment_available = ₹0`. Third/concurrent request fails with `409 Conflict`; no negative availability.

### `QA-03`: Gateway Capture, Fee & Net Payout (`EX-03`)
- **Preconditions:** `INV-004` (`₹10,000`).
- **Steps:** Deliver verified `payment.captured` (`₹10,000`), then `settlement.processed` (`gross=₹10,000, fee=₹200, net=₹9,800`), then import bank CSV `+₹9,800` and confirm match to payout.
- **Expected:** `INV-004` remains `paid` (`₹10,000`). Payout is `reconciled` (`₹9,800`). Bank transaction is `matched`.

### `QA-04`: Ambiguous Match Evidence (`EX-04`)
- **Preconditions:** `INV-005` (`₹8,000`, Client A) and `INV-006` (`₹8,000`, Client B) open; bank CSV `+₹8,000` from Client A.
- **Steps:** Open Reconciliation workbench; inspect suggestions; confirm `INV-005`.
- **Expected:** Both suggested with clear evidence and `"Review needed"` state before confirmation; neither marked `paid` automatically; after confirmation, `INV-005` is `paid` and `INV-006` remains `unpaid`.

### `QA-05`: Duplicate CSV & Duplicate Webhook (`EX-05`)
- **Preconditions:** Bank CSV already imported; `payment.captured` webhook (`evt_123`) already processed.
- **Steps:** Re-upload identical CSV; re-send `evt_123` webhook; also upload CSV with two distinct-UTR `₹8,000` rows on the same date.
- **Expected:** Identical CSV rows auto-skipped (`confirmed_duplicate`); duplicate webhook returns `200 OK` with `0` new rows; two distinct-UTR `₹8,000` rows both import (or if UTR missing, second is flagged `possible_duplicate` for review).

### `QA-06`: Reversal & Recalculation (`EX-06`)
- **Preconditions:** Confirmed match on `INV-007` (`₹5,000`).
- **Steps:** Reverse match with reason `"Wrong customer"`.
- **Expected:** Original match (`status='reversed'`) and reversal audit event both visible; `INV-007` returns to `unpaid` (`₹5,000` outstanding); bank transaction returns to `unmatched`.

### `QA-07`: Cross-Workspace Access
- **Preconditions:** User belongs to Workspace A, not Workspace B.
- **Steps:** Call `GET /invoices/{ws_b_invoice_id}` or `POST /allocations` mixing Workspace A receipt with Workspace B invoice.
- **Expected:** `403 Forbidden` / `404 Not Found` and `0` rows returned or modified.

### `QA-08`: Malformed CSV Import
- **Steps:** Upload CSV with 3 valid rows and 2 malformed rows (bad date, non-numeric amount).
- **Expected:** Partial success: 3 valid rows imported, 2 rejected with downloadable error CSV detailing row numbers and reasons.

### `QA-09`: Partial Refund
- **Preconditions:** `INV-008` (`₹10,000`) paid via gateway.
- **Steps:** Process verified `refund.processed` webhook for `₹3,000`.
- **Expected:** `refunds` row created (`₹3,000`); `INV-008` outstanding recalculates to `₹3,000` (`partial`) per formula in [Workflows §4.2](./02-workflows-and-financial-rules.md#42-authoritative-formulas).

### `QA-10`: Period Close & Historical Aging
- **Preconditions:** `2026-11` closed on `2026-12-05`.
- **Steps:** Attempt to issue/void/reverse a transaction dated `2026-11-20`; query aging `as_of=2026-11-30`.
- **Expected:** Mutation blocked with `422 Period Closed`; `as_of=2026-11-30` aging matches snapshot prior to any December activity. After authorized `Owner` reopen with reason, backdated adjustment is permitted and audited.
- **Closure note (2026-12-12):** `as_of` aging is a live, workspace-local recalculation (`DEC-13`); Phase 2 does not persist a month-end snapshot. Authorized backdated corrections after reopening **can change a report recalculated for the prior month**. Frozen snapshots are tracked as a Phase 4 reporting decision (`DEC-14`).

### `QA-11`: Backup & Restore Verification
- **Steps:** Restore daily PostgreSQL snapshot + WAL to isolated test DB; run balance integrity check (`SUM(allocations) <= receipt_amount`).
- **Expected:** Zero orphan records, zero balance invariant violations, RTO `< 4h`.

### `QA-12` & `QA-13`: Webhook Signature & Visual/A11y Gates
- **Steps:** Send tampered webhook payload; run Playwright + `axe-core` at `1440x900` and `375x812`.
- **Expected:** Tampered webhook rejected (`401`); `0` critical/serious `axe-core` violations; tabular currency alignment verified.
