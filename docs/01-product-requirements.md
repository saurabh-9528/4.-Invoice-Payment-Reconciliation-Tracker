# Product Requirements Document (PRD)

**Status:** Phase 0 Documentation Pack (Reviewed against `Invoice_Reconciliation_Product_Blueprint.md` v0.1)  
**Decision Baseline:** Aligned with `Invoice_Reconciliation_Product_Blueprint.md` (**Established**) and Phase 0 Master Prompt. Architectural, UI refinements, and post-MVP choices remain tagged **Proposed** or **Open**.

---

## 1. Problem Statement

Indian freelancers, boutique agencies, and small service businesses (typically 1–50 staff) frequently manage invoicing in one tool, collect payments across bank transfers (NEFT/RTGS/IMPS/UPI) and payment gateways (e.g., Razorpay), and reconcile receivables manually in spreadsheets. This causes three recurring failures:

1. **Fragmented receivables truth:** Issued invoices, partial payments, credit notes, and gateway fees live in separate places, making true customer outstanding balances error-prone.
2. **Double counting and misattribution:** Recording a manual receipt *and* importing a bank statement credit for the same transfer—or matching a net gateway payout (gross minus fee) against a gross invoice total—corrupts cash and revenue reporting.
3. **Opaque month-end close:** Without auditable reversals, immutable issued-invoice snapshots, or period locks, historical aging reports shift retroactively whenever a past record is edited.

The **Invoice & Payment Reconciliation Tracker** solves this by unifying billing, collections, bank CSV reconciliation, and gateway settlement tracking inside a multi-tenant, audit-ready workspace starting with **INR** receivables.

---

## 2. Target Users & Personas

| Persona | Profile | Primary Goals | Pain Points |
|---|---|---|---|
| **Freelancer / Solo Founder** (`Owner`) | Independent consultant or studio lead | Set up workspace, configure billing, invite team, review close | Wastes weekends matching UPI/NEFT credits to invoices in Excel |
| **Accountant / Bookkeeper** (`Accountant`) | External or in-house finance reviewer | Import bank CSVs, resolve ambiguous matches, manage exceptions, close periods | Unverified amount-only auto-matches; retroactive edits break prior-month aging |
| **Operations / Billing Staff** (`Staff`) | Client-facing operations or project manager | Maintain customers and prepare quotes/invoice drafts (issue & refund require separate grants) | Needs to prepare billing without full financial close or refund authority |
| **Stakeholder / Auditor** (`Auditor`) | Co-founder or external auditor | Inspect records, audit history, and report evidence (read-only; export is explicit grant) | Needs read-only access without risk of altering financial state |
| **B2B Client** (`Client`) | Customer's accounts payable contact | Open portal, view/download invoice PDF, pay online, download receipts | Loses email attachments; unclear on remaining balance after partial payments |

---

## 3. Primary User Journeys

1. **Quote to Issued Invoice:** Create customer -> draft quote or invoice -> finalize/issue (locks billing snapshot and assigns unique invoice number) -> generate PDF and send client portal link.
2. **Online Gateway Collection & Settlement:** Client opens portal link -> pays via gateway -> webhook records gross capture (`₹10,000`) and marks invoice paid -> gateway settles net payout (`₹9,800` after `₹200` fee) -> bank CSV import matches `₹9,800` credit to the settlement payout without altering the invoice's `₹10,000` paid status.
3. **Bank CSV Import & Ambiguous Match Resolution:** Accountant uploads bank CSV -> parser deduplicates overlapping rows -> engine suggests two open `₹8,000` invoices -> reviewer inspects evidence (customer name, reference, date) and confirms the correct invoice -> invoice balance updates atomically.
4. **Split & Partial Payments:** Customer sends one `₹15,000` NEFT covering a `₹6,000` invoice and a `₹9,000` invoice -> reviewer creates/links one receipt and allocates `₹6,000` and `₹9,000` -> both invoices become `paid` with `₹0` remaining unapplied.
5. **Reversal & Period Close:** Reviewer spots a misapplied match -> reverses the match with a mandatory reason -> original match and reversal remain visible in audit history, balances recalculate -> Accountant closes the financial period, preventing backdated edits unless formally reopened by an authorized actor.

---

## 4. Product Scope & Release Strategy

The ecosystem is designed for full receivables and reconciliation coverage without shrinking the final architecture to Release 1. See [Roadmap and Release Gates](./10-roadmap-and-release-gates.md) for phase sequencing.

### 4.1 Full Ecosystem Capabilities (**Established**)

1. **Workspace & Governance:** Business workspaces, team invitations, role-based permission grants, billing settings (tax/numbering defaults), and bank accounts.
2. **Receivables & Billing:** Customers, quotes, invoice drafts, issued invoices (immutable snapshots), PDF generation, credit notes, and recurring invoices.
3. **Client Portal & Delivery:** Tokenized client portal, invoice delivery, online payment initiation, downloadable receipts, and reminder history.
4. **Cash & Statement Ingestion:** Manual receipts, bank CSV imports, duplicate/possible-duplicate review, and import batch history.
5. **Allocations & Balances:** Partial payments, one payment across multiple invoices for the same customer, unapplied balances, overpayments, and opening balances.
6. **Reconciliation Workbench:** Suggested matches, manual matching, grouped settlement matching, exception queues, reviewer assignment, and auditable reversals.
7. **Gateway Settlements:** Gateway captures, refunds, fees, chargebacks, settlements, payout-to-bank matching, and out-of-order/failed provider event recovery.
8. **Reporting & Period Control:** Aging reports (current and historical as-of date), customer statements, collection reports, reconciliation reports, CSV/PDF exports, period close, and authorized reopening.
9. **Platform & Operations:** Audit history, strict workspace isolation, notification retries, backup and recovery, monitoring, and deployment planning.

### 4.2 Release 1 (Core MVP) vs. Later Releases (**Proposed**)

| Capability Area | Release 1 (Core Billing & Bank Reconciliation) | Later Releases (Phases 3–5) |
|---|---|---|
| Workspace & Roles | Workspace setup, `Owner`/`Accountant`/`Staff`/`Auditor` roles, bank accounts, billing settings | Team invitation emails, granular permission grants (`can_issue`, `can_refund`, `can_export`) |
| Billing | Customers, invoice drafts, issued invoices, PDF documents, basic credit notes | Quotes, recurring invoices, automated reminder schedules |
| Client Portal | Read-only invoice/receipt view via secure token | Online gateway payment initiation, reminder history UI |
| Payments & CSV | Manual receipts, bank CSV import, duplicate review, partial & split allocations | Opening balances import wizard, bulk overpayment refunds |
| Reconciliation | Suggested matches, manual matching, exceptions, reversals | Grouped settlement matching, gateway payout-to-bank matching |
| Gateway | Deferred to Phase 4 (manual/CSV first) | Captures, refunds, fees, chargebacks, webhook recovery |
| Reporting & Close | Current/historical aging, customer statements, reconciliation report, CSV export | Collection trends, period close & authorized reopening |

### 4.3 Out-of-Scope & Deferred Scope Decisions

| Area | Proposed Scope | Open Questions | Dependent Phase |
|---|---|---|---|
| **Vendor Payables (AP)** | **Proposed:** Out of scope for all planned releases; product focuses strictly on Accounts Receivable (AR). | Whether future multi-product expansion requires a separate AP ledger. | Post-Phase 5 (Out of Scope) |
| **General Ledger (GL)** | **Proposed:** Out of scope as a full double-entry GL; exportable reconciliation/collection reports serve external accounting software. | Export format mappings (e.g., Tally/Zoho Books CSV templates). | Phase 4 / Post-Phase 5 |
| **GST Filing (GSTR-1/3B)** | **Proposed:** Capture optional GSTIN, HSN/SAC, and tax line breakdowns on invoices; actual tax return filing is out of scope. | Exact statutory field set required on PDFs vs. exports for Indian service SMBs ([CGST Rule 46](./11-decisions-and-sources.md)). | Phase 1 (Billing Foundation) |
| **E-Invoicing (IRP / IRN)** | **Proposed:** Out of scope for Release 1; businesses above ₹5 Cr AATO must generate IRN externally ([CBIC Notification 10/2023](./11-decisions-and-sources.md)). | Whether Phase 5+ adds an IRP/GSP adapter for IRN & QR code embedding. | Post-Phase 5 |
| **Foreign Currencies (FX)** | **Proposed:** INR-only in Release 1; schema stores `currency_code` (`INR`) and integer minor units to allow future FX without schema rewrites. | Realized/unrealized FX gain/loss accounting on bank settlement. | Post-Phase 5 |
| **Direct Bank Connections (AA / Open Banking)** | **Proposed:** Bank CSV upload is the primary ingestion path; direct Account Aggregator or bank API feeds are deferred. | Which Indian aggregator/bank API partner to support and consent UX. | Post-Phase 5 |

---

## 5. Role Permissions Matrix

Workspace membership and explicit permission grants are enforced on every request. See [Security and Audit Design](./07-security-privacy-and-audit.md) for enforcement architecture.

| Action / Resource | Owner | Accountant | Staff | Auditor | Client |
|---|---|---|---|---|---|
| Manage workspace settings, billing defaults, bank accounts | Allow | Deny | Deny | Deny | Deny |
| Manage team memberships & permission grants | Allow | Deny | Deny | Deny | Deny |
| View customers, invoices, receipts, reports, audit log | Allow | Allow | Assigned / Workspace | Allow (Read-only) | Own Account & Issued Invoices |
| Maintain customers, create/edit quotes & invoice drafts | Allow | Allow | Allow | Deny | Deny |
| Issue/void invoices, issue credit notes | Allow | Allow | Separate Grant | Deny | Deny |
| Issue refunds | Allow | Allow | Separate Grant | Deny | Deny |
| Record manual receipts, allocate payments, import bank CSVs | Allow | Allow | Deny | Deny | Deny |
| Confirm/reject/reverse matches, resolve exceptions | Allow | Allow | Deny | Deny | Deny |
| Close financial period | Allow | Allow | Deny | Deny | Deny |
| Reopen a closed financial period | Allow | Deny (Owner-approved) | Deny | Deny | Deny |
| Export reports & audit logs | Allow | Allow | Deny | Explicit Grant | Own PDF/Receipt Only |
| Initiate online payment | N/A | N/A | N/A | N/A | Allow |

---

## 6. Success Metrics (**Established** / **Proposed**)

- **Pilot Baseline Measures (**Established**):** Establish baseline pilot measures for **time to reconcile**, **unmatched credits by age**, and **frequency of reversed matches**. Finalize numeric targets after observing a representative workflow.
- **Zero Silent Corruption (**Established**):** 0% silent double-counting or over-allocation incidents.
- **Audit Completeness (**Proposed**):** 100% of financial state mutations emit an immutable audit event with actor/system source, timestamp, reason, and affected records.

---

## 7. Functional Requirements

| ID | Requirement | Acceptance Criteria |
|---|---|---|
| `FR-01` | **Workspace Isolation & RBAC** | Every business record belongs to a `workspace_id`. Requests by a user without membership in that workspace return `403`/`404` with zero data leakage. |
| `FR-02` | **Customer Directory** | Users can create, edit, search, and archive customers with billing address, email, phone, and optional GSTIN/PAN. |
| `FR-03` | **Draft & Issued Invoices** | Drafts are editable. Issuing an invoice freezes billing details, line items, taxes, and totals as an immutable snapshot and assigns a workspace-unique invoice number. |
| `FR-04` | **Credit Notes & Voiding** | Issued invoices with zero confirmed payments can be voided (with reason). Partially or fully paid invoices are adjusted via credit notes, never silent edits. |
| `FR-05` | **Quotes & Recurring Invoices** | Quotes can convert to draft invoices. Recurring schedules generate draft or issued invoices on configured intervals without duplicating periods. |
| `FR-06` | **PDF & Client Portal** | Issued invoices generate a deterministic PDF. Clients access their invoice, payment status, online payment initiation, and receipt downloads via a scoped, unguessable portal link. |
| `FR-07` | **Manual Receipts & Allocations** | Authorized users record receipts (`> 0` minor units) and allocate them to one or more open invoices of the *same customer*, preventing over-allocation. |
| `FR-08` | **Bank CSV Import & Deduplication** | Users upload bank CSVs, preview column mappings, and inspect rows flagged as `confirmed_duplicate` (auto-skipped) or `possible_duplicate` (reviewer decision). |
| `FR-09` | **Reconciliation Suggestions & Matching** | The engine ranks candidate invoices/payouts using amount, reference/UTR, date proximity, and customer signals. Amount alone never auto-marks an invoice `paid`. |
| `FR-10` | **Direct Bank Receipt Creation** | Confirming a bank credit against an invoice either links an existing unlinked receipt or atomically creates a receipt + allocation without double-posting. |
| `FR-11` | **Gateway Captures, Fees & Payouts** | Verified gateway webhooks record gross captures (`₹10,000` paid on invoice), fees (`₹200`), refunds, chargebacks, and net payouts (`₹9,800`) matched to bank credits. |
| `FR-12` | **Auditable Reversals** | Confirmed matches and allocations can be reversed with a mandatory reason. Original records remain visible; balances recalculate atomically. |
| `FR-13` | **Period Close & Reopening** | Closing a period blocks backdated mutations in that period. Authorized reopening requires a reason and records an audit event. |
| `FR-14` | **Reporting & Exports** | System generates current and historical (as-of date) aging, customer statements, collection summaries, and reconciliation reports with CSV export. |
| `FR-15` | **Immutable Audit Trail** | Every create/issue/void/allocate/match/reverse/close/reopen action logs actor, role, timestamp, resource ID, and payload diff. |

---

## 8. Non-Functional Requirements

| ID | Category | Requirement & Acceptance Criteria |
|---|---|---|
| `NFR-01` | **Monetary Precision** | **Established:** All monetary values stored as 64-bit integer minor units (`paise`) with currency code (`INR`). Zero floating-point arithmetic in financial calculations. |
| `NFR-02` | **Transactional Atomicity & Idempotency** | **Established:** Balance-changing operations execute inside a single ACID transaction with optimistic/row locking and idempotency keys; duplicate webhook/CSV submissions produce zero duplicate financial effects. |
| `NFR-03` | **Performance (Proposed)** | **Proposed** (Assumed workload: 1,000 active workspaces, up to 10,000 invoices/workspace, 500-row CSV imports): API p95 read latency `< 300 ms`; p95 write/match confirmation `< 500 ms`; 500-row CSV parse & duplicate check `< 5 s`. |
| `NFR-04` | **Security & Privacy** | **Established:** TLS in transit, HMAC-SHA256 verification on raw webhook bytes, private object storage with short-lived signed URLs, and redacted financial/PII secrets in logs. |
| `NFR-05` | **Accessibility** | **Established:** UI conforms to [WCAG 2.2 Level AA](./11-decisions-and-sources.md), including keyboard navigation, visible focus indicators, `>= 4.5:1` text contrast, and non-color status cues. |
| `NFR-06` | **Reliability & Recovery** | **Proposed:** Automated daily PostgreSQL backups with point-in-time recovery (PITR), RPO `<= 1 hour`, RTO `<= 4 hours`, and dead-letter retry for failed webhooks/notifications. |
