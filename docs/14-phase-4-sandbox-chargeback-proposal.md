# Phase 4: Smallest DEC-08 Sandbox Chargeback Slice — Proposal for Approval

**Status:** **PROPOSAL ONLY — NOT AUTHORIZED, NOT IMPLEMENTED (2026-12-17).** This document records read-only inspection findings and the revised smallest proposed sandbox chargeback slice under approved `DEC-08`. No chargeback code, schema migration, or tests have been written; no database was modified for this proposal. Implementation requires explicit approval.

**Related records:** [`docs/02` workflows & formulas](./02-workflows-and-financial-rules.md), [`docs/04` data model](./04-data-model-and-erd.md), [`docs/05` API contract](./05-api-and-integrations.md), [`docs/08` `QA-09`](./08-testing-and-acceptance.md), [`docs/10` §5.4–§5.5](./10-roadmap-and-release-gates.md), [`docs/11` `DEC-08`](./11-decisions-and-sources.md).

---

## 1. Purpose & Scope Boundary

**Approved decision (`DEC-08`):** Reopening `invoice_outstanding` when a chargeback is lost (via compensating event) so AR reflects the true collectible balance.

**Proposed slice:** In-house `sandbox` provider only — simulate chargeback lifecycle events (`provisional`, `lost`, `won`) for a succeeded sandbox gateway capture, persist an immutable compensating debit only on `lost`, recalculate invoice outstanding/payment status, and record the lost debit as a signed `chargeback` payout item **exactly once through a later payout settlement** without changing any existing payout totals or bank matches.

**Explicitly out of scope for this slice:**

- Refund processing (`refunds` table/API/`QA-09`), payment-availability refund coordination, and refund settlement lines.
- Mutating any existing `payouts` row, existing `payout_items` row, or existing payout-to-bank `reconciliation_matches` / bank transaction state; payout-to-bank re-matching. A **new later settlement** may carry pending chargeback debit lines as defined in §5.3, while all original payouts and bank matches remain unchanged.
- Reversing a lost chargeback or appeals after `lost`/`won` (terminal states in the smallest slice).
- UI, bank CSV changes, reporting snapshots (`DEC-14`), Razorpay adapter, and deployment.

---

## 2. Current State & Schema Gaps (Read-Only Inspection)

1. **No chargeback or refund persistence exists.** `backend/app/models/core.py` has no `Chargeback`, `ChargebackDebit`, `ChargebackEvent`, or `Refund` model; no migration creates them. `docs/04` §2.6 only *proposes* a `refunds` table; it was never implemented and `QA-09` (₹3,000 partial refund) remains pending a separate slice.
2. **`gateway_events` is capture-only.** Existing columns require non-null `sandbox_payment_id` (FK to `sandbox_payments`), restrict `outcome` to `success|failure`, and store the capture simulation result under unique `(provider, provider_event_id)`. Adding chargeback outcomes would weaken capture invariants and conflate two event domains.
3. **Receipts and allocations must stay intact.** A gateway capture has a confirmed `receipts` row (`amount_minor > 0`, immutable amount) and one active `payment_allocations` row (`amount_minor > 0`, `status='active'`). Reversing or reducing them would mutate the original capture history and conflict with `DEC-08`'s compensating-event approach. A new append-only debit ledger is required.
4. **Existing payout schema has no chargeback deduction slot.** `payouts` currently enforces `net_minor = gross_minor - fee_minor - tax_on_fee_minor`; `payout_items.payout_id` is non-null and `payout_items.item_type` allows `'chargeback'`, but there is no link from a capture's lost chargeback debit to a future payout item and no way to carry a deduction into a later settlement without changing original payout totals. Existing settled/reconciled payouts and their bank matches are historical records and must remain unchanged.
5. **Balance formulas currently omit chargebacks.** `docs/02` §4.2 formula #2 includes `refunded_allocations` but not chargeback debits; live code additionally has several manual copies of the simpler formula (enumerated in §4.3). Without one consistent net-applied calculation, invoice status, portal view/pay, allocation caps, bank-match suggestions, and aging would disagree after a lost chargeback.
6. **Existing infrastructure can be reused.** `lock_financial_workspace`, `guard_periods`, append-only `audit_events`, workspace-scoped composite FKs, `RECONCILIATION_WRITE` + trusted-origin CSRF, `sandbox_payments_enabled` gate, and the unified deterministic lock order are already in place.

**Schema gaps to close in the slice:** (a) chargeback lifecycle persistence, (b) provider-event replay/dedup persistence for chargeback events, (c) an immutable compensating-debit ledger, (d) additive payout/payout-item columns to record a lost chargeback as a payout item once through a later settlement, and (e) net-applied balance/status updates across every path in §4.3. The missing `refunds` schema is recorded as a separate gap, not created by this slice.

---

## 3. Proposed Schema Changes (New Migration after `t42a1b2c3d4e`)

All new tables are workspace-scoped with composite `(workspace_id, id)` uniqueness and composite workspace-scoped FKs; all monetary amounts are integer paise (`BIGINT`). No existing rows are changed or backfilled. Existing payouts/matches are preserved by additive columns with defaults.

### 3.1 `chargebacks` — dispute lifecycle header

- **Columns:** `id` (`UUID PK`), `workspace_id` (`UUID NOT NULL`), `provider` (`VARCHAR(32) NOT NULL DEFAULT 'sandbox'`), `provider_chargeback_id` (`TEXT NOT NULL`), `sandbox_payment_id` (`UUID NOT NULL`), `receipt_id` (`UUID NOT NULL`), `payment_allocation_id` (`UUID NOT NULL`), `invoice_id` (`UUID NOT NULL`), `amount_minor` (`BIGINT NOT NULL`), `currency_code` (`CHAR(3) NOT NULL DEFAULT 'INR'`), `status` (`VARCHAR(16) NOT NULL DEFAULT 'provisional'`), `reason` (`TEXT NULL`), `opened_at` (`TIMESTAMPTZ NOT NULL`), `resolved_at` (`TIMESTAMPTZ NULL`), `version` (`INTEGER NOT NULL DEFAULT 1`), standard `created_at`/`updated_at`.
- **Checks:** `provider = 'sandbox'`; `char_length(provider_chargeback_id) > 0`; `char_length(currency_code) = 3`; `amount_minor > 0`; `status IN ('provisional', 'lost', 'won')`; `version >= 1`; `(status = 'provisional' AND resolved_at IS NULL) OR (status IN ('lost', 'won') AND resolved_at IS NOT NULL)`.
- **Uniqueness / indexes:** `UNIQUE (workspace_id, provider, provider_chargeback_id)`; indexes on `(workspace_id, sandbox_payment_id, status)`, `(workspace_id, receipt_id, status)`, `(workspace_id, invoice_id, status)`.

### 3.2 `chargeback_debits` — immutable compensating debit ledger

- **Purpose:** The only row that changes invoice outstanding and the single source that later creates a payout item. One row per lost chargeback; never updated or deleted by application paths (only the controlled disposable-teardown exception below), and never touches `receipts` or `payment_allocations`.
- **Columns:** `id` (`UUID PK`), `workspace_id` (`UUID NOT NULL`), `chargeback_id` (`UUID NOT NULL`), `sandbox_payment_id` (`UUID NOT NULL`), `receipt_id` (`UUID NOT NULL`), `payment_allocation_id` (`UUID NOT NULL`), `invoice_id` (`UUID NOT NULL`), `amount_minor` (`BIGINT NOT NULL`), `currency_code` (`CHAR(3) NOT NULL`), `effective_date` (`DATE NOT NULL`), `created_by` (`UUID NULL`), `created_at` (`TIMESTAMPTZ NOT NULL DEFAULT now()`).
- **Checks / uniqueness:** `amount_minor > 0`; `char_length(currency_code) = 3`; `UNIQUE (workspace_id, id)` (target for workspace-scoped FKs); `UNIQUE (workspace_id, chargeback_id)` (one debit per chargeback); composite workspace-scoped FKs to `chargebacks`, `sandbox_payments`, `receipts`, `payment_allocations`, and `invoices`; indexes on `(workspace_id, invoice_id, effective_date)`, `(workspace_id, receipt_id)`, `(workspace_id, payment_allocation_id)`, and `(workspace_id, currency_code, effective_date, id)` for deterministic pending-debit sweeps during settlement.
- **Immutability enforcement:** no update/delete ORM or API path; migration adds a `BEFORE UPDATE OR DELETE` trigger on `chargeback_debits` that raises an exception for application writes. A debit row is inserted only in the same transaction that transitions its chargeback from `provisional` to `lost`. The trigger must still permit the workspace `ON DELETE CASCADE` teardown used by disposable test cleanup (via a controlled teardown exception, never exposed by the API); direct ledger `UPDATE`/`DELETE` stays blocked. Payout-item disposition is derived without mutating the debit: **pending** = no `payout_items` row links `chargeback_debit_id = debit.id`; **recorded** = the unique linked payout item exists.

### 3.3 `chargeback_events` — provider event identity, replay & stored result

- **Columns:** `id` (`UUID PK`), `workspace_id` (`UUID NOT NULL`), `provider` (`VARCHAR(32) NOT NULL DEFAULT 'sandbox'`), `provider_event_id` (`TEXT NOT NULL`), `sandbox_payment_id` (`UUID NOT NULL`), `provider_chargeback_id` (`TEXT NOT NULL`), `chargeback_id` (`UUID NULL` — set after the chargeback row exists; successful transitions always set it), `outcome` (`VARCHAR(16) NOT NULL`), `amount_minor` (`BIGINT NOT NULL`), `result_status` (`INTEGER NULL` while claiming), `result_body` (`JSONB NULL`), `processed_at` (`TIMESTAMPTZ NULL`), standard timestamps.
- **Checks / uniqueness:** `provider = 'sandbox'`; non-empty `provider_event_id` and `provider_chargeback_id`; `outcome IN ('provisional', 'lost', 'won')`; `amount_minor > 0`; `UNIQUE (provider, provider_event_id)` (mirrors `gateway_events`); indexes on `(workspace_id, sandbox_payment_id)` and `(workspace_id, chargeback_id)`.

**Why not reuse `gateway_events`?** Its non-null capture FK and `success|failure` check preserve T4.1 capture replay semantics; a separate event table avoids weakening those constraints. A new `chargeback_events` row is committed only with a successful transition and stores the exact response for replay.

### 3.4 Additive payout schema extensions (`payouts` & `payout_items`)

- **`payouts.chargeback_minor`:** new `BIGINT NOT NULL DEFAULT 0` column with `CHECK (chargeback_minor >= 0)`; replace the net-equation check with `net_minor = gross_minor - fee_minor - tax_on_fee_minor - chargeback_minor`. Existing payouts get `chargeback_minor = 0`, so their `gross_minor`, `fee_minor`, `tax_on_fee_minor`, `net_minor`, `status`, `version`, bank matches, and all existing payout-item sums remain valid and unchanged. New settlements set `chargeback_minor` to the sum of claimed pending lost debits.
- **`payout_items.chargeback_debit_id`:** new nullable `UUID` column with composite workspace-scoped FK `(workspace_id, chargeback_debit_id) -> chargeback_debits(workspace_id, id)`, partial unique index `UNIQUE (workspace_id, chargeback_debit_id) WHERE chargeback_debit_id IS NOT NULL` (a debit can produce at most one payout item), and check `chargeback_debit_id IS NULL OR (item_type = 'chargeback' AND amount_minor < 0)`. Existing payout items are untouched; no backfill.
- The existing signed `payout_items` invariant remains: all item amounts on a payout sum exactly to `payout.net_minor`; a claimed chargeback contributes a negative `item_type='chargeback'` line (`amount_minor = -chargeback_debits.amount_minor`, `provider_ref_id = provider_chargeback_id`) and `payouts.chargeback_minor` is its positive magnitude. `gross_minor > 0` and `net_minor >= 0` remain unchanged.

---

## 4. Balance & Payment-Status Changes

### 4.1 Proposed authoritative formulas (to be written into `docs/02` on approval)

Let, for an invoice and an optional as-of date:

- `effective_total = invoice.total_minor − sum(issued credit notes applied)`
- `A = sum(active payment allocations)` (`status = 'active'`; allocations unchanged by chargebacks)
- `D = sum(chargeback_debits.amount_minor)` for the invoice (live: all rows; historical as-of `as_of`: rows with `effective_date <= as_of`)
- `F = sum(completed refund debits allocated to the invoice)` (future refund slice; `0` in this slice)
- `net_applied = A − D − F`

Then:

```
invoice_outstanding = max(0, effective_total − net_applied)
                    = max(0, effective_total − A + D + F)
```

`payment_status` for an issued invoice:

```
if effective_total <= 0:  paid
elif net_applied <= 0:    unpaid
elif net_applied < effective_total: partial
else:                     paid
```

This preserves the existing `effective_total <= 0` behavior and makes a lost debit reopen `partial`/`unpaid` status, not just the outstanding amount.

The original `receipt` (`amount_minor`, `status`, `version`), `payment_allocation` (`amount_minor`, `status`, `version`), and existing payouts/matches are never mutated by a chargeback. Receipt availability (`receipt.amount_minor - active allocations`) is not reduced by a chargeback.

### 4.2 Worked example — ₹3,000 partial lost chargeback on a ₹10,000 capture

| Step | Live state | Outstanding | `payment_status` |
|---|---|---:|---|
| Issued invoice `INV-001` total ₹10,000 (`1,000,000` paise) | `A = 0`, `D = 0` | ₹10,000 | `unpaid` |
| Sandbox capture ₹10,000 creates confirmed gateway receipt + active allocation ₹10,000 | `A = 1,000,000`, `D = 0` | `max(0, 1,000,000 − 1,000,000 + 0)` = **₹0** | `paid` |
| Provisional chargeback ₹3,000 (`300,000` paise) | no debit row; `A` unchanged; `D = 0` | **₹0** (unchanged) | `paid` (unchanged) |
| Chargeback resolved **lost** ₹3,000 | insert immutable debit `300,000`; receipt/allocation/payout snapshots unchanged | `max(0, 1,000,000 − 1,000,000 + 300,000)` = **₹3,000** | `partial` (`net_applied = 700,000`) |
| Chargeback resolved **won** instead | no debit row; `D = 0` | **₹0** (unchanged) | `paid` (unchanged) |

After the partial lost chargeback, the reopened ₹3,000 is ordinary collectible outstanding: a new ₹3,000 receipt/allocation or a new ₹3,000 sandbox capture brings outstanding back to ₹0 (`A = 1,300,000`, `D = 300,000`, `net_applied = 1,000,000`). A full ₹10,000 lost chargeback yields `D = 1,000,000`, `net_applied = 0`, outstanding ₹10,000, and status `unpaid`.

### 4.3 Complete balance-path inventory — every path must use the same `net_applied`

The slice introduces one shared domain calculation:

- `invoice_allocated_minor` stays the raw active-allocation sum (receipt availability and allocation-side caps still use raw allocations).
- New `invoice_net_applied_minor` computes `A − D − F`, with `as_of` including allocations `allocated_at <= as_of` and lost debits `effective_date <= as_of`, and `F = 0` in this slice.
- `compute_invoice_outstanding_minor` computes `max(0, effective_total − net_applied)`.
- `compute_payment_status` derives status from `effective_total` and `net_applied` using the rule above.

Every path below must call/use these primitives or the same pure calculation; no path may keep an independent `total − credit_notes − allocations` formula.

| # | Balance path | Required use of net-applied calculation |
|---|---|---|
| 1 | `backend/app/domain/payments.py::compute_invoice_outstanding_minor` | Single live/historical outstanding source; includes `D` (`effective_date <= as_of` when as-of supplied; all lost debits live) and future `F`; retains opening-balance visibility. |
| 2 | `backend/app/domain/payments.py::compute_payment_status` | Derive status from `net_applied = A − D − F` versus `effective_total`, not raw allocations. |
| 3 | `backend/app/domain/payments.py::refresh_invoice_payment_status` | Recalculate `payment_status` and return outstanding from net applied; bump invoice `version` once; called by allocation writes, bank-match reversal, lost chargeback, and other balance-changing writes. |
| 4 | `backend/app/domain/payments.py::validate_allocation_request` | Pre-lock per-invoice allocation cap must compare requested amount to net-applied outstanding. |
| 5 | `backend/app/api/receipts.py` manual allocation endpoint (under-lock cap and `outstanding_minor` response) | Per-invoice cap and returned outstanding use the shared helper. Receipt availability itself stays raw. |
| 6 | `backend/app/api/reconciliations.py` direct/bank confirmation and reversal | Direct-match per-invoice allocation cap and `updated_invoices[].outstanding_minor` / `payment_status` must reflect lost debits. Payout-match branch never writes invoices/allocations. |
| 7 | `backend/app/domain/reconciliation.py::_invoice_outstanding_minor`, consumed by `backend/app/api/bank_transactions.py` suggestions | Replace the manual formula with net-applied outstanding; candidate eligibility, open balance, amount delta, and evidence use `D`. Reopened invoices can become candidates. |
| 8 | `backend/app/domain/sandbox_payments.py::simulate_sandbox_payment` | Capture success checks live payment amount against net-applied outstanding (`CONFLICT_STALE_BALANCE` uses the same value), so a reopened ₹3,000 balance can be captured and a pending payment becomes stale after a lost chargeback. |
| 9 | `backend/app/api/portal.py::get_portal_invoice` | Remove the manual `total − active_allocations − credit_notes_applied` formula; return `outstanding_minor` from the shared calculation and expose the refreshed `payment_status` (portal shows reopened ₹3,000/`partial` without disclosing chargeback internals). |
| 10 | `backend/app/api/portal.py::pay_portal_invoice` | Pending payment creation/replay compares and charges the full net-applied outstanding (`compute_invoice_outstanding_minor`); a partial lost chargeback makes a new ₹3,000 sandbox payment available and supersedes a stale pending amount. |
| 11 | `backend/app/api/portal.py::get_portal_invoice_receipt` | Paid receipt-download gate relies on the refreshed `payment_status` from the same calculation (`paid` gate closes when a lost chargeback reopens). `get_portal_invoice_pdf` renders the immutable commercial invoice face value and is not an AR outstanding path. |
| 12 | `backend/app/api/invoices.py::_serialize_invoice` (list/detail/create/issue/credit-note/void responses) | Replace the manual outstanding formula with the shared helper; keep `active_allocated_minor` as raw active allocations for backward compatibility while `outstanding_minor` and `payment_status` reflect net applied. |
| 13 | `backend/app/api/invoices.py` credit-note issuance | Recalculate `payment_status` via the shared helper after the issued credit note changes `effective_total` (the current endpoint only forces `paid` when the remaining cap hits zero); bump invoice `version` once. |
| 14 | `backend/app/api/invoices.py` void guard | Depends on the refreshed status plus active-allocation check (`void` still requires zero active allocations and `unpaid`); must not rely on stale pre-chargeback status. |
| 15 | `backend/app/api/reports.py::get_aging_report` | Batch aging computes net applied per invoice: allocations as of the aging cutoff (preserving existing reversed-at-cutoff visibility) minus lost debit sum where `effective_date <= as_of` minus future refund debits; `outstanding = max(0, total − credit_notes − net_applied)` feeds `total_outstanding_minor`, buckets, and `items[].outstanding_minor`. A lost debit enters aging from its effective date; closed-period aging stays unchanged. |
| 16 | Downstream API/UI/delivery consumers | Invoice list/detail, portal view/pay/receipt gate, aging report, reconciliation suggestions, and delivery eligibility use the API values or refreshed stored `payment_status`; no separate client-side outstanding formula is added. |

**Explicit non-paths that must not be changed to net-applied:** `receipt_availability_minor` (receipt amount minus active allocations; a chargeback does not reduce receipt availability), the credit-note cap (`total − prior credit notes`), `domain/pdf.py` `net_due` (credit-note-only invoice face value), and T4.3 payout matching (which already uses the payout's actual `net_minor`, now including `chargeback_minor` for new payouts). Opening-balance invoices are not chargeback-eligible; their visibility rule remains inside the shared helper.

---

## 5. Lifecycle, Cumulative Caps & Payout Item Recording

### 5.1 Provisional vs. lost vs. won

| Transition | Financial effect | Invoice mutation | Audit |
|---|---|---|---|
| `provisional` (open dispute) | None; reserves exposure capacity only | None (outstanding/status/version unchanged) | `chargeback.provisional_opened` |
| `provisional -> lost` | Insert exactly one immutable debit row; outstanding reopens; debit starts **pending payout item** | `payment_status`/`version` refresh only | `chargeback.lost`, `chargeback_debit.created` (and invoice update) |
| `provisional -> won` | None; releases reserved capacity | None (outstanding/status/version unchanged) | `chargeback.won` |

`lost` and `won` are terminal. Invalid/terminal transitions and mismatched amounts return conflicts with zero writes.

### 5.2 Cumulative refunds + chargebacks cap

For a captured sandbox receipt with amount `R`:

- `F` = completed refunds against the receipt (separate future refund slice; `0` today because `refunds` does not exist),
- `P` = sum of `provisional` chargeback amounts on the receipt,
- `L` = sum of `lost` chargeback amounts on the receipt (`= sum(chargeback_debits)`),
- `W` = sum of `won` amounts (no longer consumes capacity).

**Invariant:** `F + P + L <= R`; equivalently, a new provisional chargeback of `x` is allowed only when `F + P + L + x <= R`, and `lost` re-asserts `F + L + amount <= R` under lock. For the sandbox single-allocation capture, the linked allocation cap `L <= payment_allocation.amount_minor` is equivalent to the receipt cap. Over-cap requests return `409 CHARGEBACK_EXCEEDS_CAPTURE` with zero writes.

**Combined example:** ₹10,000 capture, future ₹2,000 completed refund (`F = 200,000`): max remaining chargeback capacity is ₹8,000. A ₹3,000 lost chargeback (`L = 300,000`) plus a ₹5,000 provisional chargeback (`P = 500,000`) reaches the cap exactly; a further 1 paisa is rejected. If the ₹5,000 provisional is later `won`, capacity frees back to ₹5,000 while outstanding still reflects only the ₹3,000 lost debit. The cap helper accepts the refunded amount term now and will sum `refunds` in the separate refund slice. **No `refunds` table, refund debit rows, or refund API are created or exercised in this slice; `F` is always `0` in runtime queries and is injectable only into the pure cap helper for the helper arithmetic test in §9.**

### 5.3 Where the chargeback payout item is recorded (unsettled vs. settled/reconciled capture)

The immutable `chargeback_debits` row is created immediately on `lost` and is the **only** queue for payout-item recognition. No branch updates or deletes a debit, and no branch mutates an existing payout, payout item, receipt, allocation, reconciliation match, or bank transaction. Whether a capture is unsettled, settled, or reconciled determines which **later settlement** records the negative payout item, never whether the invoice balance reopens (it always reopens on `lost`, exactly once).

**One recognition rule for both cases:** After the `lost` transaction commits, the **next successful sandbox settlement in the same workspace and currency** (the next settlement to acquire the workspace lock after the debit exists) claims every pending lost debit for that workspace/currency in deterministic order `(effective_date, id)`, subject to the net-sufficiency check below. "Pending" is derived as `NOT EXISTS (SELECT 1 FROM payout_items WHERE workspace_id = debit.workspace_id AND chargeback_debit_id = debit.id)`. No debit row is updated when claimed.

- **Case A — capture is not yet settled at loss (`receipt.payout_id IS NULL`):**
  - On `lost`, insert `chargeback_debits` only; no payout exists yet, so no `payout_items` row is created and no payout header is touched. The debit is pending (`payout_item_status = "pending"`), while the invoice reopens immediately by the debit amount.
  - The next settlement in the workspace/currency claims it. Normally that is this capture's own `POST /v1/workspaces/{workspace_id}/sandbox-payments/{payment_id}/settle`; if another settlement commits first, that settlement claims the pending debit instead and this capture later settles without it. Either way the negative item is recorded once, and this capture's original receipt amount/allocation remain unchanged (only the previously null `receipt.payout_id` is set if this capture is the one settling).
  - That settlement creates one negative `payout_items` row (`item_type='chargeback'`, `amount_minor = -debit.amount_minor`, `provider_ref_id = provider_chargeback_id`, unique `chargeback_debit_id`), sets the new payout's `chargeback_minor = sum(claimed debit amounts)`, and computes `net_minor = gross_minor − fee_minor − tax_on_fee_minor − chargeback_minor`. The payout's capture/fee/tax/adjustment lines plus negative chargeback line satisfy the existing signed-sum invariant (`items_sum_minor == net_minor`); a future T4.3 payout-to-bank match uses this actual net.

- **Case B — capture payout is already settled (`payout.status = 'settled'`) or reconciled (`payout.status = 'reconciled'`, bank match exists) at loss:**
  - On `lost`, insert `chargeback_debits` only. The original payout row, its `gross_minor`/`fee_minor`/`tax_on_fee_minor`/`net_minor`, `chargeback_minor=0`, existing `payout_items`, `receipt.payout_id`, payout `status`/`version`, original reconciliation match, and bank transaction status/version/coverage are **all preserved unchanged** — no re-matching or mutation of historical totals.
  - The lost debit remains visibly **pending** in `chargeback_debits` (`payout_item_status = "pending"`, no linked payout item) until a later settlement. It is **never** attached to the original payout.
  - The **next successful settlement of another sandbox capture in the same workspace/currency** claims all pending lost debits for that workspace/currency (including this settled/reconciled capture's debit and any other then-pending debit) in `(effective_date, id)` order and records one negative `payout_items.chargeback` row per debit on that **new** payout, with the new payout's `chargeback_minor` and net reflecting the deduction. The original payout and its bank match remain untouched; the new payout receives its own actual net and later its own bank match.
  - If no later settlement occurs, the debit stays pending in `chargeback_debits` while invoice outstanding is already reopened.

- **Net sufficiency rule:** If the total pending debit amount for the workspace/currency exceeds the new settlement's `gross_minor − fee_minor − tax_on_fee_minor`, the new settlement is rejected with `409 PAYOUT_CHARGEBACK_EXCEEDS_NET` and zero writes (no partial split of an immutable debit; no payout/items/receipt change). All debits stay pending for a later sufficient settlement. Existing `net_minor >= 0` remains enforced.

- **No double AR adjustment:** Claiming a debit at settlement changes only the payout ledger. It does **not** refresh or re-open the invoice again; the invoice balance/status changes once, on `lost`, when the debit is inserted. The later payout item is the cash-settlement representation of that same immutable debit, not a second AR event.

- **Exactly-once rule (both cases):** The workspace row lock serializes chargebacks and settlements. Settlement locks the candidate pending `chargeback_debits` rows (`FOR UPDATE`, ordered `(effective_date, id)`), re-evaluates the anti-join, and inserts `payout_items` with unique `chargeback_debit_id` in the same transaction that creates the new payout and sets the settling receipt's `payout_id`. A rollback leaves payout/items/linkages absent and the debit pending; a settlement replay by `provider_payout_id` returns the stored payout without inserting another item; a concurrent or later settlement's anti-join cannot see the linked debit as pending. `UNIQUE (workspace_id, chargeback_debit_id)` on `payout_items` is the database backstop.

**Worked payout examples:**

- **Unsettled capture:** ₹10,000 capture, actual settlement fee ₹100, tax ₹18; ₹3,000 chargeback lost before settlement. Lost inserts pending debit `300,000` and reopens invoice outstanding to ₹3,000 (`partial`). The capture's later settlement has `gross=1,000,000`, `fee=10,000`, `tax=1,800`, `chargeback=300,000`, `net=688,200` (₹6,882); items are `capture +1,000,000`, `fee −10,000`, `tax −1,800`, `chargeback −300,000`, summing to `688,200`, with exactly one item linked to the debit. Invoice outstanding stays ₹3,000 after settlement.
- **Reconciled capture:** Original ₹10,000 capture paid out with `gross=1,000,000`, `fee=10,000`, `tax=1,800`, `net=988,200` (₹9,882), matched to a ₹9,882 bank credit (payout `reconciled`). A ₹3,000 lost chargeback reopens the invoice to ₹3,000 (`partial`) and leaves every original payout/item/match/bank row unchanged; debit `300,000` is pending. A later ₹5,000 capture (fee ₹50 = `5,000`, tax ₹9 = `900`) settles into a **new** payout: `gross=500,000`, `fee=5,000`, `tax=900`, `chargeback=300,000`, `net=194,100` (₹1,941); items include one negative `chargeback −300,000` linked to the old debit, sum to `194,100`, and can later bank-match at ₹1,941. The original ₹9,882 payout and its bank match remain unchanged, and the invoice stays ₹3,000 outstanding.

---

## 6. Proposed API & Event Replay Contract

**Chargeback endpoint (proposed):** `POST /v1/workspaces/{workspace_id}/sandbox-payments/{payment_id}/chargebacks/simulate`

- **Auth & guards:** session cookie + `Permission.RECONCILIATION_WRITE`; trusted `Origin`/`Referer`; `403 SANDBOX_DISABLED` when sandbox provider disabled; unknown/cross-workspace payment `404`. Authorization, origin, sandbox gate, and workspace-scoped payment lookup run **before** any chargeback-event lookup.
- **Request:** `{ "event_id": "<1..255 trimmed>", "provider_chargeback_id": "<1..255 trimmed>", "outcome": "provisional" | "lost" | "won", "amount_minor": <int > 0>, "reason": "<optional <= 500>" }`.
- **Response (`200`):** `chargeback_id` (internal UUID), `provider_chargeback_id`, `payment_id`, `receipt_id`, `invoice_id`, `outcome`/`event_id`, `status`, `amount_minor`, `currency_code`, `debit_id` (`null` unless lost), `payout_item_status` (`null` unless lost; `"pending"` at processing time), `invoice_payment_status`, `invoice_outstanding_minor`, `invoice_version`. `Cache-Control: no-store`.
- **Replay:** identity is `(provider='sandbox', provider_event_id=event_id)`. A matching stored event replays its stored HTTP status/body verbatim **before** rechecking mutable invoice/chargeback/period/payout/settlement state (including after later settlement, resolution, invoice changes, or period close/reopen). Because the body is stored at processing time, a replayed lost-event body reports its processing-time `payout_item_status: "pending"` even if a later settlement has since linked the item; payout/chargeback reads expose current disposition.
- **Conflict:** reusing an event ID with a different workspace, payment, `provider_chargeback_id`, outcome, or amount returns generic `409 CHARGEBACK_EVENT_ID_CONFLICT` with zero side effects (same shape as T4.1's `EVENT_ID_CONFLICT`).
- **Lifecycle validation:** `provisional` creates the chargeback for an eligible succeeded sandbox capture (existing provisional with same amount returns current state without duplicates; different amount/terminal state conflicts); `lost`/`won` require an existing `provisional` chargeback with matching amount. Eligible capture means succeeded sandbox payment, confirmed `gateway` receipt with matching `gateway_payment_id`, one active allocation to the invoice, issued non-opening invoice, same workspace/customer/currency (settled/reconciled payout status is **not** an eligibility blocker). Rejected new events commit **zero** rows (no event/chargeback/debit/audit) so they can be retried after the blocking condition clears.

**Settlement contract extension (existing T4.2 endpoint):** `POST /v1/workspaces/{workspace_id}/sandbox-payments/{payment_id}/settle` and `GET /v1/workspaces/{workspace_id}/payouts/{payout_id}` keep existing fields and add backward-compatible `chargeback_minor` (default `0` for legacy payouts) and `chargeback_items` (`chargeback_debit_id`, `provider_chargeback_id`, signed `amount_minor`) plus `pending_chargeback_debits_remaining` when relevant. `net_variance_minor` continues to measure capture fee/tax variance against the payment estimate using actual capture net before chargebacks (`net_minor + chargeback_minor`), so a chargeback is never misreported as fee-estimate variance; legacy payouts are unchanged because `chargeback_minor = 0`. Settlement replay returns the stored payout; existing payouts with no charged-back captures behave exactly as T4.2.

---

## 7. Proposed Transaction Flow

### 7.1 Shared pre-lock checks

1. Validate request, permission, trusted origin, sandbox gate, and workspace-scoped payment lookup (`404` if unknown/cross-workspace). Do not reveal chargeback/event existence before this.
2. Look up `(provider='sandbox', provider_event_id)` in `chargeback_events`; if found, compare identity and either replay stored result or return generic `409 CHARGEBACK_EVENT_ID_CONFLICT` with zero writes.

### 7.2 Locked chargeback transaction

3. Lock workspace (`lock_financial_workspace`), then recheck the event under the workspace lock (concurrent identical delivery replays; different identity conflicts).
4. Lock invoice (by `payment.invoice_id`), `sandbox_payments` row, confirmed gateway receipt, active allocation, and existing chargeback (if any) in the deterministic order in §8. Re-read all state under lock. Do not lock or mutate existing payouts/matches.
5. Validate capture eligibility and outcome rules:
   - **`provisional`:** validate `amount_minor <= capture capacity` (`R − F − P − L`), same-currency, eligible capture; insert `chargebacks` (`status='provisional'`, no debit); leave invoice outstanding/payment_status/version unchanged; write `chargeback.provisional_opened` audit.
   - **`lost`:** require existing provisional chargeback with matching amount; compute `effective_date = workspace_day(now, ws)`; run `guard_periods(db, ctx, ws, "chargeback.lost", [effective_date])`; re-assert cumulative cap; insert one immutable `chargeback_debits` row (`amount_minor`, `effective_date`, workspace-scoped links; no payout item yet); set chargeback `status='lost'`, `resolved_at=now`, `version += 1`; refresh invoice payment status/outstanding via the updated net-applied formula (invoice `version += 1` only); write audit events; do not touch receipt, allocation, existing payout, payout items, or bank match.
   - **`won`:** require existing provisional chargeback with matching amount; set `status='won'`, `resolved_at=now`, `version += 1`; insert no debit; leave invoice/payout untouched; write `chargeback.won` audit.
6. Insert `chargeback_events` row with final `result_status=200`, `result_body`, `processed_at=now` (unique event identity guard; on IntegrityError re-read and replay/conflict). Commit all changes atomically; any failure rolls back chargeback state, debit, invoice update, event, and audit together.

### 7.3 Later settlement recording flow (exactly once, originals preserved)

1. Existing T4.2 settlement pre-checks run first: authorization/origin/sandbox gate, payment lookup, replay check by `(provider_payout_id)` returning the stored payout before mutable rechecks.
2. Lock `workspaces -> sandbox_payments -> receipts`; recheck succeeded payment, confirmed eligible gateway receipt, and `receipt.payout_id IS NULL` (a receipt already pointing at an original payout never re-enters this flow).
3. Lock all **pending** `chargeback_debits` for the same `chargeback.provider='sandbox'` and `debit.currency_code = payment.currency_code` (`NOT EXISTS` linked `payout_items.chargeback_debit_id`) with `ORDER BY effective_date, id FOR UPDATE`; sum their amounts as `chargeback_minor`. If `chargeback_minor > gross_minor − fee_minor − tax_on_fee_minor`, reject `409 PAYOUT_CHARGEBACK_EXCEEDS_NET` with zero writes and leave every debit pending and unlinked.
4. Validate period guard (`settlement_date` as T4.2), build the new payout header with unchanged capture `gross_minor`, actual `fee_minor`/`tax_on_fee_minor`, `chargeback_minor`, and `net_minor = gross_minor − fee_minor − tax_on_fee_minor − chargeback_minor`; add T4.2 capture/fee/tax/adjustment lines plus one negative `payout_items` row per claimed debit (`item_type='chargeback'`, `chargeback_debit_id`, `provider_ref_id`, `-debit.amount_minor`); assert signed item sum equals `net_minor`. Do not update the invoice again.
5. Set this new receipt's `payout_id` to the new payout (any original receipt pointing at an older payout is never changed), write audit events, store idempotent result, commit once. Subsequent replays return the stored payout; pending query excludes all linked debits; unique `chargeback_debit_id` blocks any duplicate even across races.

---

## 8. Concurrency, Lock Order & Period-Close Protection

- **Extended unified lock order:** `workspaces -> invoices (ordered by id) -> sandbox_payments -> receipts (ordered by id) -> payment_allocations (ordered by id) -> chargebacks (ordered by id) -> chargeback_debits (ordered by effective_date, id) -> chargeback_events`; settlement then inserts `payouts -> payout_items` at the tail. This extends `docs/12` §5.2 and remains consistent with T4.1 (`workspaces -> invoices -> sandbox_payments -> gateway_events -> receipts -> payment_allocations`), T4.2 settlement (`workspaces -> sandbox_payments -> receipts -> chargeback_debits -> new payouts -> new payout_items`), and T4.3 payout matching (`workspaces -> payouts -> bank_transactions -> reconciliation_matches`; disjoint from chargeback debit locks). All concurrent paths acquire workspace first and shared tables in this order, so deadlocks cannot form. All rows are re-read under lock before checks.
- **Concurrency guarantees:** workspace + invoice locks serialize chargeback resolution with allocation, credit-note, void, portal pay, and other chargebacks. Settlement takes workspace + payment/receipt locks and pending-debit locks before inserting the new payout/items, so a lost chargeback racing a settlement either is claimed by that settlement (if the lost transaction committed first) or stays pending for a later settlement (if committed after the settlement's claim), never both and never lost. `UNIQUE (workspace_id, chargeback_debit_id)` on `payout_items` guarantees one payout item per debit even if two lost deliveries or settlements race; cumulative capacity is checked under the same locks so concurrent distinct provisional/lost chargebacks cannot exceed the capture or allocation. Original payouts and matches are never locked for mutation by chargebacks.
- **Period close:** only the balance-changing `lost` transition is period-guarded; its server-derived workspace-local `effective_date` (the loss day) is checked against `closed_periods` after the workspace lock and before writes. If closed, return `422 PERIOD_CLOSED` with zero chargeback/debit/invoice/event/audit/payout-item writes; the chargeback stays `provisional` so a new lost event can succeed after the period is reopened (permitted reopen audit behavior applies). Provisional and won never post a financial debit and therefore do not change balances; stored-event replay bypasses all period rechecks. Later settlement still applies its existing `settlement_date` period guard; because the original receipt/allocation/payout/match are never mutated by a chargeback, previously closed periods and historical payouts remain unchanged; aging as-of a date includes lost debits only when `effective_date <= as_of`.

---

## 9. Focused Test Plan (Proposed — Not Yet Written)

Run against disposable PostgreSQL port `55432` with a fail-closed DB guard (database `invoice_tracker`, user `invoice_app`, server port `55432`, exact new Alembic head after migration), real-commit barrier-synchronized concurrency tests, and workspace/user cleanup like T4.1–T4.3.

1. `test_chargeback_schema_and_debit_immutability` — new tables/constraints/FKs exist; direct application `UPDATE`/`DELETE` on `chargeback_debits` is rejected; controlled workspace-cascade teardown still succeeds; one debit per chargeback; payout schema extensions default safely (`chargeback_minor=0`, nullable link) for existing payouts; unique link blocks a second payout item for the same debit.
2. `test_partial_lost_chargeback_reopens_exact_r3000_without_mutating_receipt_or_allocation` — ₹10,000 capture → provisional ₹3,000 (still paid, outstanding ₹0) → lost → outstanding exactly ₹3,000, status `partial`, debit ₹3,000, receipt/allocation amount/status/version unchanged.
3. `test_provisional_and_won_chargebacks_leave_outstanding_and_version_unchanged` — provisional and provisional→won leave outstanding ₹0, status `paid`, invoice version, receipt, allocation, and any existing payout/match untouched; no debit row.
4. `test_full_lost_chargeback_reopens_full_outstanding_unpaid` — full ₹10,000 lost → outstanding ₹10,000, `unpaid`; new collection behavior works through the central formula.
5. `test_cumulative_chargebacks_and_cap_rejects_over_capture_without_writes` — cumulative partial lost chargebacks (e.g., ₹3,000 + ₹2,000 → ₹5,000 outstanding); over-cap provisional/lost returns `409 CHARGEBACK_EXCEEDS_CAPTURE` with zero writes.
6. **HELPER TEST ONLY — no refunds exist yet:** `test_chargeback_cap_helper_with_refund_term_arithmetic` — pure/domain cap helper arithmetic with `R = ₹10,000` and a passed refund term `F = ₹2,000` allows at most ₹8,000 of non-won chargebacks; a won provisional releases capacity. This is a unit arithmetic test only; it does not create/exercise any `refunds` table, refund API, refund debit, settlement line, or `QA-09` behavior.
7. `test_chargeback_event_replay_returns_stored_result_before_state_and_period_rechecks` — identical event replay after later resolution/settlement/invoice changes/period close returns stored status/body verbatim; no extra debit/state change/audit; processing-time `payout_item_status` in the stored lost body is preserved on replay while payout reads show recorded disposition.
8. `test_conflicting_chargeback_event_id_returns_generic_409_without_writes` — same event ID with different workspace/payment/chargeback/outcome/amount returns generic `409 CHARGEBACK_EVENT_ID_CONFLICT` with zero side effects.
9. `test_lost_chargeback_blocked_in_closed_period_without_writes_and_retry_after_reopen` — provisional then close period; lost returns `422 PERIOD_CLOSED` leaving outstanding/status/debit/event/audit unchanged; after reopen a new lost event succeeds; closed-period history unchanged.
10. `test_chargeback_authorization_origin_sandbox_gate_and_workspace_isolation` — `401`/`403`, untrusted origin `403`, `403 SANDBOX_DISABLED`, cross-workspace payment/chargeback `404`, checked before event lookup.
11. `test_chargeback_rejects_ineligible_capture_and_invalid_state_transitions_without_writes` — non-succeeded payment, missing/reversed receipt or allocation, opening/void invoice, unknown chargeback, lost/won before provisional, terminal re-transition, amount mismatch all reject with zero writes.
12. `test_lost_chargeback_before_settlement_recorded_once_on_later_settlement` — unsettled ₹10,000 capture loses ₹3,000 before settlement: debit pending (`payout_item_status="pending"`, no payout exists), invoice outstanding ₹3,000 `partial`; settlement creates new payout `gross=1,000,000`, `fee=10,000`, `tax=1,800`, `chargeback_minor=300,000`, `net_minor=688,200` with exactly one negative `payout_items.chargeback` row `−300,000` linked to the debit, signed item sum equals net, and invoice outstanding/status/version are not changed again by settlement; replay/duplicate settlement adds no second item.
13. `test_partial_lost_chargeback_after_payout_reconciliation_preserves_original_and_records_once_on_next_settlement` — ₹10,000 capture settled as payout `gross=1,000,000`, `fee=10,000`, `tax=1,800`, `net=988,200` and matched to a ₹9,882 bank credit (payout `reconciled`); provisional/lost ₹3,000 reopens invoice outstanding exactly ₹3,000 `partial`; original payout totals/`chargeback_minor=0`/status/version, all original payout items, original reconciliation match, bank transaction status/version/coverage, receipt, and allocation remain unchanged; debit `300,000` remains pending; a later ₹5,000 capture (fee ₹50, tax ₹9) settles into a **new** payout with `chargeback_minor=300,000`, `net_minor=194,100`, and exactly one linked negative `payout_items.chargeback` row; original payout/match stay unchanged, a new T4.3 match later uses the new actual net ₹1,941, replay/another settlement records no duplicate, and invoice outstanding remains ₹3,000.
14. `test_lost_chargeback_after_payout_settled_before_reconciliation_preserves_payout` — payout status `settled` (no bank match yet): lost debit leaves original payout/items/totals/status/version unchanged, does not alter the original payout's future match expectation (still actual net ₹9,882), is absorbed once by the next new settlement, and the original ₹9,882 payout can still be matched without re-matching/alteration.
15. `test_settlement_rejects_when_pending_chargebacks_exceed_net_without_writes` — pending lost debit larger than next capture's `gross − fee − tax` returns `409 PAYOUT_CHARGEBACK_EXCEEDS_NET` with no payout/items/receipt changes; debit stays pending and a later sufficient settlement records it once.
16. `test_concurrent_lost_chargeback_events_create_one_debit_and_one_reopen` — barrier-synchronized same/different event IDs for one chargeback produce one debit/one lost state/one reopen, consistent responses, original receipt/allocation/payout untouched.
17. `test_concurrent_distinct_chargebacks_respect_cumulative_cap_and_invoice_lock` — competing partial chargebacks at the cap boundary yield at most `R − F` exposure and a consistent invoice balance/status; no over-capture or over-allocation.
18. `test_chargeback_atomic_rollback_on_mid_transaction_failure` — forced audit/event failure rolls back chargeback status, debit, invoice version/status, and event atomically; settlement failure rolls back payout/items/linkages together leaving debit pending.
19. `test_invoice_portal_and_aging_use_same_net_applied_after_lost_chargeback` — after a partial lost chargeback: invoice list/detail, portal GET and pay (full reopened ₹3,000), paid-receipt gate (now unavailable), and aging as-of before/on/after `effective_date` agree on outstanding/status; credit-note issuance recalculates status/outstanding via the shared helper; void guard blocks correctly.
20. `test_allocation_capture_and_reconciliation_suggestions_use_same_net_applied` — receipt allocation cap/response, sandbox capture stale-balance rejection/re-capture of the reopened ₹3,000, and bank-transaction suggestion open balance/candidate eligibility all match the shared net-applied value.
21. `test_direct_invoice_and_payout_paths_remain_intact` — existing `direct_invoice` confirmation, T4.1 capture, T4.2 settlement (including zero-chargeback legacy payouts), and T4.3 payout match behavior (including a new payout's reduced actual net matching its own bank credit) remain intact after balance-formula/payout-schema updates.

---

## 10. Approval Requested

Approval is requested for this smallest `DEC-08` slice only:

- Add the three new sandbox chargeback tables (`chargebacks`, `chargeback_debits`, `chargeback_events`), the additive `payouts.chargeback_minor` / `payout_items.chargeback_debit_id` extensions, and the debit immutability trigger via one forward migration after `t42a1b2c3d4e`.
- Add the chargeback simulate endpoint/domain flow, the later-settlement pending-debit sweep (exactly-once payout item recording preserving original payouts/matches and never re-adjusting the invoice), and the shared net-applied balance-formula updates across every path in §4.3 (including portal, invoice/credit-note/void, allocation/capture/reconciliation suggestions, and aging), with documented `docs/02`/`docs/04`/`docs/05` updates on approval; receipts, allocations, existing payouts/matches, refunds, UI, snapshots, and Razorpay remain out of scope.
- Implement and run the focused test plan above (including the post-reconciliation partial lost chargeback test and the explicitly helper-labelled refund-cap arithmetic test) on disposable PostgreSQL port `55432` (never port `5432`).
