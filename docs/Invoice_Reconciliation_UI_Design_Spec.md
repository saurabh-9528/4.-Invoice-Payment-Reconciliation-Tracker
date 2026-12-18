# Invoice & Payment Reconciliation Tracker
## UI and visual design specification

**Version 0.1 · Proposed design direction**

### Visual direction

Create a polished finance workspace with a deep navy sidebar, off-white canvas, white panels and a restrained teal primary accent. Use Geist or Inter for text and tabular figures for amounts. Give the workspace a calm light theme first. Use color for semantic feedback with an adjacent text label and icon. Use spacing, type hierarchy and thin borders to separate sections. Keep large headings and display typography for the dashboard and portal. Financial tables need denser, readable rows.

| Token | Starting value |
|---|---|
| Canvas / surface / border | #F5F7FB / #FFFFFF / #DDE4EC |
| Sidebar / text / secondary text | #102138 / #142337 / #53647A |
| Primary / focus | #006B61 / #2563EB |
| Error / warning text | #A3182D / #854D0E |
| Spacing / radius | 4, 8, 12, 16, 24, 32 px / 8 px controls, 12 px cards |
| Type hierarchy | 28–32 px page title, 18–20 px section title, 14–16 px body |

Check actual foreground and background combinations during mockup review. Define hover, focus, selected, disabled and destructive component states before screen implementation.

### Navigation and screen requirements

| Screen | Layout and behavior |
|---|---|
| Dashboard | Workspace and date context at top. Invoiced, collected, outstanding and overdue cards. Below them, collections trend and a prioritized work queue for unmatched credits and overdue invoices. Every card opens the filtered records behind it |
| Customers | Searchable list with open balance and last payment. Detail shows invoices, payments, credits and activity |
| Invoices | Filterable list with invoice, customer, due date, outstanding and payment status. Detail shows total, credits, allocated payments and remaining balance. PDF preview and timeline sit below the primary actions |
| Invoice editor | Customer and invoice fields above line items. Totals panel stays visible on wide screens. On mobile, totals appear below line items. Show save state and preview before issuing |
| Import wizard | Select bank account, upload CSV, map columns, preview errors and duplicates, commit valid rows, then land on the import summary with a review action |
| Reconciliation | Desktop queue on the left and bank credit, candidates and amount breakdown on the right. Review reasons next to each candidate. Before confirm, show applied amount and remaining amount. Provide a reason field for reversal |
| Exceptions | Show ownership, age and reason. Filter by duplicate, ambiguous, missing reference or amount difference. Support reopening and viewing prior decisions |
| Reports and close | Date and customer filters, drill-down totals, CSV export and a history of close and reopen events |
| Client portal | Brand header, invoice summary, amount due, due date, PDF download and one primary payment action when enabled. Show payment pending, success and failure with a clear follow-up action |
| Settings | Organize billing, team roles, bank accounts, integrations and audit history into clearly labeled sections |

### Reconciliation interaction

When two invoices both have ₹8,000 outstanding, display both customers, invoice references and dates side by side on a wide layout. If neither candidate has a strong reference match, show “Review needed” and keep confirmation unavailable until the user selects an invoice and enters an allocation. Show the bank amount, applied amount and still-unapplied amount in the action area. After confirmation, refresh the invoice balance and allow authorized reversal from the record history.

### Responsive and accessible behavior

- Design at 1440, 1024, 768 and 375 px. At phone widths, reconciliation becomes a queue-to-detail flow with a persistent way back. Keep totals and decisions legible without horizontal page scrolling.
- Use semantic tables, labeled controls, visible keyboard focus, predictable focus after dialogs close and status messages that assistive technologies can announce.
- Support keyboard-only invoice creation and reconciliation. Target WCAG 2.2 AA and review contrast, focus visibility, zoom, target size and error recovery against the standard.
- Preserve filters and pasted input after recoverable errors. For loading, empty, no results, permission denied, concurrent update and import failure, specify visible copy and a recovery action.
- Provide a readable data alternative for graphs. Keep destructive actions distinct and show amounts, entity references and consequences before confirmation.

### Visual deliverables and approval evidence

Create high-fidelity dashboard, invoice detail and editor, reconciliation, import review and client portal mockups. Include desktop and mobile layouts for the dashboard, invoice portal and reconciliation. Use realistic synthetic records and show a normal state plus an exception state. Before approving UI implementation, compare screenshots against the mockups and verify that a new reviewer can find an unmatched credit, explain a suggestion and confirm or reverse a match without assistance.

Source for accessibility criteria. https://www.w3.org/TR/WCAG22/
