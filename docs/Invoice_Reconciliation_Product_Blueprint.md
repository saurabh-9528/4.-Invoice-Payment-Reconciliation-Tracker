# Invoice & Payment Reconciliation Tracker
## Product and technical blueprint

**Version 0.1 · 11 December 2026 · Planning baseline**

### 1. Product goal

Give freelancers, agencies and small service businesses one workspace to issue invoices, track customer balances, verify incoming payments against bank activity, resolve exceptions and review collections at month-end. The initial market assumption is India, INR and receivables. Vendor payables, general ledger and statutory filing require separate product decisions. Establish baseline pilot measures for time to reconcile, unmatched credits by age and frequency of reversed matches. Set targets after observing a representative workflow.

### 2. Roles and journeys

| Role | Primary journey | Permissions |
|---|---|---|
| Owner | Set up workspace, configure billing, invite team, review close | Workspace administration and approved financial operations |
| Accountant | Import, review matches, resolve exceptions and close a period | Manage financial records, reports and reconciliation within the assigned workspace |
| Staff | Maintain customers and prepare invoice drafts | Customer and draft actions. Issue and refund permissions are separate grants |
| Auditor | Inspect records, audit history and report evidence | Read-only. Export permission is explicit |
| Client | Open portal, download invoice and pay | Own customer account and issued invoices only |

**Sales** → Create customer → draft quote or invoice → issue immutable invoice snapshot → deliver PDF or portal link → collect payment → allocate to invoices → send receipts and chase overdue balances.

**Finance** → Select bank account → preview and commit statement import → review suggested matches → confirm allocations or assign exceptions → run reports → save period-close evidence.

### 3. Functional requirements

| ID | Module | Acceptance condition |
|---|---|---|
| FR-01 | Workspace and users | Users can switch among assigned businesses. A revoked member loses access to workspace records, downloads and exports |
| FR-02 | Customers, quotes and invoices | An accepted quote can generate a draft. An issued invoice has a unique workspace number and preserved billing details. Credit notes reference their original invoice |
| FR-03 | Recurring billing and reminders | A scheduled run creates at most one invoice per template occurrence. Reminders respect delivery settings and skip settled or void invoices |
| FR-04 | Client portal | An authenticated client sees only their own issued invoices, can download PDFs and can start checkout when enabled |
| FR-05 | Imports | User maps fields, previews normalized rows, sees row errors and duplicate candidates, then commits a repeat-safe import |
| FR-06 | Payment allocation | An authorized user can apply installments and split a receipt across invoices. Unused payment value stays visible as unapplied |
| FR-07 | Reconciliation | Reviewer can inspect candidate evidence, confirm exact or grouped matches, assign exceptions and reverse a match with a recorded reason |
| FR-08 | Gateway | Verified capture, refund, fee and payout records are represented separately. Replayed events cannot create another payment or allocation |
| FR-09 | Reports and close | Collections, aging, customer statements and unmatched balances reconcile with drill-down records. Closed periods block backdated mutations until an authorized, audited reopen |
| FR-10 | Audit and notifications | Financial changes record actor or system source, timestamp, reason and affected records. Delivery retries preserve the original event identity |

### 4. Financial rules

- Invoice lifecycle is draft, issued or void. Payment state is unpaid, partial or paid. Overdue is derived from due date, workspace time zone and positive outstanding. Bank reconciliation has its own unmatched, partially matched and matched states.
- Store amounts as integer minor units with a currency code. Define document rounding at line and total level before invoice implementation. Split allocations stay within the same workspace, customer and currency. One identifiable receipt may fund several invoices for that customer.
- Outstanding equals issued total minus applied credit notes and active payment allocations. Payment availability equals confirmed receipts minus confirmed refunds and active allocations. An allocated refund requires a coordinated allocation adjustment to keep both balances valid. Excess value remains unapplied.
- A bank credit is evidence of cash movement. If no payment exists for a direct transfer, authorized confirmation may create exactly one receipt linked to the bank credit. Otherwise link the existing receipt, or match the net payout for a gateway settlement. Do not post the same cash as both a direct transfer and a gateway receipt.
- A ₹10,000 captured payment with a ₹200 fee can pay a ₹10,000 invoice. A ₹9,800 bank credit is matched to the payout. Preserve gross, fees, provider-reported taxes or adjustments, refunds and net as separate values. A refund or chargeback changes availability through traceable events and may reopen an invoice balance.
- Suggestions use references, customer evidence, available amounts and date windows. Show the reasons and let a reviewer decide. Equal amounts alone never trigger automatic posting. Overlapping imports with weak identifiers go to review so legitimate identical payments can be kept.
- Lock affected records while confirming or reversing. Validate remaining balances on the server in the same transaction. Reversals preserve original history. A stale decision returns a conflict and refreshes balances.
- Drafts can be edited. An issued invoice preserves its original number and snapshot. Use credit notes or auditable voiding with appropriate preconditions for corrections. Model opening invoices and unapplied balances with import provenance for onboarding.

### 5. Architecture and data

Proposed stack is Next.js and Tailwind for the workspace and portal, FastAPI for domain APIs and PostgreSQL for transactional data. Begin with a modular backend. Use private object storage for PDFs and source statements. Use a durable job queue or transactional outbox for import processing, scheduled jobs, webhooks and email. A staging workspace and synthetic fixtures support demos.

| Domain | Main records and links |
|---|---|
| Access | Workspace, user, membership and permission grants. Client identities link to customer accounts |
| Sales | Customer, quote, recurring template, invoice, invoice line and credit note |
| Money | Payment, payment allocation joining payment and invoice, refund, gateway payout and itemized payout entries |
| Banking | Bank account, import batch, statement row and reconciliation allocation linking eligible receipts or settlements to statement credits |
| Operations | Review case, close period, provider event, delivery job and audit event |

Scope all records, jobs, PDFs and export links to the workspace. Enforce relationships with database constraints and transactional checks. Use provider event IDs, import fingerprints and operation idempotency keys with uniqueness scoped to their source. Protect browser sessions, verify provider signatures, redact logs and restrict sensitive imports and downloads. Audit changes and protect backups with tested restoration.

### 6. API outline

| Operation | Proposed route | Contract |
|---|---|---|
| Issue invoice | POST /v1/workspaces/{id}/invoices/{invoiceId}/issue | Return issued number and immutable totals. Repeat with the same key returns the same invoice |
| Preview statement | POST /v1/workspaces/{id}/imports | Return batch and processing status. Batch detail returns row and mapping errors |
| Commit statement | POST /v1/workspaces/{id}/imports/{batchId}/commit | Commit reviewed rows once. Return accepted, skipped and rejected counts |
| Review match | GET /v1/workspaces/{id}/bank-transactions/{transactionId}/suggestions | Return candidates, remaining amounts and match reasons |
| Confirm or reverse | POST /v1/workspaces/{id}/reconciliations and POST /v1/workspaces/{id}/reconciliations/{matchId}/reverse | Validate actor, allocations and period. Return committed balances or a conflict with current review state |
| Provider events | POST /v1/webhooks/{provider} | Verify signature on original bytes and persist deduplicated event for asynchronous processing |
| Reports | GET /v1/workspaces/{id}/reports/aging | Accept date and filters. Return balance buckets with drill-down identifiers |

API errors carry a stable code and readable message. Lists use bounded pagination. Private bill and statement downloads require authorization or short-lived access. Version the full API contract and ERD during architecture review.

### 7. Delivery roadmap

1. **Design and architecture** — Review requirements, scope decisions, ERD, API contracts, synthetic fixtures and high-fidelity dashboard, reconciliation and portal designs.
2. **Billing foundation** — Workspace isolation, team permissions, customers, invoice lifecycle, PDF and aging calculations.
3. **Core reconciliation** — CSV import, direct receipts, split allocations, deduplication, exception handling, reversal and reconciliation reports.
4. **Customer operations** — Portal, quotes, recurring billing, receipts, reminder history and delivery retry handling.
5. **Gateway and month-end** — Sandbox checkout, settlements and refunds, audited period close, exports and historical reporting.
6. **Production verification** — Isolation and recovery drills, accessibility and responsive review, deployment runbook and portfolio demo.

### 8. Acceptance scenarios

| Scenario | Expected result |
|---|---|
| ₹20,000 invoice and ₹12,000 + ₹8,000 receipts | Outstanding moves to ₹8,000 then ₹0. Both original receipts remain visible |
| One ₹15,000 receipt for ₹6,000 and ₹9,000 invoices | Both invoices clear. A concurrent second allocation fails safely |
| ₹10,000 capture, ₹200 fee and ₹9,800 credit | Invoice is paid. Payout reconciles only after matching the bank credit |
| Same statement uploaded again or webhook replayed | No new financial effect. Import and delivery history remain visible |
| Two open invoices with the same amount | Both candidates appear with reasons. Neither balance changes without confirmation |
| Reverse a match or refund part of a receipt | The original action remains traceable and all affected balances recalculate consistently |
| Closed period or wrong workspace | Mutation is rejected and private data is inaccessible |
| Historical aging and backup restoration | Aging reflects the selected date. Restored reports reconcile to the verified backup totals |

### 9. Open decisions and sources

Validate GST and e-invoicing requirements against official sources before specifying compliant production tax behavior. Decide supported bank formats, first gateway, retention periods, reminder channels, balance close policy and production performance targets during architecture review. The first integration should be exercised in a sandbox using synthetic customer and bank data.

- Zoho Books workflow reference for statement imports and transaction matching. https://www.zoho.com/us/books/help/banking/matching-transactions.html
- Razorpay payment lifecycle reference for capture, refunds and settlement details. https://razorpay.com/docs/payments/payments/dashboard/
- W3C accessibility specification. https://www.w3.org/TR/WCAG22/
