# Phase 3: Client & Team Workflows — Readiness Verdict and Plan

**Status:** **Phase 3 FUNCTIONALLY VERIFIED — CLOSED** (2026-12-16) at Alembic head `t313a1b2c3d4` on disposable PostgreSQL port `55432`, based on existing `RC-1`–`RC-5` evidence (§4, §8.5, §8.16–§8.18, §8.23–§8.24). **Closed slices:** `T3.1`–`T3.5` (§8.1–§8.3, §8.20, §8.23), `T3.6` schema & `T3.7` HTTP API (`RC-2` VERIFIED — CLOSED, §8.23–§8.24), `T3.8` schema & `T3.9` generation/concurrency/rollback/scheduling/catch-up/workspace-isolation (`RC-1` and `RC-5` verified at head `t313a1b2c3d4` in §8.23; historical `t39a6b7c8d9e` boundary preserved separately as `PARTIAL` in §8.4), `T3.9-B` recurring-template create/list API & `T3.9-UI` `/recurring-templates` UI (17 passing backend tests, Jan 31 → Feb 28 → Mar 31 generation, production build, four Playwright + `axe-core` checks, §8.5), `T3.10` (`T3.10-S/P/C/R/U` including `/opening-balance-import` wizard UX & accessibility in §8.8–§8.13), `T3.11` (`T3.11-B/D/C1/C2`; `RC-4` acceptance checks satisfied with `MockTransport`, §8.14–§8.17), `T3.12` (`RC-3 CLOSED` with `MockTransport`, §8.18), and `T3.13-S`/`T3.13-A`/`T3.13-UI` (existing-account team invitations schema, API, and `/settings` + `/invitations` UI, §8.21–§8.22). **Approved scope decision:** new-user invitation onboarding is **deferred to a separate follow-up** (§8.19.1). **Production prerequisites** (real delivery adapters, production worker deployment, production frontend deployment, invitation email delivery, portal URL access-log redaction, and Phase 4/5 dependencies) are tracked separately in §8.19.3 and do not block functional closure.

Source docs reviewed: `01-product-requirements.md`, `02-workflows-and-financial-rules.md`, `04-data-model-and-erd.md`, `05-api-and-integrations.md`, `06-ui-ux-and-design-system.md`, `07-security-privacy-and-audit.md`, `08-testing-and-acceptance.md`, `10-roadmap-and-release-gates.md`, `11-decisions-and-sources.md`, `12-phase-2-reconciliation-readiness.md`.

---

## 1. Phase 3 Readiness Verdict

**Functional Verdict: PHASE 3 FUNCTIONALLY VERIFIED — CLOSED (head `t313a1b2c3d4`, port `55432`):**
- **Verified functional capabilities:** `T3.1`–`T3.5` (portal helpers, token CRUD, public invoice/PDF/receipt & frontend), `T3.6` schema + `T3.7` HTTP API (**RC-2** VERIFIED — CLOSED, `6/6` HTTP + `7/7` DB/CRUD tests, §8.24), `T3.8` schema + `T3.9` recurring generation, concurrency, rollback-retry, scheduling, catch-up dates, and workspace isolation (**RC-1**, **RC-5** verified at head `t313a1b2c3d4`, §8.23), `T3.9-B` recurring-template create/list API and `T3.9-UI` `/recurring-templates` UI (**VERIFIED — CLOSED**, 17 passing backend tests, Jan 31 → Feb 28 → Mar 31 generation, production build, four Playwright + `axe-core` checks, §8.5), `T3.10` (`T3.10-S/P/C/R/U` including `/opening-balance-import` wizard UI & accessibility, §8.13), `T3.11` (**RC-4** acceptance checks satisfied, `MockTransport`), `T3.12` (**RC-3 CLOSED**, `MockTransport`), and `T3.13-S`/`T3.13-A`/`T3.13-UI` (existing-account team invitations).
- **Acceptance checks (`RC-1` through `RC-5`):** verified/satisfied at head `t313a1b2c3d4` — see §4 and §8.19.2 (`RC-1`/`RC-5`: §8.5, §8.23; `RC-2`: §8.24; `RC-3`: §8.18; `RC-4`: §8.16–§8.17).
- **Approved scope decision (§8.19.1):** new-user invitation onboarding (registration/password-setup for invited emails without an existing `User` account) is **deferred to a separate follow-up**; existing-account invitations (`T3.13-S/A/UI`) are closed.
- **Production prerequisites (tracked separately from functional closure, §8.19.3):** real delivery adapters, production worker deployment, production frontend deployment, invitation email delivery, portal URL access-log redaction (§8.3, §8.20.3), and Phase 4/5 dependencies. Primary dev DB on port `5432` untouched.

Phase 2 closure evidence is verified and recorded in `docs/10` §4 and `docs/12` §9:
- 111 backend tests passed (final T2.10 suite)
- Alembic head `a8c2e4f6b0d9` (`current` and `heads` both report `a8c2e4f6b0d9 (head)`)
- Production browser acceptance passed at 1440×900 and 375×812
- Next.js 15.5.29 production build passed with no type or lint errors; all 11 routes generated
- Zero `axe-core` violations over 14 state/viewport scans

**Historical T3.9 schema-boundary note (§8.4) and T3.10 status:** The isolated `t39a6b7c8d9e` boundary run in §8.4 remains separately preserved as `PARTIAL` (blocked at that earlier schema tag by post-T3.9 ORM columns), while the 2026-12-16 run against unified head `t313a1b2c3d4` on port `55432` verified `RC-1` and `RC-5` (§8.23). `DEC-06` is approved and all `T3.10` slices (`T3.10-S`, `T3.10-P`, `T3.10-C`, `T3.10-R`, and `T3.10-U`, including `/opening-balance-import` build, recovery, conflict, and viewport accessibility checks in §8.13) are **VERIFIED — CLOSED**.

| # | Decision | Status / effect |
|---|---|---|
| D1 | `DEC-06` Opening balance representation | **Approved (2026-12-15), Option A:** synthetic opening receivable invoices plus unapplied opening-credit receipts with row provenance. The decision no longer blocks T3.10 planning; schema work requires separate authorization. |

Carry-overs from Phase 1–2 (not blockers): pending manual screen-reader walkthrough; dependency warnings (278 warnings incl. 270 per-request TestClient cookies); scratch-only QA artifacts. These are tracked in `docs/12` §9.8 and do not block Phase 3 planning.

---

## 2. Current State vs Phase 3 Scope

Phase 3 scope (per `docs/10` §1 and PRD `FR-05`, `FR-06`): **quotes -> invoice conversion, recurring invoices, client portal view/PDF, team invitations, reminder history, opening balances import.**

### 2.1 Schema gap (read-only inspection)

Present (Phase 1–2, alembic head `a8c2e4f6b0d9`): `users`, `workspaces`, `sessions`, `audit_events`, `customers`, `memberships`, `invoices`, `invoice_lines`, `credit_notes`, `receipts`, `payment_allocations`, `bank_accounts`, `import_batches`, `bank_transactions`, `reconciliation_matches`, `review_cases`, `closed_periods`, `idempotency_keys`.

Missing for Phase 3 (per `docs/04` §2.2a): `quotes`, `recurring_templates`. The `invoices.portal_token_hash` column already exists (`String(64)`, nullable) from Phase 1 schema.

### 2.2 API gap

Implemented: `auth`, `customers`, `invoices` (draft/issue/void/credit-notes/pdf), `workspaces`, `receipts`, `reconciliations`, `imports`, `bank_transactions`, `review_cases`, `periods`, `reports`.

Missing for Phase 3: `quotes` (create/send/accept/decline/convert), `recurring_templates` (create/generate/pause), `/v1/portal/...` client portal token-scoped routes, reminder/delivery job endpoints. `Permission.PORTAL_VIEW` / `PORTAL_PAY` do not yet exist in `app/core/permissions.py`.

### 2.3 Financial-rule alignment

Current domain layer (`app/domain/billing.py`, `payments.py`, `periods.py`) implements ROUND_HALF_UP paise, Indian financial year, workspace-tz overdue status, aging, same-customer constraint, no over-allocation, `FOR UPDATE` lock order, period-close guard — directly reusable for Phase 3.

Key rules Phase 3 code must enforce:
- **Quote-to-draft conversion** is repeat-safe: a quote can convert once; `converted_invoice_id` guards re-conversion.
- **Recurring invoices**: one invoice per occurrence, `(id, last_generated_period)` guard prevents duplicate generation per period (`docs/04` §2.2a).
- **Reminders suppressed** when an invoice is paid or void.
- **Portal token isolation**: token-scoped read/pay/PDF on a single invoice only; no staff routes; no cross-customer access.
- **Link expiry and revocation**: optional expiration; revocation on `void`; reissue behavior generates a new token + new hash.

### 2.4 Mockup alignment (DEC-10 approved, visual design only)

High-fidelity mockups exist in `design-mockups/previews/` including `06-client-portal-1440.png`, `06-client-portal-375.png`, `06-client-portal-pending-1440.png`. Written spec: `docs/06` §6.4 (Client Portal Mockup Criteria). **T3.5 VERIFIED — CLOSED (2026-12-16, §8.20):** route `frontend/src/app/portal/[token]/page.tsx` implements the distraction-free portal invoice view with one semantic `<main>` landmark across all states, responsive 3-column/stacked KPI grid, `#006B61`/`#DDE4EC` PDF and payment-receipt download buttons, and loading/unavailable/error states (pay button deferred to Phase 4 gateway checkout per §3.6); Next.js `15.5.29` production build and Playwright + `axe-core` checks at `1440px` and `375px` passed with `0` violations and `0` incomplete checks on disposable DB port `55432` (head `t312a1b2c3d4`). Portal URL access-log redaction and production deployment remain separate operational gates (§8.3, §8.19).

---

## 3. Founder Decision Brief — Portal Access

**Decision required before T3.2 (portal routes) implementation.** This brief compares the two approved portal access models against the PRD requirements and recommends the smallest release.

### 3.1 Options

| | Option A — Invoice-Scoped Links | Option B — Customer Accounts |
|---|---|---|
| **Mechanism** | 256-bit random token stored as SHA-256 hash on `invoices.portal_token_hash`; single invoice per link | Customer registers/login; workspace-customer relationship; view all own invoices |
| **Auth** | Public token URL (`/v1/portal/invoices/{token}`), no password | Customer credentials + session |
| **What each client can see** | Only the linked invoice (summary, status, balance due, PDF download, pay) | All invoices for their customer account |
| **Link expiry** | Optional `portal_token_expires_at`; revoked on `void` | Session-based expiry |
| **Reissue** | New token + new hash; old hash invalidated | N/A (re-login) |
| **Voided invoices** | Token returns 404/410; void banner on PDF | Voided invoices visible with void status |
| **Isolation** | Token only unlocks one invoice; no workspace routes | Customer scoped to own workspace/customer |
| **Staff route isolation** | Portal routes under `/v1/portal/...`, separate from `/v1/workspaces/...`; no session cookie required | Same |
| **Other-customer isolation** | N/A (one invoice per token) | Customer can only see own invoices |
| **Effort** | Smallest release; reuses existing `portal_token_hash` column | Larger; needs customer auth, registration, profile |

### 3.2 Requirement comparison (PRD `FR-06`)

PRD `FR-06`: "Clients access their invoice, payment status, online payment initiation, and receipt downloads via a scoped, unguessable portal link."

- **Scoped, unguessable portal link** → Option A satisfies directly. Option B requires additional customer registration/auth not in PRD `FR-06`.
- **View invoice + payment status + PDF download + pay online** → Option A satisfies all four.
- **No customer account creation mentioned** → Option A is the smaller release.

### 3.3 Recommendation

**Adopt Option A (invoice-scoped links) as the smallest Phase 3 release.** It satisfies the approved portal requirements (`FR-06`, DEC-10 client portal mockups) with minimal new surface area:
- Reuses existing `invoices.portal_token_hash` column (Phase 1 schema).
- Portal routes under `/v1/portal/...`, token-authenticated, no cookie/CSRF requirement.
- No customer registration, login, or multi-invoice account UI.

**Option B (customer accounts) is deferred** — it is a larger investment not required by `FR-06` and can be reconsidered after Phase 3.

### 3.4 Portal access contract (recommended)

| Element | Rule |
|---|---|
| What each client can see | Linked invoice only: number, issue/due dates, total, paid, balance due, status, PDF download URL, pay action |
| Link expiry | Optional `portal_token_expires_at` (timestamp); expired tokens return 410 |
| Revocation | Token hash cleared (or invoice voided) → token returns 404/410; audit event `portal.token_revoked` |
| Reissue | Staff regenerates token → new random token + new SHA-256 hash; old token invalidated immediately |
| Voided invoices | Portal returns 404/410; void reason shown if previously accessed; no PDF download of voided invoice |
| Isolation from staff routes | Portal routes under `/v1/portal/...`; no `WorkspaceContext`; no session cookie; no access to `/v1/workspaces/...` |
| Isolation from other customers | Token bound to one `invoice_id`; query `WHERE portal_token_hash = digest AND id = invoice_id`; no customer-level listing |

### 3.5 Founder Decision Table — T3.2 Portal Token CRUD + Revocation

Approved by founder (2026-12-12). Extracted from the T3.2 task row (Phase 3A)
and §3.4 contract.

| Element | Approved Default / Rule | Decision |
|---|---|---|
| Invoice scope | One active token per issued invoice; bound to `invoices.id` via `invoices.portal_token_hash` (column exists, Phase 1) | Decided |
| Token storage | SHA-256 hash only; raw token never logged or persisted | Decided |
| Link expiry | `portal_token_expires_at` = issue time + 7 days by default; expired tokens return 410 | Decided (7-day default) |
| Revocation | Revoke clears `portal_token_hash` + expiry; **automatic** revocation on invoice `void` within the void transaction; audit `portal.token_revoked` | Decided (automatic on void) |
| Reissue | Staff regenerates → new random token + new SHA-256 hash; old token invalidated immediately (FOR UPDATE serialization on invoice row) | Decided (immediate invalidation) |
| Who can manage links | `Permission.PORTAL_MANAGE` ("portal:manage"); granted to `owner` and `accountant` roles; staff/auditor denied | Decided (PORTAL_MANAGE, owner+accountant) |
| Access after voided invoice | Portal returns 404/410; void reason not disclosed via public portal; no PDF download of voided invoice | Decided |
| T3.2 endpoint shape | `POST /v1/workspaces/{workspace_id}/invoices/{invoice_id}/portal-link` (issue/reissue, returns raw token once); `DELETE .../portal-link` (revoke, idempotent); workspace-scoped, cookie auth, trusted-origin check | Decided |

### 3.6 Founder Decision Table — T3.3 Public Portal Invoice Read & PDF Contract

Implemented (2026-12-12). Public, token-authenticated routes under `/v1/portal/...`.
No staff session cookie is required or accepted. `POST /v1/portal/invoices/{token}/pay`
is deferred to Phase 4 gateway checkout.

| Element | Rule / Contract |
|---|---|
| Read route | `GET /v1/portal/invoices/{token}` → 200 with customer-visible allowlist: `invoice_id`, `invoice_number`, `financial_year`, `lifecycle_status`, `payment_status`, `issue_date`, `due_date`, `currency_code`, `total_minor`, `outstanding_minor`, `pdf_url` |
| PDF route | `GET /v1/portal/invoices/{token}/pdf` → 200 `application/pdf` reusing `render_commercial_invoice_pdf` + frozen issue snapshots; `Cache-Control: no-store` |
| Token resolution | Token hashed; matched to `invoices.portal_token_hash`; resolves to exactly one bound invoice — never another invoice in the same workspace |
| Generic unavailable | Invalid / unknown / malformed / revoked / superseded / void-invoice → generic 404 "Link not found or unavailable." (no void reason, no internal data, no token echo) |
| Expired | Explicit `portal_token_expires_at` set and past → 404 "Link not found or unavailable." (same generic response as every other unavailable link) |
| Caching | Invoice JSON and PDF responses set `Cache-Control: no-store` |
| Staff session | Not required, not accepted, not sufficient; portal routes resolve `WorkspaceContext` nowhere |
| Raw token | Travels only in the URL path (client-delivered); never logged, audited, or echoed in errors/responses by the application |

---

## 4. Retry and Scheduling Acceptance Checks

These acceptance checks apply to Phase 3 delivery and reminder infrastructure:

| # | Acceptance Check | Expected Behavior |
|---|---|---|
| RC-1 | One invoice per recurring occurrence | `(recurring_template_id, period)` guard; generating for an already-generated period is idempotent (no duplicate invoice) (**VERIFIED 2026-12-16** at head `t313a1b2c3d4` on port `55432`: `test_t39_focused.py` `1/1`, `test_t39_concurrency.py` `1/1`, `test_t39_rollback_retry.py` `1/1`, plus the `T3.9-B` creation suite and Jan 31 → Feb 28 → Mar 31 continuity check (`tests/test_t39_template_creation_api.py` `5/5`; **17/17** T3.9 backend tests across seven files), §8.5, §8.23; historical `t39a6b7c8d9e` boundary preserved separately in §8.4) |
| RC-2 | Repeat-safe quote conversion | Quote converts to draft once; `converted_invoice_id` set; second conversion returns cached/invoice already converted (`409` or idempotent) (**VERIFIED — CLOSED 2026-12-16** at head `t313a1b2c3d4` on port `55432`: `tests/test_t37_quotes_api.py` `6/6` HTTP tests including sequential `201`/`200` repeat conversion, pre-existing `QuoteLine` conversion, and `[200, 201]` concurrent conversion with `1` `Invoice` and `1` `quote.converted` `AuditEvent`, plus `tests/test_quotes_t37.py` `7/7`, §8.23–§8.24) |
| RC-3 | Reminders suppressed when paid or void | Reminder/delivery job skips invoices with `payment_status = 'paid'` or `lifecycle_status = 'void'` (**CLOSED 2026-12-16 — T3.12** at head `t312a1b2c3d4` on port `55432`; schema unchanged through head `t313a1b2c3d4`; `MockTransport` only; check-to-send race limitation documented in §8.18) |
| RC-4 | Visible delivery failure and retry history | `delivery_jobs` records `attempt_count`, `last_error`, `status` (`queued`/`sent`/`failed`); failed jobs visible with retry history (acceptance checks satisfied in T3.11-C1/C2 at head `129ad17636e1`, carried forward to `t313a1b2c3d4` with no schema change; §8.16–§8.17; production worker deployment tracked separately in §8.19.3) |
| RC-5 | Workspace-local scheduling | Recurring `next_run_date` evaluated in workspace timezone; due dates and reminders respect workspace `timezone` (**VERIFIED 2026-12-16** at head `t313a1b2c3d4` on port `55432`: `test_t39_scheduling.py` `4/4` after catch-up `issue_date` test fix, §8.23; historical `t39a6b7c8d9e` boundary preserved separately in §8.4) |

---

## 5. Ordered Phase 3 Task Plan

Conventions: each task lists exact scope (in/out of scope), dependencies, and acceptance checks. Tasks are sequenced so no task begins before its dependencies merge. **Closed/verified slices at head `t313a1b2c3d4` (port `55432`):** `T3.1`–`T3.5` (§8.1–§8.3, §8.20, §8.23), `T3.6` schema & `T3.7` HTTP API (`RC-2` VERIFIED — CLOSED, §8.23–§8.24), `T3.8` schema & `T3.9` generation/concurrency/rollback/scheduling/catch-up/workspace-isolation (`RC-1`, `RC-5`, §8.23; historical `t39a6b7c8d9e` boundary preserved separately in §8.4), `T3.9-B` recurring-template create/list API & `T3.9-UI` `/recurring-templates` UI (§8.5), `T3.10` (`T3.10-S/P/C/R/U` including `/opening-balance-import` wizard UX & accessibility, §8.8–§8.13), `T3.11` (`T3.11-B/D/C1/C2`; `RC-4` acceptance checks satisfied, §8.14–§8.17), `T3.12` (`RC-3 CLOSED`, §8.18), and `T3.13-S`/`T3.13-A`/`T3.13-UI` (§8.21–§8.22). Scope decision (approved): new-user onboarding deferred to a separate follow-up (§8.19.1). Production prerequisites (real delivery adapters, production worker deployment, production frontend deployment, invitation email delivery, and portal URL access-log redaction) are tracked separately (§8.19.3).

### Phase 3A — Portal Foundation

| Task | Type | Scope | Dependencies | Acceptance checks |
|---|---|---|---|---|
| **T3.1** Portal token helpers | Backend helpers + unit tests | `backend/app/core/portal_tokens.py`: `generate_portal_token()` (32 random bytes → URL-safe base64 unpadded), `hash_portal_token(token)` (SHA-256 lowercase hex), `verify_portal_token(candidate, expected_digest)` (`hmac.compare_digest`; errors never include token values). Focused unit tests. | Phase 2 closure verified | Unit tests pass: generation from 32 bytes; digest correctness vs fixture; successful verify; mismatch and malformed inputs fail; `hmac.compare_digest` used for valid-format inputs |
| **T3.2** Portal token CRUD + revocation | Backend API | Generate/store/revoke portal token on `invoices.portal_token_hash` (+ optional `portal_token_expires_at`); reissue generates new token; audit events `portal.token_generated`/`portal.token_revoked`. No migration (column exists). | T3.1 merged | Token stored as hash only; raw token never logged/persisted; revoke clears hash; reissue invalidates old token |
| **T3.3** Portal read/pay/PDF routes | Backend API | `GET /v1/portal/invoices/{token}` (sanitized invoice summary + PDF URL) implemented; `POST /v1/portal/invoices/{token}/pay` deferred to Phase 4 gateway. Token-authenticated; no cookie/CSRF; 404/410 on expired/revoked/missing; workspace + customer isolation; no `WorkspaceContext`; staff session cookie not accepted. | T3.2 merged; Phase 4 gateway for pay capture | Invalid/revoked/expired/superseded token → generic 404/410; valid token returns only the linked invoice; no staff routes accessible; cross-invoice token rejection; PDF bytes match staff PDF; snapshots retained after billing change |
| **T3.4** Customer-facing PDF + receipt download | Backend API + frontend | Portal-scoped PDF download (`/v1/portal/invoices/{token}/pdf`) using existing `render_commercial_invoice_pdf`; receipt download (`/v1/portal/invoices/{token}/receipt`) for cash-paid issued invoices. Draft/void/unpaid/partial/credit-note-only invoices denied (`404` generic unavailable). Gateway-paid receipt source deferred to Phase 4 (§6). | T3.3 merged | **VERIFIED — CLOSED** (2026-12-16, §8.20, §8.23): `tests/test_portal_receipt.py` passed **10/10** on port `55432` at head `t313a1b2c3d4` (single receipt, itemized installments, split receipt isolation, payment + credit note, unpaid/partial/CN-only/reversed/invalid/revoked/expired denials) + Playwright keyboard `200` PDF/receipt downloads in `T3.5` (§8.20.2). |
| **T3.5** Client portal frontend | Frontend | Next.js `/portal/[token]` route (`frontend/src/app/portal/[token]/page.tsx`, distraction-free, no `AppShell`/sidebar, single `<main>` landmark across all states, responsive KPI grid, design-system download buttons): invoice summary, outstanding balance, due date, PDF & payment-receipt downloads, loading/error/success states (per mockup `06-client-portal`; pay button deferred to Phase 4 gateway checkout per §3.6). | T3.3 merged; DEC-10 mockups | **VERIFIED — CLOSED** (2026-12-16; §8.20): Next.js `15.5.29` build passed; Playwright + `axe-core` passed at `1440×1000` (3-col KPI) and `375×812` (stacked 1-col KPI) on disposable DB port `55432` (head `t312a1b2c3d4`): `Paid`, `₹5,000.00` credit notes, `₹0.00` outstanding, `0` overflow, visible focus + `Enter` downloads (`200` PDF + `200` receipt), `0` `axe-core` violations / `0` incomplete (`31` passes); screenshots `docs/qa/t35-portal/desktop-1440.png` and `docs/qa/t35-portal/mobile-375.png` (token URLs excluded). Access-log redaction & deployment tracked separately as operational gates. |

### Phase 3B — Quotes & Recurring Invoices

| Task | Type | Scope | Dependencies | Acceptance checks |
|---|---|---|---|---|
| **T3.6** Quotes schema + models | Schema + ORM | Alembic migration adding `quotes` and `quote_lines` tables per `docs/04` §2.2a; ORM models `Quote`, `QuoteLine`, composite FK `fk_quote_lines_workspace_quote`, `converted_invoice_id` FK. | Phase 2 closure verified; PostgreSQL provisioned | **SCHEMA VERIFIED — CLOSED** (2026-12-16, §8.4, §8.21.2, §8.23): migration chain replayed cleanly (`t39a6b7c8d9e` -> `t313a1b2c3d4`, `alembic check` exit `0`) and `tests/test_quotes_t37.py` passed (`test_quote_lines_table_exists`, `test_quote_lines_fk_constraint`, `test_quote_lines_workspace_isolation`). |
| **T3.7** Quotes API | Backend API + conversion + focused tests | Registered workspace-scoped routes under `/v1/workspaces/{workspace_id}/quotes` (`POST`, `GET` list/detail, `PATCH` with `expected_version`, `POST /accept`, `POST /convert`) using `WorkspaceContext`, `WORKSPACE_READ`/`BILLING_WRITE_DRAFT`, `verify_trusted_origin`, `ROUND_HALF_UP` totals (`tax_total_minor=0`), `FOR UPDATE` conversion (`201` initial / `200` repeat with persisted totals), and `quote.*` audit events (`docs/05` §3.6). `status: draft\|sent\|accepted\|declined\|converted`. | T3.6 merged | **T3.7 HTTP API VERIFIED — CLOSED** & **RC-2 VERIFIED** (2026-12-16, §8.23–§8.24): `tests/test_t37_quotes_api.py` (`6/6` HTTP tests: RBAC/origin, cross-workspace `403`/`404`, stale `expected_version` `409`/lifecycle, newly created & pre-existing line quote conversion + `200` replay, and `[200, 201]` concurrent conversion) + `tests/test_quotes_t37.py` (`7/7`) = **13/13 passed** on port `55432` at head `t313a1b2c3d4`; port `5432` untouched. |
| **T3.8** Recurring templates schema + models | Schema + ORM | Alembic migration adding `recurring_templates`, `recurring_template_lines`, `recurring_occurrences` per `docs/04` §2.2a; composite FKs, `(id, last_generated_period)` / `uq_recurring_occurrences_ws_template_key` uniqueness guard, `anchor_day`. | Phase 2 closure verified | **SCHEMA VERIFIED — CLOSED** (2026-12-16, §8.4, §8.21.2, §8.23): migration chain replayed (`t39a6b7c8d9e` -> `t313a1b2c3d4`, `alembic check` exit `0`), `test_t39_workspace_isolation.py` passed **4/4** (composite FK enforcement on `recurring_template_lines` and `recurring_occurrences`) on port `55432` at head `t313a1b2c3d4`. |
| **T3.9** Recurring generation + scheduling | Backend service + worker/schema support | Durable template lines and occurrences; one draft per occurrence; locked idempotent generation; workspace-timezone `next_run_date`; rollback-safe schedule advance. **Verified at head `t313a1b2c3d4` on port `55432` (§8.23); historical `t39a6b7c8d9e` boundary preserved separately as `PARTIAL` (§8.4).** Template creation and listing are delivered by `T3.9-B`/`T3.9-UI` (§8.5); `anchor_day` is server-derived from the initial scheduled date. | T3.8 merged; T3.4 (PDF) | **RC-1 & RC-5 VERIFIED at head `t313a1b2c3d4` (2026-12-16, port `55432`, §8.5, §8.23):** `tests/test_t39_template_creation_api.py` (`5/5`), `test_t39_focused.py` (`1/1`), `test_t39_concurrency.py` (`1/1`), `test_t39_rollback_retry.py` (`1/1`), `test_t39_scheduling.py` (`4/4` rerun after stale catch-up `issue_date` assertion fix), `test_t39_catchup_dates.py` (`1/1`), and `test_t39_workspace_isolation.py` (`4/4`) — **17/17 passed**; port `5432` untouched. |
| **T3.9-B** Recurring-template create/list API (slice) | Backend API + focused tests | `POST`/`GET /v1/workspaces/{workspace_id}/recurring-templates` (`backend/app/api/recurring_templates.py`, schemas in `backend/app/schemas/recurring_template.py`): JSON create with active customer, name, interval/count, first scheduled date, and lines; server derives `anchor_day = initial_scheduled_date.day` and creates the template, lines, initial pending occurrence, and `recurring_template.created` audit event in one locked transaction; list is workspace-scoped and newest-first (`docs/05` §5). | T3.8 merged; T3.9 generation verified | **VERIFIED — CLOSED** (2026-12-16, §8.5): `tests/test_t39_template_creation_api.py` **5/5 passed** on disposable port `55432` at head `t313a1b2c3d4` (RBAC/trusted origin, customer/workspace isolation, validation & rollback, Jan 31 → Feb 28 → Mar 31 continuity with `anchor_day = 31` and zero duplicate retries, generation-failure rollback); **17/17** T3.9 backend tests total; port `5432` untouched. |
| **T3.9-UI** Recurring-template frontend (slice) | Frontend + Playwright/axe QA | `/recurring-templates` route (`frontend/src/app/recurring-templates/page.tsx`) and `frontend/src/lib/api.ts` client: writer form (customer, name, interval/count, first date, line items, preview total) for `owner`/`accountant`/`staff`; read-only list and permission notice for `auditor`; desktop table and mobile cards; visible `anchor_day`; loading/empty/error states. | T3.9-B merged | **VERIFIED — CLOSED** (2026-12-16, §8.5): Next.js production build passed; four Playwright + `axe-core` checks (writer and auditor at `1440px` and `375px`) passed on disposable DB port `55432` (head `t313a1b2c3d4`); screenshots `docs/qa/t39-ui/desktop-writer-1440.png`, `desktop-auditor-1440.png`, `mobile-writer-375.png`, `mobile-auditor-375.png`; port `5432` untouched. |
| **T3.10** Opening balances import | Backend API + frontend | `DEC-06` **Approved — Option A**: synthetic opening receivable invoices and unapplied opening-credit receipts with workspace/source/source-row provenance; required `effective_date`; original invoice dates retained for aging; portal/PDF exclusion for opening invoices. See §8.6. **T3.10-S schema slice: IMPLEMENTED — SCHEMA VERIFIED (2026-12-15), Alembic head `t310a1b2c3d4e` (§8.8). T3.10-P preview slice (CSV preview, batch detail, error CSV): IMPLEMENTED — VERIFIED (§8.9). T3.10-C commit slice: IMPLEMENTED — VERIFIED (§8.11). T3.10-R reporting/balance-rule slice: IMPLEMENTED — VERIFIED (§8.12). T3.10-U (`/opening-balance-import` wizard route built + Playwright/axe verified): IMPLEMENTED — VERIFIED (2026-12-16, `.t310u-route-fetch/route-fetch.cjs`, `conflict.cjs`, `viewport-test.cjs`; screenshots `docs/qa/t310u-viewport/desktop-1440.png`, `mobile-375.png`; §8.13).** | `DEC-06` resolved; T3.10-S, T3.10-P, T3.10-C, T3.10-R, T3.10-U authorized | **VERIFIED — CLOSED** (§8.6, §8.8–§8.13): schema, preview, commit, reporting rules, lost-response recovery, commit-time conflict, viewport accessibility (`0` axe violations), and Next.js `15.5.29` build for `/opening-balance-import` verified. |

### Phase 3C — Delivery & Reminders

| Task | Type | Scope | Dependencies | Acceptance checks |
|---|---|---|---|---|
| **T3.11** Delivery jobs + retry | Backend API + worker | `delivery_jobs` table (exists in `docs/04` §2.8); queue email/portal delivery; exponential backoff up to 5 attempts; dead-letter; `attempt_count`/`last_error` visible. | Phase 2 closure verified | RC-4: failed jobs visible with retry history; dead-letter after 5 attempts |
| **T3.11-B** Delivery jobs schema (slice) | Schema + ORM | `delivery_jobs` + `delivery_job_attempts` tables; workspace-scoped idempotency; `next_attempt_at` scheduling; `attempt_count` 0–5; `channel` email|webhook; `UNIQUE (workspace_id, id)` for composite FK; `delivery_job_attempts` child table with per-attempt history (workspace-scoped, attempt_number 1–5). **Implemented in revision `t311b1c2d3e4` (2026-12-16); extra artifacts (`delivery_job_attempts`, its ORM export, parent `UNIQUE (workspace_id, id)`) implemented outside original scope and subsequently approved for retention.** | T3.10 merged; `DEC-06` resolved | Schema verified on disposable DB (port 55432, sole head `t311b1c2d3e4`, clean alembic check). **T3.11-B SCHEMA VERIFIED — CLOSED.** RC-4 remains OPEN pending worker attempt writes, visible retry history, and end-to-end dead-letter verification after 5 failed attempts. Port 5432 (primary dev DB) untouched. |
| **T3.11-D** Delivery jobs schema gap (slice) | Schema + ORM | `delivery_jobs` only: add `processing` status, `lease_expires_at`, `claim_token`, `request_jsonb`, `payload_hash`; partial index `ix_delivery_job_lease` WHERE `status='processing'`. Preserve existing rows, both unique constraints, `next_attempt_at` NOT NULL. `delivery_job_attempts` unchanged. **Implemented in revision `129ad17636e1` (2026-12-16), parent `t311b1c2d3e4`.** | T3.11-B merged | Schema verified on disposable DB (port 55432, sole head `129ad17636e1`, clean `alembic check` exit 0). **T3.11-D SCHEMA VERIFIED — CLOSED.** RC-4 remains OPEN; T3.11-C API/worker requires separate authorization. Port 5432 (primary dev DB) untouched. |
| **T3.11-C1** Delivery Jobs API (slice) | Backend API | Focused API tests for idempotency replay (201 initial / 200 replay), conflict detection (409), legacy row blocking, workspace isolation (cross-workspace job detail returns 404), concurrent identical requests (same job ID, one job persisted), job detail with seeded attempts (status, timestamps, error details), failed list filtering (failed only, excludes queued and other-workspace jobs). **Implemented and verified at Alembic head `129ad17636e1` on disposable DB port 55432.** | T3.11-D merged | **API VERIFIED — CLOSED** (2026-12-16). 8 focused API tests pass. ORM/migration edit status: UNVERIFIED (no schema changes in C1; C1 is API-only). RC-4 remains OPEN (worker not implemented). Port 5432 untouched. |
| **T3.11-C2** Delivery Worker (slice) | Backend worker + focused tests | Mock transport only. Atomically claims due queued jobs, creates numbered attempts. Reclaims expired leases with fresh token, same attempt number. Skips legacy jobs without verifiable request. Finalizes job + started attempt in one transaction (guards: processing status, current token, valid lease). Rolls back on failure. Exponential backoff 30/60/120/240s. 5th failure terminal; preserves next_attempt_at; zero 6th attempts. Crash simulation: worker replaced, same mock/dedup state, one underlying send, successful finalization. | T3.11-C1 merged | **WORKER VERIFIED — CLOSED** (2026-12-16). 12 focused tests pass. No schema changes. RC-4: all acceptance checks satisfied (visible retry history, dead-letter after 5 attempts). Port 5432 untouched. |
| **T3.12** Reminder rules | Schema + API + worker + focused tests | Reminders for unpaid/partial issued invoices (`purpose="reminder"` persisted in `request_jsonb`); suppressed (`suppressed` status + `suppression_reason`) when paid/void/draft/missing (RC-3); `MockTransport` only. **Implemented and verified at Alembic head `t312a1b2c3d4` on disposable DB port 55432 (§8.18).** | T3.11 merged | **VERIFIED — CLOSED** (2026-12-16) and **RC-3 CLOSED**; 17 focused API + worker tests pass (no mock sends once final eligibility check sees paid/void); check-to-send race limitation and production deployment open; workspace-local scheduling (`RC-5`) tracked in §8.4/T3.9; port `5432` untouched. |

### Phase 3D — Team Invitations

| Task | Type | Scope | Dependencies | Acceptance checks |
|---|---|---|---|---|
| **T3.13-S** Team invitations schema (slice) | Schema + ORM | Dedicated `workspace_invitations` table (`backend/alembic/versions/t313a1b2c3d4_t3_13s_workspace_invitations_schema.py`, ORM `WorkspaceInvitation`): normalized `email`, `role IN ('accountant','staff','auditor')`, unique 64-char `token_hash`, `expires_at`, mutually exclusive `accepted_at`/`revoked_at`, partial unique index `WHERE accepted_at IS NULL AND revoked_at IS NULL`. | T3.12 merged (`t312a1b2c3d4`) | **SCHEMA VERIFIED — CLOSED** (2026-12-16, §8.21): `current == heads == t313a1b2c3d4`, clean `alembic check` exit `0`, rolled-back constraint checks pass on port `55432`; port `5432` untouched. |
| **T3.13-A** Team invitations existing-account API (slice) | Backend API + focused tests | Owner-only `POST`/`GET`/`DELETE /v1/workspaces/{id}/invitations` + signed-in `POST /v1/invitations/accept` (existing active `User` accounts, 7-day TTL, expired invite revoked+replaced atomically, `Cache-Control: no-store` one-time `invite_token`, no tokens/digests in lists or audits, `active`/`suspended` memberships rejected `409` unchanged). Settings/acceptance UI delivered separately in `T3.13-UI`; new-user onboarding is deferred to a separate follow-up (§8.19.1) and invitation email delivery is a production prerequisite (§8.19.3). | T3.13-S merged (`t313a1b2c3d4`) | **API VERIFIED — CLOSED** (2026-12-16, §8.21): 10/10 focused API tests pass on port `55432` (including `[200, 409]` concurrent acceptance with 1 membership and 1 `invitation.accepted` audit event); port `5432` untouched. |
| **T3.13-UI** Team invitations existing-account frontend (slice) | Frontend + Playwright/axe QA | Owner-only `/settings` invitation panel (`frontend/src/app/settings/page.tsx`: create/list/revoke, masked one-time copyable invite code held in memory until dismissed, status list, non-owner restriction card), signed-in `/invitations` paste-code flow (`frontend/src/app/invitations/page.tsx`: submits token in `POST /v1/invitations/accept` JSON body, works with `0+` initial memberships, immediate workspace-list refresh, `200`/`403`/`404`/`409` feedback), `AppShell` nav links (`frontend/src/components/AppShell.tsx`), and `frontend/src/lib/api.ts`. Codes kept out of URLs, storage, logs, and screenshots. | T3.13-A merged (`t313a1b2c3d4`) | **VERIFIED — CLOSED** (2026-12-16, §8.22): Next.js `15.5.29` production build passed (`EXIT_CODE=0`, 15 routes); 5 Playwright + `axe-core` checks (`1440px` & `375px`) passed on disposable DB port `55432` (head `t313a1b2c3d4`) with `0` violations, `0` incomplete checks, and `0` horizontal overflow; screenshots `docs/qa/t313-ui/settings-owner-1440.png`, `settings-owner-375.png`, `invitations-1440.png`, `settings-non-owner-1440.png`, `invitations-375.png`; port `5432` untouched. |

---

## 6. Dependencies on Phase 4 Gateway Checkout

| Phase 3 capability | Phase 4 dependency | Notes |
|---|---|---|
| Portal `pay` action (T3.3) | Razorpay order creation + webhook (`FR-11`) | Portal initiates gateway order; actual capture is Phase 4 |
| Receipt download for gateway-paid invoices | Gateway receipt source type | `receipts.source_type='gateway'` populated by Phase 4 webhooks |
| Recurring auto-issue + online payment | Gateway + payout matching | Auto-issued invoices paid online rely on Phase 4 webhook flow |
| Opening balances import (T3.10) | None | `DEC-06` approved; T3.10-S, T3.10-P, T3.10-C, T3.10-R, T3.10-U verified; independent of Phase 4 |

`DEC-14` (frozen month-end reporting snapshots) is carried forward to Phase 4 and does not block Phase 3.

---

## 7. Carry-Overs (do not block Phase 3 planning)

1. **Manual screen-reader walkthrough:** automated `axe-core` and keyboard checks are clean; manual screen-reader pass not yet performed. Complete before production readiness (Phase 5). Applies to Phase 3 portal screens.
2. **Dependency warnings (non-blocking):** 278 warnings from Phase 2 run (270 TestClient cookies, 1 Starlette/httpx, 6 deprecated 422 constants, 1 legacy multipart). Address during planned maintenance.
3. **`DEC-14` frozen month-end snapshots:** tracked for Phase 4 reporting; not a Phase 3 gate.
4. **`DEC-06` opening balances:** **resolved (Approved 2026-12-15), Option A**; the T3.10-S schema slice (§8.8), the T3.10-P preview slice (§8.9), the T3.10-C commit slice (§8.11), the T3.10-R reporting/balance-rule slice (§8.12), and the T3.10-U `/opening-balance-import` wizard UX/recovery, commit-time conflict, viewport accessibility/keyboard tests, and Next.js production build (§8.13) are **VERIFIED — CLOSED** (2026-12-16).
5. **Windows `&`-path build workaround:** invoke Next.js via `node node_modules/next/dist/bin/next ...`; do not rename folder.

---

## 8. Authorization Blocks

### 8.1 Authorization Block — T3.1 (Portal Token Helpers)

```
===============================================================================
PHASE 3 AUTHORIZATION BLOCK — TASK 3.1 (PORTAL TOKEN HELPERS)
===============================================================================

Task ID:     T3.1 — Portal Token Helpers
Type:        Backend helper module + focused unit tests (no DB, no schema,
             no migration, no routes, no UI)
Status:      VERIFIED — complete (2026-12-12). All 14 unit tests pass.

EXACT SCOPE (in scope):
  New module backend/app/core/portal_tokens.py:
    - generate_portal_token() -> str
        * 32 cryptographically secure random bytes (secrets.token_bytes(32))
        * Return unpadded URL-safe Base64 string (base64.urlsafe_b64encode
          with padding stripped)
        * Raw token may be returned to caller; never logged or persisted
    - hash_portal_token(token: str) -> str
        * SHA-256 digest of the encoded token
        * Lowercase hexadecimal digest
    - verify_portal_token(candidate: str, expected_digest: str) -> bool
        * Use hmac.compare_digest for fixed-length digest comparison
        * Invalid formats (non-string, empty, wrong length) -> False
        * Mismatches -> False
        * Error messages must NEVER include token values

  New test file backend/tests/test_portal_tokens.py:
    - Generation from exactly 32 random bytes; URL-safe encoding (no padding,
      URL-safe alphabet)
    - Digest correctness against a deterministic fixture
    - Successful verification
    - Mismatched token -> False
    - Malformed inputs (None, empty, non-string) -> False
    - hmac.compare_digest used for valid-format inputs (mock/inspect)

EXPLICITLY OUT OF SCOPE:
  Database schema changes; migrations; portal_token_hash column (already
  exists in Phase 1); portal routes (T3.2/T3.3); UI (T3.5); workers;
  external sends; T3.2 and later tasks; Git commits; pushes; deployment.

DEPENDENCIES:
  [x] Done: Phase 2 closure verified — 111 backend tests passed; alembic head
        a8c2e4f6b0d9; production browser build passed; 0 axe violations
  [ ] Required before start: None (helper code only; no open decisions block
        T3.1)

VERIFICATION RECORD (T3.1):
  - Result: 14/14 passed, 0 failed
  - Command: & "backend\.venv\Scripts\python.exe" -m pytest tests/test_portal_tokens.py -v
  - Working directory: C:\Users\karti\OneDrive\Documents\4. Invoice & Payment Reconciliation Tracker\backend
  - Elapsed: 0.11s (60s timeout); single foreground pytest process; no database or app server
  - Changed file: backend/tests/test_portal_tokens.py (scoped monkeypatch, distinct token fixtures, added hmac import)
  - No helper defect found; backend/app/core/portal_tokens.py unchanged

ACCEPTANCE CHECKS (gate to mark T3.1 complete):
  - All unit tests in backend/tests/test_portal_tokens.py pass
  - Exact test command: & "backend\.venv\Scripts\python.exe" -m pytest tests/test_portal_tokens.py -v
  - No raw token values in any error message or log

===============================================================================
APPROVAL (founder sign-off required before implementing):
  Name / Role: __________________________
  Signature:   __________________________   Date: __________
  Scope as written above approved:  [ ] YES      [ ] NO — return with comments
===============================================================================
```

### 8.2 Authorization Block — T3.2 (Portal Token CRUD + Revocation)

```
===============================================================================
PHASE 3 AUTHORIZATION BLOCK — TASK 3.2 (PORTAL TOKEN CRUD + REVOCATION)
===============================================================================

Task ID:     T3.2 — Portal Token CRUD + Revocation
Type:        Backend API (workspace-scoped staff actions; no DB schema change
             beyond the c1d2e3f4a5b6 migration already applied; no UI)
Status:      APPROVED — founder sign-off given (2026-12-12). T3.2 only.

APPROVED POLICY:
  - One active portal link per issued invoice (invoices.portal_token_hash).
  - Default link lifetime: 7 days (portal_token_expires_at).
  - Link management: Owner and Accountant (Permission.PORTAL_MANAGE).
  - Reissue: new token + new digest; old token invalidated immediately.
  - Revocation: clears hash + expiry; automatic on invoice void (within the
    void transaction, same FOR UPDATE invoice row).
  - Raw token returned only on successful issue/reissue response; never in
    logs, audit events, errors, or stored records.

EXACT SCOPE (in scope):
  - backend/app/models/core.py: Invoice.portal_token_expires_at column.
  - backend/app/core/permissions.py: Permission.PORTAL_MANAGE + accountant grant.
  - Migration alembic/versions/c1d2e3f4a5b6_add_portal_token_expiry.py
    (applied; adds nullable portal_token_expires_at, no invented expiry for
    pre-existing rows).
  - backend/app/api/invoices.py:
      * POST /v1/workspaces/{workspace_id}/invoices/{invoice_id}/portal-link
        (issue/reissue; requires PORTAL_MANAGE + trusted origin; issued only;
        returns raw token once)
      * DELETE /v1/workspaces/{workspace_id}/invoices/{invoice_id}/portal-link
        (revoke; idempotent; requires PORTAL_MANAGE + trusted origin)
      * void_invoice auto-revokes + audits portal.token_revoked.
  - backend/tests/test_portal_links.py: 10 tests.

EXPLICITLY OUT OF SCOPE:
  - Public portal routes GET /v1/portal/invoices/{token}, /pay, /pdf (T3.3).
  - Client portal frontend (T3.5); workers; external sends; gateway capture
    (Phase 4); Git commits; pushes; deployment.

EXISTING PORTAL HASHES (pre-change): 0 rows in invoices have portal_token_hash
set (verified against invoice_tracker DB). No existing links to migrate or
invalidate; behavior change applies only to newly generated links.

DEPENDENCIES:
  [x] Done:   T3.1 merged and verified (14/14 tests pass); alembic head
              c1d2e3f4a5b6 (== current); PostgreSQL invoice_tracker reachable.
  [ ] Required before start: None.

ACCEPTANCE CHECKS (gate to mark T3.2 complete):
  - All tests in backend/tests/test_portal_links.py pass
  - T3.1 tests still pass (regression)
  - Affected invoice tests still pass (void/aging/receipts)
  - Alembic current == head after migration
  - Raw token never appears in audit_event.payload or logs
  - Concurrent reissue + void cannot leave an active link on a void invoice

VERIFICATION RECORD (T3.2):
  - Command: & "backend\.venv\Scripts\python.exe" -m pytest tests/test_portal_tokens.py tests/test_portal_links.py tests/test_customer_invoice_aging.py tests/test_receipts_and_allocations.py -q
  - Working directory: C:\Users\karti\OneDrive\Documents\4. Invoice & Payment Reconciliation Tracker\backend
  - Result: 41 passed, 0 failed (14 T3.1 + 10 T3.2 + invoice/receipt regression)
  - Elapsed: ~21s
  - Changed files:
      backend/app/models/core.py
      backend/app/core/permissions.py
      backend/app/api/invoices.py
      backend/alembic/versions/c1d2e3f4a5b6_add_portal_token_expiry.py (new)
      backend/tests/test_portal_links.py (new)
  - Alembic current vs head: c1d2e3f4a5b6 (head) == c1d2e3f4a5b6 (current)

===============================================================================
APPROVAL (founder sign-off required before implementing):
  Name / Role: __________________________
  Signature:   __________________________   Date: __________
  Scope as written above approved:  [ ] YES      [ ] NO — return with comments
===============================================================================
```

### 8.3 Authorization Block — T3.3 (Public Portal Invoice Read & PDF)

```
===============================================================================
PHASE 3 AUTHORIZATION BLOCK — TASK 3.3 (PUBLIC PORTAL INVOICE READ & PDF)
===============================================================================

Task ID:     T3.3 — Public Portal Invoice Read & PDF
Type:        Backend API (public token-authenticated routes; no DB schema
             change; no migration; no UI)
Status:      APPROVED — founder sign-off given (2026-12-12). T3.3 only.

EXACT SCOPE (in scope):
  - backend/app/api/portal.py (new):
      * GET /v1/portal/invoices/{token} — customer-visible invoice allowlist;
        Cache-Control: no-store
      * GET /v1/portal/invoices/{token}/pdf — issued commercial invoice PDF
        reusing render_commercial_invoice_pdf + frozen snapshots;
        Cache-Control: no-store
  - backend/app/main.py: register portal_router.
  - backend/tests/test_portal_public.py: 10 tests.

EXPLICITLY OUT OF SCOPE:
  - POST /v1/portal/invoices/{token}/pay (gateway checkout — Phase 4).
  - Client portal frontend (T3.5); workers; external sends; schema migrations
    (T3.3 reuses invoices.portal_token_hash / portal_token_expires_at);
    Git commits; pushes; deployment.

SECURITY NOTES:
  - Raw token travels in the URL path (client-delivered). The application
    writes no access-logging middleware, so the token is not captured by app
    logs; error responses use generic token-free detail; the raw token is
    never echoed. Limitation: URL-based tokens inherently appear in
    infrastructure access logs (nginx/load balancer) and browser history —
    outside application scope.
  - Staff session cookies are neither required nor accepted on portal routes;
    no WorkspaceContext is resolved.

DEPENDENCIES:
  [x] Done:   T3.2 merged and verified (41/41 targeted tests pass); alembic
              head c1d2e3f4a5b6 (== current).
  [ ] Required before start: None.

ACCEPTANCE CHECKS (gate to mark T3.3 complete):
  - All tests in backend/tests/test_portal_public.py pass
  - T3.1 and T3.2 suites still pass (regression)
  - Affected invoice/PDF tests still pass (test_pdf, test_customer_invoice_aging,
    test_receipts_and_allocations)
  - Alembic current == head (no new migration)
  - Raw token never appears in audit events, logs, or error responses
  - Portal PDF bytes match staff PDF; snapshots retained after customer change

VERIFICATION RECORD (T3.3):
  - Command: & "backend\.venv\Scripts\python.exe" -m pytest tests/test_portal_tokens.py tests/test_portal_links.py tests/test_portal_public.py tests/test_customer_invoice_aging.py tests/test_pdf.py tests/test_receipts_and_allocations.py -q
  - Working directory: C:\Users\karti\OneDrive\Documents\4. Invoice & Payment Reconciliation Tracker\backend
  - Result: 52 passed, 0 failed (14 T3.1 + 10 T3.2 + 10 T3.3 + invoice/PDF regression)
  - Elapsed: ~42s
  - Changed files:
      backend/app/api/portal.py (new)
      backend/app/main.py
      backend/tests/test_portal_public.py (new)
      docs/13-phase-3-customer-operations-readiness.md
  - Alembic current vs head: c1d2e3f4a5b6 (head) == c1d2e3f4a5b6 (current)
  - Functional evidence:
      * JSON and PDF access denied (404) after reissue supersedes the token
      * JSON and PDF access denied (404) after explicit revocation
      * JSON and PDF access denied (404) after invoice void (void reason not disclosed)
      * Expired links return 410 "Link expired or unavailable."; all other
        unavailable links return 404 "Link not found or unavailable."
  - Raw tokens: never included in test bodies, assertions, error responses,
    audit events, or this record.

EXPIRED-LINK RESPONSE (resolved): all unavailable links return a single
generic 404 "Link not found or unavailable."
  - Expired tokens (portal_token_expires_at in the past) now return HTTP 404
    with detail "Link not found or unavailable." — identical to invalid /
    unknown / malformed / revoked / superseded / void-invoice links.
  - Rationale: distinct 404 vs 410 codes leak whether a link was once valid
    and merely expired versus never issued or revoked, so the public surface
    must not distinguish link states beyond HTTP status. No raw token is
    echoed in any error body.

LOG SURFACES FOR PORTAL LINKS — VERIFICATION TRACKER:
  - Application logs: CHECKED. The app registers no access-logging middleware
    (CORSMiddleware only); error responses use generic token-free detail; raw
    token never echoed. Verified via test assertions and code review.
  - Uvicorn access logs: NOT CHECKED. Uvicorn is not run in this session;
    TestClient exercises routes without an access log. Must verify before
    external portal links are enabled that Uvicorn access logs do not record
    request paths containing raw tokens.
  - Proxy / load-balancer access logs (nginx etc.): NOT CHECKED. Outside
    application scope; URL-based tokens inherently appear here. Must verify
    log retention/redaction policy before external portal links are enabled.
  - Browser history: NOT CHECKED. URL-based tokens inherently appear here;
    outside application scope; customer communication should note bookmarking
    shares the link.

===============================================================================
APPROVAL (founder sign-off required before implementing):
  Name / Role: __________________________
  Signature:   __________________________   Date: __________
  Scope as written above approved:  [ ] YES      [ ] NO — return with comments
===============================================================================
```

### 8.4 T3.9 Verification Record — PARTIAL (not re-verified at the T3.9 schema boundary, 2026-12-16)

**Status:** **PARTIAL** — the 2026-12-15 closure record below is **STALE** and is not re-verified. The T3.9 recurring generation path was repaired and migration replay was verified, but the acceptance tests could not be run at the T3.9 schema boundary: the ORM carries T3.10/T3.11 content that is not present in a schema migrated only to `t39a6b7c8d9e`. No acceptance evidence may be claimed for the T3.9 boundary until the ORM and the T3.9-scope schema are reconciled (or the ORM's post-T3.9 content is made consistent with the boundary).

**Historical closure record (2026-12-15, stale — preserved for reference):**

| Check | Command | Result (stale) |
|---|---|---|
| Invoice and quote regressions | `python -m pytest tests/test_customer_invoice_aging.py tests/test_quotes_t37.py -v` | **11 passed, 0 failed** (4 customer-invoice-aging + 7 quote checks); 253 warnings; 13.27s |
| Schema drift | `python -m alembic check` | **Exit code 0**; `No new upgrade operations detected.` |

**Stale previously verified areas:**

| Verified area | Previously verified result (stale) |
|---|---|
| Generation and idempotent retry | `test_t39_focused.py`: **1/1 passed**. A first run created one ₹5,000 draft (`total_minor=500000`) for the synthetic occurrence; retrying that occurrence returned the same draft ID, with exactly one draft and one occurrence in the synthetic workspace. |
| Concurrent generation | `test_t39_concurrency.py`: **1/1 passed**. Two independent sessions targeting one occurrence resolved to the same draft; exactly one draft, one occurrence, one generation audit event, and one schedule advance were persisted. |
| Rollback followed by clean retry | `test_t39_rollback_retry.py`: **1/1 passed**. An injected post-flush failure committed no draft, line, or generation audit event; the occurrence remained pending and the schedule did not advance. A clean retry then produced one ₹5,000 draft and one schedule advance. |
| Scheduling rules | `test_t39_scheduling.py`: **4/4 passed**. Monthly month-end anchoring worked for non-leap and leap years, the workspace-local date boundary was respected, and bounded catch-up processed due occurrences oldest-first and idempotently. |
| Catch-up dates | `test_t39_catchup_dates.py`: **1/1 passed**. A past-due occurrence retained its original `scheduled_date`, while the generated draft used the current workspace date as `issue_date`. |
| Workspace isolation | `test_t39_workspace_isolation.py`: **4/4 passed**. Same-workspace recurring template lines and occurrences were accepted; cross-workspace references were rejected by the composite foreign keys. |

**2026-12-16 honest record:**

Migration replay was verified on disposable databases (`invoice_tracker_t39_fresh`, `invoice_tracker_t39_existing`), never on the dev database:

- **Empty DB from base** (`python -m alembic upgrade t39a6b7c8d9e`): exit 0 — all 28 T3.9-scope revisions applied; current == `t39a6b7c8d9e`; re-run no-op (exit 0); 24 tables; FKs live (`fk_recurring_template_lines_workspace_template`, `fk_recurring_occurrences_workspace_template`, `fk_recurring_occurrences_template`, all composite, CASCADE); `uq_recurring_occurrences_ws_template_key` and `uq_recurring_templates_workspace_id_id` live; `recurring_template_lines.id` has no legacy server default; `anchor_day` column present on `recurring_templates`.
- **Existing-head path** — base → `59d754d12b8c`, synthetic fixture inserted (1 workspace, 1 customer, 1 template, 1 active line, 1 pending occurrence, 1 draft invoice, 1 invoice line), legacy `gen_random_uuid()` default simulated, `python -m alembic upgrade t39a6b7c8d9e`: exit 0 — fixture data survived with unchanged counts (1/1/1/1/1/1/1); legacy default dropped; `anchor_day` added; composite FKs + unique constraint live; current == `t39a6b7c8d9e`; re-run no-op (exit 0).

**Schema drift** (`python -m alembic check` at the T3.9 boundary): FAILS — `Target database is not up to date` (non-zero exit). Expected — the ORM carries T3.10/T3.11 schema content (T3.10-S opening-balance tables/columns + T3.11-B/D delivery-job tables and the opening-balance check constraint) that does not exist at the T3.9 boundary. Drift items are entirely out of T3.9 scope; this is not a T3.9 schema defect. Current head is `129ad17636e1` (T3.11-D; beyond T3.9 scope).

**Acceptance tests: BLOCKED at the T3.9 boundary.** The ORM (`backend/app/models/core.py`) includes T3.10-S columns (`invoices.is_opening_balance` and `invoices.opening_balance_effective_date` + the check constraint) that do not exist in a schema migrated only to `t39a6b7c8d9e`. The first per-occurrence draft insert fails with:

```
$env:DATABASE_URL = "<disposable-DATABASE_URL>"
python -m pytest test_t39_focused.py -v
# FAILED test_t39_focused.py::TestT39Focused::test_first_run_and_retry_same_draft_id
# psycopg2.errors.UndefinedColumn: column "is_opening_balance" of relation "invoices" does not exist
# INSERT INTO invoices (..., is_opening_balance, opening_balance_effective_date, version, id, ...) VALUES (...)
```

Traceback: `test_t39_focused.py:152` → `app/services/recurring_generation.py::generate_recurring_invoice_for_occurrence` → `_generate_for_occurrence` → `_process_locked_occurrence` → `_create_draft_invoice_with_lines` → `db.flush()` → `ProgrammingError` (`is_opening_balance` column missing).

**Service repairs applied (2026-12-16 — unit-level only; the acceptance tests could not be run):**

1. `app/services/recurring_generation.py::_generate_for_occurrence` — the occurrence passed as a loaded `RecurringOccurrence` no longer triggers a duplicate-occurrence insert. The existing pending occurrence is locked (`FOR UPDATE`) and processed through the normal path; missing rows return `(None, False)`. Never inserts a new `RecurringOccurrence` (the previous branch created one with the same `occurrence_key`/`primary key` via `_get_or_create_occurrence`). The dead occurrence-creation helpers were removed.
2. `issue_date` now defaults to the workspace-local current date (`workspace_today(settings.timezone)`), not `occ.scheduled_date`, on the retry/exact-occurrence path — drafts are not backdated; `scheduled_date` is preserved on the occurrence and the generated invoice stays a draft.

These repairs are **unverified** — the acceptance tests cannot run at the T3.9 boundary (see above).

**Verification commands and exit codes (2026-12-16):**

| Command | Result |
|---|---|
| `python -m alembic upgrade t39a6b7c8d9e` (empty DB) | exit 0 — 28 revisions applied |
| `python -m alembic upgrade t39a6b7c8d9e` (existing-head copy) | exit 0 — no-op after base→head applied |
| `python -m alembic upgrade t39a6b7c8d9e` (re-run) | exit 0 — no-op |
| `python -m alembic heads` | `129ad17636e1 (head)` (T3.11-D; out of T3.9 scope) |
| `python -m alembic check` (T3.9 boundary) | FAIL — `Target database is not up to date` (expected; T3.10/T3.11 drift) |
| `python -m pytest test_t39_focused.py -v` | 1 failed — `UndefinedColumn: column "is_opening_balance" of relation "invoices" does not exist` |
| `python -m pytest test_t39_concurrency.py / test_t39_rollback_retry.py / test_t39_scheduling.py -v` | NOT run — same root cause; do not attempt |

**T3.9 historical schema-boundary outcome (2026-12-16, preserved separately):** migration chain replay is verified (both paths, exit 0, current == `t39a6b7c8d9e`, re-run no-op, FKs and unique constraint live, legacy server default dropped, `anchor_day` added), while acceptance tests remained **blocked** at the isolated `t39a6b7c8d9e` schema boundary by post-T3.9 ORM content (`T3.10`/`T3.11`). Accordingly, the isolated `t39a6b7c8d9e` boundary record stays **PARTIAL**; subsequent verification of `RC-1` and `RC-5` at the unified Alembic head `t313a1b2c3d4` on disposable PostgreSQL port `55432` is recorded separately in §8.23.

### 8.5 T3.9-B & T3.9-UI Verification Record — RECURRING-TEMPLATE CREATION & UI VERIFIED — CLOSED

**Status:**
- **T3.9-B (recurring-template create/list API):** **VERIFIED — CLOSED** (2026-12-16).
- **T3.9-UI (`/recurring-templates` frontend):** **VERIFIED — CLOSED** (2026-12-16).

**Verification database:** disposable PostgreSQL on port `55432` (`current_database() = 'invoice_tracker'`, `current_user = 'invoice_app'`, `inet_server_port() = 55432`, `alembic current == alembic heads == t313a1b2c3d4`). Primary dev DB on port `5432` untouched.

#### 8.5.1 Backend Artifacts & Contract
- **Router:** `backend/app/api/recurring_templates.py` — `POST`/`GET /v1/workspaces/{workspace_id}/recurring-templates`, registered in `backend/app/main.py`.
- **Schemas:** `backend/app/schemas/recurring_template.py` (`RecurringTemplateCreate`, `RecurringTemplateLineInput`, `RecurringTemplateOut`, `RecurringTemplateLineOut`).
- **Contract:** `docs/05` §5. Create requires `Permission.BILLING_WRITE_DRAFT` (`owner`, `accountant`, `staff`; `auditor` `403`) plus a trusted `Origin`/`Referer`; list requires `Permission.WORKSPACE_READ` (`owner`, `accountant`, `staff`, `auditor`). Unauthenticated requests return `401`.
- **Validation:** active, non-archived, same-workspace customer (`404` otherwise); `template_name` `1..128` characters; `interval` in `daily|weekly|monthly|quarterly|yearly`; `interval_count` `1..2,147,483,647`; at least one line with a `1..128`-character description, positive `quantity_milli`, `unit_price_minor` `0..2,147,483,647`, `tax_rate_bps = 0`, and a positive template total; `initial_scheduled_date` on or after the workspace-local today. Every violation returns `422` with zero template, line, or occurrence rows persisted.
- **Server-derived `anchor_day`:** the request schema has no `anchor_day` field. The server stores `anchor_day = initial_scheduled_date.day`, sets `next_run_date = initial_scheduled_date`, and preserves the stored anchor across schedule advances (month-end clamping). Legacy `anchor_day IS NULL` rows are not backfilled and keep the existing fallback (current base day clamped to the target month).
- **Transaction:** workspace lock, template + ordered lines + one initial `pending` occurrence (`occurrence_key = initial_scheduled_date.isoformat()`) + one `recurring_template.created` audit event in a single commit.

#### 8.5.2 Backend Verification (Port `55432`, Head `t313a1b2c3d4`)
- **Result:** **17 passed, 0 failed, 0 skipped** across the seven focused T3.9 files (credentials redacted):
  - `tests/test_t39_template_creation_api.py` — **5/5**: RBAC/trusted origin (`owner`/`accountant`/`staff` create, `auditor` list-only, suspended and unauthenticated denied); customer validation and workspace isolation; past-date/input validation with rollback; Jan 31 → Feb 28 → Mar 31 continuity with no duplicate retries; generation-failure rollback of the draft, schedule advance, and successor occurrence.
  - `test_t39_focused.py` `1/1`, `test_t39_concurrency.py` `1/1`, `test_t39_rollback_retry.py` `1/1`, `test_t39_scheduling.py` `4/4`, `test_t39_catchup_dates.py` `1/1`, `test_t39_workspace_isolation.py` `4/4`.
- **Month-end generation evidence:** a template created with `initial_scheduled_date = 2026-01-31` persists `anchor_day = 31`. Generation runs on Jan 31, Feb 28, and Mar 31 produce exactly three ₹5,000 drafts dated Jan 31, Feb 28, and Mar 31; `next_run_date` advances Feb 28 → Mar 31 → Apr 30; the matching successor occurrences are created; and retrying each run creates zero duplicates.

#### 8.5.3 Frontend Verification (Port `55432`, Head `t313a1b2c3d4`)
- **Route & client:** `frontend/src/app/recurring-templates/page.tsx`; recurring-template types and calls added to `frontend/src/lib/api.ts`.
- **Production build:** Next.js production build passed.
- **Playwright + `axe-core`:** four desktop/mobile checks passed:
  - Writer (`owner`/`accountant`/`staff`) desktop `1440px` — create form, line items, preview cycle total, template list with anchor day; screenshot `docs/qa/t39-ui/desktop-writer-1440.png`.
  - Auditor desktop `1440px` — read-only permission notice and template list, no create form; screenshot `docs/qa/t39-ui/desktop-auditor-1440.png`.
  - Writer mobile `375px` — stacked form and mobile template cards; screenshot `docs/qa/t39-ui/mobile-writer-375.png`.
  - Auditor mobile `375px` — read-only notice and mobile cards; screenshot `docs/qa/t39-ui/mobile-auditor-375.png`.
- **Operational:** production deployment remains a separate prerequisite (§8.19); primary dev DB on port `5432` untouched.

### 8.6 T3.10 Opening-Balance Import Contract — DEC-06 Approved

`DEC-06` was approved on 2026-12-15 as **Option A**: opening receivables become synthetic opening-balance invoices, opening credits become unapplied opening-credit receipts, and every source row retains provenance. Opening invoices are excluded from customer portal and PDF surfaces.

#### 8.6.1 Effective Date, Period Close, and As-Of Visibility

- Every receivable and credit row requires `effective_date`. It is the financial date on which the imported state enters the workspace.
- For an opening receivable, the synthetic invoice's existing `issue_date` and `due_date` retain the **original invoice dates**. `opening_balance_effective_date` is stored separately and is never substituted for either original date.
- For an opening credit, the receipt's `receipt_date` is the row's `effective_date`.
- Commit checks only `effective_date` against closed periods because it is the mutation's financial effective date. Original invoice dates are historical facts and do not independently block a commit.
- Preview may flag rows whose `effective_date` falls in a closed period. If any new row to commit is blocked, the commit returns `422 Period Closed` and creates zero financial records or financial audit events. An authorized period reopen permits a later commit.
- A receivable becomes visible to outstanding and aging for `as_of >= effective_date`. For an as-of date before `effective_date`, it is absent even if its original invoice dates are earlier.
- Once visible, aging uses the preserved original invoice dates, including `original_due_date` for the bucket calculation. The opening invoice's age is not recalculated from `effective_date`.
- An opening credit becomes visible to available funds for `as_of >= effective_date`. It is not a current-period cash collection.

#### 8.6.2 Stable Source Identity, Replay, and Conflicts

- A logical `source` identifies the system or ledger from which rows originate. It is stable across revisions of that source and is scoped by workspace.
- Every row requires a stable `source_row_reference`, unique within `(workspace_id, source, source_row_reference)` **for committed rows**. Preview rows are identified within their batch (`batch_id`, `row_index`) and are preserved for review even when the reference is missing, invalid, duplicated, or conflicting; the committed-row uniqueness rule is not applied to preview rows. The reference is compared exactly after trimming; it is not case-folded or fuzzy-matched.
- File identity is the SHA-256 of the uploaded file bytes, scoped by `(workspace_id, source, file_sha256)`.
- Re-previewing an identical file for the same workspace and source returns the existing draft or committed batch. Replaying an identical committed file is a no-op with zero new financial records and zero financial audit events.
- A different file may overlap a previously committed source row. If the canonical persisted payload is identical, the overlapping row is classified as `duplicate` and skipped. If any canonical field differs, it is classified as `conflict`, rejected, and never overwrites the committed row.
- The canonical payload consists of row type, resolved customer, `effective_date`, amount in paise, original invoice dates/reference, and description. A hash may accelerate comparison, but comparison is against the canonical values.
- Within one new file, a source-row reference that occurs more than once forms a conflict group: every row in that group is a conflict, even when the payloads are identical, so no row in the group may be committed. A repeated reference that also exists in an earlier committed import is still reported as a conflict for the same reason and never overwrites the committed row.
- Reusing an `Idempotency-Key` with the same request returns the cached result. Reusing it with a changed payload is rejected according to the API idempotency contract.
- Import is not an update mechanism. Correcting a committed source row requires a separately approved workflow.

#### 8.6.3 Financial and Reporting Semantics

- Opening receivables are issued synthetic invoices. They contribute their outstanding amount to customer outstanding and to the correct aging bucket.
- Opening receivables are excluded from **new invoiced revenue** and from current-period invoiced/revenue KPIs. They remain visible in AR outstanding and aging.
- Opening credits are confirmed receipts with no initial allocation. They contribute to **available funds** and can later be allocated under the existing same-customer and no-over-allocation rules.
- Opening credits are excluded from **current cash collections** and collection-period cash metrics because they represent pre-system funds rather than a current-period receipt.
- Opening invoices are marked as opening balances and are unavailable to customer portal-link creation and client-facing PDF rendering.
- Every committed receivable or credit retains a traceable link to its import batch and source row.

#### 8.6.4 Preview and Audit Transaction Boundary

- Preview may persist a draft import batch and normalized draft rows, including validation, duplicate, and conflict classifications.
- Preview creates no invoice, receipt, allocation, balance change, or financial `audit_event`.
- A successful commit creates new financial records, updates row/batch status, and writes financial audit events in one transaction. One financial audit event is written for each newly committed receivable invoice or credit receipt, with batch ID, row ID, source, source-row reference, effective date, amount, and target record ID in its payload.
- Duplicate, conflicting, and rejected rows create no financial audit event because they create no financial effect.
- If commit rolls back, all financial records and financial audit events roll back together. The draft batch remains non-financial and may be retried.

#### 8.6.5 Revised CSV Fields

A file represents exactly one logical `source`. The same canonical field names may be remapped in the wizard.

| CSV field | Required | Contract |
|---|---:|---|
| `source` | Yes | Stable logical source key; trimmed, case-sensitive, at most 64 characters; identical for every row in the file. |
| `source_row_reference` | Yes | Stable row key within `source`; trimmed, case-sensitive, at most 128 characters; immutable across source-file revisions. |
| `row_type` | Yes | `opening_receivable` or `opening_credit`. |
| `customer_ref` | Yes | Exact customer UUID or an email uniquely identifying one customer in the active workspace; ambiguous names are invalid. |
| `effective_date` | Yes | ISO `YYYY-MM-DD` financial effective date for either row type. |
| `amount` | Yes | Positive INR amount with at most two decimal places; converted exactly to paise. |
| `original_issue_date` | Receivable only | ISO date of the original invoice; blank for credits; must not be later than `effective_date`. |
| `original_due_date` | Receivable only | ISO date of the original invoice; blank for credits; must not be earlier than `original_issue_date`. |
| `original_invoice_number` | No | Legacy/source invoice reference retained as provenance; it is not the synthetic invoice number. |
| `description` | No | Source description retained as provenance. |

#### 8.6.6 Revised Acceptance Alignment

| ID | Acceptance check |
|---|---|
| T3.10-AT-01 | Both row types reject a missing/invalid `effective_date`; receivable rows reject missing original issue/due dates; original dates remain separate from effective date. |
| T3.10-AT-02 | A closed effective period rejects the entire commit with zero financial/audit writes; original invoice dates alone do not trigger the period-close guard; authorized reopen permits commit. |
| T3.10-AT-03 | A receivable is absent from outstanding/aging before `effective_date`, then appears after it using original invoice dates and the original due date for its aging bucket. |
| T3.10-AT-04 | Source-row uniqueness is enforced within `(workspace_id, source, source_row_reference)` for committed rows only; preview rows use a batch-scoped identity and invalid, duplicate, and conflicting preview rows are preserved for review; no cross-workspace collision exists. |
| T3.10-AT-05 | Identical file replay and identical overlapping source rows create zero duplicate financial records and zero financial audit events; a source-row reference that occurs more than once inside one uploaded file makes every row in that group a conflict, so no row in the group is eligible or committable. |
| T3.10-AT-06 | A changed canonical payload for an existing source-row reference is reported as a conflict and never overwrites the committed row; import is not an upsert. |
| T3.10-AT-07 | Opening receivables increase outstanding/aging but not new invoiced revenue; opening credits increase available funds but not current cash collections. |
| T3.10-AT-08 | Preview persists only draft batch/row state and no financial record or financial audit event; successful commit writes financial records and their audit events in one transaction; rollback removes both. |
| T3.10-AT-09 | Portal-link creation and client-facing PDF rendering are unavailable for opening invoices. |
| T3.10-AT-10 | Existing invoice, receipt/allocation, import, quote, aging, workspace-isolation, and period-close regressions remain green; Alembic schema check remains clean. |

### 8.7 T3.10 Schema-Only Authorization Block

```text
===============================================================================
PHASE 3 AUTHORIZATION BLOCK — T3.10 SCHEMA ONLY
===============================================================================

Task ID:     T3.10-S — Opening-Balance Import Schema
Type:        Forward-only Alembic migration + matching ORM mappings only
Status:      AUTHORIZED (2026-12-15) — IMPLEMENTED AND SCHEMA-VERIFIED
             (see §8.8; Alembic head t310a1b2c3d4e)
Decision:    DEC-06 Approved (2026-12-15), Option A

APPROVED SCOPE:
  - Add opening_balance_imports and opening_balance_import_rows with:
      * workspace-scoped ownership and foreign keys
      * source, file_sha256, batch status/counts, uploader, and file provenance
      * source_row_reference, row_type, customer, effective_date, amount_minor,
        original invoice dates/reference, canonical payload hash, row status,
        validation errors, raw source values, and optional invoice/receipt target
      * UNIQUE (workspace_id, source, file_sha256)
      * batch-scoped preview row identity: UNIQUE (batch_id, row_index)
      * committed-row source identity only: partial UNIQUE
        (workspace_id, source, source_row_reference) WHERE status = 'committed'
      * one-to-one target links (unique invoice_id / receipt_id) so a
        committed financial record traces to exactly one source row
      * invalid, duplicate, and conflicting preview rows are preserved for
        review; a normalized value stays NULL when its raw value failed
        validation, and the raw values remain readable in the row payload
      * financial requirements apply only to rows eligible to commit
        (status 'eligible' or 'committed'): source-row reference present,
        allowed row_type, resolved customer, effective_date, amount_minor > 0,
        original_issue_date <= effective_date, and original_due_date >=
        original_issue_date; an original due date after the effective date is
        allowed, and credit rows carry no original dates
      * committed rows additionally require a type-consistent invoice/receipt
        target, which stays nullable while a row is still draft
      * lookup indexes on batch, source-row reference, customer, effective
        date, row status, and committed target IDs
  - Extend invoices with:
      * is_opening_balance BOOLEAN NOT NULL DEFAULT false
      * opening_balance_effective_date DATE NULL
      * a check requiring that date when is_opening_balance is true
  - Extend receipts.source_type to permit 'opening_balance'.
  - Existing invoice and receipt rows remain unchanged; no backfill creates
    financial records.
  - Migration and ORM mappings must pass `python -m alembic check` with no new
    upgrade operations.

EXPLICITLY OUT OF SCOPE:
  - API routes, import parsing/commit services, report-query changes,
    frontend work, portal/PDF enforcement, audit-event writes, automated
    test-suite execution, deployment, Git commits, and pushes.
    (`python -m alembic check` remains a required schema verification step.)

APPROVAL:
  Schema-only scope approved:  [x] YES   [ ] NO — return with comments
  Authorized in the task thread on 2026-12-15, limited to T3.10-S and to
  the two corrections stated there:
    1. date rule is original_issue_date <= effective_date and
       original_due_date >= original_issue_date (an original due date after
       the effective date is allowed);
    2. invalid, duplicate, and conflicting preview rows are preserved for
       review with a batch-scoped row identity, the
       (workspace_id, source, source_row_reference) uniqueness applies to
       committed rows only, and financial row requirements apply when a row
       is eligible to commit.

===============================================================================
```

### 8.8 T3.10-S Implementation and Schema Verification Record

**Status:** **IMPLEMENTED — SCHEMA VERIFIED** (2026-12-15)
**New Alembic revision:** `t310a1b2c3d4e` (`down_revision = t39a6b7c8d9e`, the verified sole head)
**Sole head after the change:** `t310a1b2c3d4e (head)`

#### 8.8.1 Changes made

| Path | Change |
|---|---|
| `backend/app/models/opening_balance_imports.py` | New `OpeningBalanceImport` ORM model for import batches (`source`, `file_sha256`, status, row counts, uploader, file provenance). |
| `backend/app/models/opening_balance_import_rows.py` | New `OpeningBalanceImportRow` ORM model for normalized preview and committed source rows with batch-scoped identity, raw-value preservation, validation errors, canonical payload hash, and optional invoice/receipt targets. |
| `backend/app/models/core.py` | `Invoice.is_opening_balance` (`BOOLEAN NOT NULL DEFAULT false`), `Invoice.opening_balance_effective_date` (`DATE NULL`) with `ck_invoices_opening_balance_effective_date`; `Receipt.source_type` check extended with `'opening_balance'`. |
| `backend/app/models/__init__.py` | New models exported so Alembic metadata includes them. |
| `backend/alembic/versions/t310a1b2c3d4e_t3_10s_opening_balance_import_schema.py` | The single forward migration from `t39a6b7c8d9e`. |
| `docs/13-phase-3-customer-operations-readiness.md` | §8.7 scope corrected per authorization; §8.6.2 and AT-04 clarified for preview-row preservation. |
| `docs/04-data-model-and-erd.md` | Data dictionary updated for the new tables and the invoice/receipt changes. |

No API route, service, report query, frontend, portal/PDF guard, or audit-event write was added. No financial record was created by the migration.

#### 8.8.2 Verification database and commands

All commands ran from `backend/` with `DATABASE_URL` pointing only at the disposable PostgreSQL instance (local instance on port `55439`, database `invoice_tracker_t310s_schema`). The development database on port `5432` was never connected to for migration work.

| Check | Command | Result |
|---|---|---|
| Chain from scratch to the verified head | `python -m alembic upgrade t39a6b7c8d9e` | Exit code 0; full chain applied to the disposable database. |
| Forward migration | `python -m alembic upgrade head` | Exit code 0; `Running upgrade t39a6b7c8d9e -> t310a1b2c3d4e, t3.10s opening balance import schema`. |
| Schema drift | `python -m alembic check` | **Exit code 0**; `No new upgrade operations detected.` |
| Applied revision | `python -m alembic current` | `t310a1b2c3d4e (head)`. |
| Sole head | `python -m alembic heads` | `t310a1b2c3d4e (head)` (single head). |

#### 8.8.3 Database-level behaviour checks (disposable database, rolled back)

The checks below were executed as direct SQL in a transaction that was rolled back, so no rows persisted.

| # | Check | Result |
|---|---|---|
| 1 | An invalid preview row is stored with NULL normalized values and its raw values preserved | PASS |
| 2 | The same `source_row_reference` in two different preview batches is accepted (preview identity is batch-scoped) | PASS |
| 3 | An eligible receivable whose `original_due_date` is after `effective_date` is accepted | PASS |
| 4 | An eligible receivable whose `original_issue_date` is after `effective_date` is rejected | PASS |
| 5 | An invalid preview row may keep an unusable amount (financial rules apply only to eligible/committed rows) | PASS |
| 6 | An opening invoice without `opening_balance_effective_date` is rejected | PASS |
| 7 | A synthetic opening invoice and an `opening_balance` receipt are accepted | PASS |
| 8 | A second committed row with the same `(workspace_id, source, source_row_reference)` is rejected | PASS |
| 9 | A committed opening-credit row with a receipt target and no original dates is accepted | PASS |
| 10 | A committed opening-credit row without a receipt target is rejected | PASS |
| 11 | A repeated `row_index` inside one batch is rejected | PASS |
| 12 | An identical file replay for the same workspace and source is rejected | PASS |

#### 8.8.4 Remaining scope

- Preview API, commit API, import parsing/classification service, report-query changes (outstanding, aging, invoiced revenue, available funds, cash collections), portal/PDF exclusion enforcement, and the wizard UI are **not implemented** and require separate authorization. *(Superseded by §8.9 for the preview slice, §8.11 for the commit slice, §8.12 for the report-query changes, and §8.13 for the T3.10-U `/opening-balance-import` wizard UI build & browser verification.)*
- The application test suite was not executed for this schema-only task; regression gating remains part of the later T3.10 implementation task.

### 8.9 T3.10-P Opening-Balance Preview API — Implementation and Verification Record

**Status:** **IMPLEMENTED — VERIFIED** (2026-12-15), on schema head `t310a1b2c3d4e`
**Scope:** opening-balance CSV preview, batch detail, and downloadable error CSV only.

#### 8.9.1 Changed files

| Path | Change |
|---|---|
| `backend/app/api/opening_balance_imports.py` | New preview API: `POST /v1/workspaces/{workspace_id}/opening-balance-imports`, `GET .../{batch_id}`, `GET .../{batch_id}/error-csv`. Reuses workspace context, `reconciliation:write` permission, trusted-origin verification, and the existing multipart/idempotency patterns. |
| `backend/app/domain/opening_balance_import.py` | New domain module: mapping validation, paise-exact amount parsing, strict ISO date parsing, customer resolution hook, row-level validation errors, canonical payload hashing, and duplicate/conflict classification. |
| `backend/app/core/idempotency.py` | New shared module holding the idempotency helpers previously local to the bank import API. |
| `backend/app/api/imports.py` | Uses the shared idempotency helpers (behaviour unchanged); unused imports removed. |
| `backend/app/main.py` | Registers the opening-balance import router. |
| `backend/tests/test_t310p_opening_balance_preview.py` | New focused test suite (12 tests). |
| `docs/05-api-and-integrations.md` | §2 endpoint table row and new §3.3 preview contract. |
| `docs/13-phase-3-customer-operations-readiness.md` | This record. |

No schema change was made: the preview runs entirely on head `t310a1b2c3d4e`.

#### 8.9.2 Endpoint contracts

| Endpoint | Authorization | Behaviour |
|---|---|---|
| `POST /v1/workspaces/{workspace_id}/opening-balance-imports` | Owner / Accountant (`reconciliation:write`); trusted `Origin`/`Referer` required | `multipart/form-data` with `file` and `column_mapping` (JSON). Returns `201` with the batch, counts, and every classified row; `200` with `replayed: true` for an identical file replay; `422` for mapping/file problems; `409` for an `Idempotency-Key` reused with a different payload. Persists a draft batch and rows only. |
| `GET /v1/workspaces/{workspace_id}/opening-balance-imports/{batch_id}` | Owner / Accountant | Batch metadata, counts, and classified rows with row-level errors. `404` for another workspace's batch. |
| `GET /v1/workspaces/{workspace_id}/opening-balance-imports/{batch_id}/error-csv` | Owner / Accountant | `text/csv` attachment listing every row that is not eligible to commit (invalid, duplicate, conflicting) with its reasons. |

Row statuses are `eligible`, `invalid`, `duplicate`, and `conflict`. Preview writes **no** invoice, receipt, allocation, balance change, or audit event. The `effective_date` period-close guard stays a commit-time rule (`422 Period Closed`).

#### 8.9.3 Verification (disposable PostgreSQL only)

Disposable instance on port `55439`; databases `invoice_tracker` and `invoice_tracker_t310p_t39`, both migrated to head `t310a1b2c3d4e`. The development database on port `5432` was never used.

| Check | Command | Result |
|---|---|---|
| Focused preview suite | `python -m pytest tests/test_t310p_opening_balance_preview.py -v` | **14 passed, 0 failed**; 225 warnings; 13.93s (after the duplicate-reference correction in §8.10) |
| Bank import + receipts regression (shared idempotency refactor) | `python -m pytest tests/test_imports.py tests/test_receipts_and_allocations.py -v` | **35 passed, 0 failed**; 441 warnings; 26.03s |
| Full backend suite | `python -m pytest tests -q` | **165 passed, 0 failed, 10 collection errors**; 1773 warnings; 119.18s. The 10 errors are the disposable-database guard in `tests/test_customer_invoice_aging.py` and `tests/test_quotes_t37.py`, which require a database name containing `t39`; they are not product failures. |
| Guarded files on a matching disposable database | `python -m pytest tests/test_customer_invoice_aging.py tests/test_quotes_t37.py -v` (database `invoice_tracker_t310p_t39`) | **11 passed, 0 failed**; 259 warnings; 12.06s |
| Schema drift | `python -m alembic check` | **Exit code 0**; `No new upgrade operations detected.` |
| Applied revision | `python -m alembic current` | `t310a1b2c3d4e (head)` |

Preview behaviour covered by the focused suite: batch and row persistence with no financial writes; row-level validation errors (amount precision, non-positive amount, invalid date, missing/unknown/ambiguous customer, invalid row type, original-date rules); original due date after the effective date accepted; identical file replay; committed duplicate; changed-payload conflict; duplicate references inside one file (identical and differing); batch detail; error CSV content; cross-workspace `404`; Staff/Auditor `403`; untrusted/missing origin `403`; mapping validation `422`; and `Idempotency-Key` replay plus changed-payload `409`.

#### 8.9.4 Remaining scope

- The commit API (synthetic opening invoices, unapplied opening-credit receipts, financial audit events, period-close guard) is **not implemented** and requires separate authorization. *(Implemented and verified later in §8.11.)*
- Report-query changes (outstanding, aging, invoiced revenue, available funds, current cash collections) and portal/PDF exclusion enforcement are not implemented. *(Portal/PDF exclusion enforced for opening invoices in §8.11; the report-query changes implemented and verified in §8.12.)*
- The opening-balance import wizard UI is not implemented. *(Later implemented and verified in `T3.10-U`; see §8.13.)*

### 8.10 T3.10-P Duplicate-Reference Rule Correction — VERIFIED

**Status:** **CORRECTED — VERIFIED** (2026-12-15)

**Rule before:** inside one uploaded file, identical rows sharing a source-row reference produced one eligible row plus duplicate skips, while differing rows sharing a reference formed a conflict group.

**Rule now:** inside one uploaded file, a source-row reference that occurs more than once forms a conflict group. **Every** row in that group is reported as a `conflict`, even when the payloads are identical, so no row in the group can be eligible or committed. A row that is itself invalid keeps its `invalid` status and additionally records the repeated-reference reason.

**Preserved rules:** identical-file replay still returns the existing draft or committed batch with `replayed: true` and creates no second batch; a row whose reference is already committed with the same canonical payload is still a `duplicate`, and a changed canonical payload for a committed reference is still a `conflict` and never overwrites committed data. A repeated reference that also exists in an earlier committed import is reported as a conflict for the repeated-reference reason.

#### 8.10.1 Changed files

| Path | Change |
|---|---|
| `backend/app/domain/opening_balance_import.py` | `classify_rows` now groups every row that carries a source-row reference and marks each group with more than one occurrence as a conflict group; the committed-import comparison runs for references that occur once in the file. |
| `backend/tests/test_t310p_opening_balance_preview.py` | Intra-file duplicate test updated to the new rule; two new tests cover a repeated reference with an invalid occurrence and a repeated reference that matches an earlier committed import. |
| `docs/05-api-and-integrations.md` | §3.3 classification rule updated. |
| `docs/13-phase-3-customer-operations-readiness.md` | §8.6.2 contract, `T3.10-AT-05`, §8.9.3 test count, and this record updated. |

No schema change and no new endpoint: the correction is confined to preview classification.

#### 8.10.2 Verification

| Check | Command | Result |
|---|---|---|
| Focused preview suite | `python -m pytest tests/test_t310p_opening_balance_preview.py -v` | **14 passed, 0 failed**; 225 warnings; 13.93s |
| Schema drift | `python -m alembic check` | **Exit code 0**; `No new upgrade operations detected.` (head unchanged at `t310a1b2c3d4e`) |

Coverage added or updated: identical repeated rows are both `conflict` with zero eligible rows; differing repeated rows stay both `conflict`; a repeated reference with one invalid occurrence leaves the valid occurrence `conflict` and the invalid one `invalid`, with zero eligible rows; a repeated reference matching an earlier committed import is `conflict` (never eligible); committed duplicate and changed-payload conflict classification and identical-file replay are unchanged.

### 8.11 T3.10-C Opening-Balance Commit API — Implementation and Verification Record

**Status:** **IMPLEMENTED — VERIFIED** (2026-12-15), on schema head `t310a1b2c3d4e`
**Scope:** `POST /v1/workspaces/{workspace_id}/opening-balance-imports/{batch_id}/commit` plus the portal-link and client-PDF guards for opening invoices.

#### 8.11.1 Changed files

| Path | Change |
|---|---|
| `backend/app/api/opening_balance_imports.py` | New commit endpoint: locks and rechecks the batch, source-row identity, customer eligibility and effective-date period status, then creates the opening invoices/receipts, row links, batch counts, one financial audit event per committed record and the idempotency result in one transaction. The preview and commit routes now refresh an expired idempotency record instead of failing on the unique key. |
| `backend/app/domain/opening_balance_import.py` | New `canonical_payload_values` / `canonical_payload_from_record` helpers so commit-time comparisons use the canonical values (not only the stored hash), as DEC-06 requires. |
| `backend/app/core/idempotency.py` | New shared `upsert_idempotency` helper: stores the response of a write endpoint by refreshing the existing (workspace, route, key) record, including an expired one, instead of inserting a duplicate key. |
| `backend/app/api/invoices.py` | Portal-link creation and client-PDF rendering now reject opening invoices (`409`). |
| `backend/app/api/portal.py` | The public portal resolver treats an opening invoice as an unavailable link, so it can never be reached through a portal token. |
| `backend/tests/test_t310c_opening_balance_commit.py` | New focused test suite (11 tests). |
| `docs/05-api-and-integrations.md` | §2 endpoint table row and new §3.4 commit contract. |
| `docs/13-phase-3-customer-operations-readiness.md` | This record. |

No schema change: the commit runs entirely on head `t310a1b2c3d4e`.

#### 8.11.2 Endpoint contract

| Endpoint | Authorization | Behaviour |
|---|---|---|
| `POST /v1/workspaces/{workspace_id}/opening-balance-imports/{batch_id}/commit` | Owner / Accountant (`reconciliation:write`); trusted `Origin`/`Referer` required | `201` with the batch, the final row statuses and the created `invoice_ids` / `receipt_ids`; `200` with `replayed: true` when the batch was already committed (a no-op); `422 PERIOD_CLOSED` when an effective date falls in a closed period; `422 CUSTOMER_NOT_ELIGIBLE` when a row's customer is no longer active; `409` when the same `Idempotency-Key` is reused for a different batch or when the committed-row source identity is lost in a race; `404` for another workspace's batch; `403` for Staff/Auditor or an untrusted origin. |

Rules enforced at commit time:

- the workspace row is locked first, then the batch and its rows, so two commits of the same or of overlapping batches serialize;
- a row whose source-row reference was committed by an earlier import with an identical canonical payload becomes a `duplicate` and is skipped; with a changed canonical payload it becomes a `conflict` and is rejected. Neither creates a financial record or a financial audit event;
- a source-row reference that occurs more than once inside the batch stays a conflict group and is never committed;
- an archived or missing customer rejects the whole commit with zero writes;
- only the row's `effective_date` is checked against closed periods; the original invoice dates are historical facts and never block a commit;
- an eligible receivable becomes an **issued** synthetic invoice with `is_opening_balance = true`, `opening_balance_effective_date` = the row's effective date, `issue_date`/`due_date` = the original invoice dates, the imported amount in paise, one invoice line, and a separate `OB-<batch>-<row>` identifier. The regular `PREFIX-FY-SEQ` invoice sequence is not advanced;
- an eligible credit becomes a **confirmed, unapplied** `opening_balance` receipt dated on the row's effective date;
- the financial records, the row links, the batch counts, one financial audit event per committed record (`opening_balance.invoice_committed` / `opening_balance.receipt_committed`, carrying the batch ID, row ID, source, source-row reference, effective date, amount and target record ID), and the idempotency result are written in one transaction; a failure rolls all of them back together and leaves the draft batch retryable;
- opening invoices are unavailable for portal-link creation and client-facing PDF rendering.

#### 8.11.3 Verification (disposable PostgreSQL only)

Disposable instance on port `55439`; database `invoice_tracker` migrated to head `t310a1b2c3d4e`. The development database on port `5432` was never used.

| Check | Command | Result |
|---|---|---|
| Focused commit suite | `python -m pytest tests/test_t310c_opening_balance_commit.py -v` | **11 passed, 0 failed**; 257 warnings; 13.87s |
| Focused preview suite (regression) | `python -m pytest tests/test_t310p_opening_balance_preview.py -q` | **14 passed, 0 failed**; 227 warnings; 13.71s |
| Import, receipt, PDF and portal regression | `python -m pytest tests/test_t310p_opening_balance_preview.py tests/test_t310c_opening_balance_commit.py tests/test_imports.py tests/test_receipts_and_allocations.py tests/test_pdf.py tests/test_portal_links.py tests/test_portal_public.py tests/test_portal_receipt.py tests/test_portal_tokens.py -q` | **106 passed, 0 failed**; 1247 warnings; 72.98s |
| Full backend suite | `python -m pytest tests -q` | **178 passed, 0 failed, 10 collection errors**; 1923 warnings; 133.25s. The 10 errors are the disposable-database guard in `tests/test_customer_invoice_aging.py` and `tests/test_quotes_t37.py`, which require a database name containing `t39`; they are not product failures. |
| Guarded files on a matching disposable database | `python -m pytest tests/test_customer_invoice_aging.py tests/test_quotes_t37.py -q` (database `invoice_tracker_t310p_t39`) | **11 passed, 0 failed**; 261 warnings; 11.77s |
| Schema drift | `python -m alembic check` | **Exit code 0**; `No new upgrade operations detected.` |
| Applied revision | `python -m alembic current` | `t310a1b2c3d4e (head)` |

Behaviour covered by the focused suite: both record types created from one batch (invoice dates, amounts, `OB-...` identifier, unchanged regular sequence, unapplied receipt); row links, batch counts and one audit event per committed record; replay of an identical commit and of an `Idempotency-Key`; an expired idempotency key refreshed instead of duplicating a key; overlapping batches becoming a duplicate and a conflict; closed-period rejection with zero writes; archived-customer rejection with zero writes; forced mid-commit failure rolling back every financial write while leaving the batch retryable; permission, trusted-origin and workspace-scope guards; portal-link and client-PDF rejection for opening invoices; and a genuine two-thread concurrent commit of two overlapping batches creating exactly one invoice and one audit event.

#### 8.11.3.1 Synthetic commit result (disposable PostgreSQL, one file, two rows)

A synthetic file `legacy_erp` with one opening receivable (`R-1001`, ₹12,500.00, original issue 2025-11-15, original due 2026-02-28, effective 2026-01-01) and one opening credit (`C-1001`, ₹3,200.25, effective 2026-01-01) was previewed and committed through the public API on database `invoice_tracker` (user `invoice_app`). The workspace was deleted afterwards; the disposable database was left with zero rows in every affected table.

Commit response: `status = committed`, `total_rows = 2`, `committed_rows = 2`, `duplicate_rows = 0`, `conflict_rows = 0`, `error_rows = 0`, `replayed = false`, one `invoice_ids` entry and one `receipt_ids` entry.

Persisted record counts for that workspace:

| Table | Count |
|---|---:|
| `invoices` | 1 |
| `invoice_lines` | 1 |
| `receipts` | 1 |
| `payment_allocations` | 0 |
| `audit_events` | 2 |
| `opening_balance_imports` | 1 |
| `opening_balance_import_rows` | 2 |

Opening invoice: `invoice_number = OB-E8E45BD8B117-0001` (separate `OB-...` identifier), `financial_year = 2025-26`, `lifecycle_status = issued`, `payment_status = unpaid`, `issue_date = 2025-11-15`, `due_date = 2026-02-28`, `opening_balance_effective_date = 2026-01-01`, `is_opening_balance = true`, `total_minor = 1250000`, `subtotal_minor = 1250000`, `tax_total_minor = 0`, `portal_token_hash = null`, `pdf_storage_key = null`.

Opening receipt: `source_type = opening_balance`, `receipt_date = 2026-01-01`, `amount_minor = 320025`, `status = confirmed`, `reference = C-1001`, `bank_transaction_id = null`, no allocation.

Batch after commit: `status = committed`, `total_rows = 2`, `eligible_rows = 0`, `imported_rows = 2`, `duplicate_rows = 0`, `conflict_rows = 0`, `error_rows = 0`; both rows are `committed` with their invoice/receipt link set.

Audit events: `opening_balance.invoice_committed` (resource `invoice`) and `opening_balance.receipt_committed` (resource `receipt`), each carrying the batch ID, row ID, row index, source, source-row reference, effective date, amount, customer ID and target record ID.

#### 8.11.4 Remaining scope

- Report-query changes (outstanding, aging, invoiced revenue, available funds, current cash collections) were **not implemented** in this slice; opening invoices and receipts therefore still reached the current-period revenue and collection KPIs. `T3.10-AT-03` and `T3.10-AT-07` were closed later by the T3.10-R reporting slice (§8.12).
- The opening-balance import wizard UI is **not implemented**. *(Later implemented and verified in `T3.10-U`; see §8.13.)*
- No deployment was performed.

---

### 8.12 T3.10-R Opening-Balance Reporting & Balance Rules — Implementation and Verification Record

**Status:** **IMPLEMENTED — VERIFIED** (2026-12-15), on schema head `t310a1b2c3d4e`
**Scope:** the reporting and balance rules of `DEC-06` §8.6.3 — aging/outstanding visibility by effective date, original-due-date aging buckets, available funds from the effective date, cash-collection exclusion, invoiced-revenue exclusion, and the dashboard KPI inputs. No schema change, no import wizard, no deployment.

#### 8.12.1 What was traced before editing

| Surface | Calculation before T3.10-R | Defect under DEC-06 |
|---|---|---|
| Aging & as-of outstanding (`app/api/reports.py::get_aging_report`) | selected issued invoices with `issue_date <= as_of`, bucketed on `due_date` | an opening invoice qualified on its **original** issue date, so it reached aging/outstanding **before** its effective date |
| Invoice outstanding / customer balance (`app/domain/payments.py::compute_invoice_outstanding_minor`, `app/api/invoices.py::_serialize_invoice`) | `total - credit notes - active allocations` for every issued invoice | no effective-date gate, so a not-yet-effective opening receivable already showed as outstanding and overdue |
| Available funds (`app/domain/payments.py::receipt_availability_minor`, `app/api/receipts.py::_receipt_read`) | `amount - active allocations` for every confirmed receipt | an opening credit was spendable before its effective date |
| Cash collections (`app/api/receipts.py` bank-coverage fields, `app/api/reconciliations.py`) | `bank_coverage_remaining_minor = amount - covered`; any confirmed receipt could be linked to a bank transaction | an opening credit (no bank cash) looked like full bank coverage and could be matched to a bank credit, turning pre-system funds into a current cash collection |
| Bank-match candidates (`app/domain/reconciliation.py::rank_invoice_candidates`) | outstanding computed from totals and allocations | a not-yet-effective opening invoice could be suggested as a bank-match target |
| Dashboard KPIs (`frontend/src/app/page.tsx`) | "Invoiced" = Σ `total_minor` of every issued invoice; "Outstanding" = aging total; "Overdue" = Σ `outstanding_minor` of invoices flagged overdue | the "Invoiced" tile counted opening receivables as new revenue; the API exposed no flag to tell them apart |

#### 8.12.2 Changed files

| Path | Change |
|---|---|
| `backend/app/domain/opening_balance.py` | **New** shared rule module: `invoice_visible_on` / `invoice_visible_on_filter`, `receipt_visible_on`, `receipt_has_bank_cash`, and the effective-date accessors. The SQL filter mirrors the Python helper so report queries and single-record helpers cannot drift. |
| `backend/app/domain/payments.py` | `compute_invoice_outstanding_minor` and `receipt_availability_minor` accept a workspace-local `balance_date` and return `0` for an opening invoice/receipt that is not yet effective. |
| `backend/app/api/reports.py` | The aging report selects invoices through `invoice_visible_on_filter(as_of)`; opening invoices join only from their effective date and are bucketed on their original due date. |
| `backend/app/api/invoices.py` | `InvoiceOut` now carries `is_opening_balance` and `opening_balance_effective_date`; `outstanding_minor` is `0` and `overdue_status` is `not_applicable` until an opening invoice is effective. |
| `backend/app/api/receipts.py` | `payment_available_minor` follows the opening-credit effective date; `bank_coverage_remaining_minor` is `0` for an opening credit (no bank cash). The allocation caps use the workspace-local balance date. |
| `backend/app/api/reconciliations.py` | Linking an opening credit to a bank transaction is rejected (`409 CONFLICT_RECEIPT_INELIGIBLE`); outstanding and availability caps use the balance date. |
| `backend/app/domain/reconciliation.py` | Bank-match candidates use the effective-date-aware outstanding, so a not-yet-effective opening invoice is not suggested. |
| `frontend/src/lib/api.ts` | `InvoiceOut` carries `is_opening_balance` and `opening_balance_effective_date`. |
| `frontend/src/app/page.tsx` | The dashboard "Invoiced (Issued)" tile excludes opening invoices; "Outstanding" and "Overdue" keep them. |
| `backend/tests/test_t310r_opening_balance_reporting.py` | **New** focused suite (10 tests). |

#### 8.12.3 Implemented rules

- **As-of outstanding and aging:** an opening receivable is absent from `GET /reports/aging` for every `as_of < effective_date` and present from `effective_date` onward. Once visible, `issue_date`, `due_date`, `days_past_due` and the bucket come from the preserved **original** invoice dates.
- **Available funds:** an opening credit is available (`payment_available_minor`) only from its effective date (`receipt_date`) onward; before that date it is `0` and cannot be allocated (`409`).
- **Cash-collection exclusion:** an opening credit has no bank cash (`bank_coverage_remaining_minor = 0`) and cannot be linked to a bank transaction (`409`). Allocating it creates a `payment_allocations` row with `reconciliation_match_id = null` — available funds and outstanding fall, but no cash collection is created, even after the allocation.
- **Invoiced-revenue exclusion:** opening invoices are excluded from the "Invoiced (Issued)" KPI and stay in Outstanding and Overdue.
- **Unchanged behaviour:** ordinary invoices keep their issue-date aging visibility, ordinary cash receipts keep their availability and bank-coverage values, and ordinary allocations behave exactly as before.

#### 8.12.4 Verification

| Check | Command | Result |
|---|---|---|
| Focused reporting suite | `python -m pytest tests/test_t310r_opening_balance_reporting.py -v` | **10 passed, 0 failed**; 197 warnings; 10.59s |
| Opening-balance + import/receipt/PDF/portal regression | `python -m pytest tests/test_t310p_opening_balance_preview.py tests/test_t310c_opening_balance_commit.py tests/test_t310r_opening_balance_reporting.py tests/test_imports.py tests/test_receipts_and_allocations.py tests/test_pdf.py tests/test_portal_links.py tests/test_portal_public.py tests/test_portal_receipt.py tests/test_portal_tokens.py -q` | **116 passed, 0 failed**; 1325 warnings; 79.60s |
| Full backend suite | `python -m pytest tests -q` | **188 passed, 0 failed, 10 collection errors**; 2001 warnings; 130.44s. The 10 errors are the disposable-database guard in `tests/test_customer_invoice_aging.py` and `tests/test_quotes_t37.py`, which require a database name containing `t39`; they are not product failures. |
| Guarded files on `invoice_tracker_t310p_t39` | `python -m pytest tests/test_customer_invoice_aging.py tests/test_quotes_t37.py -q` | **11 passed, 0 failed**; 261 warnings; 12.03s |
| Frontend type check | `node ./node_modules/typescript/bin/tsc --noEmit -p tsconfig.json` | **Exit 0** — no type errors |
| Schema drift | `python -m alembic check` | **Exit 0** — `No new upgrade operations detected.` |
| Applied revision / heads | `python -m alembic current` | `t310a1b2c3d4e (head)` |

Behaviour covered by the focused suite: the day before and the day of the effective date for both record types (as-of aging totals and per-invoice balances); overdue classification from the original due date (`days_61_90` / `days_90_plus` buckets and `overdue_status`); KPI exclusions (invoiced revenue excludes opening invoices, outstanding and overdue keep them); available funds before and after the effective date; an allocation of an opening credit after the effective date (availability `320025 → 0`, outstanding `1250000 → 929975`, no `reconciliation_matches` row, `reconciliation_match_id = null`); the rejection of an early allocation and of a bank-transaction link; ordinary invoice and manual cash-receipt controls; and a guard on the dashboard KPI source.

#### 8.12.5 Synthetic result (expected vs actual)

Two committed opening-balance batches plus one ordinary invoice and one manual receipt, then one allocation of the opening credit:

| Check | Expected | Actual |
|---|---|---|
| Aging total @2025-12-31 (day before the 2026-01-01 effective date) | 0 | 0 |
| Aging total @2026-01-01 (day of) | 1250000 | 1250000 |
| Aging bucket @2026-01-01 (original due 2025-12-15 → 17 days) | `days_1_30` | `days_1_30` |
| Days past due @today / bucket | 365 / `days_90_plus` | 365 / `days_90_plus` |
| Invoice `overdue_status` / `outstanding_minor` | `overdue` / 1250000 | `overdue` / 1250000 |
| KPI "Invoiced (Issued)" (opening excluded) | 0 | 0 |
| KPI "Outstanding" / "Overdue" | 1250000 / 1250000 | 1250000 / 1250000 |
| Opening credit `payment_available_minor` / `bank_coverage_remaining_minor` | 320025 / 0 | 320025 / 0 |
| Future batch (effective tomorrow): aging total @today, invoice outstanding, credit availability | 1250000 / 0 / 0 | 1250000 / 0 / 0 |
| Future batch @its effective date: aging total | 1350000 | 1350000 |
| Ordinary invoice control: aging total / manual receipt availability / bank coverage | 1325000 / 10000 / 10000 | 1325000 / 10000 / 10000 |
| After allocating the opening credit: receipt availability / invoice outstanding / aging total | 0 / 929975 / 1004975 | 0 / 929975 / 1004975 |
| Cash collections (`reconciliation_matches`) / allocation `reconciliation_match_id` / receipt `bank_transaction_id` | 0 / null / null | 0 / null / null |
| Persisted records | 3 invoices, 3 receipts, 1 allocation, 4 opening-balance audit events | 3 invoices, 3 receipts, 1 allocation, 4 opening-balance audit events |

The disposable database was left empty (0 rows in every affected table).

#### 8.12.6 Remaining scope

- The opening-balance import wizard UI is **not implemented**. *(Later implemented and verified in `T3.10-U`; see §8.13.)*
- No deployment was performed.
- `T3.10-AT-03` and `T3.10-AT-07` are **closed** by this slice.

---

### 8.13 T3.10-U Opening-Balance UX & Resilience — Implementation and Verification Record

**Scope:** Playwright browser tests covering route-fetch lost-response recovery, commit-time conflict detection, and viewport accessibility/keyboard navigation for the opening-balance import wizard preview.

All tests target the disposable PostgreSQL instance at port 55432 (database `invoice_tracker`, user `invoice_app`, Alembic head `t310a1b2c3d4e`), never the production database on port 5432.

| Test file | Scenario | Key assertions | Evidence |
|---|---|---|---|
| `.t310u-route-fetch/route-fetch.cjs` | Route-fetch lost-response recovery | 1. First commit forwarded to real backend → **201 Created**<br>2. Response dropped to browser → page shows "commit outcome is uncertain"<br>3. Commit actually landed (invoices +1, receipts +1)<br>4. Reload recovers committed result with batch ID<br>5. Retry with same batch ID + idempotency key → **201** (cached), `committed_rows=2`, `replayed=false`, counts unchanged | Exit code 0; JSON output `{ "status": "passed", "batch_id": "...", "idempotency_key_reused": true, "replay_response_status": 201, "invoices": 2, "receipts": 1 }` |
| `.t310u-route-fetch/conflict.cjs` | Commit-time conflict (same source ref, different amount) | 1. Batch A preview: both rows eligible<br>2. Batch B preview: same source ref, different amount, both eligible<br>3. Commit Batch A → succeeds, adds invoice + receipt<br>4. Commit Batch B → **conflict detected**: `committed=0, duplicate=1, conflict=1`<br>5. Conflict row (receivable): status `conflict`, error `conflict: changed payload for a committed source-row reference`, **no `invoice_id`**<br>6. Duplicate row (credit): status `duplicate`, error `duplicate: identical payload for a committed source-row reference`, **no `receipt_id`**<br>7. Financial records unchanged after Batch B<br>8. Error CSV contains both rows with source refs and reasons | Exit code 0; JSON output `{ "status": "passed", "conflict_detected": true, "no_financial_record_for_conflict_row": true, "error_csv_verified": true }` |
| `.t310u-route-fetch/viewport-test.cjs` | Viewport accessibility & keyboard (1440×1000 & 375×812) | 1. First data row displays "Row 1" (desktop table `th`, mobile list)<br>2. Keyboard tabs reach file input → Preview button → Review button (focus visible, in viewport)<br>3. **Axe**: 0 violations, 0 incomplete checks at both widths<br>4. Document width = viewport width (no horizontal overflow)<br>5. Screenshots saved | Exit code 0; Axe results: Desktop 1440: `violations=[], incomplete=[], widths=[1440,1440], passes=42`; Mobile 375: `violations=[], incomplete=[], widths=[375,375], passes=41`; screenshots `docs/qa/t310u-viewport/desktop-1440.png` (130 KB), `mobile-375.png` (117 KB) |

**Production build:** Next.js 15.5.29 production build passed (2026-12-16); all 13 routes generated; `/opening-balance-import` at 6.44 kB First Load JS; no type or lint errors.

**Earlier QA writes to `invoice_tracker` (port 5432) are documented separately** in `.t310u-qa/` and preserved. The disposable instance at port 55432 used for T3.10-U tests is isolated and was not reset.

---

### 8.14 T3.11-B Delivery Jobs Schema — Implementation and Verification Record

**Scope:** Schema-only slice for delivery jobs (`delivery_jobs` + `delivery_job_attempts` tables) per `docs/04` §2.8 and `docs/13` RC-4/T3.11.

All schema work targets the disposable PostgreSQL instance at port 55432 (database `invoice_tracker`, user `invoice_app`, Alembic head `t310a1b2c3d4e`), never the production database on port 5432.

| Artifact | Description |
|---|---|
| **Migration** | `t311b1c2d3e4` (revises `t310a1b2c3d4e`): creates `delivery_jobs` + `delivery_job_attempts` tables |
| **Tables** | `delivery_jobs`: workspace-scoped delivery queue with `channel` (`email`|`webhook`), `status` (`queued`|`sent`|`failed`), `attempt_count` (0–5), `next_attempt_at`, `last_error`, `idempotency_key` (workspace-scoped unique).<br>`delivery_job_attempts`: per-attempt history with workspace-scoped uniqueness, composite FK to `delivery_jobs(workspace_id, id)`, `attempt_number` 1–5. |
| **ORM** | `DeliveryJob`, `DeliveryJobAttempt` in `backend/app/models/delivery_jobs.py`; exported in `backend/app/models/__init__.py` |
| **Constraints** | `chk_delivery_channel`, `chk_delivery_status`, `chk_attempt_count_range` (0–5), `chk_delivery_attempt_number` (1–5), `chk_delivery_attempt_status`; `UNIQUE (workspace_id, idempotency_key)`, `UNIQUE (workspace_id, id)` on parent for composite FK; partial index `ix_delivery_job_next_attempt` WHERE `status='queued'` |
| **Parent unique constraint** | `UNIQUE (workspace_id, id)` on `delivery_jobs` added to support composite FK from `delivery_job_attempts` |

**Scope deviation & approval:** The `delivery_job_attempts` table, its ORM model/export, and the parent `UNIQUE (workspace_id, id)` constraint were implemented outside the original T3.11-B scope (which covered `delivery_jobs` only). These extra artifacts were **subsequently approved for retention** (2026-12-16).

**Verification evidence (disposable DB, port 55432):**
- Pre-migration: `current` = `heads` = `t310a1b2c3d4e`
- Migration `t311b1c2d3e4` applied cleanly
- Post-migration: `current` = `heads` = `t311b1c2d3e4` (sole head)
- `alembic check` → exit 0 ("No new upgrade operations detected")
- All constraints, indexes, FKs, CHECK constraints verified via `information_schema` / `pg_constraint`
- Port 5432 (primary development DB) untouched: no `delivery_jobs`/`delivery_job_attempts` tables; alembic remains `t39a6b7c8d9e`

**Status:** **T3.11-B SCHEMA VERIFIED — CLOSED** at head `t311b1c2d3e4`.

**RC-4 remains OPEN** — schema-only child table `delivery_job_attempts` does not satisfy RC-4 closure. RC-4 closure requires: worker writes per-attempt records, failed jobs show visible retry history, dead-letter after 5 failed attempts verified end-to-end. These require a separate T3.11 API/worker task with separate authorization.

---

### 8.15 T3.11-D Delivery Jobs Schema Gap — Implementation and Verification Record

**Scope:** Schema-only slice for delivery jobs (`delivery_jobs` only) per T3.11-C worker contract requirements.

All schema work targets the disposable PostgreSQL instance at port 55432 (database `invoice_tracker`, user `invoice_app`, Alembic head `t311b1c2d3e4`), never the production database on port 5432.

| Artifact | Description |
|---|---|
| **Migration** | `129ad17636e1` (revises `t311b1c2d3e4`): adds `processing` status, `lease_expires_at`, `claim_token`, `request_jsonb`, `payload_hash` to `delivery_jobs`; partial index `ix_delivery_job_lease` WHERE `status = 'processing'` |
| **Tables** | `delivery_jobs` only: adds `processing` status, `lease_expires_at`, `claim_token`, `request_jsonb`, `payload_hash`; partial index `ix_delivery_job_lease` WHERE `status = 'processing'`. `delivery_job_attempts` unchanged. |
| **ORM** | `DeliveryJob` in `backend/app/models/delivery_jobs.py`: adds `processing` to `DeliveryStatus` enum, fields `lease_expires_at`, `claim_token`, `request_jsonb`, `payload_hash`; updated `chk_delivery_status` CHECK constraint; adds partial index `ix_delivery_job_lease` WHERE `status = 'processing'` |
| **Constraints** | `chk_delivery_status` updated to include `'processing'`; `chk_delivery_channel`, `chk_attempt_count_range` preserved; `UNIQUE (workspace_id, idempotency_key)` and `UNIQUE (workspace_id, id)` preserved; `next_attempt_at` NOT NULL preserved |
| **Parent unique constraint** | `UNIQUE (workspace_id, id)` preserved for composite FK from `delivery_job_attempts` |

**Existing rows backfill:**
- `payload_hash = ''` (empty string)
- `request_jsonb = NULL`
- `lease_expires_at = NULL`
- `claim_token = NULL`
- `status` unchanged (no data migration)

**Verification evidence (disposable DB, port 55432):**
- Pre-migration: `current` = `heads` = `t311b1c2d3e4`
- Migration `129ad17636e1` applied cleanly
- Post-migration: `current` = `heads` = `129ad17636e1` (sole head)
- `alembic check` → exit 0 ("No new upgrade operations detected")
- All constraints, indexes, FKs, CHECK constraints verified via `information_schema` / `pg_constraint`
- Partial index `ix_delivery_job_lease` verified: `WHERE status = 'processing'`
- Port 5432 (primary development DB) untouched: no `delivery_jobs`/`delivery_job_attempts` tables; alembic remains `t39a6b7c8d9e`

**Status:** **T3.11-D SCHEMA VERIFIED — CLOSED** at head `129ad17636e1` (parent `t311b1c2d3e4`).

**RC-4 remains OPEN** — worker implementation (T3.11-C) requires separate authorization.

---

### 8.16 T3.11-C1 Verification Record — API VERIFIED — CLOSED

**Status:** **T3.11-C1 API VERIFIED — CLOSED** (2026-12-16) at Alembic head `129ad17636e1`.  
**Verification database:** disposable PostgreSQL instance on port 55432 (`invoice_tracker` / `invoice_app`); primary dev DB on port 5432 untouched.

The focused API test suite was run from `backend/`:

| Check | Command | Result |
|---|---|---|
| Focused API suite (8 tests) | `python -m pytest tests/test_t311c1_delivery_jobs_api.py -v` | **8 passed, 0 failed** |
| Alembic current == head | `python -m alembic current` | `129ad17636e1 (head)` |
| Schema drift | `python -m alembic check` | **Exit code 0** ("No new upgrade operations detected") |

**Focused API tests (all passing):**

| Test | Assertion |
|---|---|
| `test_enqueue_basic` | Initial enqueue returns 201 with `job_id`, `status=queued`, `attempt_count=0` |
| `test_replay_same_key_same_payload` | Identical replay returns **200** with same `job_id` |
| `test_conflict_same_key_different_payload` | Same key + changed payload returns **409** |
| `test_legacy_row_blocked` | Legacy row without `request_jsonb`/`payload_hash` returns **409** |
| `test_concurrent_identical_requests_same_job_id` | Sequential identical requests return same `job_id`; exactly one job persisted |
| `test_job_detail_returns_seeded_attempts` | Job detail returns seeded attempts with `status`, `started_at`, `finished_at`, `error_text` |
| `test_failed_list_includes_failed_excludes_queued_and_other_workspace` | Failed list includes failed jobs; excludes queued in same workspace; excludes failed in other workspace |
| `test_job_detail_cross_workspace_returns_404` | Cross-workspace job detail request returns **404** (workspace isolation) |

**ORM/migration edit status:** **UNVERIFIED** — T3.11-C1 is an API-only slice; no schema changes, migrations, or ORM edits were made in this slice. The baseline schema (`129ad17636e1` from T3.11-D) was pre-existing and unchanged.

**RC-4 remains OPEN** — worker implementation (attempt processing, retry scheduling, dead-letter) requires separate authorization. Port 5432 (primary dev DB) untouched.

---

### 8.17 T3.11-C2 Verification Record — WORKER VERIFIED — CLOSED

**Status:** **T3.11-C2 WORKER VERIFIED — CLOSED** (2026-12-16) at Alembic head `129ad17636e1`.  
**Verification database:** disposable PostgreSQL instance on port 55432 (`invoice_tracker` / `invoice_app`); primary dev DB on port 5432 untouched.  
**Worker module:** `backend/app/services/delivery_worker.py`  
**Test module:** `backend/tests/test_t311c2_delivery_worker.py`

The focused worker test suite was run from `backend/`:

| Check | Command | Result |
|---|---|---|
| Focused worker suite (12 tests) | `python -m pytest tests/test_t311c2_delivery_worker.py -v` | **12 passed, 0 failed** |
| Alembic current == head | `python -m alembic current` | `129ad17636e1 (head)` |
| Schema drift | `python -m alembic check` | **Exit code 0** ("No new upgrade operations detected") |

**Focused worker tests (all passing):**

| Test | Assertion |
|---|---|
| `test_basic_process_success` | Job claimed, sent via mock transport, finalized as `sent`; attempt `succeeded` with timestamps |
| `test_concurrent_claims_different_jobs` | Two workers claim different jobs; no double-claim; each finalizes independently |
| `test_stale_token_rejection` | Finalize with wrong token returns `False`; job stays `processing`; correct token succeeds |
| `test_stale_lease_rejection` | Finalize with expired lease returns `False`; job stays `processing` |
| `test_retry_timing_and_backoff` | Failures schedule retries at 30/60/120/240s; `attempt_count` increments; `next_attempt_at` set |
| `test_visible_attempt_history` | Attempts show `started`/`succeeded`/`failed` with `started_at`, `finished_at`, `error_text` |
| `test_dead_lettering_fifth_failure_terminal` | 5th failure → `failed` status; `next_attempt_at` preserved; zero 6th attempts |
| `test_crash_simulation_same_mock_dedup` | Worker crash after send; new worker with same mock finalizes; exactly one underlying send |
| `test_reclaim_expired_lease` | Expired lease reclaimed with fresh token, same attempt number; no duplicate attempts |
| `test_legacy_job_skipped` | Legacy job (no `request_jsonb`, empty `payload_hash`) marked `failed`; no attempts; no sends |
| `test_retry_max_attempts_constant` | `MAX_ATTEMPTS=5`, `RETRY_DELAYS=[30,60,120,240]` |
| `test_lease_duration_constant` | `LEASE_DURATION_SECONDS=300` |

**ORM/migration edit status:** **UNVERIFIED** — T3.11-C2 is a worker-only slice; no schema changes, migrations, or ORM edits were made in this slice. The baseline schema (`129ad17636e1` from T3.11-D) was pre-existing and unchanged.

**RC-4 status:** **ALL ACCEPTANCE CHECKS SATISFIED** — failed jobs visible with retry history; dead-letter after 5 attempts verified. RC-4 remains OPEN only in the sense that a production worker process (cron/systemd) is not deployed; the core worker logic and tests are complete.

---

### 8.18 T3.12 Verification Record — REMINDER SUPPRESSION VERIFIED — CLOSED

**Status:** **T3.12 VERIFIED — CLOSED** (2026-12-16) at Alembic head `t312a1b2c3d4` (parent `129ad17636e1`).  
**RC-3 status:** **CLOSED** (2026-12-16) — all 17 focused API and worker checks pass on disposable PostgreSQL port `55432`.  
**Verification database:** disposable PostgreSQL instance on port `55432` (`invoice_tracker` / `invoice_app`); primary dev DB on port `5432` untouched.

#### 8.18.1 Artifacts
- **Migration:** `backend/alembic/versions/t312a1b2c3d4_t312_delivery_suppression_schema.py` (`revision = 't312a1b2c3d4'`, `down_revision = '129ad17636e1'`): adds nullable `delivery_jobs.suppression_reason VARCHAR(64)` and extends `chk_delivery_status` (`queued`, `processing`, `sent`, `failed`, `suppressed`) and `chk_delivery_attempt_status` (`started`, `succeeded`, `failed`, `suppressed`).
- **ORM:** `backend/app/models/delivery_jobs.py` (`DeliveryStatus.suppressed`, `DeliveryAttemptStatus.suppressed`, `DeliveryJob.suppression_reason`, updated table-level CHECK constraints).
- **API:** `backend/app/api/delivery_jobs.py` (`DeliveryJobEnqueueRequest.purpose`, canonical request + `request_jsonb` + `payload_hash`/idempotency persistence, `_validate_reminder_target` for new `purpose="reminder"` jobs: allows only active-workspace `issued` invoices with `unpaid` or `partial` status; returns `422` with zero job writes for `paid`, `void`, or `draft` invoices, and `404` with zero job writes for missing or cross-workspace invoices).
- **Worker:** `backend/app/services/delivery_worker.py` (`_is_reminder_job`, `_check_reminder_eligibility`, `_suppress_attempt`, updated `process_delivery_jobs`): reloads the same-workspace `Invoice` (`populate_existing=True`) immediately before each `transport.send(job)` call (including retries and lease reclaims). A `paid` or `void` (or non-issued / missing) state visible at that final eligibility check blocks `MockTransport.send()` (zero transport sends) and atomically marks both the `DeliveryJob` and its matching `started` `DeliveryJobAttempt` as `suppressed` in one savepoint/transaction (recording `suppression_reason`, `finished_at`, and `error_text`, clearing `claim_token` and `lease_expires_at`, preserving `attempt_count`, rolling back both updates if either fails, and preventing further claims or retries). Ordinary delivery jobs without `purpose="reminder"` preserve existing behavior.
- **Focused test suites:** `backend/tests/test_t312_reminder_enqueue_api.py` (8 tests) and `backend/tests/test_t312_reminder_worker.py` (9 tests).

#### 8.18.2 Verification Commands & Results (disposable DB, port 55432)

| Check | Command | Result |
|---|---|---|
| Schema migration | `python -m alembic upgrade t312a1b2c3d4` | Exit code `0` (`129ad17636e1 -> t312a1b2c3d4`) |
| Applied revision & sole head | `python -m alembic current` / `python -m alembic heads` | Both `t312a1b2c3d4 (head)` (exit code `0`) |
| Schema drift | `python -m alembic check` | Exit code `0` (`No new upgrade operations detected.`) |
| Live CHECK & rolled-back fixture check | SQL fixture script on port `55432` | Exit code `0`; `delivery_jobs` accepts all 5 statuses and rejects invalid status; `delivery_job_attempts` accepts all 4 statuses and rejects invalid status; rolled back (`0` rows persisted) |
| Combined focused API + worker suite (17 tests) | `python -m pytest tests/test_t312_reminder_enqueue_api.py tests/test_t312_reminder_worker.py -v` | **17 passed, 0 failed** (4 warnings, 10.33s, exit code `0`) |

**Focused API tests (`backend/tests/test_t312_reminder_enqueue_api.py` — 8/8 passed):**
- Issued `unpaid` and `partial` invoices enqueue (`201`, `status=queued`, `request_jsonb["purpose"] == "reminder"`).
- `paid`, `void`, and `draft` invoices return `422` with zero job writes.
- Missing and cross-workspace invoices return `404` with zero job writes (workspace isolation).
- Idempotent replay returns `200` with the same `job_id` (even if the invoice later becomes `paid`).
- Reusing `Idempotency-Key` with changed `purpose` (omitted or different string) returns `409`.
- Ordinary delivery regression (no `purpose`, arbitrary `entity_id`) returns `201`, replays `200`, and conflicts `409` if replayed with `purpose="reminder"`.

**Focused worker tests (`backend/tests/test_t312_reminder_worker.py` — 9/9 passed, `MockTransport`):**
- `paid` and `void` after enqueue suppress (`invoice_paid` / `invoice_void`) with **zero mock sends**, `attempt_count=1` preserved, lease cleared, visible suppressed attempt, and zero further claims.
- `paid` and `void` before retry (attempt 1 failed, attempt 2 due) suppress with **zero new mock sends**, `attempt_count=2` preserved, and attempt history `[failed, suppressed]`.
- `paid` before expired-lease reclaim suppresses with **zero mock sends** and `attempt_count=1` preserved.
- Visible suppression history verified through `GET /v1/workspaces/{workspace_id}/delivery-jobs/{job_id}`.
- Stale-claim rejection: wrong `claim_token`, expired lease, and missing/non-started attempt all return `False` and roll back atomically without mutating the `processing` job.
- Eligible `unpaid` and `partial` reminder controls and ordinary delivery jobs send via `MockTransport` and finalize as `sent`.

#### 8.18.3 Explicit Limitations & Deployment Status
- **Check-to-send race limitation:** Reloading the `Invoice` immediately before `transport.send(job)` narrows the TOCTOU window, but because external email/webhook sends are not transactional with PostgreSQL, an invoice payment or void committed concurrently between the final eligibility `SELECT` and completion of the external transport call cannot be rolled back by the database.
- **Production deployment status:** **Not deployed.** Worker tests used `MockTransport` only; real email/webhook transport adapters and a production worker process (cron/systemd) are not deployed and require separate authorization. Primary dev DB on port `5432` was untouched.

---

### 8.19 Reconciled Phase 3 Checklist — Final Verdict, Scope Decision, Production Prerequisites & Carry-Overs

Reconciled against verified evidence through §8.24 in `docs/13`. **Phase 3 functional status: FUNCTIONALLY VERIFIED — CLOSED** at Alembic head `t313a1b2c3d4` on disposable PostgreSQL port `55432`.

- **Closed / verified functional slices in `docs/13`:**
  - `DEC-06` (§8.6)
  - `T3.1`–`T3.3`: portal token helpers, portal token CRUD/revocation, and public portal invoice read/PDF routes (§8.1–§8.3)
  - `T3.4`: customer-facing portal receipt download **VERIFIED — CLOSED** (`tests/test_portal_receipt.py` **10/10 passed** on disposable port `55432` at head `t313a1b2c3d4`, plus `T3.5` Playwright keyboard `200` download checks; §8.20, §8.23; gateway receipt type deferred to Phase 4 per §6)
  - `T3.5`: client portal frontend `/portal/[token]` **VERIFIED — CLOSED** (`frontend/src/app/portal/[token]/page.tsx`, Next.js `15.5.29` build, `1440px`/`375px` Playwright + `axe-core` pass on port `55432` at head `t312a1b2c3d4`, token-free screenshots `docs/qa/t35-portal/desktop-1440.png` and `docs/qa/t35-portal/mobile-375.png`; §8.20)
  - `T3.6` schema (`quotes`, `quote_lines`, composite FKs) & **`T3.7` Quotes HTTP API (`T3.7 HTTP API VERIFIED — CLOSED`, `RC-2` VERIFIED)**: migration chain replayed cleanly (`t39a6b7c8d9e` -> `t313a1b2c3d4`, `alembic check` exit `0`), `tests/test_t37_quotes_api.py` (**6/6 passed** including concurrent conversion) and `tests/test_quotes_t37.py` (**7/7 passed**) = **13/13 passed** on port `55432` at head `t313a1b2c3d4` (§8.23–§8.24)
  - `T3.8` schema (`recurring_templates`, `recurring_template_lines`, `recurring_occurrences`, composite FKs, `anchor_day`) & `T3.9` generation, concurrency, rollback-retry, scheduling, catch-up dates, and workspace isolation (`RC-1` & `RC-5` **VERIFIED** at unified head `t313a1b2c3d4` on port `55432`: `test_t39_focused.py` `1/1`, `test_t39_concurrency.py` `1/1`, `test_t39_rollback_retry.py` `1/1`, `test_t39_scheduling.py` `4/4` after catch-up `issue_date` test fix, `test_t39_catchup_dates.py` `1/1`, `test_t39_workspace_isolation.py` `4/4`; §8.23; historical `t39a6b7c8d9e` schema-boundary record preserved separately as `PARTIAL` in §8.4)
  - `T3.9-B` recurring-template create/list API and `T3.9-UI` `/recurring-templates` UI: **VERIFIED — CLOSED** (**17/17** T3.9 backend tests including `tests/test_t39_template_creation_api.py` `5/5`; Jan 31 → Feb 28 → Mar 31 generation with `anchor_day = 31`; production build; four Playwright + `axe-core` checks at `1440px`/`375px`; screenshots under `docs/qa/t39-ui/`; §8.5)
  - `T3.10`: `T3.10-S`/`P`/`C`/`R` backend slices and `T3.10-U` opening-balance import wizard (`/opening-balance-import`) build, recovery, conflict, and viewport accessibility closure (§8.8–§8.13)
  - `T3.11`: `T3.11-B`/`D`/`C1`/`C2`, with `RC-4` acceptance checks satisfied (`MockTransport`; §8.14–§8.17)
  - `T3.12`: schema, API, and worker reminder suppression at head `t312a1b2c3d4`, with `RC-3` **CLOSED** (`MockTransport`; §8.18)
  - `T3.13-S`, `T3.13-A`, and `T3.13-UI`: team invitations schema (`SCHEMA VERIFIED — CLOSED`), existing-account backend API (`API VERIFIED — CLOSED`, 10/10 focused tests including concurrent acceptance), and existing-account frontend (`VERIFIED — CLOSED`, `/settings` + signed-in `/invitations` paste-code flow, Next.js `15.5.29` build, 5 Playwright + `axe-core` checks at `1440px` and `375px`, screenshots under `docs/qa/t313-ui/`) at head `t313a1b2c3d4` on disposable PostgreSQL port `55432` (§8.21–§8.22)

#### 8.19.1 Final Scope Decision (Approved 2026-12-16)

- **New-user invitation onboarding — DEFERRED to a separate follow-up.** Existing-account invitations (`T3.13-S`/`T3.13-A`/`T3.13-UI`, §8.21–§8.22) are **VERIFIED — CLOSED** and cover inviting users who already have an active `User` account. Registration / password-setup for invited emails without an existing `User` account (plus optional resend and granular grants) is deferred to a separately authorized follow-up (`docs/10` §1 `FR-05`/`FR-06`). This approved deferral resolves the only remaining Phase 3 scope decision and does not block functional closure.

#### 8.19.2 Functional Acceptance Evidence (`RC-1`–`RC-5` at Head `t313a1b2c3d4`)

| Check | Verdict | Evidence |
|---|---|---|
| `RC-1` One invoice per recurring occurrence | **VERIFIED** | §4, §8.5, §8.23.2–§8.23.5: `test_t39_focused.py` `1/1`, `test_t39_concurrency.py` `1/1`, `test_t39_rollback_retry.py` `1/1`, and Jan 31 → Feb 28 → Mar 31 no-duplicate continuity via `tests/test_t39_template_creation_api.py` `5/5`; historical `t39a6b7c8d9e` boundary preserved separately as `PARTIAL` in §8.4 |
| `RC-2` Repeat-safe quote conversion | **VERIFIED — CLOSED** | §4, §8.23–§8.24: `tests/test_t37_quotes_api.py` `6/6` (including `201`/`200` repeat and `[200, 201]` concurrent conversion with one `Invoice` and one `quote.converted` audit event) + `tests/test_quotes_t37.py` `7/7` = `13/13` |
| `RC-3` Reminders suppressed when paid or void | **CLOSED** | §4, §8.18: `tests/test_t312_reminder_enqueue_api.py` `8/8` + `tests/test_t312_reminder_worker.py` `9/9` = `17/17` (`MockTransport`); verified at head `t312a1b2c3d4`, schema unchanged through `t313a1b2c3d4`; check-to-send race limitation documented in §8.18.3 |
| `RC-4` Visible delivery failure and retry history | **ACCEPTANCE CHECKS SATISFIED** | §4, §8.16–§8.17: `tests/test_t311c1_delivery_jobs_api.py` `8/8` and `tests/test_t311c2_delivery_worker.py` `12/12` (`MockTransport`), covering failure/retry history and dead-letter after 5 attempts; production worker deployment tracked separately in §8.19.3 |
| `RC-5` Workspace-local scheduling | **VERIFIED** | §4, §8.23.3–§8.23.5: `test_t39_scheduling.py` `4/4` (including Asia/Kolkata date boundary and catch-up), `test_t39_catchup_dates.py` `1/1`; historical `t39a6b7c8d9e` boundary preserved separately as `PARTIAL` in §8.4 |

#### 8.19.3 Production Prerequisites (Tracked Separately from Functional Closure)

These items are **not** part of the functional verdict and do not block Phase 3 functional closure; none were deployed or exercised against production during verification:

1. **Real delivery adapters (§8.17, §8.18.3):** `T3.11-C2` and `T3.12` were verified with `MockTransport` only. Production email/webhook transport adapters covering delivery/reminder jobs and invitation emails are not deployed.
2. **Production worker deployment (§8.17, §8.18.3):** worker logic is verified, but no production background worker process (cron/systemd) is deployed; this requires separate authorization.
3. **Production frontend deployment:** Next.js production builds (`T2.10`, `T3.9-UI`, `T3.10-U`, `T3.5`, `T3.13-UI`) are verified locally against disposable PostgreSQL port `55432`; production deployment has not been performed and requires separate authorization (`port 5432` primary dev DB untouched).
4. **Invitation email delivery (§8.21–§8.22):** `T3.13-A`/`T3.13-UI` return the one-time invite code in the API response only; real email delivery of invitations (requiring a production transport adapter and worker) is not deployed.
5. **Portal URL access-log redaction (§8.3, §8.20.3):** Uvicorn and reverse-proxy/load-balancer access-log redaction and retention policies for raw portal tokens in URLs remain unverified and must be checked before enabling external portal links.
6. **Phase 4 / Phase 5 dependencies (§6, §7):** portal `pay` action (`POST /v1/portal/invoices/{token}/pay`) and `receipts.source_type='gateway'` depend on Phase 4 Razorpay integration; manual screen-reader walkthrough (§7 item 1) is tracked for Phase 5; `DEC-14` frozen month-end reporting snapshots (§7 item 3) are tracked for Phase 4.

#### 8.19.4 Non-Blocking Carry-Overs (§7)

- Non-blocking dependency warnings (`HTTP_422_UNPROCESSABLE_ENTITY`, `TestClient`/`httpx`, cookie/multipart, Pydantic v2 `Config` warnings; §7 item 2, §8.18.2, §8.23).
- Windows `&`-path Next.js build invocation workaround (`node node_modules/next/dist/bin/next ...`, §7 item 5).

---

### 8.20 T3.5 Verification Record — CLIENT PORTAL FRONTEND VERIFIED — CLOSED

**Status:** **T3.5 VERIFIED — CLOSED** (2026-12-16) against disposable PostgreSQL port `55432` (`invoice_tracker` / `invoice_app`) at Alembic head `t312a1b2c3d4`. Primary dev DB on port `5432` untouched.

#### 8.20.1 Scope & Component
- **Portal route:** `frontend/src/app/portal/[token]/page.tsx` (`PortalPage`, `PortalInvoiceView`), rendered directly under `frontend/src/app/layout.tsx` without `AppShell`, staff sidebar, or staff session cookies (`0` cookies, `0` `<nav>`/`<aside>` elements).
- **Accessibility & layout fixes verified:**
  - Single semantic `<main>` landmark wrapping all portal states (missing-token error, loading skeleton, API/network error, and invoice summary view).
  - Responsive KPI summary grid (`grid grid-cols-1 gap-4 sm:grid-cols-3`): 3-column horizontal row on desktop (`1440px`) and 1-column vertical stack on mobile (`375px`).
  - Design-system button styling (`#006B61` primary `Download Invoice PDF`, `#DDE4EC`/`#142337` secondary `Download Payment Receipt`) with visible focus indicator (`outline: 2px solid #2563eb`).
  - Pay button remains deferred to Phase 4 gateway checkout (`POST /v1/portal/invoices/{token}/pay`, §3.6).

#### 8.20.2 Build & Browser Verification Results (disposable DB port `55432`, head `t312a1b2c3d4`)
- **Production build (`node node_modules/next/dist/bin/next build`):** Exit code `0`; zero type or lint errors (`/portal/[token]` dynamic route `4.86 kB`, `108 kB` First Load JS; all 13 static pages built).
- **Synthetic mixed-payment fixture:** Issued invoice `INV-T35-6E600C0A` (`₹20,000.00` total = `₹5,000.00` issued credit note + `₹15,000.00` active receipt allocation, `payment_status = 'paid'`, valid 7-day portal token).
- **Playwright (`msedge`) + `axe-core` results (`EXIT_CODE=0`, `"status": "passed"`):**

| Check | Desktop (`1440×1000`) | Mobile (`375×812`) |
|---|---|---|
| Staff session / landmarks | `0` cookies, `0` `<nav>`/`<aside>`, `1` `<main>` | `0` cookies, `0` `<nav>`/`<aside>`, `1` `<main>` |
| Mixed-payment invoice values | `Paid`, `₹5,000.00` credit notes applied, `₹0.00` outstanding | `Paid`, `₹5,000.00` credit notes applied, `₹0.00` outstanding |
| Responsive KPI grid | `3` columns (`top: 145` across all 3 cards) | `1` column stacked (`top: 205`, `307`, `409`) |
| Horizontal overflow | None (`scrollWidth = 1440 === innerWidth = 1440`) | None (`scrollWidth = 375 === innerWidth = 375`) |
| Keyboard `Download Invoice PDF` | Tab (`1`), `focusVisible: true`, `inViewport: true`, Enter → `200` `application/pdf` | Tab (`1`), `focusVisible: true`, `inViewport: true`, Enter → `200` `application/pdf` |
| Keyboard `Download Payment Receipt` | Tab (`1`), `focusVisible: true`, `inViewport: true`, Enter → `200` `application/pdf` | Tab (`1`), `focusVisible: true`, `inViewport: true`, Enter → `200` `application/pdf` |
| `axe-core` scan | **`0` violations**, **`0` incomplete**, `31` passes | **`0` violations**, **`0` incomplete**, `31` passes |
| Token-free screenshot | `docs/qa/t35-portal/desktop-1440.png` | `docs/qa/t35-portal/mobile-375.png` |

#### 8.20.3 Operational Items (Separate from Functional Acceptance)
- **Portal URL access-log redaction (§8.3):** Uvicorn was launched with `--no-access-log` during verification; production Uvicorn and reverse-proxy/load-balancer access-log redaction/retention for URL tokens remain unverified operational prerequisites before external portal activation.
- **Production deployment:** Not deployed; port `5432` (primary dev DB) untouched.

---

### 8.21 T3.13-S & T3.13-A Verification Record — EXISTING-ACCOUNT INVITATIONS CLOSED

**Status:**
- **T3.13-S:** **SCHEMA VERIFIED — CLOSED** (2026-12-16) at Alembic head `t313a1b2c3d4` (parent `t312a1b2c3d4`).
- **T3.13-A:** **API VERIFIED — CLOSED** (2026-12-16) at Alembic head `t313a1b2c3d4`.

**Verification database:** disposable PostgreSQL instance on port `55432` (`invoice_tracker` / `invoice_app`); primary dev DB on port `5432` untouched.

#### 8.21.1 Artifacts
- **Migration:** `backend/alembic/versions/t313a1b2c3d4_t3_13s_workspace_invitations_schema.py` (`revision = 't313a1b2c3d4'`, `down_revision = 't312a1b2c3d4'`): creates `workspace_invitations` with normalized `email` (`ck_workspace_invitations_email_normalized`), non-owner `role` (`ck_workspace_invitations_role`: `'accountant'`, `'staff'`, `'auditor'`), 64-char SHA-256 `token_hash` (`ck_workspace_invitations_token_hash_len`, `uq_workspace_invitations_token_hash`), mutually exclusive `accepted_at`/`revoked_at` (`ck_workspace_invitations_terminal_state`), lookup index `ix_workspace_invitations_ws_created`, and partial unique index `uq_workspace_invitations_pending_ws_email` (`UNIQUE (workspace_id, email) WHERE accepted_at IS NULL AND revoked_at IS NULL`).
- **ORM model:** `WorkspaceInvitation` in `backend/app/models/workspace_invitations.py`, registered and exported in `backend/app/models/__init__.py`.
- **API module:** `backend/app/api/invitations.py` (`workspace_invitations_router`, `invitations_accept_router`), registered in `backend/app/main.py`:
  - `POST /v1/workspaces/{workspace_id}/invitations` (`Owner` only via `Permission.WORKSPACE_MANAGE_MEMBERSHIPS`, `verify_trusted_origin`): validates active existing `User`, rejects existing memberships and unexpired pending invites (`409`), revokes an expired unaccepted invite (`invitation.revoked`) and creates its 7-day replacement (`invitation.created`) in one locked transaction, and returns raw `invite_token` once with `Cache-Control: no-store`.
  - `GET /v1/workspaces/{workspace_id}/invitations` (`Owner` only): lists workspace invitations excluding `invite_token` and `token_hash`.
  - `DELETE /v1/workspaces/{workspace_id}/invitations/{invitation_id}` (`Owner` only + `verify_trusted_origin`): locks and revokes pending workspace invitations (`404` missing/cross-workspace, `409` if already accepted), recording `invitation.revoked`.
  - `POST /v1/invitations/accept` (`get_current_user` + `verify_trusted_origin`, JSON body `{ "token": ... }`): hashes token to `token_hash`, locks invitation (`SELECT ... FOR UPDATE`), returns generic `404` for unknown/expired/revoked tokens, `403` for mismatched signed-in account email, and `409` for already-accepted tokens or existing `active`/`suspended` memberships without altering access; atomically marks `accepted_at`/`accepted_by`, inserts one `active` `Membership` with `can_issue_invoice=False`, `can_refund=False`, `can_export=False`, and emits `invitation.accepted` (no raw tokens or digests in lists, logs, or audit payloads).
- **Focused test file:** `backend/tests/test_t313a_invitations_api.py` (10 tests).

#### 8.21.2 Schema & API Verification Results (disposable DB, port 55432)

| Check | Command | Result |
|---|---|---|
| Schema migration | `python -m alembic upgrade t313a1b2c3d4` | Exit code `0` (`t312a1b2c3d4 -> t313a1b2c3d4`) |
| Applied revision & sole head | `python -m alembic current` / `python -m alembic heads` | Both `t313a1b2c3d4 (head)` (exit code `0`) |
| Schema drift | `python -m alembic check` | Exit code `0` (`No new upgrade operations detected.`) |
| Constraint & partial index checks | Rolled-back SQL fixture script on port `55432` | Exit code `0`; accepted `accountant`/`staff`/`auditor`; rejected `owner`/`bogus`, unnormalized/empty emails, short/duplicate `token_hash`, simultaneous `accepted_at`+`revoked_at`, and duplicate pending `(workspace_id, email)`; permitted cross-workspace email and replacement after revoke/accept (`0` persisted rows after rollback) |
| Focused invitation API suite (10 tests) | `python -m pytest tests/test_t313a_invitations_api.py -v` | **10 passed, 0 failed** (1 warning, 9.93s, exit code `0`) |

**Focused API test coverage (`backend/tests/test_t313a_invitations_api.py` — 10/10 passed):**
- `test_owner_create_list_accept_and_token_redaction`: `201` with `Cache-Control: no-store` and normalized email, `token_hash` digest stored, `GET /invitations` and `audit_events` redact `invite_token` and `token_hash`, accepted membership starts `active` with all grant flags `False`, replay returns `409`.
- `test_rbac_disallowed_roles_and_inactive_or_missing_accounts`: non-owners (`staff`, `accountant`, `auditor`, outsider) receive `403`; `role="owner"` and missing/inactive accounts receive `422`; unauthenticated accept returns `401`.
- `test_trusted_origin_enforced_on_all_writes`: untrusted `Origin` rejected (`403`) on create, revoke, and accept.
- `test_workspace_isolation_and_cross_workspace_revoke_404`: cross-workspace list (`403`), cross-workspace revoke (`404`), acceptance grants access strictly in the target workspace.
- `test_duplicate_unexpired_409_and_expired_replacement_transaction`: unexpired duplicate returns `409`; expired invite returns `404` on accept and is atomically revoked when replaced (`201`).
- `test_revoke_blocks_accept_and_accepted_cannot_be_revoked`: revoked token returns `404` on accept; revoking accepted invite returns `409`.
- `test_wrong_account_acceptance_rejected_without_consuming_invite`: wrong signed-in email returns `403`, leaving invite pending for the intended account (`200`).
- `test_existing_active_and_suspended_memberships_rejected_without_changing_access[active|suspended]`: create and accept return `409` while preserving existing role, grants, and `active`/`suspended` access (`suspended` stays `403` on workspace routes).
- `test_concurrent_acceptance_creates_one_membership_and_one_audit_event`: two concurrent `POST /v1/invitations/accept` threads produced `[200, 409]`, exactly `1` `Membership` row, and exactly `1` `invitation.accepted` `AuditEvent`.

#### 8.21.3 Deferred Follow-Up & Production Items (Separate Authorization Required)
- **Settings & acceptance UI (`T3.13-UI`, §8.22):** **VERIFIED — CLOSED** (2026-12-16) for existing accounts via owner-only `/settings` and signed-in `/invitations` paste-code acceptance (invite codes submitted in the `POST /v1/invitations/accept` JSON body, never in URL paths).
- **New-user onboarding:** **DEFERRED to a separate follow-up** per the approved scope decision (§8.19.1) — registration / password-setup flow for invited emails without an existing `User` account (plus resend / granular grants if authorized).
- **Email delivery & deployment:** production prerequisites tracked separately (§8.19.3) — real email transport adapter (`delivery_jobs` integration beyond the one-time response token) and production deployment.

---

### 8.22 T3.13-UI Verification Record — EXISTING-ACCOUNT INVITATIONS FRONTEND VERIFIED — CLOSED

**Status:** **T3.13-UI VERIFIED — CLOSED** (2026-12-16) against disposable PostgreSQL port `55432` (`invoice_tracker` / `invoice_app`) at Alembic head `t313a1b2c3d4`. Primary dev DB on port `5432` untouched.

#### 8.22.1 Frontend Artifacts & Flows
- **API client (`frontend/src/lib/api.ts`):** Added `InviteRole`, `InvitationStatus`, `InvitationOut`, `InvitationCreateOut`, and `InvitationAcceptOut` types, plus `listInvitations`, `createInvitation`, `revokeInvitation`, and `acceptInvitation` methods on `api`.
- **Navigation (`frontend/src/components/AppShell.tsx`, lines 131–138):** Added `/invitations` (`Accept Invite`, all signed-in roles) and `/settings` (`Settings`, `roles: ["owner"]`) to `navItems`.
- **Owner-only `/settings` (`frontend/src/app/settings/page.tsx`):** Wrapped in `AppShell` (`title="Workspace Settings"`, `subtitle="Team invitations and workspace access"`).
  - **Owners:** Render invite creation form (`email`, `role` in `accountant` | `staff` | `auditor`), a one-time in-memory `One-Time Invite Code Created` banner (`type="password"` masked input by default with `Reveal Code`/`Hide Code`, `Copy Invite Code`, and `Dismiss`), desktop table + mobile cards with `StatusBadge` statuses, and `Revoke` action on `pending` invitations.
  - **Non-owners:** Display workspace overview and an owner-only restriction status card without calling `listInvitations` or rendering create/list/revoke controls.
- **Signed-in `/invitations` paste-code flow (`frontend/src/app/invitations/page.tsx`):** Standalone signed-in page calling `api.me()` and `api.getWorkspace()` directly (instead of wrapping with `AppShell`, so signed-in users with `0` active memberships can still accept their first invite; redirects to `/login` on `401`).
  - Paste-code form (`type="password"` masked input by default with `Show`/`Hide` toggle) submits `{ token }` in the `POST /v1/invitations/accept` JSON body—never in URL paths.
  - Displays clear result feedback for `200` accepted, `403` wrong signed-in account, `404` unavailable/revoked/expired invite, and `409` already accepted/existing membership.
  - On `200` acceptance, calls `refreshAccountAndWorkspaces` immediately so the workspace list updates in-place (tested from `0` initial memberships to active membership) and enables `Open Workspace` / `Open` using `sessionStorage("active_workspace_id")`.
  - Raw invite codes remain in React component memory only until dismissed/cleared and are excluded from URLs, `localStorage`/`sessionStorage`, logs, and screenshots.

#### 8.22.2 Build & Playwright/Axe Results (disposable DB port `55432`, head `t313a1b2c3d4`)
- **Next.js production build (`node node_modules/next/dist/bin/next build`):** `EXIT_CODE=0`, compiled in `8.4s`, zero type or lint errors, 15 static pages built including `/invitations` (`3.91 kB`, `110 kB` First Load JS) and `/settings` (`3.05 kB`, `114 kB` First Load JS).
- **Playwright (`msedge`) + `axe-core` run** (`uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log` on disposable port `55432` + `node node_modules/next/dist/bin/next start -H localhost -p 3000`): `EXIT_CODE=0`, `"status": "passed"`, `0` horizontal overflow across all five checked states, JSON-body token transmission verified on `POST /v1/invitations/accept`, and zero raw invite codes present in `window.location.href`, `localStorage`, `sessionStorage`, `document.body.innerText`, or screenshot images:

| Checked State | Viewport & Width Check | `axe-core` Result | Screenshot Path |
|---|---|---|---|
| `Settings Owner Create (1440px)` | `[1440, 1440]` (`0` overflow) | `0` violations, `0` incomplete, `42` passes | `docs/qa/t313-ui/settings-owner-1440.png` |
| `Settings Owner List (375px)` | `[375, 375]` (`0` overflow) | `0` violations, `0` incomplete, `40` passes | `docs/qa/t313-ui/settings-owner-375.png` |
| `Invitations Accepted (1440px)` | `[1440, 1440]` (`0` overflow) | `0` violations, `0` incomplete, `36` passes | `docs/qa/t313-ui/invitations-1440.png` |
| `Settings Non-Owner (1440px)` | `[1440, 1440]` (`0` overflow) | `0` violations, `0` incomplete, `31` passes | `docs/qa/t313-ui/settings-non-owner-1440.png` |
| `Invitations Accepted (375px)` | `[375, 375]` (`0` overflow) | `0` violations, `0` incomplete, `36` passes | `docs/qa/t313-ui/invitations-375.png` |

**Focused interactive flows verified in Playwright:**
- Owner navigates to `/settings` on desktop (`1440px`), creates an `accountant` invite, copies the masked one-time invite code (`Copy Invite Code` → `Copied`), dismisses the banner, creates and revokes a `staff` invite (`Revoked`), and creates an `auditor` invite on mobile (`375px`).
- Wrong signed-in account on `/invitations` receives `"Wrong account:"` (`403`) for another user's code and `"Unavailable invite:"` (`404`) for the revoked code.
- Signed-in invitee with `0` initial memberships sees `"You do not belong to any active workspace yet."` on `/invitations`, submits the pasted code via `POST /v1/invitations/accept` JSON body, sees `"Invitation accepted"`, immediately receives the refreshed workspace list containing `"T3.13-UI QA Workspace e8ad2953"`, gets `"already been accepted"` (`409`) on replay, clicks `Open` to enter `"Dashboard"` with the `Settings` nav link hidden (`count == 0`), and on direct `/settings` visit sees `"Only workspace owners can create, view, or revoke team invitations"` with `0` `Create Invite` buttons.
- Mobile (`375×812`) invitee accepts the `auditor` invite on `/invitations` and sees the refreshed workspace list.

#### 8.22.3 Deferred Follow-Up & Production Items (Not in T3.13-UI Scope)
- **New-user onboarding:** **DEFERRED to a separate follow-up** per the approved scope decision (§8.19.1) — registration / password-setup flow for invited emails without an existing `User` account (plus optional resend / granular grants if authorized).
- **Invitation email delivery & deployment:** production prerequisites tracked separately (§8.19.3) — real email transport adapter (`delivery_jobs` integration beyond the one-time copied invite code) and production deployment.

---

### 8.23 Phase 3 Closure Verification Record — T3.4, T3.6–T3.8, and T3.9 (`RC-1`, `RC-2`, `RC-5`) at Head `t313a1b2c3d4`

**Verification database:** Disposable PostgreSQL on port `55432` (`current_database() = 'invoice_tracker'`, `current_user = 'invoice_app'`, `inet_server_port() = 55432`, `alembic current == alembic heads == t313a1b2c3d4`). Primary dev DB on port `5432` untouched.

#### 8.23.1 `T3.4` Portal Receipt Download — VERIFIED — CLOSED
- **Suite:** `backend/tests/test_portal_receipt.py`
- **Result:** **10 passed, 0 failed, 0 skipped** (`66 warnings`, `9.28s`, exit code `0`) at head `t313a1b2c3d4` on disposable port `55432`.
- **Verified assertions:** Full single-receipt PDF download (`Cache-Control: no-store`, `RECEIPT-{invoice_number}.pdf`, customer allowlist with no internal IDs/reasons), itemized multi-receipt installments with byte-for-byte determinism, split-receipt isolation across invoices, cash payment + credit-note exclusion of credit-note amounts from the receipt PDF, `404` generic unavailable denial for unpaid / partial / credit-note-only / reversed-allocation / invalid / unknown / revoked / expired links with no raw token echo, complemented by `T3.5` Playwright keyboard `200` receipt downloads (§8.20.2). Gateway-paid receipt `source_type='gateway'` remains a Phase 4 dependency (§6).

#### 8.23.2 Combined `T3.7` Quote + `T3.9` Recurring Run (Original 13-Pass / 1-Fail Record Preserved)
After updating fail-closed DB guards in the five fixture-compatible suites (`tests/test_quotes_t37.py`, `test_t39_focused.py`, `test_t39_concurrency.py`, `test_t39_rollback_retry.py`, `test_t39_scheduling.py`) to require `invoice_tracker / invoice_app / port 55432` and live Alembic revision `t313a1b2c3d4` (credentials redacted), all five files ran once:
- **Combined outcome:** **13 passed, 1 failed, 0 skipped** (`2 warnings`, `5.48s`, exit code `1`):
  - `tests/test_quotes_t37.py`: **7 passed, 0 failed, 0 skipped** (`test_quote_lines_table_exists`, `test_quote_lines_fk_constraint`, `test_quote_lines_zero_tax_line`, `test_quote_lines_fractional_rounding`, `test_quote_lines_workspace_isolation`, `test_quote_conversion_atomicity`, `test_quote_conversion_preserves_customer_and_lines`).
  - `test_t39_focused.py`: **1 passed, 0 failed, 0 skipped** (`TestT39Focused::test_first_run_and_retry_same_draft_id`).
  - `test_t39_concurrency.py`: **1 passed, 0 failed, 0 skipped** (`test_concurrent_generation_of_one_occurrence`).
  - `test_t39_rollback_retry.py`: **1 passed, 0 failed, 0 skipped** (`test_rollback_then_clean_retry`).
  - `test_t39_scheduling.py`: **3 passed, 1 failed, 0 skipped** — `test_monthly_anchor_non_leap_year`, `test_leap_year_anchor`, and `test_workspace_local_date_boundary` passed; `test_bounded_catch_up_oldest_first_and_idempotent` failed at line 328 on a stale test assertion expecting backdated draft `issue_date`s (`[date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 3)]`) instead of `[date(2026, 1, 4), date(2026, 1, 4), date(2026, 1, 4)]`.

#### 8.23.3 Catch-Up Assertion Correction & Separate `test_t39_scheduling.py` Rerun
- **Documented rule reconciliation:** Per §8.4 (catch-up date policy and 2026-12-16 repair note) and `backend/app/services/recurring_generation.py` (`today = _workspace_today()` passed to `_generate_for_occurrence`), catch-up drafts use the **current workspace-local date** as `issue_date` (`2026-01-04` when frozen at `2026-01-04 12:00:00 Asia/Kolkata`) rather than backdating to `occ.scheduled_date`, while preserving each occurrence's original `scheduled_date` (`2026-01-01..03`).
- **Test update & separate rerun:** Updated `test_bounded_catch_up_oldest_first_and_idempotent` in `backend/test_t39_scheduling.py` to expect `[date(2026, 1, 4), date(2026, 1, 4), date(2026, 1, 4)]` across the three generated drafts while preserving first-run oldest-two generation (`created == 2`), `occ1/2/3.scheduled_date` (`Jan 1`, `Jan 2`, `Jan 3`), and the third-run `created == 0` idempotency assertion.
- **Rerun result (`test_t39_scheduling.py`):** **4 passed, 0 failed, 0 skipped** (`2.12s`, exit code `0`) on port `55432` at head `t313a1b2c3d4`:
  - `test_monthly_anchor_non_leap_year` **PASSED**
  - `test_leap_year_anchor` **PASSED**
  - `test_workspace_local_date_boundary` **PASSED**
  - `test_bounded_catch_up_oldest_first_and_idempotent` **PASSED**

#### 8.23.4 Remaining `T3.9` Catch-Up Dates & Workspace Isolation Run (Port `55432`, Head `t313a1b2c3d4`)
- **Fail-closed DB guard update:** Replaced hardcoded port-`5432` `DB_URL` strings in `backend/test_t39_catchup_dates.py` and `backend/test_t39_workspace_isolation.py` with `DATABASE_URL` plus fail-closed checks (redacting credentials via `make_url(...).render_as_string(hide_password=True)`, rejecting any non-`invoice_tracker / invoice_app / port 55432` target before connecting, and verifying live `current_database()`, `current_user`, `inet_server_port()`, and `alembic_version == ['t313a1b2c3d4']` before fixture writes), keeping all product assertions intact.
- **Command (`credentials redacted`):** `python -m pytest test_t39_catchup_dates.py test_t39_workspace_isolation.py -v`
- **Result:** **5 passed, 0 failed, 0 skipped** (`1.97s`, exit code `0`) on disposable PostgreSQL port `55432` at head `t313a1b2c3d4`:
  - `backend/test_t39_catchup_dates.py` (**1/1 passed**): `test_catchup_draft_dates` **PASSED** (confirms `occurrence.scheduled_date` remains `2026-01-31` while catch-up `draft.issue_date` uses `workspace_today`).
  - `backend/test_t39_workspace_isolation.py` (**4/4 passed**): `test_recurring_template_lines_same_workspace_succeeds`, `test_recurring_occurrences_same_workspace_succeeds`, `test_recurring_template_lines_cross_workspace_rejected` (`fk_recurring_template_lines_workspace_template`), and `test_recurring_occurrences_cross_workspace_rejected` (`fk_recurring_occurrences_workspace_template`) all **PASSED**.

#### 8.23.5 Acceptance Criteria & Slice Reconciliation (`RC-1`, `RC-2`, `RC-5`, `T3.6`–`T3.9`)
- **RC-1 (`One invoice per recurring occurrence`) — VERIFIED at head `t313a1b2c3d4`:**
  - `test_t39_focused.py::TestT39Focused::test_first_run_and_retry_same_draft_id`: creates one `₹5,000` draft (`status="generated"`, `draft_invoice_reference == first_draft_id`) and returns the exact same draft ID on retry (`draft_count == 1`, `occurrence_count == 1`).
  - `test_t39_concurrency.py::test_concurrent_generation_of_one_occurrence`: two barrier-synchronized sessions return identical draft IDs (`outcomes["A"] == outcomes["B"]`), `draft_count == 1`, `occurrence_count == 1`, `total_minor == 500000`, and a single schedule advance (`next_run_date == date(2026, 2, 15)`).
  - `test_t39_rollback_retry.py::test_rollback_then_clean_retry`: injected post-flush failure commits `0` drafts/`0` lines/`0` audit events and leaves `occ.status == "pending"` and `next_run_date` unchanged; clean retry persists `1` draft, `1` line, `1` audit event, and `1` schedule advance (`date(2026, 4, 15)`).
- **RC-2 (`Repeat-safe quote conversion`) — VERIFIED at head `t313a1b2c3d4`:**
  - `tests/test_quotes_t37.py::test_quote_conversion_atomicity`: converts an `accepted` quote once (`status="converted"`), returns the identical `draft_invoice_id` on second call (`len(drafts) == 1`).
  - `tests/test_quotes_t37.py::test_quote_conversion_preserves_customer_and_lines`: verifies converted draft matches quote `customer_id`, `workspace_id`, and `total_minor >= 0`.
  - See §8.24 for full HTTP API repeat and concurrent conversion verification (`6/6` HTTP + `7/7` DB/CRUD).
- **RC-5 (`Workspace-local scheduling`) — VERIFIED at head `t313a1b2c3d4`:**
  - `test_t39_scheduling.py::test_monthly_anchor_non_leap_year` & `test_leap_year_anchor`: verify `anchor_day=31` preservation across Feb 28 (`2026-03-31`) and leap-year Feb 29 (`2028-03-31`).
  - `test_t39_scheduling.py::test_workspace_local_date_boundary`: verifies `Asia/Kolkata` boundary (`0` drafts at `2026-01-14 23:59:59`, `1` draft at `2026-01-15 00:00:00` while UTC is `2026-01-14 18:30`, advancing `next_run_date` to `2026-02-15`).
  - `test_t39_scheduling.py::test_bounded_catch_up_oldest_first_and_idempotent`: verifies bounded oldest-first catch-up (`limit=2`: `2` then `1` then `0`), preserved occurrence `scheduled_date`s (`Jan 1–3`), schedule advance (`2026-04-01`), and `issue_date == date(2026, 1, 4)` on all three drafts.
  - `test_t39_catchup_dates.py::test_catchup_draft_dates`: confirms catch-up draft uses `workspace_today` while occurrence retains `scheduled_date = 2026-01-31`.
- **T3.6 / T3.7 / T3.8 / T3.9 reconciliation notes:**
  - **T3.6 & T3.8 (`SCHEMA VERIFIED — CLOSED`):** Migration chain replay (§8.4), clean `alembic check` at `t313a1b2c3d4` (§8.21.2), `test_quotes_t37.py` schema/FK/isolation tests, and `test_t39_workspace_isolation.py` (`4/4`) confirm schema and ORM alignment.
  - **T3.7 (`RC-2` & HTTP API verified — CLOSED in §8.24):** `tests/test_quotes_t37.py` (`7/7`) + `tests/test_t37_quotes_api.py` (`6/6`) = **13/13 passed** on port `55432` at head `t313a1b2c3d4`.
  - **T3.9 (`RC-1` & `RC-5` verified at `t313a1b2c3d4`; historical boundary kept separate):** Historical isolated `t39a6b7c8d9e` boundary failure (`UndefinedColumn: is_opening_balance`, §8.4) remains separately documented as `PARTIAL`; at unified head `t313a1b2c3d4`, all `T3.9` suites (`test_t39_focused.py` `1/1`, `test_t39_concurrency.py` `1/1`, `test_t39_rollback_retry.py` `1/1`, `test_t39_scheduling.py` `4/4`, `test_t39_catchup_dates.py` `1/1`, `test_t39_workspace_isolation.py` `4/4`) passed on port `55432`. Recurring-template creation API and UI are closed in §8.5 (`T3.9-B`/`T3.9-UI`; `tests/test_t39_template_creation_api.py` `5/5`, **17/17** T3.9 backend tests).

---

### 8.24 T3.7 Verification Record — QUOTES HTTP API VERIFIED — CLOSED (`RC-2`)

**Status:** **T3.7 HTTP API VERIFIED — CLOSED** (2026-12-16) and **RC-2 VERIFIED** against disposable PostgreSQL port `55432` (`invoice_tracker` / `invoice_app`) at Alembic head `t313a1b2c3d4`. Zero schema/migration changes; primary dev DB on port `5432` untouched.

#### 8.24.1 Implemented Artifacts
- **Schemas (`backend/app/schemas/quote_line.py`, `backend/app/schemas/quote.py`):** Removed nonexistent model fields (`terms`, `accepted_at`, `accepted_by`); defined `QuoteLineInput`, `QuoteLineOut`, `QuoteCreate`, `QuoteUpdate` (with required `expected_version: int`), `QuoteAccept` (optional `expected_version`), `QuoteOut`, and `QuoteConvertOut` (`quote_id`, `draft_invoice_id`, `status`, `replayed`, `subtotal_minor`, `tax_total_minor`, `total_minor`, `line_count`).
- **CRUD / Domain Conversion (`backend/app/crud/quotes.py`):**
  - Workspace-scoped `create_quote`, `get_quote`, `get_quotes`, `edit_quote` (enforces `expected_version` optimistic lock → `409`, `draft`/`sent` editability, valid transitions, `valid_until >= quoted_date`, `ROUND_HALF_UP` line totals > 0, `quote.updated` audit event), and `accept_quote` (`draft`/`sent` → `accepted`, optional `expected_version`, `quote.accepted` audit event).
  - Atomic `convert_quote_to_draft`: acquires `lock_financial_workspace` then workspace-scoped `Quote ... FOR UPDATE`; creates draft `Invoice` (`lifecycle_status='draft'`, `payment_status='unpaid'`, `currency_code=ws.base_currency`, `tax_total_minor=0`) + copied `InvoiceLine`s (`round_half_up_line_subtotal`), sets `quote.status = 'converted'` + `quote.converted_invoice_id`, increments `quote.version`, and writes one `quote.converted` `AuditEvent` in a single transaction (`replayed=False`); on repeat conversion returns `replayed=True` with original `draft_invoice_id` and persisted `Invoice`/`InvoiceLine` totals.
- **Router & Registration (`backend/app/api/quotes.py`, `backend/app/main.py`):** Registered all six workspace-scoped routes under `/v1/workspaces/{workspace_id}/quotes` (`POST`, `GET` list, `GET` detail, `PATCH`, `POST /accept`, `POST /convert`) enforcing `session_token` cookie + `WorkspaceContext`, `Permission.WORKSPACE_READ` on reads, `Permission.BILLING_WRITE_DRAFT` + `verify_trusted_origin` on all `POST`/`PATCH` writes, and `201` (initial) / `200` (repeat replay) on `/convert` (`docs/05` §3.6).
- **Focused HTTP suite (`backend/tests/test_t37_quotes_api.py`, 6 tests):** Covers RBAC & trusted origin (`owner`/`accountant`/`staff`/`auditor`/suspended/unauthenticated), cross-workspace isolation (`403` cross-WS path, `404` cross-WS quote or customer), stale `expected_version` (`409`) & lifecycle validation (`409`/`422`), newly created quote lifecycle + repeat `200` conversion, conversion of a quote with pre-existing DB `QuoteLine`s + repeat `200`, and two-thread barrier-synchronized concurrent conversion (`[200, 201]`, identical `draft_invoice_id` & persisted totals, `1` `Invoice`, `1` `quote.converted` `AuditEvent`).

#### 8.24.2 Verification Runs on Disposable PostgreSQL Port `55432` (Head `t313a1b2c3d4`)
- **Command (`credentials redacted`):** `python -m pytest tests/test_t37_quotes_api.py tests/test_quotes_t37.py -v`
- **Initial run (preserved):** **12 passed, 1 failed, 0 skipped** (`8.51s`, exit code `1`). All functional/product assertions passed across all 13 tests—including concurrent `[200, 201]` conversion, `1` `Invoice`, `1` `quote.converted` `AuditEvent`, and `q_row.status == "converted"`—failing solely in `test_concurrent_conversion_yields_one_draft_and_one_audit_event`'s `finally:` DB teardown (`NotNullViolation` on `quotes.workspace_id` triggered when `DELETE FROM workspaces` cascaded `customers` against `fk_quotes_workspace_customer`'s `ON DELETE SET NULL` composite FK).
- **Fix & final rerun:** Updated the test's `finally:` cleanup order to delete `Quote` and `Invoice` rows before `Workspace`, cleared the aborted test workspace on port `55432`, and reran cleanly:
  - **Result:** **13 passed, 0 failed, 0 skipped** (`3 warnings`, `8.02s`, exit code `0`):
    - `tests/test_t37_quotes_api.py`: **6/6 passed** (`test_rbac_and_trusted_origin`, `test_cross_workspace_isolation`, `test_stale_edits_and_lifecycle_validation`, `test_newly_created_quote_edit_accept_convert_and_repeat_200`, `test_convert_quote_with_existing_db_lines_and_repeat_200`, `test_concurrent_conversion_yields_one_draft_and_one_audit_event`).
    - `tests/test_quotes_t37.py`: **7/7 passed** (`test_quote_lines_table_exists`, `test_quote_lines_fk_constraint`, `test_quote_lines_zero_tax_line`, `test_quote_lines_fractional_rounding`, `test_quote_lines_workspace_isolation`, `test_quote_conversion_atomicity`, `test_quote_conversion_preserves_customer_and_lines`).

---

**End of Phase 3 plan.** **Phase 3 FUNCTIONALLY VERIFIED — CLOSED** on disposable PostgreSQL port `55432` up to Alembic head `t313a1b2c3d4`, based on existing `RC-1`–`RC-5` evidence (§4, §8.5, §8.16–§8.18, §8.23–§8.24; consolidated in §8.19.2): **T3.1–T3.5** (§8.1–§8.3, §8.20, §8.23), **T3.6** schema & **T3.7 HTTP API** (`RC-2` **VERIFIED — CLOSED**, §8.23–§8.24), **T3.8** schema & **T3.9** `RC-1`/`RC-5`/catch-up/workspace-isolation at head `t313a1b2c3d4` (§8.23; historical `t39a6b7c8d9e` boundary preserved separately in §8.4), **T3.9-B** recurring-template create/list API & **T3.9-UI** `/recurring-templates` UI (**VERIFIED — CLOSED**, 17 passing backend tests, Jan 31 → Feb 28 → Mar 31 generation, production build, four Playwright + `axe-core` checks, screenshots under `docs/qa/t39-ui/`, §8.5), **T3.10** (`T3.10-S/P/C/R/U` including `/opening-balance-import` wizard UI, §8.8–§8.13), **T3.11** (`RC-4` acceptance checks satisfied, §8.14–§8.17), **T3.12** (`RC-3 CLOSED`, §8.18), and **T3.13-S / T3.13-A / T3.13-UI** (§8.21–§8.22). **Approved scope decision:** new-user invitation onboarding (registration/password-setup for invited emails without an existing `User` account) is **deferred to a separate follow-up** (§8.19.1). **Production prerequisites** (real delivery adapters, production worker deployment, production frontend deployment, invitation email delivery, portal URL access-log redaction, and Phase 4/5 dependencies) are tracked separately in §8.19.3 and do not block functional closure. Port `5432` (primary dev DB) untouched.
