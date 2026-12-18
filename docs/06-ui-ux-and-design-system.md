# UI/UX and Design System Specification

**Baseline Status:** Reviewed against `Invoice_Reconciliation_UI_Design_Spec.md` (v0.1). Starting color, typography, and spacing tokens from the baseline spec are preserved below; minor refinements may be proposed during mockup review.

**Design Deliverable Status:** **Written screen specifications and briefs exist in this document.** **Actual reviewable high-fidelity visual mockups do not yet exist** and must be produced (for Dashboard, Invoice Detail & Editor, Reconciliation Workbench, Import Review, and Client Portal) before Phase 1 frontend UI implementation begins (`DEC-10`).

---

## 1. Visual Direction & Design Tokens (**Established** Baseline / **Proposed**)

**Aesthetic:** Calm, light-first financial workspace—deep navy sidebar, off-white canvas, white panels, restrained teal primary accent, thin borders, large display headings on Dashboard/Portal, and denser readable financial tables with right-aligned `tabular-nums` INR currency figures (`₹15,000.00`).

| Token Category | Token Name | Baseline Value | Usage |
|---|---|---|---|
| **Surface** | `--bg-canvas` | `#F5F7FB` | Main page background |
| | `--bg-surface` | `#FFFFFF` | Cards, tables, review panes |
| | `--bg-nav` | `#102138` | Left sidebar navigation (deep navy) |
| **Text** | `--text-primary` | `#142337` | Headings, table values |
| | `--text-secondary` | `#53647A` | Labels, metadata |
| **Accent & Focus** | `--accent-primary` | `#006B61` | Primary CTA, active nav indicator |
| | `--focus-ring` | `2px solid #2563EB` (`2px` offset) | Keyboard focus visibility (WCAG 2.2 AA) |
| **Borders & Radius** | `--border-subtle` | `#DDE4EC` (`1px`) | Table rows, card outlines |
| | `--radius-control` / `--radius-card` | `8px` / `12px` | Controls (`8px`), cards & modals (`12px`) |
| **Status** | `paid` / `matched` | `#DCFCE7` bg / `#166534` text + Check icon | Positive settled state |
| | `partial` / `partially_matched` / `suggested` | `#FEF3C7` bg / `#854D0E` text + Clock icon | Needs completion or review |
| | `overdue` / `exception` / `error` | `#FEE2E2` bg / `#A3182D` text + Alert icon | Action required / error |
| | `draft` / `unmatched` / `void` | `#F1F5F9` bg / `#53647A` text + Dot icon | Neutral / inactive |
| **Typography** | `--font-sans` | `Geist, Inter, system-ui, sans-serif` | `28–32px` page title, `18–20px` section title, `14–16px` body |
| | `--font-mono` | `JetBrains Mono, ui-monospace` | Invoice numbers, UTRs, tabular figures (`tabular-nums`) |
| **Spacing & Breakpoints** | Scale / Widths | `4, 8, 12, 16, 24, 32 px` / `1440, 1024, 768, 375 px` | Responsive design targets without horizontal page scrolling |

---

## 2. Navigation & Page Map

- **Business Workspace** (Persistent left rail `240px` desktop; bottom bar + drawer mobile):
  - `Dashboard` (`/dashboard`)
  - `Invoices` (`/invoices`, `/invoices/new`, `/invoices/[id]`)
  - `Customers` (`/customers`)
  - `Reconciliation` (`/reconciliation`, `/reconciliation/import`, `/reconciliation/exceptions`)
  - `Reports` (`/reports`)
  - `Settings` (`/settings` — Workspace, Team, Bank Accounts, Billing, Audit Log)
- **Client Portal** (Standalone distraction-free layout, no sidebar):
  - `Invoice View & Pay` (`/portal/[token]`)

---

## 3. Screen Specifications

| Screen | User Goal | Hierarchy & Key Components | Primary Action | Financial Data & Permissions | Desktop vs. Mobile |
|---|---|---|---|---|---|
| **Dashboard** | Assess cash health & pending work | Workspace & date context at top; 4 KPI cards (**Invoiced**, **Collected**, **Outstanding**, **Overdue**) each opening filtered drill-down records; Collections Trend (with readable data-table alternative); Prioritized Work Queue for unmatched credits & overdue invoices. | Review top unmatched credit | Formula-backed INR totals; `Auditor+` read, `Accountant+` act. | 4-col KPI + 2-col lower grid on `1440/1024px`; stacked single-column cards on `768/375px`. |
| **Customer Directory** | Find customer & check balance | Searchable list with open balance & last payment; Detail shows invoices, payments, credits, and activity. | `+ New Customer` | Per-customer outstanding & unapplied INR; `Staff+` maintain, `Accountant+` financial actions. | Full table desktop; summary cards with key balance mobile. |
| **Invoice List** | Track & filter receivables | Status tabs (`All`, `Draft`, `Unpaid`, `Partial`, `Overdue`, `Paid`), search, date filter, dual status badges (`payment_status` + `overdue_status`). | `+ New Invoice` | Total, Paid, Outstanding (`tabular-nums`); `Staff+` create drafts. | Sticky header table desktop; stacked cards with amount & status mobile. |
| **Invoice Editor** | Draft & issue accurate invoice | Customer & invoice fields above line items; save state indicator + preview before issuing; sticky totals panel. | `Issue Invoice` (with confirmation) | Subtotal, Tax, Grand Total in INR; `Staff+` draft, `Accountant`/granted `Staff` issue. | 2-col (lines + sticky totals) desktop; single-col + totals below line items mobile. |
| **Invoice Detail** | Inspect snapshot, payments & history | Header with dual badges, immutable billing snapshot, total/credits/allocated/remaining breakdown, PDF preview & timeline below primary actions. | `Record Payment` / `Download PDF` | Total, Credit Notes, Paid, Outstanding; `Accountant+` mutate. | 2/3 main + 1/3 timeline desktop; tabbed sections mobile. |
| **CSV Import** | Upload & deduplicate statement | Bank account selector, upload CSV, map columns, preview errors & duplicates (`confirmed_duplicate` vs `possible_duplicate`), commit valid rows -> summary with review action. | `Commit Import` | Credit/Debit amounts, running balance, row counts; `Accountant+`. | Stepper + wide preview table desktop; vertical step cards mobile. |
| **Reconciliation** | Match bank credits accurately | **Split-screen:** Left Transaction Queue; Right Review Pane with bank credit, side-by-side candidate invoices, match reasons, `"Review needed"` guard when ambiguous, Applied/Remaining breakdown, and reversal reason field. | `Confirm Match` | Bank credit, candidate invoice outstanding, match evidence; `Accountant+`. | Split-pane (`1440/1024px`); queue-to-detail flow with persistent Back on `375px`. |
| **Exceptions** | Resolve ambiguous/unmatched items | Filter by `duplicate`, `ambiguous`, `missing_reference`, or `amount_difference`; show ownership, age, reason, and prior decisions. | `Resolve / Reopen` | Unreconciled amount, days pending; `Accountant+`. | Table + slide-over detail desktop; card list mobile. |
| **Reports** | Analyze aging, collections & close | Date & customer filters, drill-down totals, CSV export, Period Close banner, and history of close/reopen events. | `Export CSV` / `Close Period` | Bucketed aging (`Current`, `1-30`, `31-60`, `61-90`, `90+`); `Auditor` (with export grant)+ export, `Owner/Accountant` close. | Data table + summary header desktop; horizontal-scroll table + summary cards mobile. |
| **Client Portal** | View invoice, pay & get receipt | Brand header, invoice summary, amount due, due date, PDF download, single primary payment action, and pending/success/failure states with follow-up. | `Pay ₹X,XXX Now` | Total, Paid, Balance Due; scoped `Client` token access only. | Centered `760px` card desktop; full-width mobile-first checkout card. |
| **Settings** | Configure workspace & controls | Labeled sections: Billing, Team Roles & Grants, Bank Accounts, Integrations, and Audit History. | `Save Settings` / `Invite` | Numbering prefix, timezone, bank details; `Owner` only. | Left sub-tabs + form desktop; accordion sections mobile. |

---

## 4. Shared Components & Interaction States

- **Shared Components:** `<CurrencyAmount />` (right-aligned `tabular-nums`, `₹` prefix), `<StatusBadge />` (icon + text + semantic tint), `<FilterBar />`, `<DataTable />` (keyboard-navigable rows), `<ImportPreviewTable />`, `<EmptyState />`, `<FinancialConfirmDialog />` (shows before/after balance impact and requires reason for reversals/voids).
- **Required UI States:** Every data screen must implement **Loading** (skeleton rows), **Empty** (clear explanation + primary CTA), **Validation** (inline field errors), **Permission** (`403` read-only banner or hidden mutation CTAs for `Auditor`/`Staff` without grants), **Stale Data** (inline `409` banner with `Refresh Suggestions` button), **Import Failure / Partial Success** (summary banner + downloadable error CSV), and **Success** (non-blocking toast with undo/view link where applicable).

---

## 5. Accessibility (WCAG 2.2 AA) (**Established**)

- Full keyboard operability (`Tab`, `Shift+Tab`, `Enter`/`Space`, `Esc` to close dialogs) with visible `2px` teal focus rings.
- Status never conveyed by color alone: every badge pairs color with a distinct icon and explicit text label.
- Contrast `>= 4.5:1` for normal text and `>= 3:1` for large text/UI icons per [WCAG 2.2](./11-decisions-and-sources.md).
- Tables use semantic `<th scope="col">` and `aria-sort`; confirmation dialogs trap focus and announce balance changes via `aria-live="polite"`.

---

## 6. High-Fidelity Mockup Briefs & Acceptance Criteria (**Design Deliverable Pending**)

**Existing vs. Needed:** Only these written screen specifications and briefs exist today. Before frontend implementation begins (`DEC-10`), high-fidelity visual mockups must be produced and approved for **Dashboard**, **Reconciliation Workbench**, **Invoice Detail & Editor**, **Import Review**, and **Client Portal** across desktop (`1440px`) and mobile (`375px`) widths, each showing a normal state and an exception/error state.

### 6.1 Dashboard Mockup Criteria
- **Main User Task:** Assess workspace cash position and jump directly into the highest-priority unmatched bank credit or overdue invoice.
- **Desktop (`1440px`) & Mobile (`375px`) Layout:** Desktop shows workspace/date bar, 4 equal-width KPI cards (`Invoiced`, `Collected`, `Outstanding`, `Overdue`), 6-month Collections Trend (with data-table toggle), and Prioritized Work Queue. Mobile stacks KPIs vertically and keeps the Work Queue accessible without horizontal scroll.
- **Representative Synthetic Data:** `Acme Design Studio` (`Nov 2026`): Invoiced `₹2,40,000.00`, Collected `₹98,000.00`, Outstanding `₹1,42,000.00`, Overdue `₹28,000.00` (2 invoices); Queue top item: `+₹8,000.00 UPI Credit (Review needed — 2 open matches)`.
- **Primary Action:** Click `Review Match` on the top Work Queue item (or click any KPI card to drill down into filtered records).
- **Exception / Error State:** Stale/failed data fetch banner (`"Could not refresh KPI totals"`) with a `Retry` button that preserves the selected date filter.

### 6.2 Reconciliation Workbench Mockup Criteria
- **Main User Task:** Inspect match evidence for an incoming bank credit, resolve ambiguous candidates, allocate amounts, and confirm without double-posting.
- **Desktop (`1440px`) & Mobile (`375px`) Layout:** Desktop uses a `42%` left queue and `58%` right review pane showing candidate customers, invoice references, dates, and match reasons **side by side**. Mobile uses a queue-to-detail flow with a persistent `<- Back to Queue` header.
- **Representative Synthetic Data (Ambiguous `₹8,000` Example `EX-04`):** Bank Credit `16 Nov 2026 | UPI/998877665/CLIENT A | +₹8,000.00`. Side-by-side candidates: `INV-2026-015` (`Client A`, due `15 Nov 2026`, `₹8,000.00` — Reason badge: `"Exact amount + Customer name match"`) vs. `INV-2026-019` (`Client B`, due `18 Nov 2026`, `₹8,000.00` — Reason badge: `"Exact amount only"`). Action bar displays: `Bank Credit: ₹8,000.00 | Applied: ₹0.00 | Remaining: ₹8,000.00` (and updates live to `Applied: ₹8,000.00 | Remaining: ₹0.00` once selected).
- **Primary Action:** Select `INV-2026-015`, enter/confirm allocation `₹8,000.00`, and click `Confirm Match`. When neither candidate is selected, display `"Review needed"` and keep `Confirm Match` disabled.
- **Exception / Error State:** Concurrent update (`409 Conflict`) banner if another reviewer settled `INV-2026-015` first, offering `Refresh Balances & Suggestions` while preserving queue scroll position.

### 6.3 Invoice Detail Mockup Criteria
- **Main User Task:** Verify the immutable issued invoice snapshot, inspect applied payments/credit notes, and record a payment or reverse/void if authorized.
- **Desktop (`1440px`) & Mobile (`375px`) Layout:** Desktop uses 2/3 main document/allocations column + 1/3 right audit timeline. Mobile stacks summary, allocations, PDF preview, and timeline in clean tabbed or accordion sections.
- **Representative Synthetic Data (`EX-01`):** `INV-2026-014` (`Client A`), `Issued` + `Partial` + `Not Overdue`. Total `₹20,000.00`, Credit Notes `₹0.00`, Allocated Payments `₹12,000.00` (`RCP-2026-009`), Remaining Balance `₹8,000.00`.
- **Primary Action:** `Record Payment` (for `Accountant+`) or `Download PDF`.
- **Exception / Error State:** Attempted `Void` on a partially paid invoice shows inline disabled state + explanation (`"Cannot void an invoice with active payments; issue a Credit Note instead"`).

### 6.4 Client Portal Mockup Criteria
- **Main User Task:** Review an issued invoice, download its PDF, and complete online payment via the gateway.
- **Desktop (`1440px`) & Mobile (`375px`) Layout:** Centered `760px` card on desktop; full-width mobile-first checkout card on `375px` with no sidebar.
- **Representative Synthetic Data (`EX-03`):** `Acme Design Studio` -> `Client A`, `INV-2026-020`, Due `25 Nov 2026`, Amount Due `₹10,000.00`.
- **Primary Action:** `Pay ₹10,000.00 Now` (plus secondary `Download Invoice PDF`).
- **Exception / Error State:** Gateway payment failed / cancelled state showing clear error copy (`"Payment was not completed. Your invoice remains unpaid."`) and a `Try Payment Again` action.

---

## 7. Visual Acceptance Criteria

- [ ] Desktop (`1440px`, `1024px`) and tablet/mobile (`768px`, `375px`) screenshots reviewed against approved mockups with zero horizontal page scrolling.
- [ ] All currency columns use `tabular-nums` and align cleanly on decimal points.
- [ ] **Ambiguous Match Usability Check:** A new reviewer can find an unmatched credit, explain *why* two `₹8,000.00` invoices were suggested, confirm the correct match with Applied/Remaining amounts visible, and reverse it with a reason without assistance.
